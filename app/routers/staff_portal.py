import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import re
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from app.dependencies.auth import get_current_user
from app.config import supabase

PHT = dt.timezone(dt.timedelta(hours=8))  # Philippines time (UTC+8), used for "is the event today?"
# Set to True only for testing with a single account (lets staff scan their own QR)
ALLOW_SELF_CHECKIN = False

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


class EquipmentCheckInBody(BaseModel):
    equipment_ids: List[int] = []


class ScanBody(BaseModel):
    token: str
    confirm: bool = False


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

    by_date = {}
    for r in rows:
        available = bool(r.get("is_available"))
        by_date[r["available_date"]] = {
            "date": r["available_date"],
            "morning": available and bool(r.get("morning", True)),
            "afternoon": available and bool(r.get("afternoon", True)),
            "evening": available and bool(r.get("evening", True)),
            "conflict": None,
        }

    # days where this staff member already has an assigned shift
    mine = (
        supabase.table("staff_assignments")
        .select("booking_id")
        .eq("staff_id", staff_id)
        .neq("status", "cancelled")
        .execute()
        .data
    )
    if mine:
        bookings = (
            supabase.table("bookings")
            .select("event_name, event_date")
            .in_("id", list({m["booking_id"] for m in mine}))
            .neq("status", "cancelled")
            .gte("event_date", start.isoformat())
            .lte("event_date", end.isoformat())
            .execute()
            .data
        )
        for b in bookings:
            entry = by_date.setdefault(
                b["event_date"],
                {"date": b["event_date"], "morning": False, "afternoon": False, "evening": False, "conflict": None},
            )
            label = f"Assigned: {b['event_name']}"
            entry["conflict"] = f"{entry['conflict']}, {label}" if entry["conflict"] else label

    return sorted(by_date.values(), key=lambda x: x["date"])


