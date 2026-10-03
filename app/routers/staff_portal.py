import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import time
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from app.dependencies.auth import get_current_user
from app.config import supabase

router = APIRouter(prefix="/staff-portal", tags=["staff-portal"])


def require_staff(user: dict) -> str:
    if (user.get("role") or "").lower() != "staff":
        raise HTTPException(status_code=403, detail="Staff access required")
    return user["user_id"]


# ---------------------------------------------------------------
# Models
# ---------------------------------------------------------------
class DayAvailability(BaseModel):
    date: dt.date
    morning: bool = False
    afternoon: bool = False
    evening: bool = False


class AvailabilityUpdate(BaseModel):
    days: List[DayAvailability]


class EmergencyBody(BaseModel):
    reason: Optional[str] = None


# ---------------------------------------------------------------
# Availability
# ---------------------------------------------------------------
@router.get("/availability")
def get_availability(
    start: dt.date = Query(...),
    days: int = Query(7, ge=1, le=31),
    user=Depends(get_current_user),
):
    staff_id = require_staff(user)
    end = start + dt.timedelta(days=days - 1)

    rows = (
        supabase.table("staff_availability")
        .select("available_date, is_available, morning, afternoon, evening")
        .eq("staff_id", staff_id)
        .gte("available_date", start.isoformat())
        .lte("available_date", end.isoformat())
        .execute()
        .data
    )

    result = []
    for r in rows:
        available = bool(r.get("is_available"))
        result.append({
            "date": r["available_date"],
            "morning": available and bool(r.get("morning", True)),
            "afternoon": available and bool(r.get("afternoon", True)),
            "evening": available and bool(r.get("evening", True)),
        })
    return result


@router.put("/availability")
def save_availability(body: AvailabilityUpdate, user=Depends(get_current_user)):
    staff_id = require_staff(user)
    if not body.days or len(body.days) > 31:
        raise HTTPException(status_code=400, detail="Provide between 1 and 31 days")

    dates = [d.date.isoformat() for d in body.days]

    # replace the rows for these dates (works even without a unique constraint)
    supabase.table("staff_availability").delete().eq("staff_id", staff_id).in_("available_date", dates).execute()

    rows = [
        {
            "staff_id": staff_id,
            "available_date": d.date.isoformat(),
            "is_available": d.morning or d.afternoon or d.evening,
            "morning": d.morning,
            "afternoon": d.afternoon,
            "evening": d.evening,
        }
        for d in body.days
    ]
    supabase.table("staff_availability").insert(rows).execute()
    return {"saved": len(rows)}


# ---------------------------------------------------------------
# Assignments
# Tables: staff_assignments, bookings, users
# staff_assignments needs: acknowledged_at, emergency_declared,
#                          emergency_reason, emergency_at
# ---------------------------------------------------------------
@router.get("/assignments")
def get_assignments(user=Depends(get_current_user)):
    staff_id = require_staff(user)
    today = dt.date.today().isoformat()

    try:
        # 1) my assignments
        mine = (
            supabase.table("staff_assignments")
            .select("id, booking_id, role_assigned, acknowledged_at, emergency_declared")
            .eq("staff_id", staff_id)
            .execute()
            .data
        )
        if not mine:
            return []

        # 2) the bookings behind them (upcoming only)
        bookings = (
            supabase.table("bookings")
            .select("id, event_name, event_date, start_time, end_time, venue")
            .in_("id", list({r["booking_id"] for r in mine}))
            .gte("event_date", today)
            .execute()
            .data
        )
        bmap = {b["id"]: b for b in bookings}
        if not bmap:
            return []

        # 3) everyone assigned to those bookings (the team)
        mates = (
            supabase.table("staff_assignments")
            .select("booking_id, staff_id")
            .in_("booking_id", list(bmap.keys()))
            .execute()
            .data
        )
        names = {
            u["id"]: u.get("name")
            for u in supabase.table("users")
            .select("id, name")
            .in_("id", list({m["staff_id"] for m in mates}))
            .execute()
            .data
        }
        team_by_booking = {}
        for m in mates:
            label = "YOU" if m["staff_id"] == staff_id else (names.get(m["staff_id"]) or "UNKNOWN").upper()
            team_by_booking.setdefault(m["booking_id"], []).append(label)

        result = []
        for r in mine:
            b = bmap.get(r["booking_id"])
            if not b:
                continue  # past booking
            result.append({
                "id": r["id"],
                "title": b["event_name"],
                "role": r.get("role_assigned") or "",
                "status": "acknowledged" if r.get("acknowledged_at") else "pending",
                "emergency_declared": bool(r.get("emergency_declared")),
                "date": b["event_date"],
                "start_time": b.get("start_time"),
                "end_time": b.get("end_time"),
                "location": b.get("venue") or "TBD",
                "team": team_by_booking.get(r["booking_id"], ["YOU"]),
            })
        result.sort(key=lambda a: (a["date"], a["start_time"] or ""))
        return result

    except HTTPException:
        raise
    except Exception as e:
        # readable error in the browser instead of a CORS-looking failure
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")


