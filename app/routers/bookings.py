from fastapi import APIRouter, Depends, HTTPException, Query, BackgroundTasks
from fastapi.responses import Response
from app.dependencies.auth import get_current_user
from app.config import supabase
from pydantic import BaseModel, Field
from typing import Any, Optional, List, cast
from datetime import datetime, timedelta, timezone
from app.services.booking_notification import send_approval_email, booking_contract_data
from app.routers.promos import check_promo
from app.services.distance import (
    DistanceError,
    office_location,
    pin_distance,
    search_places,
    transport_fee,
    venue_distance,
)
from app.services.pdf_services import build_booking_pdf
from app.utils.booking_lifecycle import (
    payment_deadline,
    format_deadline_pht,
    finalize_confirmed_booking,
    maybe_expire_unpaid_bookings,
    record_cancellation,
    release_staff,
    email_cancellation,
    client_block_reason,
    compute_refund,
    verified_paid,
    CANCELLATION_LIMIT,
)
from app.utils.inventory import booking_equipment_warnings, usable_capacity

PHT = timezone(timedelta(hours=8))


def today_pht() -> str:
    """Today's date in the Philippines (the server itself runs on UTC)."""
    return datetime.now(PHT).date().isoformat()

router = APIRouter(prefix="/bookings", tags=["bookings"])

EVENT_TYPE_MAP = {
    "Webinar": "other",
    "Corporate Conference": "corporate",
    "Wedding Livestream": "wedding",
    "Concert / Music Festival": "concert",
    "Sports / Esports Broadcast": "other",
    "Product Launch": "corporate",
}

STATUS_MAP = {
    "submitted": "pending",
    "pencil_booked": "pending",
}

# Curated packages -> the real equipment.name rows that make them up
PACKAGE_MAP = {
    "Livestream Package": [
        "Obsbot Camera", "Tricaster TC1", "Tricaster NC1 IO",
        "Video Switcher", "Roland Switcher XS-1HD", "Handheld Microphone", "HDMI Cable",
    ],
    "Projector Package": [
        "Epson Projector", "Projector Stand", "Projector Screen", "HDMI Cable",
    ],
    "Lights & Sounds Package": [
        "QSC Speakers", "QSC Subwoofer", "DM3 Audio Mixer",
        "LED Bar Light", "Tiger Touch Light Controller", "Headworn Microphone", "XLR Cable",
    ],
}

# Individual catalog item labels -> real equipment.name (only where a clear match exists)
CATALOG_ALIAS = {
    "Cameras": "Obsbot Camera",
    "Obsbot Camera": "Obsbot Camera",
    "TriCaster Video Production System": "Tricaster TC1",
    "TriCaster Controller": "Tricaster NC1 IO",
    "Switcher": "Video Switcher",
    "Epson Projectors": "Epson Projector",
    "QSC Speakers": "QSC Speakers",
    "DM3 Audio Mixer": "DM3 Audio Mixer",
}

# FR-06: placeholder daily rate card for curated packages.
# equipment.purchase_price is asset acquisition cost, not a client rental
# rate, so packages are priced flat per day until real pricing is supplied.
# TODO: replace with manuscript's actual rate table.
DAILY_RATE_CARD = {
    "Livestream Package": 5000,
    "Projector Package": 2500,
    "Lights & Sounds Package": 4000,
}


def compute_quote(requested_items: List[str], distance_km: Optional[float] = None) -> dict:
    """Daily package rates + a transport fee from the office-to-venue distance.
    Individual (non-package) items aren't priced yet."""
    equipment_total = sum(DAILY_RATE_CARD.get(item, 0) for item in requested_items)
    fee = transport_fee(distance_km)
    return {"equipment": float(equipment_total), "transport_fee": fee, "subtotal": float(equipment_total) + fee}


class BookingCreate(BaseModel):
    event_name: str
    event_type: str
    start_date: str
    end_date: Optional[str] = None
    start_time: str = "00:00"   # "HH:MM" from a <input type="time">
    end_time: str = "23:59"
    venue: Optional[str] = None
    estimated_guests: Optional[int] = None
    special_notes: Optional[str] = None
    services: Optional[List[str]] = []
    equipment: List[str] = []
    status: str
    distance_km: Optional[float] = Field(None, ge=0, le=2000)   # from the map lookup on the form
    venue_lat: Optional[float] = Field(None, ge=-90, le=90)     # the pin the client dropped
    venue_lng: Optional[float] = Field(None, ge=-180, le=180)
    promo_code: Optional[str] = None
    quote_subtotal: Optional[float] = Field(None, ge=0)   # hardware + services total shown on the form