@router.put("/availability")
def save_availability(body: AvailabilityUpdate, user=Depends(get_current_user)):
    staff_id = require_staff(user)
    if len(body.days) > 31:
        raise HTTPException(status_code=400, detail="Provide at most 31 days")
    if not body.days:
        return {"saved": 0}  # e.g. every day is locked by an assigned shift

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
# staff_assignments uses: status, acknowledged_at, emergency_declared,
#   emergency_note, emergency_at, checked_in_at, checked_in_by
# ---------------------------------------------------------------
@router.get("/assignments")
def get_assignments(user=Depends(get_current_user)):
    staff_id = require_staff(user)
    today = dt.date.today().isoformat()

    try:
        # 1) my assignments
        mine = (
            supabase.table("staff_assignments")
            .select("id, booking_id, role_assigned, acknowledged_at, emergency_declared, checked_in_at")
            .eq("staff_id", staff_id)
            .neq("status", "cancelled")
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
            .neq("status", "cancelled")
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
                continue  # past or cancelled booking
            result.append({
                "id": r["id"],
                "title": b["event_name"],
                "role": r.get("role_assigned") or "",
                "status": "acknowledged" if r.get("acknowledged_at") else "pending",
                "emergency_declared": bool(r.get("emergency_declared")),
                "checked_in_at": r.get("checked_in_at"),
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


@router.post("/assignments/{assignment_id}/acknowledge")
def acknowledge_assignment(assignment_id: int, user=Depends(get_current_user)):
    staff_id = require_staff(user)
    try:
        res = (
            supabase.table("staff_assignments")
            .update({
                "acknowledged_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "status": "confirmed",
            })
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
                "emergency_note": (body.reason or "").strip() or None,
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
    # TODO: notify admin/dispatch (insert into `notifications`; needs the type enum labels)
    return {"id": assignment_id, "emergency_declared": True}


# ---------------------------------------------------------------
# Overview
# ---------------------------------------------------------------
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


def _booking_equipment(booking_id: int) -> list:
    """Equipment attached to a booking: [{id, name, tag, sn, qty}]."""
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
            .neq("status", "cancelled")
            .execute()
            .data
        )
        if not mine:
            return empty

        bookings = (
            supabase.table("bookings")
            .select("id, client_id, event_name, event_type, event_date, start_time, end_time, venue")
            .in_("id", list({a["booking_id"] for a in mine}))
            .neq("status", "cancelled")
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

        # client name
        client = {}
        if b.get("client_id"):
            crow = supabase.table("users").select("id, name").eq("id", b["client_id"]).execute().data
            client = crow[0] if crow else {}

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
            "equipment": _booking_equipment(b["id"]),
        }
        return result

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")


# ---------------------------------------------------------------
# Staff equipment verification (the checklist in Staff Overview)
# NOTE: this endpoint also sets checked_in_at itself, which bypasses
# ALLOW_SELF_CHECKIN. Decide whether staff may check themselves in.
# ---------------------------------------------------------------
@router.post("/assignments/{assignment_id}/check-in")
def checkin(assignment_id: int, body: EquipmentCheckInBody, user=Depends(get_current_user)):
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
            supabase.table("staff_assignments").update(
                {"checked_in_at": now, "checked_in_by": staff_id}
            ).eq("id", assignment_id).execute()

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
# Check-in QR + scanning
# Set CHECKIN_SECRET in your backend .env, e.g. generate one with:
#   python -c "import secrets; print(secrets.token_urlsafe(32))"
# ---------------------------------------------------------------
def _checkin_secret() -> bytes:
    secret = os.getenv("CHECKIN_SECRET") or os.getenv("OTP_PEPPER") or ""
    if not secret:
        raise HTTPException(status_code=500, detail="Check-in secret is not configured")
    return secret.encode()


def make_checkin_token(assignment_id: int, staff_id: str) -> str:
    raw = json.dumps({"a": assignment_id, "s": str(staff_id)}, separators=(",", ":")).encode()
    payload = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    sig = hmac.new(_checkin_secret(), payload.encode(), hashlib.sha256).hexdigest()[:24]
    return f"{payload}.{sig}"


def parse_checkin_token(token: str) -> dict:
    try:
        payload, sig = (token or "").strip().rsplit(".", 1)
        expected = hmac.new(_checkin_secret(), payload.encode(), hashlib.sha256).hexdigest()[:24]
        if not hmac.compare_digest(sig, expected):
            raise ValueError("bad signature")
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if not isinstance(data.get("a"), int):
            raise ValueError("bad payload")
        return data
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid QR code")


def _extract_token(raw: str) -> str:
    """The QR holds readable text ending in 'Code: <token>'. Accept that or a bare token."""
    m = re.search(r"Code:\s*(\S+)", raw or "")
    return m.group(1) if m else (raw or "").strip()


def _fmt_time_12h(t) -> str:
    try:
        return dt.time.fromisoformat(str(t)).strftime("%I:%M %p").lstrip("0")
    except Exception:
        return ""


def _fmt_date_short(iso) -> str:
    try:
        d = dt.date.fromisoformat(str(iso))
        return f"{d.strftime('%b')} {d.day}, {d.year}"
    except Exception:
        return str(iso or "")


# Both paths work: /qr (Availability Manager) and /qr-token (Staff Overview)
@router.get("/assignments/{assignment_id}/qr")
@router.get("/assignments/{assignment_id}/qr-token")
def get_assignment_qr(assignment_id: int, user=Depends(get_current_user)):
    staff_id = require_staff(user)
    try:
        rows = (
            supabase.table("staff_assignments")
            .select("id, booking_id, role_assigned, emergency_declared")
            .eq("id", assignment_id)
            .eq("staff_id", staff_id)  # only your own assignment
            .execute()
            .data
        )
        if not rows:
            raise HTTPException(status_code=404, detail="Assignment not found")
        a = rows[0]
        if a.get("emergency_declared"):
            raise HTTPException(status_code=400, detail="An emergency was declared for this assignment")

        bk = (
            supabase.table("bookings")
            .select("event_name, event_date, start_time, end_time, venue")
            .eq("id", a["booking_id"])
            .execute()
            .data
        )
        b = bk[0] if bk else {}
        me = supabase.table("users").select("name").eq("id", staff_id).execute().data
        staff_name = me[0]["name"] if me else ""
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")

    token = make_checkin_token(a["id"], staff_id)
    start, end = _fmt_time_12h(b.get("start_time")), _fmt_time_12h(b.get("end_time"))
    lines = [
        "STAFF CHECK-IN",
        f"Event: {b.get('event_name', '')}",
        f"Staff: {staff_name}" if staff_name else "",
        f"Role: {a['role_assigned']}" if a.get("role_assigned") else "",
        f"Date: {_fmt_date_short(b.get('event_date'))}" if b.get("event_date") else "",
        f"Time: {start} - {end}" if start and end else "",
        f"Venue: {b['venue']}" if b.get("venue") else "",
        f"Code: {token}",
    ]
    return {"token": token, "text": "\n".join(line for line in lines if line)}


@router.post("/check-in/verify")
def check_in_verify(body: ScanBody, user=Depends(get_current_user)):
    role = (user.get("role") or "").lower()
    if role not in ("staff", "admin"):
        raise HTTPException(status_code=403, detail="Staff or admin access required")
    operator_id = user["user_id"]

    data = parse_checkin_token(_extract_token(body.token))
    try:
        rows = (
            supabase.table("staff_assignments")
            .select("id, booking_id, staff_id, role_assigned, checked_in_at, emergency_declared")
            .eq("id", data["a"])
            .execute()
            .data
        )
        if not rows or str(rows[0]["staff_id"]) != str(data.get("s")):
            raise HTTPException(status_code=404, detail="Assignment not found")
        a = rows[0]

        if a.get("emergency_declared"):
            raise HTTPException(status_code=400, detail="This crew member declared an emergency for this event")
        if str(a["staff_id"]) == str(operator_id) and role != "admin" and not ALLOW_SELF_CHECKIN:
            raise HTTPException(
                status_code=400,
                detail="You can't check yourself in. Ask a teammate or the admin to scan your QR.",
            )

        bookings = (
            supabase.table("bookings")
            .select("event_name, event_date, start_time, end_time, venue, status, client_id")
            .eq("id", a["booking_id"])
            .execute()
            .data
        )
        if not bookings:
            raise HTTPException(status_code=404, detail="Booking not found")
        b = bookings[0]
        if b["status"] not in ("approved", "completed"):
            raise HTTPException(status_code=400, detail="This booking is not approved")

        ids = [a["staff_id"]] + ([b["client_id"]] if b.get("client_id") else [])
        people = supabase.table("users").select("id, name").in_("id", ids).execute().data
        names = {u["id"]: u["name"] for u in people}

        is_today = str(b["event_date"]) == dt.datetime.now(PHT).date().isoformat()
        checked_in_at = a.get("checked_in_at")
        already = bool(checked_in_at)

        if body.confirm:
            if already:
                raise HTTPException(status_code=400, detail="Already checked in")
            if not is_today:
                raise HTTPException(status_code=400, detail="Check-in is only allowed on the event day")
            checked_in_at = dt.datetime.now(dt.timezone.utc).isoformat()
            supabase.table("staff_assignments").update(
                {"checked_in_at": checked_in_at, "checked_in_by": operator_id}
            ).eq("id", a["id"]).execute()

        return {
            "assignment_id": a["id"],
            "event_name": b["event_name"],
            "client_name": names.get(b.get("client_id")) or "-",
            "role": a.get("role_assigned") or "",
            "staff_name": names.get(a["staff_id"]) or "Staff",
            "staff_code": f"STF-{str(a['staff_id'])[:4].upper()}",
            "date": str(b["event_date"]),
            "start_time": str(b.get("start_time") or ""),
            "end_time": str(b.get("end_time") or ""),
            "venue": b.get("venue") or "TBD",
            "equipment": _booking_equipment(a["booking_id"]),
            "is_today": is_today,
            "already_checked_in": already if not body.confirm else bool(checked_in_at),
            "checked_in_at": checked_in_at,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")
