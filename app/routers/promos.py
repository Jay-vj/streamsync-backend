from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.config import supabase
from app.dependencies.auth import get_current_user

router = APIRouter(prefix="/promos", tags=["promos"])

PHT = timezone(timedelta(hours=8))
DISCOUNT_TYPES = ("percent", "fixed")


def _today() -> date:
    return datetime.now(PHT).date()


def _d(value) -> Optional[date]:
    return date.fromisoformat(str(value)[:10]) if value else None


def _require_admin(user: dict) -> None:
    if (user.get("role") or "").lower() != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")


def _in_window(promo: dict, today: date) -> bool:
    start, end = _d(promo.get("valid_from")), _d(promo.get("valid_until"))
    return (start is None or today >= start) and (end is None or today <= end)


def calc_discount(promo: dict, subtotal: float) -> float:
    value = float(promo["discount_value"])
    raw = subtotal * value / 100 if promo["discount_type"] == "percent" else value
    return round(min(max(raw, 0.0), max(subtotal, 0.0)), 2)


def check_promo(code: str, subtotal: float, event_date: str):
    """Validate a code. Returns (promo_row, discount). Raises 422 with a client-friendly message."""
    code = (code or "").strip().upper()
    rows = supabase.table("promos").select("*").eq("code", code).execute().data
    if not rows:
        raise HTTPException(status_code=422, detail="That promo code doesn't exist.")
    promo = rows[0]
    if not promo["is_active"]:
        raise HTTPException(status_code=422, detail="This promo is no longer active.")

    today = _today()
    start, end = _d(promo.get("valid_from")), _d(promo.get("valid_until"))
    if start and today < start:
        raise HTTPException(status_code=422, detail=f"This promo starts on {start:%b %d, %Y}.")
    if end and today > end:
        raise HTTPException(status_code=422, detail=f"This promo expired on {end:%b %d, %Y}.")

    min_days = promo.get("min_days_advance")
    if min_days:
        try:
            ev = _d(event_date)
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid event date.")
        if ev is None or (ev - today).days < min_days:
            raise HTTPException(
                status_code=422,
                detail=f"This promo needs the event to be at least {min_days} days from today.",
            )
    return promo, calc_discount(promo, subtotal)


# ---------------------------------------------------------------- public / client

@router.get("/active")
def active_promos():
    """Landing page: promos that are switched on and inside their dates. No login needed."""
    rows = (
        supabase.table("promos")
        .select("code, title, description, discount_type, discount_value, min_days_advance, valid_from, valid_until")
        .eq("is_active", True)
        .order("created_at")
        .execute()
        .data
        or []
    )
    today = _today()
    return [r for r in rows if _in_window(r, today)]


@router.get("/validate")
def validate_promo(
    code: str = Query(...),
    subtotal: float = Query(0, ge=0),
    event_date: str = Query(...),
    user=Depends(get_current_user),
):
    promo, discount = check_promo(code, subtotal, event_date)
    return {
        "valid": True,
        "discount": discount,
        "promo": {
            "code": promo["code"],
            "title": promo["title"],
            "discount_type": promo["discount_type"],
            "discount_value": float(promo["discount_value"]),
        },
    }


# ---------------------------------------------------------------- admin

class PromoIn(BaseModel):
    code: str = Field(..., min_length=3, max_length=30)
    title: str
    description: Optional[str] = None
    discount_type: str                       # "percent" | "fixed"
    discount_value: float = Field(..., gt=0)
    min_days_advance: Optional[int] = Field(None, ge=0)
    valid_from: Optional[str] = None
    valid_until: Optional[str] = None
    is_active: bool = True


class PromoUpdate(BaseModel):
    code: Optional[str] = Field(None, min_length=3, max_length=30)
    title: Optional[str] = None
    description: Optional[str] = None
    discount_type: Optional[str] = None
    discount_value: Optional[float] = Field(None, gt=0)
    min_days_advance: Optional[int] = Field(None, ge=0)
    valid_from: Optional[str] = None
    valid_until: Optional[str] = None
    is_active: Optional[bool] = None


def _clean(data: dict) -> dict:
    if data.get("code"):
        data["code"] = data["code"].strip().upper()
    if data.get("discount_type") and data["discount_type"] not in DISCOUNT_TYPES:
        raise HTTPException(status_code=400, detail="discount_type must be 'percent' or 'fixed'")
    if data.get("discount_type") == "percent" and (data.get("discount_value") or 0) > 100:
        raise HTTPException(status_code=400, detail="A percent discount can't be more than 100")
    for k in ("valid_from", "valid_until"):
        if data.get(k) == "":
            data[k] = None
    return data


@router.get("/")
def list_promos(user=Depends(get_current_user)):
    """Admin: every promo, with how many bookings used it."""
    _require_admin(user)
    promos = supabase.table("promos").select("*").order("created_at", desc=True).execute().data or []
    codes = [p["code"] for p in promos]
    used: dict = {}
    if codes:
        rows = supabase.table("bookings").select("promo_code").in_("promo_code", codes).execute().data or []
        for r in rows:
            used[r["promo_code"]] = used.get(r["promo_code"], 0) + 1
    for p in promos:
        p["times_used"] = used.get(p["code"], 0)
    return promos


@router.post("/")
def create_promo(body: PromoIn, user=Depends(get_current_user)):
    _require_admin(user)
    data = _clean(body.dict())
    if supabase.table("promos").select("id").eq("code", data["code"]).execute().data:
        raise HTTPException(status_code=409, detail="A promo with this code already exists.")
    res = supabase.table("promos").insert(data).execute()
    if not res.data:
        raise HTTPException(status_code=500, detail="Failed to create promo")
    return res.data[0]


@router.patch("/{promo_id}")
def update_promo(promo_id: int, body: PromoUpdate, user=Depends(get_current_user)):
    """Edit a promo or switch it on/off (send {"is_active": false}). Promos are never deleted."""
    _require_admin(user)
    data = _clean(body.dict(exclude_unset=True))
    if not data:
        raise HTTPException(status_code=400, detail="Nothing to update")
    data["updated_at"] = datetime.utcnow().isoformat()
    res = supabase.table("promos").update(data).eq("id", promo_id).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="Promo not found")
    return res.data[0]