from datetime import date, datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.config import supabase
from app.dependencies.auth import get_current_user
from app.utils.cache import cached, invalidate
from app.utils.inventory import (
    FREQUENT_DAMAGE_THRESHOLD,
    availability_info,
    is_frequently_damaged,
    move_units,
    recent_damage_counts,
    set_unavailable_counts,
)

router = APIRouter()

EQUIPMENT_COLUMNS = (
    "id, category_id, name, qr_code, status, total_quantity, available_quantity, "
    "damaged_qty, under_repair_qty, lost_qty, last_maintained_at, updated_at, notes, "
    "equipment_categories(name)"
)


# ---------------------------------------------------------------- helpers

def _role(user: dict) -> str:
    return (user.get("role") or "").lower()


def require_admin(user: dict) -> None:
    if _role(user) != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")


def require_staff_or_admin(user: dict) -> None:
    if _role(user) not in ("staff", "admin"):
        raise HTTPException(status_code=403, detail="Staff or admin access required")


def _user_name(user_id: str) -> Optional[str]:
    rows = supabase.table("users").select("name").eq("id", user_id).execute().data
    return rows[0]["name"] if rows and rows[0].get("name") else None


def _names(ids) -> dict:
    ids = [i for i in {*ids} if i]
    if not ids:
        return {}
    rows = supabase.table("users").select("id, name").in_("id", ids).execute().data or []
    return {u["id"]: u.get("name") or "Unknown" for u in rows}


def _shape(row: dict, damage: dict) -> dict:
    """Equipment row + Available/Unavailable summary + frequent-damage badge."""
    count = damage.get(row["id"], 0)
    return {
        **row,
        **availability_info(row),
        "damage_count": count,
        "frequently_damaged": is_frequently_damaged(count),
    }


# ---------------------------------------------------------------- categories

class EquipmentCategoryCreate(BaseModel):
    name: str
    description: str | None = None


@router.get("/equipment-categories")
def get_equipment_categories():
    response = supabase.table("equipment_categories").select("*").execute()
    return response.data


@router.post("/equipment-categories")
def create_equipment_category(payload: EquipmentCategoryCreate, user=Depends(get_current_user)):
    require_admin(user)
    response = supabase.table("equipment_categories").insert({
        "name": payload.name,
        "description": payload.description,
    }).execute()
    return response.data


# ---------------------------------------------------------------- equipment list

@router.get("/equipment")
def get_equipment(
    limit: Optional[int] = Query(None, ge=1, le=200),
    offset: int = Query(0, ge=0),
    search: Optional[str] = None,
    category: Optional[str] = None,
):
    """
    Without `limit`: the full list (old behaviour - other screens rely on it).
    With `limit` / `offset`: one page -> {items, total, limit, offset}.
    Every row also carries usable_quantity, unavailable_reasons, damage_count
    and frequently_damaged.
    """
    damage = recent_damage_counts()

    if limit is None:
        rows = supabase.table("equipment").select(EQUIPMENT_COLUMNS).order("name").execute().data or []
        return [_shape(r, damage) for r in rows]

    q = supabase.table("equipment").select(EQUIPMENT_COLUMNS, count="exact")
    if search:
        q = q.ilike("name", f"%{search.strip()}%")
    if category and category.lower() != "all":
        cats = supabase.table("equipment_categories").select("id").ilike("name", f"%{category}%").execute().data or []
        ids = [c["id"] for c in cats]
        if not ids:
            return {"items": [], "total": 0, "limit": limit, "offset": offset}
        q = q.in_("category_id", ids)
    res = q.order("name").range(offset, offset + limit - 1).execute()
    return {
        "items": [_shape(r, damage) for r in (res.data or [])],
        "total": res.count or 0,
        "limit": limit,
        "offset": offset,
    }


@router.get("/equipment/summary")
def equipment_summary():
    """Totals for the Inventory summary cards (counts every row, not just one page)."""
    def _build():
        rows = supabase.table("equipment").select(
            "total_quantity, available_quantity, damaged_qty, under_repair_qty, lost_qty"
        ).execute().data or []
        s = {"total": 0, "available": 0, "deployed": 0, "damaged": 0, "under_repair": 0, "lost": 0}
        for r in rows:
            total = int(r.get("total_quantity") or 0)
            avail = int(r.get("available_quantity") or 0)
            dmg, rep, lost = (int(r.get(k) or 0) for k in ("damaged_qty", "under_repair_qty", "lost_qty"))
            s["total"] += total
            s["available"] += avail
            s["damaged"] += dmg
            s["under_repair"] += rep
            s["lost"] += lost
            s["deployed"] += max(0, total - avail - dmg - rep - lost)
        s["unavailable"] = s["damaged"] + s["under_repair"] + s["lost"]
        s["frequent_damage_threshold"] = FREQUENT_DAMAGE_THRESHOLD
        return s

    return cached("equipment:summary", 20, _build)