def resolve_equipment_names(requested: List[str]) -> List[str]:
    """Expand packages + apply aliases, dedupe case-insensitively. Returns real equipment.name candidates."""
    expanded = []
    seen_lower = set()
    for raw in requested:
        names_to_add = PACKAGE_MAP.get(raw) or [CATALOG_ALIAS.get(raw, raw)]
        for n in names_to_add:
            if n.lower() not in seen_lower:
                seen_lower.add(n.lower())
                expanded.append(n)
    return expanded


def ensure_user_and_client_rows(user: dict):
    """
    bookings.client_id -> clients.id -> users.id (FK chain).
    Supabase Auth having an account is not enough; both app-side rows
    must exist before a booking can be inserted. Create them if missing.
    """
    user_id = user["user_id"]

    existing_user = supabase.table("users").select("id").eq("id", user_id).execute()
    if not existing_user.data:
        placeholder_name = (user.get("email") or "client").split("@")[0]
        raw_role = (user.get("role") or "client").lower()
        safe_role = raw_role if raw_role in ("client", "staff", "admin") else "client"
        supabase.table("users").insert({
            "id": user_id,
            "name": placeholder_name,
            "email": user.get("email"),
            "role": safe_role,
        }).execute()

    existing_client = supabase.table("clients").select("id").eq("id", user_id).execute()
    if not existing_client.data:
        supabase.table("clients").insert({
            "id": user_id,
        }).execute()


def _normalize_time(t: str) -> str:
    """Ensure HH:MM:SS for consistent string comparison against DB values."""
    if len(t) == 5:  # "HH:MM"
        return t + ":00"
    return t


def _time_ranges_overlap(start1: str, end1: str, start2: str, end2: str) -> bool:
    """Two half-open intervals [start, end) overlap if start1 < end2 and start2 < end1.
    Works on zero-padded HH:MM:SS strings via plain lexicographic comparison."""
    return start1 < end2 and start2 < end1


def find_equipment_conflicts(
    equipment_names: List[str],
    event_date: str,
    start_time: str,
    end_time: str,
    exclude_booking_id: Optional[int] = None,
) -> List[dict]:
    """
    Core conflict-detection logic, shared by the live check-availability
    endpoint and the actual booking creation endpoint. Returns a list of
    conflict dicts (empty list = no conflicts).

    PRIVACY: this function deliberately never selects or returns anything
    that identifies another client's booking (event name, client, venue,
    booking id). Only equipment name and remaining stock are exposed.
    """
    start_time = _normalize_time(start_time)
    end_time = _normalize_time(end_time)

    if not equipment_names:
        return []

    equip_result = (
        supabase.table("equipment")
        .select("id, name, total_quantity, damaged_qty, under_repair_qty, lost_qty")
        .in_("name", equipment_names)
        .execute()
    )
    # Damaged / under-repair / lost units can't be promised to anyone.
    equipment_lookup = {row["name"]: (row["id"], usable_capacity(row)) for row in equip_result.data}

    if not equipment_lookup:
        return []

    existing = (
        supabase.table("booking_equipment")
        .select("equipment_id, quantity, bookings!inner(id, event_date, status, start_time, end_time)")
        .eq("bookings.event_date", event_date)
        .in_("bookings.status", ["pending", "approved"])
        .execute()
    )

    # Sum quantities already committed per equipment_id, only for bookings
    # whose time range actually overlaps the requested window.
    booked_totals: dict = {}
    for row in existing.data:
        b = row["bookings"]
        if exclude_booking_id and b["id"] == exclude_booking_id:
            continue
        b_start = _normalize_time(b["start_time"] or "00:00:00")
        b_end = _normalize_time(b["end_time"] or "23:59:00")
        if not _time_ranges_overlap(start_time, end_time, b_start, b_end):
            continue

        eid = row["equipment_id"]
        booked_totals[eid] = booked_totals.get(eid, 0) + row["quantity"]

    conflicts = []
    for name, (eid, total_qty) in equipment_lookup.items():
        already_booked = booked_totals.get(eid, 0)
        if already_booked + 1 > total_qty:
            conflicts.append({
                "equipment": name,
                "requested_window": f"{start_time}-{end_time}",
                "available_left": max(0, total_qty - already_booked),
                "reason": "unavailable" if total_qty == 0 else "fully_booked",
            })

    return conflicts


