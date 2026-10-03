from fastapi import APIRouter, Depends, HTTPException, Query, BackgroundTasks
from app.dependencies.auth import get_current_user
from app.config import supabase
from pydantic import BaseModel
from typing import Optional, List
from datetime import datetime
from app.services.booking_notification import send_approval_email
from app.utils.booking_lifecycle import (
    payment_deadline,
    format_deadline_pht,
    finalize_confirmed_booking,
    maybe_expire_unpaid_bookings,
)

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


def compute_quote(requested_items: List[str]) -> float:
    """Sum daily rates for requested packages. Individual (non-package) items aren't priced yet."""
    total = 0
    for item in requested_items:
        total += DAILY_RATE_CARD.get(item, 0)
    return total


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
        .select("id, name, total_quantity")
        .in_("name", equipment_names)
        .execute()
    )
    equipment_lookup = {row["name"]: (row["id"], row["total_quantity"]) for row in equip_result.data}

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

    mapped_event_type = EVENT_TYPE_MAP.get(booking.event_type, "other")
    mapped_status = STATUS_MAP[booking.status]

    # Release equipment held by unpaid, expired bookings before checking conflicts.
    maybe_expire_unpaid_bookings()

    ensure_user_and_client_rows(user)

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
    quote_total = compute_quote(booking.equipment)
    if loyalty_pct > 0:
        quote_total = quote_total * (1 - loyalty_pct / 100)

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
    if booking.services:
        notes_parts.append(f"Requested services: {', '.join(booking.services)}")
    if unmatched:
        notes_parts.append(f"Requested but not yet in inventory (arrange manually): {', '.join(unmatched)}")
    if booking.status == "pencil_booked":
        notes_parts.append("[TENTATIVE / PENCIL BOOKING]")
    if loyalty_pct > 0:
        notes_parts.append(f"🎉 Loyalty Discount Applied: {loyalty_pct}% off (valued client, 3+ confirmed bookings)")
    combined_notes = " | ".join(notes_parts) if notes_parts else None

    booking_result = supabase.table("bookings").insert({
        "client_id": user["user_id"],
        "event_name": booking.event_name,
        "event_type": mapped_event_type,
        "status": mapped_status,
        "event_date": booking.start_date,
        "start_time": _normalize_time(booking.start_time),
        "end_time": _normalize_time(booking.end_time),
        "venue": booking.venue,
        "notes": combined_notes,
        "total_amount": quote_total,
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


@router.get("/")
def get_all_bookings(user=Depends(get_current_user)):
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    result = (
        supabase.table("bookings")
        .select("*, booking_equipment(quantity, equipment(name))")
        .order("created_at", desc=True)
        .execute()
    )
    bookings = result.data

    # bookings.client_id -> users.id isn't a direct FK (it goes through
    # clients), so look up names/emails separately and merge them in.
    client_ids = list({b["client_id"] for b in bookings if b.get("client_id")})
    users_by_id = {}
    if client_ids:
        users_result = supabase.table("users").select("id, name, email").in_("id", client_ids).execute()
        users_by_id = {u["id"]: u for u in users_result.data}

    for b in bookings:
        client = users_by_id.get(b.get("client_id"))
        b["client_name"] = client["name"] if client else "Unknown"
        b["client_email"] = client["email"] if client else ""

    return bookings


@router.patch("/{booking_id}")
def update_booking_status(
    booking_id: int,
    background_tasks: BackgroundTasks,
    status: str,
    user=Depends(get_current_user),
):
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    if status not in ("approved", "declined", "completed", "cancelled"):
        raise HTTPException(status_code=400, detail="Invalid status")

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
        client_id = updated_booking.get("client_id")

        # A booking is only CONFIRMED once it is approved AND its downpayment is verified.
        # If the client already paid (and the admin already verified it) before
        # approving, this confirms it now; otherwise it stays "approved, awaiting payment".
        confirmed = finalize_confirmed_booking(booking_id)

        # FR-08 Automated Email Notifications (with the booking details PDF attached)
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
                        f"<p>Your booking details are attached as a PDF.</p>"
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
                        f"<p>If we don't receive the downpayment by then, the booking will be released "
                        f"and the equipment made available to other clients.</p>"
                        f"<p>Your booking details are attached as a PDF.</p>"
                    )

                # Runs after the response is sent, so the admin's click stays fast.
                # send_approval_email builds the PDF, emails it via Gmail, and falls
                # back to the plain email if the PDF/Gmail step fails.
                background_tasks.add_task(
                    send_approval_email,
                    user_row.data[0]["email"], subject, html,
                    updated_booking, name, bool(confirmed), deadline_text,
                )

    return updated_booking