# ---------------------------------------------------------------- add equipment

class EquipmentCreate(BaseModel):
    name: str
    category_id: Optional[int] = None
    category_name: Optional[str] = None   # e.g. "LIVESTREAM" from the Add Equipment form
    total_quantity: int = Field(1, ge=1)


def _category_id(payload: EquipmentCreate) -> Optional[int]:
    if payload.category_id:
        return payload.category_id
    name = (payload.category_name or "").strip()
    if not name:
        return None
    found = supabase.table("equipment_categories").select("id").ilike("name", name).execute().data
    if found:
        return found[0]["id"]
    created = supabase.table("equipment_categories").insert({"name": name.title()}).execute().data
    return created[0]["id"] if created else None


@router.post("/equipment")
def create_equipment(payload: EquipmentCreate, user=Depends(get_current_user)):
    require_admin(user)
    if not payload.name.strip():
        raise HTTPException(status_code=400, detail="Equipment name is required")
    response = supabase.table("equipment").insert({
        "category_id": _category_id(payload),
        "name": payload.name.strip(),
        "total_quantity": payload.total_quantity,
        "available_quantity": payload.total_quantity,
        "damaged_qty": 0,
        "under_repair_qty": 0,
        "lost_qty": 0,
        "status": "available",
    }).execute()
    if not response.data:
        raise HTTPException(status_code=500, detail="Could not save the equipment")
    return _shape(response.data[0], {})


# ---------------------------------------------------------------- mark units unavailable

class UnavailableCounts(BaseModel):
    damaged_qty: int = Field(0, ge=0)
    under_repair_qty: int = Field(0, ge=0)
    lost_qty: int = Field(0, ge=0)
    remarks: str = ""


@router.patch("/equipment/{equipment_id}/unavailable")
def update_unavailable(equipment_id: int, body: UnavailableCounts, user=Depends(get_current_user)):
    """Admin correction of damaged / under-repair / lost counts. The change is
    written to the condition log so there is a record of who changed what."""
    require_admin(user)
    if not body.remarks.strip():
        raise HTTPException(status_code=400, detail="Remarks are required")
    row = set_unavailable_counts(equipment_id, body.model_dump(exclude={"remarks"}))
    try:
        supabase.table("equipment_condition_logs").insert({
            "equipment_id": equipment_id,
            "condition": "fair",
            "comment": (
                f"Stock status updated: {body.damaged_qty} damaged, {body.under_repair_qty} under repair, "
                f"{body.lost_qty} lost. {body.remarks.strip()}"
            ),
            "staff_name": _user_name(user["user_id"]),
            "logged_by": user["user_id"],
        }).execute()
    except Exception as e:  # noqa: BLE001
        print(f"[equipment] condition log for status change failed: {e}")
    return _shape(row, recent_damage_counts())


# ---------------------------------------------------------------- condition logs
# The staff member comes from the login token (JWT), never from the form.

class ConditionLogCreate(BaseModel):
    equipment_id: int
    condition: str = "good"
    comment: Optional[str] = None


VALID_CONDITIONS = ("good", "fair", "poor")


@router.get("/condition-logs")
def list_condition_logs(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user=Depends(get_current_user),
):
    require_staff_or_admin(user)
    res = (
        supabase.table("equipment_condition_logs")
        .select("id, equipment_id, condition, comment, staff_name, logged_by, created_at, equipment(name)",
                count="exact")
        .order("created_at", desc=True)
        .range(offset, offset + limit - 1)
        .execute()
    )
    rows = res.data or []
    names = _names(r.get("logged_by") for r in rows)
    items = [
        {
            "id": r["id"],
            "equipment_id": r["equipment_id"],
            "equipment_name": (r.get("equipment") or {}).get("name") or "Unknown item",
            "condition": r.get("condition") or "fair",
            "comment": r.get("comment") or "",
            # The real name of whoever was logged in; staff_name is only a fallback for old rows.
            "staff_name": names.get(r.get("logged_by")) or r.get("staff_name") or "Unknown",
            "created_at": r.get("created_at"),
        }
        for r in rows
    ]
    return {"items": items, "total": res.count or len(items), "limit": limit, "offset": offset}