@router.get("/check-availability")
def check_availability(
    event_date: str = Query(...),
    start_time: str = Query("00:00"),
    end_time: str = Query("23:59"),
    equipment: List[str] = Query(default=[]),
    user=Depends(get_current_user),
):
    """
    Live conflict check the frontend calls *before* submission, so it can
    show a warning banner as soon as the client picks a date/time/equipment
    combination that's already taken — without actually creating a booking.
    """
    # Release equipment held by approved bookings whose 48-hour payment window has lapsed.
    maybe_expire_unpaid_bookings()

    candidate_names = resolve_equipment_names(equipment)
    conflicts = find_equipment_conflicts(candidate_names, event_date, start_time, end_time)

    return {
        "available": len(conflicts) == 0,
        "conflicts": conflicts,
    }


@router.post("/")
def create_booking(booking: BookingCreate, user=Depends(get_current_user)):
    if booking.status not in STATUS_MAP:
        raise HTTPException(status_code=400, detail="Invalid status")

    # Past dates: the form blocks them too, but the browser check can be bypassed.
    try:
        start = datetime.fromisoformat(booking.start_date[:10]).date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid event date")
    if start.isoformat() < today_pht():
        raise HTTPException(status_code=400, detail="The event date can't be in the past")
    if booking.end_date:
        try:
            end = datetime.fromisoformat(booking.end_date[:10]).date()
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid end date")
        if end < start:
            raise HTTPException(status_code=400, detail="The end date can't be before the start date")

    mapped_event_type = EVENT_TYPE_MAP.get(booking.event_type, "other")
    mapped_status = STATUS_MAP[booking.status]

    # Release equipment held by unpaid, expired bookings before checking conflicts.
    maybe_expire_unpaid_bookings()

    ensure_user_and_client_rows(user)

    # Client policy: blacklisted (3 cancellations) or archived clients can't book.
    blocked = client_block_reason(user["user_id"])
    if blocked:
        raise HTTPException(status_code=403, detail=blocked)

    # FR-07 Loyalty Discount Engine: check the client's current standing.
    # clients.loyalty_discount_pct is updated separately when a booking gets
    # approved (see update_booking_status) once total_bookings reaches 3.
    client_row = (
        supabase.table("clients")
        .select("loyalty_discount_pct, total_bookings")
        .eq("id", user["user_id"])
        .execute()
    )
    loyalty_pct = 0
    if client_row.data:
        loyalty_pct = client_row.data[0].get("loyalty_discount_pct") or 0

    # FR-06 Automated Billing & Payment: compute the quote before insert,
    # applying the loyalty discount (if any) from the check above.
    quote = compute_quote(booking.equipment, booking.distance_km)
    # The server rate card only knows the 3 old package names, so use the form's
    # hardware/services total when it's higher.
    hardware = max(quote["equipment"], booking.quote_subtotal or 0.0)
    subtotal = hardware + quote["transport_fee"]
    discount = round(hardware * loyalty_pct / 100, 2) if loyalty_pct > 0 else 0.0

    # Promo: re-validated here, so a tampered form can't fake it.
    promo_row, promo_discount = None, 0.0
    if booking.promo_code:
        promo_row, promo_discount = check_promo(booking.promo_code, hardware, booking.start_date)
        promo_discount = round(min(promo_discount, max(0.0, hardware - discount)), 2)

    quote_total = max(0.0, subtotal - discount - promo_discount)

    candidate_names = resolve_equipment_names(booking.equipment)

    equipment_lookup = {}
    unmatched = []
    if candidate_names:
        result = (
            supabase.table("equipment")
            .select("id, name, total_quantity")
            .in_("name", candidate_names)
            .execute()
        )
        found = {row["name"]: (row["id"], row["total_quantity"]) for row in result.data}
        for name in candidate_names:
            if name in found:
                equipment_lookup[name] = found[name]
            else:
                unmatched.append(name)

    # Time-aware conflict check
    conflicts = find_equipment_conflicts(
        list(equipment_lookup.keys()), booking.start_date, booking.start_time, booking.end_time
    )
    unavailable = [c["equipment"] for c in conflicts if c.get("reason") == "unavailable"]
    if unavailable:
        raise HTTPException(
            status_code=409,
            detail=f"Currently unavailable (damaged, under repair or lost): {', '.join(unavailable)}. "
                   f"Please remove these items or choose alternatives.",
        )
    if conflicts:
        conflict_names = ", ".join(c["equipment"] for c in conflicts)
        raise HTTPException(
            status_code=409,
            detail=f"Time conflict for: {conflict_names} on {booking.start_date} "
                   f"({booking.start_time}-{booking.end_time}). "
                   f"These items are already reserved for that time. "
                   f"Please choose a different date, time, or equipment.",
        )

    notes_parts = []
    if booking.special_notes:
        notes_parts.append(booking.special_notes)
    if promo_row:
        notes_parts.append(f"🏷️ Promo {promo_row['code']} applied: -₱{promo_discount:,.2f}")
    if booking.services:
        notes_parts.append(f"Requested services: {', '.join(booking.services)}")
    if unmatched:
        notes_parts.append(f"Requested but not yet in inventory (arrange manually): {', '.join(unmatched)}")
    if booking.status == "pencil_booked":
        notes_parts.append("[TENTATIVE / PENCIL BOOKING]")
    if loyalty_pct > 0:
        notes_parts.append(f"🎉 Loyalty Discount Applied: {loyalty_pct}% off (valued client, 3+ confirmed bookings)")
    combined_notes = " | ".join(notes_parts) if notes_parts else None

    pin = {}
    if booking.venue_lat is not None and booking.venue_lng is not None:
        pin = {"venue_lat": booking.venue_lat, "venue_lng": booking.venue_lng}

    booking_result = supabase.table("bookings").insert({
        **pin,
        "client_id": user["user_id"],
        "event_name": booking.event_name,
        "event_type": mapped_event_type,
        "status": mapped_status,
        "event_date": booking.start_date,
        "start_time": _normalize_time(booking.start_time),
        "end_time": _normalize_time(booking.end_time),
        "venue": booking.venue,
        "notes": combined_notes,
        "subtotal": subtotal,
        "discount_applied": discount + promo_discount,
        "total_amount": quote_total,
        "promo_code": promo_row["code"] if promo_row else None,
        "promo_discount": promo_discount,
        "distance_km": booking.distance_km,
        "transport_fee": quote["transport_fee"],
        "created_at": datetime.utcnow().isoformat(),
        "updated_at": datetime.utcnow().isoformat(),
    }).execute()

    if not booking_result.data:
        raise HTTPException(status_code=500, detail="Failed to create booking")

    new_booking = booking_result.data[0]

    if equipment_lookup:
        rows = [
            {"booking_id": new_booking["id"], "equipment_id": eid, "quantity": 1}
            for (eid, _) in equipment_lookup.values()
        ]
        supabase.table("booking_equipment").insert(rows).execute()

    return new_booking