@router.patch("/assignments/{assignment_id}/acknowledge")
def acknowledge_assignment(assignment_id: int, user=Depends(get_current_user)):
    staff_id = require_staff(user)
    try:
        res = (
            supabase.table("staff_assignments")
            .update({"acknowledged_at": dt.datetime.now(dt.timezone.utc).isoformat()})
            .eq("id", assignment_id)
            .eq("staff_id", staff_id)  # can only touch your own
            .execute()
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")
    if not res.data:
        raise HTTPException(status_code=404, detail="Assignment not found")
    return {"id": assignment_id, "status": "acknowledged"}


@router.post("/assignments/{assignment_id}/emergency")
def declare_emergency(
    assignment_id: int, body: EmergencyBody, user=Depends(get_current_user)
):
    staff_id = require_staff(user)
    try:
        res = (
            supabase.table("staff_assignments")
            .update({
                "emergency_declared": True,
                "emergency_reason": (body.reason or "").strip() or None,
                "emergency_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            })
            .eq("id", assignment_id)
            .eq("staff_id", staff_id)
            .execute()
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")
    if not res.data:
        raise HTTPException(status_code=404, detail="Assignment not found")
    # TODO: notify admin/dispatch (e.g. insert into `notifications`)
    return {"id": assignment_id, "emergency_declared": True}


# ---------------------------------------------------------------
# Overview + check-in
# Extra column needed:  staff_assignments.checked_in_at timestamptz
# Check-in also logs rows into equipment_scan_logs.
# ---------------------------------------------------------------
class CheckInBody(BaseModel):
    equipment_ids: List[int] = []


def _event_hours(b: dict) -> float:
    try:
        s = dt.time.fromisoformat(b["start_time"])
        e = dt.time.fromisoformat(b["end_time"])
    except Exception:
        return 0.0
    base = dt.date.today()
    start = dt.datetime.combine(base, s)
    end = dt.datetime.combine(base, e)
    if end < start:  # overnight event
        end += dt.timedelta(days=1)
    return (end - start).total_seconds() / 3600


@router.get("/overview")
def get_overview(user=Depends(get_current_user)):
    staff_id = require_staff(user)
    today = dt.date.today()
    today_s = today.isoformat()

    empty = {
        "staff_code": "STF-" + staff_id[:4].upper(),
        "upcoming_count": 0,
        "next_in_days": None,
        "hours_total": 0,
        "hours_week": 0,
        "tasks": [],
        "next": None,
    }

    try:
        mine = (
            supabase.table("staff_assignments")
            .select("id, booking_id, role_assigned, acknowledged_at, checked_in_at")
            .eq("staff_id", staff_id)
            .execute()
            .data
        )
        if not mine:
            return empty

        bookings = (
            supabase.table("bookings")
            .select("id, client_id, event_name, event_type, event_date, start_time, end_time, venue, approved_by")
            .in_("id", list({a["booking_id"] for a in mine}))
            .execute()
            .data
        )
        bmap = {b["id"]: b for b in bookings}

        pairs = [(a, bmap[a["booking_id"]]) for a in mine if a["booking_id"] in bmap]
        upcoming = sorted(
            [p for p in pairs if p[1]["event_date"] >= today_s],
            key=lambda p: (p[1]["event_date"], p[1]["start_time"] or ""),
        )
        past = [p for p in pairs if p[1]["event_date"] < today_s]

        # hours logged (past events only)
        week_start = (today - dt.timedelta(days=7)).isoformat()
        hours_total = sum(_event_hours(b) for _, b in past)
        hours_week = sum(_event_hours(b) for _, b in past if b["event_date"] >= week_start)

        # pending tasks = assignments not yet acknowledged
        tasks = []
        for a, b in upcoming:
            if not a.get("acknowledged_at"):
                days_left = (dt.date.fromisoformat(b["event_date"]) - today).days
                tasks.append({
                    "assignment_id": a["id"],
                    "title": f"Acknowledge assignment: {b['event_name']}",
                    "date": b["event_date"],
                    "high_priority": days_left <= 3,
                })

        result = {
            **empty,
            "upcoming_count": len(upcoming),
            "hours_total": round(hours_total, 1),
            "hours_week": round(hours_week, 1),
            "tasks": tasks,
        }
        if not upcoming:
            return result

        a, b = upcoming[0]
        result["next_in_days"] = (dt.date.fromisoformat(b["event_date"]) - today).days

        # client + event manager (approved_by) names/emails
        people_ids = [i for i in {b.get("client_id"), b.get("approved_by")} if i]
        people = {}
        if people_ids:
            for u in (
                supabase.table("users").select("id, name, email").in_("id", people_ids).execute().data
            ):
                people[u["id"]] = u
        client = people.get(b.get("client_id")) or {}
        manager = people.get(b.get("approved_by"))

        # equipment for this booking
        equipment = []
        be = (
            supabase.table("booking_equipment")
            .select("equipment_id, quantity")
            .eq("booking_id", b["id"])
            .execute()
            .data
        )
        if be:
            eq_rows = (
                supabase.table("equipment")
                .select("id, name, qr_code, category_id")
                .in_("id", [r["equipment_id"] for r in be])
                .execute()
                .data
            )
            eq_map = {e["id"]: e for e in eq_rows}
            cat_ids = [c for c in {e.get("category_id") for e in eq_rows} if c]
            cat_map = {}
            if cat_ids:
                cat_map = {
                    c["id"]: c["name"]
                    for c in supabase.table("equipment_categories")
                    .select("id, name")
                    .in_("id", cat_ids)
                    .execute()
                    .data
                }
            for r in be:
                e = eq_map.get(r["equipment_id"])
                if not e:
                    continue
                equipment.append({
                    "id": e["id"],
                    "name": e["name"],
                    "tag": cat_map.get(e.get("category_id"), "Equipment"),
                    "sn": e.get("qr_code") or "-",
                    "qty": r.get("quantity") or 1,
                })

        result["next"] = {
            "assignment_id": a["id"],
            "booking_id": b["id"],
            "title": b["event_name"],
            "event_type": str(b.get("event_type") or "").replace("_", " ").title(),
            "role": a.get("role_assigned") or "",
            "date": b["event_date"],
            "start_time": b.get("start_time"),
            "end_time": b.get("end_time"),
            "venue": b.get("venue") or "TBD",
            "client_name": client.get("name") or "-",
            "event_code": f"LM-{b['event_date'].replace('-', '')}-{b['id']}",
            "checked_in_at": a.get("checked_in_at"),
            "manager": (
                {"name": manager.get("name"), "email": manager.get("email")} if manager else None
            ),
            "equipment": equipment,
        }
        return result

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")


@router.post("/assignments/{assignment_id}/check-in")
def checkin(assignment_id: int, body: CheckInBody, user=Depends(get_current_user)):
    staff_id = require_staff(user)
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    try:
        existing = (
            supabase.table("staff_assignments")
            .select("id, checked_in_at")
            .eq("id", assignment_id)
            .eq("staff_id", staff_id)  # can only check in to your own assignment
            .execute()
            .data
        )
        if not existing:
            raise HTTPException(status_code=404, detail="Assignment not found")
        checked_in_at = existing[0].get("checked_in_at")
        if not checked_in_at:  # keep the first arrival time
            checked_in_at = now
            supabase.table("staff_assignments").update({"checked_in_at": now}).eq("id", assignment_id).execute()

        if body.equipment_ids:
            supabase.table("equipment_scan_logs").insert([
                {
                    "equipment_id": eid,
                    "action": "checkin",
                    "scanned_by": staff_id,
                    "scanned_at": now,
                }
                for eid in body.equipment_ids
            ]).execute()
        return {"id": assignment_id, "checked_in_at": checked_in_at}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")


# ---------------------------------------------------------------
# Signed check-in QR token
# Set CHECKIN_SECRET in your backend .env, e.g. generate one with:
#   python -c "import secrets; print(secrets.token_urlsafe(32))"
# ---------------------------------------------------------------
CHECKIN_TTL_SECONDS = 30 * 60  # token is valid for 30 minutes


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _checkin_secret() -> bytes:
    secret = os.getenv("CHECKIN_SECRET")
    if not secret:
        raise HTTPException(status_code=500, detail="CHECKIN_SECRET is not set on the server")
    return secret.encode()


def create_checkin_token(assignment_id: int, booking_id: int):
    payload = {
        "a": assignment_id,
        "b": booking_id,
        "exp": int(time.time()) + CHECKIN_TTL_SECONDS,
    }
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    sig = _b64(hmac.new(_checkin_secret(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}", payload["exp"]


def verify_checkin_token(token: str) -> dict:
    """Returns the payload {a, b, exp} or raises HTTPException(400)."""
    try:
        body, sig = token.split(".")
        expected = _b64(hmac.new(_checkin_secret(), body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            raise ValueError("bad signature")
        payload = json.loads(_unb64(body))
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid QR code")
    if payload.get("exp", 0) < time.time():
        raise HTTPException(status_code=400, detail="QR code expired")
    return payload


@router.get("/assignments/{assignment_id}/qr-token")
def get_qr_token(assignment_id: int, user=Depends(get_current_user)):
    staff_id = require_staff(user)
    try:
        rows = (
            supabase.table("staff_assignments")
            .select("id, booking_id")
            .eq("id", assignment_id)
            .eq("staff_id", staff_id)  # only your own assignment
            .execute()
            .data
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")
    if not rows:
        raise HTTPException(status_code=404, detail="Assignment not found")

    token, exp = create_checkin_token(assignment_id, rows[0]["booking_id"])
    return {"token": token, "expires_at": exp}


# ---------------------------------------------------------------
# Scanner side (admin / manager)
# POST /staff-portal/check-in/verify
#   confirm=false -> returns the booking details for the scanned QR
#   confirm=true  -> also marks the staff member as checked in
# ---------------------------------------------------------------
SCANNER_ROLES = {"admin", "manager"}  # roles allowed to scan; edit to match your users.role values
LOCAL_TZ = dt.timezone(dt.timedelta(hours=8))  # Philippines (UTC+8); used for "is the event today?"


def require_scanner(user: dict) -> str:
    if (user.get("role") or "").lower() not in SCANNER_ROLES:
        raise HTTPException(status_code=403, detail="Admin or manager access required")
    return user["user_id"]


class VerifyBody(BaseModel):
    token: str
    confirm: bool = False


def _booking_equipment(booking_id: int) -> list:
    be = (
        supabase.table("booking_equipment")
        .select("equipment_id, quantity")
        .eq("booking_id", booking_id)
        .execute()
        .data
    )
    if not be:
        return []
    eq_rows = (
        supabase.table("equipment")
        .select("id, name, qr_code, category_id")
        .in_("id", [r["equipment_id"] for r in be])
        .execute()
        .data
    )
    eq_map = {e["id"]: e for e in eq_rows}
    cat_ids = [c for c in {e.get("category_id") for e in eq_rows} if c]
    cat_map = {}
    if cat_ids:
        cat_map = {
            c["id"]: c["name"]
            for c in supabase.table("equipment_categories").select("id, name").in_("id", cat_ids).execute().data
        }
    out = []
    for r in be:
        e = eq_map.get(r["equipment_id"])
        if e:
            out.append({
                "id": e["id"],
                "name": e["name"],
                "tag": cat_map.get(e.get("category_id"), "Equipment"),
                "sn": e.get("qr_code") or "-",
                "qty": r.get("quantity") or 1,
            })
    return out


@router.post("/check-in/verify")
def verify_checkin(body: VerifyBody, user=Depends(get_current_user)):
    require_scanner(user)
    payload = verify_checkin_token(body.token.strip())  # raises 400 if invalid / expired

    try:
        rows = (
            supabase.table("staff_assignments")
            .select("id, booking_id, staff_id, role_assigned, checked_in_at")
            .eq("id", payload["a"])
            .execute()
            .data
        )
        if not rows or rows[0]["booking_id"] != payload["b"]:
            raise HTTPException(status_code=404, detail="This assignment no longer exists")
        a = rows[0]

        bk = (
            supabase.table("bookings")
            .select("id, client_id, event_name, event_type, event_date, start_time, end_time, venue")
            .eq("id", a["booking_id"])
            .execute()
            .data
        )
        if not bk:
            raise HTTPException(status_code=404, detail="Booking not found")
        b = bk[0]

        people = {
            u["id"]: u
            for u in supabase.table("users")
            .select("id, name")
            .in_("id", [i for i in {a["staff_id"], b.get("client_id")} if i])
            .execute()
            .data
        }

        today = dt.datetime.now(LOCAL_TZ).date().isoformat()
        is_today = b["event_date"] == today
        already = bool(a.get("checked_in_at"))
        checked_in_at = a.get("checked_in_at")

        if body.confirm:
            if not is_today:
                raise HTTPException(
                    status_code=400,
                    detail=f"This check-in is for {b['event_date']}, not today",
                )
            if not already:
                checked_in_at = dt.datetime.now(dt.timezone.utc).isoformat()
                supabase.table("staff_assignments").update({"checked_in_at": checked_in_at}).eq("id", a["id"]).execute()

        return {
            "assignment_id": a["id"],
            "staff_name": (people.get(a["staff_id"]) or {}).get("name") or "Unknown",
            "staff_code": "STF-" + str(a["staff_id"])[:4].upper(),
            "role": a.get("role_assigned") or "",
            "event_name": b["event_name"],
            "event_type": str(b.get("event_type") or "").replace("_", " ").title(),
            "client_name": (people.get(b.get("client_id")) or {}).get("name") or "-",
            "date": b["event_date"],
            "start_time": b.get("start_time"),
            "end_time": b.get("end_time"),
            "venue": b.get("venue") or "TBD",
            "equipment": _booking_equipment(b["id"]),
            "is_today": is_today,
            "already_checked_in": already,
            "checked_in_at": checked_in_at,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")