@router.post("/condition-logs")
def create_condition_log(body: ConditionLogCreate, user=Depends(get_current_user)):
    require_staff_or_admin(user)
    condition = (body.condition or "").lower()
    if condition not in VALID_CONDITIONS:
        raise HTTPException(status_code=400, detail=f"Condition must be one of {VALID_CONDITIONS}")
    exists = supabase.table("equipment").select("id").eq("id", body.equipment_id).execute().data
    if not exists:
        raise HTTPException(status_code=404, detail="Equipment not found")

    # Any "staff_name" the browser sends is ignored: the model doesn't even have the field.
    staff_name = _user_name(user["user_id"]) or (user.get("email") or "Staff").split("@")[0]
    res = supabase.table("equipment_condition_logs").insert({
        "equipment_id": body.equipment_id,
        "condition": condition,
        "comment": (body.comment or "").strip() or "Inspection complete.",
        "staff_name": staff_name,
        "logged_by": user["user_id"],
    }).execute()
    if not res.data:
        raise HTTPException(status_code=500, detail="Could not save the condition log")
    return {**res.data[0], "staff_name": staff_name}


# ---------------------------------------------------------------- lost / missing

class LostReport(BaseModel):
    equipment_id: int
    quantity: int = Field(1, ge=1)
    lost_date: Optional[date] = None
    remarks: str
    booking_id: Optional[int] = None


class LostResolve(BaseModel):
    status: str                      # "found" | "written_off"
    resolution_notes: Optional[str] = None


@router.get("/lost-items")
def list_lost_items(status: Optional[str] = None, user=Depends(get_current_user)):
    require_staff_or_admin(user)
    q = supabase.table("equipment_lost_logs").select("*, equipment(name)").order("created_at", desc=True)
    if status:
        q = q.eq("status", status)
    rows = q.execute().data or []
    names = _names([r.get("reported_by") for r in rows] + [r.get("resolved_by") for r in rows])
    return [
        {
            **r,
            "equipment_name": (r.get("equipment") or {}).get("name") or "Unknown item",
            "reported_by_name": names.get(r.get("reported_by"), "Unknown"),
            "resolved_by_name": names.get(r.get("resolved_by")),
        }
        for r in rows
    ]


@router.post("/lost-items")
def report_lost(body: LostReport, user=Depends(get_current_user)):
    """Report units lost/missing: they move from the shelf into lost_qty."""
    require_staff_or_admin(user)
    if not body.remarks.strip():
        raise HTTPException(status_code=400, detail="Remarks are required")
    if body.lost_date and body.lost_date > date.today():
        raise HTTPException(status_code=400, detail="The date lost can't be in the future")

    move_units(body.equipment_id, to_field="lost_qty", qty=body.quantity)
    try:
        res = supabase.table("equipment_lost_logs").insert({
            "equipment_id": body.equipment_id,
            "booking_id": body.booking_id,
            "quantity": body.quantity,
            "lost_date": (body.lost_date or date.today()).isoformat(),
            "reported_by": user["user_id"],
            "remarks": body.remarks.strip(),
            "status": "missing",
        }).execute()
    except Exception:
        move_units(body.equipment_id, from_field="lost_qty", qty=body.quantity)  # undo the count
        raise
    return res.data[0] if res.data else {}


@router.patch("/lost-items/{log_id}")
def resolve_lost(log_id: int, body: LostResolve, user=Depends(get_current_user)):
    """found -> units go back on the shelf; written_off -> they leave the inventory for good."""
    require_staff_or_admin(user)
    if body.status not in ("found", "written_off"):
        raise HTTPException(status_code=400, detail="Status must be 'found' or 'written_off'")
    if body.status == "written_off" and _role(user) != "admin":
        raise HTTPException(status_code=403, detail="Only an admin can write off lost equipment")

    rows = supabase.table("equipment_lost_logs").select("*").eq("id", log_id).execute().data
    if not rows:
        raise HTTPException(status_code=404, detail="Lost item record not found")
    log = rows[0]
    if log["status"] != "missing":
        raise HTTPException(status_code=409, detail="This record is already resolved")

    # Claim the row first so a double click can't move the units twice.
    claim = (
        supabase.table("equipment_lost_logs")
        .update({
            "status": body.status,
            "resolved_at": datetime.now(timezone.utc).isoformat(),
            "resolved_by": user["user_id"],
            "resolution_notes": (body.resolution_notes or "").strip() or None,
        })
        .eq("id", log_id)
        .eq("status", "missing")
        .execute()
    )
    if not claim.data:
        raise HTTPException(status_code=409, detail="This record is already resolved")

    move_units(
        log["equipment_id"],
        from_field="lost_qty",
        qty=int(log.get("quantity") or 1),
        shrink_total=(body.status == "written_off"),
    )
    return claim.data[0]