@router.get("/mine")
def get_my_bookings(user=Depends(get_current_user)):
    result = (
        supabase.table("bookings")
        .select("*, booking_equipment(quantity, equipment(name))")
        .eq("client_id", user["user_id"])
        .eq("is_archived", False)
        .order("created_at", desc=True)
        .execute()
    )
    return result.data


@router.get("/loyalty/me")
def get_my_loyalty_status(user=Depends(get_current_user)):
    """FR-07: lets the client-side UI show progress toward / status of the loyalty discount."""
    client_row = (
        supabase.table("clients")
        .select("total_bookings, loyalty_discount_pct")
        .eq("id", user["user_id"])
        .execute()
    )
    if not client_row.data:
        return {"total_bookings": 0, "loyalty_discount_pct": 0, "eligible": False, "bookings_until_eligible": 3}

    data = client_row.data[0]
    total = data.get("total_bookings") or 0
    pct = data.get("loyalty_discount_pct") or 0
    return {
        "total_bookings": total,
        "loyalty_discount_pct": pct,
        "eligible": pct > 0,
        "bookings_until_eligible": max(0, 3 - total),
    }


@router.get("/policy/me")
def get_my_policy_status(user=Depends(get_current_user)):
    """Client policy standing: cancellations so far and whether new bookings are blocked."""
    rows = (
        supabase.table("clients")
        .select("cancellation_count, is_blacklisted")
        .eq("id", user["user_id"])
        .execute()
        .data
    )
    c = rows[0] if rows else {}
    count = int(c.get("cancellation_count") or 0)
    return {
        "cancellation_count": count,
        "cancellation_limit": CANCELLATION_LIMIT,
        "is_blacklisted": bool(c.get("is_blacklisted")),
        "cancellations_left": max(0, CANCELLATION_LIMIT - count),
        "message": client_block_reason(user["user_id"]),
    }


