"""
Booking payment lifecycle (put this file in app/utils/ next to email.py).

Manuscript rule: after the admin approves a booking, the client has 48 hours to
pay the downpayment. If it isn't paid, the booking is released so the
equipment can be booked by someone else.

A booking is CONFIRMED only when BOTH are true:
  1. the admin has approved it, and
  2. its downpayment has been verified by the admin.
Loyalty credit is counted at that moment (once), not at approval.
"""
import time
from datetime import datetime, timedelta
from typing import Optional

from app.config import supabase
from app.utils.email import send_email

PAYMENT_WINDOW_HOURS = 48
CONFIRMED_STATUSES = ("approved", "ongoing", "completed")

_EXPIRY_CHECK_INTERVAL_SECONDS = 60
_last_expiry_check = 0.0


# ---------------------------------------------------------------- deadline

def payment_deadline() -> datetime:
    """Naive UTC datetime, matching how the rest of the backend stores times."""
    return datetime.utcnow() + timedelta(hours=PAYMENT_WINDOW_HOURS)


def format_deadline_pht(dt: datetime) -> str:
    """Human-friendly deadline for emails, in Philippine time (UTC+8)."""
    return (dt + timedelta(hours=8)).strftime("%B %d, %Y, %I:%M %p") + " (Philippine time)"


# ---------------------------------------------------------------- confirmation

def has_verified_downpayment(booking_id: int) -> bool:
    res = (
        supabase.table("payments")
        .select("id")
        .eq("booking_id", booking_id)
        .eq("payment_type", "downpayment")
        .eq("proof_status", "verified")
        .limit(1)
        .execute()
    )
    return bool(res.data)


def finalize_confirmed_booking(booking_id: int) -> bool:
    """
    If the booking is approved AND its downpayment is verified, count it toward
    the client's loyalty total exactly once. Returns True only the first time
    the booking becomes confirmed, so callers can word their email accordingly.

    Safe to call from both places (booking approval and payment verification):
    whichever happens second is the one that confirms the booking.
    """
    booking = (
        supabase.table("bookings")
        .select("id, client_id, status, loyalty_counted")
        .eq("id", booking_id)
        .execute()
    )
    if not booking.data:
        return False

    b = booking.data[0]
    if b["status"] not in CONFIRMED_STATUSES or b.get("loyalty_counted"):
        return False
    if not has_verified_downpayment(booking_id):
        return False

    # Claim it atomically: only one caller can flip loyalty_counted false -> true.
    claim = (
        supabase.table("bookings")
        .update({"loyalty_counted": True})
        .eq("id", booking_id)
        .eq("loyalty_counted", False)
        .execute()
    )
    if not claim.data:
        return False

    client_id = b.get("client_id")
    if client_id:
        client_row = supabase.table("clients").select("total_bookings").eq("id", client_id).execute()
        current_total = (client_row.data[0]["total_bookings"] if client_row.data else 0) or 0
        new_total = current_total + 1

        client_update = {"total_bookings": new_total}
        if new_total >= 3:
            client_update["loyalty_discount_pct"] = 10  # manuscript: 10% after 3 confirmed bookings
        supabase.table("clients").update(client_update).eq("id", client_id).execute()

    return True


# ---------------------------------------------------------------- expiry

def expire_unpaid_bookings() -> int:
    """
    Cancel approved bookings whose 48-hour payment window has passed with no
    downpayment. A booking is NOT cancelled while a proof is verified or still
    waiting for the admin's review (the client did pay; the admin is just slow).
    Cancelling frees the equipment, since availability only counts
    pending/approved bookings. Returns how many bookings were released.
    """
    now = datetime.utcnow().isoformat()

    candidates = (
        supabase.table("bookings")
        .select("id, client_id, event_name, event_date, notes")
        .eq("status", "approved")
        .lt("payment_due_at", now)
        .execute()
    ).data
    if not candidates:
        return 0

    ids = [c["id"] for c in candidates]
    protected_rows = (
        supabase.table("payments")
        .select("booking_id")
        .in_("booking_id", ids)
        .eq("payment_type", "downpayment")
        .in_("proof_status", ["verified", "submitted"])
        .execute()
    ).data
    protected = {r["booking_id"] for r in protected_rows}

    released = 0
    for b in candidates:
        if b["id"] in protected:
            continue

        note = "[AUTO-CANCELLED: no downpayment received within 48 hours of approval]"
        notes = f"{b['notes']} | {note}" if b.get("notes") else note

        # .eq("status", "approved") guards against a race with an admin action.
        res = (
            supabase.table("bookings")
            .update({"status": "cancelled", "notes": notes, "updated_at": now})
            .eq("id", b["id"])
            .eq("status", "approved")
            .execute()
        )
        if not res.data:
            continue

        released += 1
        _email_released(b)

    return released


def maybe_expire_unpaid_bookings() -> None:
    """
    Throttled wrapper (runs at most once a minute) so correctness doesn't depend
    on a background scheduler: it is called whenever availability is checked or a
    booking/payment is created. It must never break the request that called it.
    """
    global _last_expiry_check
    nowt = time.time()
    if nowt - _last_expiry_check < _EXPIRY_CHECK_INTERVAL_SECONDS:
        return
    _last_expiry_check = nowt
    try:
        expire_unpaid_bookings()
    except Exception as e:
        print(f"[lifecycle] expiry check failed: {e}")


def _email_released(booking: dict) -> None:
    try:
        client_id = booking.get("client_id")
        if not client_id:
            return
        user = supabase.table("users").select("email, name").eq("id", client_id).execute()
        if not user.data or not user.data[0].get("email"):
            return
        name = user.data[0].get("name", "there")
        send_email(
            to=user.data[0]["email"],
            subject=f"Your booking for '{booking['event_name']}' was released",
            html=(
                f"<p>Hi {name},</p>"
                f"<p>We didn't receive a downpayment for <strong>{booking['event_name']}</strong> "
                f"(on {booking['event_date']}) within 48 hours of approval, so the booking has been "
                f"released and the equipment is available to other clients.</p>"
                f"<p>You're welcome to submit a new booking request any time.</p>"
            ),
        )
    except Exception as e:
        print(f"[lifecycle] release email failed: {e}")