@router.get("/office-location")
def get_office_location(user=Depends(get_current_user)):
    """Where the map starts and where distances are measured from."""
    return office_location()


@router.get("/places")
def find_places(q: str = Query(..., min_length=3), user=Depends(get_current_user)):
    """Search suggestions for the map picker."""
    try:
        return search_places(q)
    except DistanceError as e:
        raise HTTPException(status_code=503, detail=str(e))


@router.get("/pin-distance")
def get_pin_distance(lat: float = Query(...), lng: float = Query(...), user=Depends(get_current_user)):
    """Road distance, transport fee, address and route line for a pin dropped on the map."""
    try:
        return pin_distance(lat, lng)
    except DistanceError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.get("/distance")
def get_venue_distance(address: str = Query(..., min_length=5), user=Depends(get_current_user)):
    """Road distance (km) from the office to the venue + the transport fee it adds to the quote."""
    try:
        return venue_distance(address)
    except DistanceError as e:
        raise HTTPException(status_code=422, detail=str(e))


def _attach_client_names(bookings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # bookings.client_id -> users.id isn't a direct FK (it goes through
    # clients), so look up names/emails separately and merge them in.
    rows = [b for b in (bookings or []) if isinstance(b, dict)]
    client_ids = list({b["client_id"] for b in rows if b.get("client_id")})
    users_by_id: dict[Any, dict[str, Any]] = {}
    if client_ids:
        users_result = supabase.table("users").select("id, name, email").in_("id", client_ids).execute()
        user_rows = cast(list[dict[str, Any]], users_result.data or [])
        users_by_id = {u["id"]: u for u in user_rows if isinstance(u, dict) and "id" in u}
    for b in rows:
        client = users_by_id.get(b.get("client_id"))
        b["client_name"] = client.get("name", "Unknown") if client else "Unknown"
        b["client_email"] = client.get("email", "") if client else ""
    return rows


@router.get("/")
def get_all_bookings(
    limit: Optional[int] = Query(None, ge=1, le=100),
    offset: int = Query(0, ge=0),
    status: Optional[str] = None,
    archived: bool = False,
    user=Depends(get_current_user),
):
    """
    Admin list. Archived bookings are hidden unless ?archived=true.
    Without `limit`: the full list (the calendars use this).
    With `limit` / `offset`: one page -> {items, total, limit, offset, counts}.
    """
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")

    select = "*, booking_equipment(quantity, equipment(name))"
    if limit is None:
        result = (
            supabase.table("bookings")
            .select(select)
            .eq("is_archived", archived)
            .order("created_at", desc=True)
            .execute()
        )
        return _attach_client_names(result.data)

    q = supabase.table("bookings").select(select, count="exact").eq("is_archived", archived)
    if status and status != "all":
        statuses = [x.strip() for x in status.split(",") if x.strip()]
        q = q.in_("status", statuses)
    res = q.order("created_at", desc=True).range(offset, offset + limit - 1).execute()

    # Status counts for the summary cards (all bookings, not just this page).
    all_status = (
        supabase.table("bookings").select("status").eq("is_archived", archived).execute().data or []
    )
    counts: dict = {}
    for r in all_status:
        counts[r["status"]] = counts.get(r["status"], 0) + 1

    return {
        "items": _attach_client_names(res.data or []),
        "total": res.count or 0,
        "limit": limit,
        "offset": offset,
        "counts": counts,
    }


# ---------------------------------------------------------------- cancellation logs

def _require_admin(user: dict) -> None:
    if (user.get("role") or "").lower() != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")


@router.get("/cancellations")
def list_cancellations(user=Depends(get_current_user)):
    """Cancellation Logs tab: every cancellation with its refund and policy count."""
    _require_admin(user)
    rows = (
        supabase.table("booking_cancellations")
        .select("*, bookings(event_name, event_date)")
        .order("cancelled_at", desc=True)
        .execute()
        .data
        or []
    )
    ids = list({r["client_id"] for r in rows if r.get("client_id")} | {r["cancelled_by"] for r in rows if r.get("cancelled_by")})
    users = {}
    if ids:
        users = {u["id"]: u for u in supabase.table("users").select("id, name, email").in_("id", ids).execute().data}
    counts = {}
    cids = list({r["client_id"] for r in rows if r.get("client_id")})
    if cids:
        counts = {
            c["id"]: c
            for c in supabase.table("clients").select("id, cancellation_count, is_blacklisted").in_("id", cids).execute().data
        }
    out = []
    for r in rows:
        client = users.get(r.get("client_id")) or {}
        by = users.get(r.get("cancelled_by")) or {}
        standing = counts.get(r.get("client_id")) or {}
        out.append({
            **r,
            "event_name": (r.get("bookings") or {}).get("event_name"),
            "client_name": client.get("name") or "Unknown",
            "client_email": client.get("email") or "",
            "cancelled_by_name": by.get("name") or ("System" if r["source"] == "auto_no_downpayment" else None),
            "client_cancellation_count": standing.get("cancellation_count", 0),
            "client_blacklisted": bool(standing.get("is_blacklisted")),
        })
    return {"items": out, "cancellation_limit": CANCELLATION_LIMIT}


class RefundUpdate(BaseModel):
    refund_status: str   # "pending" | "processed"


@router.patch("/cancellations/{cancellation_id}/refund")
def update_refund(cancellation_id: int, body: RefundUpdate, user=Depends(get_current_user)):
    _require_admin(user)
    if body.refund_status not in ("pending", "processed"):
        raise HTTPException(status_code=400, detail="refund_status must be 'pending' or 'processed'")
    update = {
        "refund_status": body.refund_status,
        "refund_processed_at": datetime.utcnow().isoformat() if body.refund_status == "processed" else None,
    }
    res = supabase.table("booking_cancellations").update(update).eq("id", cancellation_id).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="Cancellation not found")
    return res.data[0]


# ---------------------------------------------------------------- client cancels

class CancelBody(BaseModel):
    reason: str = ""


CANCELLABLE = ("pending", "approved")


def _cancel(booking: dict, *, reason: str, source: str, by: str, counts: bool,
            force_majeure: bool = False, background_tasks: Optional[BackgroundTasks] = None) -> dict:
    now = datetime.utcnow().isoformat()
    notes = booking.get("notes") or ""
    tag = f"[CANCELLED by {source}: {reason or 'no reason given'}]"
    res = (
        supabase.table("bookings")
        .update({
            "status": "cancelled",
            "cancelled_at": now,
            "cancellation_reason": reason or None,
            "updated_at": now,
            "notes": f"{notes} | {tag}" if notes else tag,
        })
        .eq("id", booking["id"])
        .in_("status", list(CANCELLABLE))      # guards against a double cancel
        .execute()
    )
    if not res.data:
        raise HTTPException(status_code=409, detail="This booking can no longer be cancelled")
    policy = record_cancellation(booking, source=source, reason=reason, cancelled_by=by,
                                 counts=counts, force_majeure=force_majeure)
    release_staff(booking["id"])
    if background_tasks is not None:
        background_tasks.add_task(email_cancellation, booking, policy["cancellation"], policy["refund_rule"])
    else:
        email_cancellation(booking, policy["cancellation"], policy["refund_rule"])
    return {"booking": res.data[0], **policy}


@router.get("/{booking_id}/cancel-preview")
def cancel_preview(booking_id: int, user=Depends(get_current_user)):
    """What cancelling would mean for this client: refund and policy count, before they confirm."""
    rows = supabase.table("bookings").select("*").eq("id", booking_id).execute().data
    if not rows or (rows[0]["client_id"] != user["user_id"] and user.get("role") != "admin"):
        raise HTTPException(status_code=404, detail="Booking not found")
    b = rows[0]
    refund = compute_refund(verified_paid(b["id"]), b.get("event_date"), datetime.utcnow())
    c = supabase.table("clients").select("cancellation_count").eq("id", b["client_id"]).execute().data
    count = int((c[0].get("cancellation_count") if c else 0) or 0)
    return {
        **refund,
        "cancellation_count": count,
        "count_after": count + 1,
        "cancellation_limit": CANCELLATION_LIMIT,
        "will_blacklist": count + 1 >= CANCELLATION_LIMIT,
    }


@router.post("/{booking_id}/cancel")
def client_cancel_booking(booking_id: int, body: CancelBody, background_tasks: BackgroundTasks,
                          user=Depends(get_current_user)):
    """The client cancels their own booking. It is logged and counts toward the 3-cancellation limit."""
    rows = supabase.table("bookings").select("*").eq("id", booking_id).execute().data
    if not rows or rows[0]["client_id"] != user["user_id"]:
        raise HTTPException(status_code=404, detail="Booking not found")
    b = rows[0]
    if b["status"] not in CANCELLABLE:
        raise HTTPException(status_code=409, detail="Only pending or approved bookings can be cancelled")
    if not body.reason.strip():
        raise HTTPException(status_code=400, detail="Please give a reason for cancelling")
    out = _cancel(b, reason=body.reason.strip(), source="client", by=user["user_id"], counts=True,
                  background_tasks=background_tasks)
    left = max(0, CANCELLATION_LIMIT - (out.get("cancellation_count") or 0))
    out["message"] = (
        "Booking cancelled. Your account has reached the cancellation limit, so new bookings are on hold."
        if out.get("blacklisted")
        else f"Booking cancelled. You have {left} cancellation(s) left before new bookings are blocked."
    )
    return out


# ---------------------------------------------------------------- archive (replaces delete)

class ArchiveBody(BaseModel):
    archived: bool = True


@router.patch("/{booking_id}/archive")
def archive_booking(booking_id: int, body: ArchiveBody, user=Depends(get_current_user)):
    """Bookings are never deleted: archiving hides them from the active lists but keeps the record."""
    _require_admin(user)
    rows = supabase.table("bookings").select("id, status").eq("id", booking_id).execute().data
    if not rows:
        raise HTTPException(status_code=404, detail="Booking not found")
    if body.archived and rows[0]["status"] in ("pending", "approved"):
        raise HTTPException(status_code=409, detail="Finish, decline or cancel the booking before archiving it")
    res = (
        supabase.table("bookings")
        .update({"is_archived": body.archived, "archived_at": datetime.utcnow().isoformat() if body.archived else None})
        .eq("id", booking_id)
        .execute()
    )
    return res.data[0] if res.data else {}


# ---------------------------------------------------------------- receipt / contract PDF

@router.get("/{booking_id}/contract")
def download_contract(booking_id: int, user=Depends(get_current_user)):
    """The receipt-as-contract PDF (client: own bookings only; admin: any)."""
    rows = supabase.table("bookings").select("*").eq("id", booking_id).execute().data
    if not rows:
        raise HTTPException(status_code=404, detail="Booking not found")
    b = rows[0]
    if b["client_id"] != user["user_id"] and (user.get("role") or "").lower() != "admin":
        raise HTTPException(status_code=404, detail="Booking not found")
    deadline = None
    if b.get("payment_due_at") and b["status"] == "approved":
        try:
            deadline = format_deadline_pht(datetime.fromisoformat(str(b["payment_due_at"]).replace("Z", "")[:19]))
        except ValueError:
            deadline = None
    pdf = build_booking_pdf(booking_contract_data(b, deadline_text=deadline))
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="StreamSync-Contract-BK-{booking_id}.pdf"'},
    )


# ---------------------------------------------------------------- admin status changes

@router.patch("/{booking_id}")
def update_booking_status(
    booking_id: int,
    background_tasks: BackgroundTasks,
    status: str,
    reason: Optional[str] = None,
    client_requested: bool = False,
    force_majeure: bool = False,
    user=Depends(get_current_user),
):
    """
    Admin approves / declines / completes / cancels.
    Cancelling here is logged in Cancellation Logs; it counts toward the client's
    limit only with ?client_requested=true (e.g. the client asked by phone).
    ?force_majeure=true (weather, disaster, lockdown, unresolvable equipment failure)
    refunds the full downpayment and never counts against the client.
    """
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    if status not in ("approved", "declined", "completed", "cancelled"):
        raise HTTPException(status_code=400, detail="Invalid status")

    if status == "cancelled":
        rows = supabase.table("bookings").select("*").eq("id", booking_id).execute().data
        if not rows:
            raise HTTPException(status_code=404, detail="Booking not found")
        out = _cancel(
            rows[0],
            reason=(reason or "").strip() or ("Force majeure" if force_majeure else "Cancelled by admin"),
            source="admin",
            by=user["user_id"],
            counts=client_requested and not force_majeure,
            force_majeure=force_majeure,
            background_tasks=background_tasks,
        )
        return {**out["booking"], "cancellation_count": out.get("cancellation_count"), "blacklisted": out.get("blacklisted")}

    now_iso = datetime.utcnow().isoformat()
    update_data = {"status": status, "updated_at": now_iso}

    deadline = None
    if status == "approved":
        # Manuscript: the client has 48 hours after approval to pay the downpayment.
        deadline = payment_deadline()
        update_data["approved_by"] = user["user_id"]
        update_data["approved_at"] = now_iso
        update_data["payment_due_at"] = deadline.isoformat()

    result = supabase.table("bookings").update(update_data).eq("id", booking_id).execute()
    if not result.data:
        raise HTTPException(status_code=404, detail="Booking not found")

    updated_booking = result.data[0]

    if status == "approved":
        # Warn (not block) when the booking uses units that became unavailable after it was made.
        try:
            updated_booking["equipment_warnings"] = booking_equipment_warnings(booking_id)
        except Exception as e:  # noqa: BLE001
            print(f"[bookings] equipment warning check failed: {e}")
            updated_booking["equipment_warnings"] = []

        client_id = updated_booking.get("client_id")

        # A booking is only CONFIRMED once it is approved AND its downpayment is verified.
        # If the client already paid (and the admin already verified it) before
        # approving, this confirms it now; otherwise it stays "approved, awaiting payment".
        confirmed = finalize_confirmed_booking(booking_id)

        # FR-08 Automated Email Notifications (with the booking contract PDF attached)
        if client_id:
            user_row = supabase.table("users").select("email, name").eq("id", client_id).execute()
            if user_row.data and user_row.data[0].get("email"):
                name = user_row.data[0].get("name", "there")
                event_name = updated_booking["event_name"]
                event_date = updated_booking["event_date"]
                deadline_text = format_deadline_pht(deadline)

                if confirmed:
                    subject = f"Your booking for '{event_name}' is confirmed!"
                    html = (
                        f"<p>Hi {name},</p>"
                        f"<p>Your booking for <strong>{event_name}</strong> on {event_date} has been "
                        f"approved and your downpayment is verified. You're all set!</p>"
                        f"<p>Your booking contract is attached as a PDF.</p>"
                    )
                else:
                    subject = f"Your booking for '{event_name}' is approved — downpayment due"
                    html = (
                        f"<p>Hi {name},</p>"
                        f"<p>Good news: your booking for <strong>{event_name}</strong> on {event_date} "
                        f"has been approved.</p>"
                        f"<p>To confirm it, please pay the 50% downpayment and upload your proof from "
                        f"<strong>Billing &amp; Payments</strong> by "
                        f"<strong>{deadline_text}</strong>.</p>"
                        f"<p>If we don't receive the downpayment by then, the booking will be released, "
                        f"the equipment made available to other clients, and the cancellation recorded "
                        f"on your account.</p>"
                        f"<p>Your booking contract is attached as a PDF.</p>"
                    )

                # Runs after the response is sent, so the admin's click stays fast.
                background_tasks.add_task(
                    send_approval_email,
                    user_row.data[0]["email"], subject, html,
                    updated_booking, name, bool(confirmed), deadline_text,
                )

    return updated_booking
