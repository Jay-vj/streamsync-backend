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
import os
import time
from datetime import datetime, timedelta
from typing import Optional

from app.config import supabase
from app.utils.email import send_email

PAYMENT_WINDOW_HOURS = 48

# ---- Client policy (revision 4) -------------------------------------------
# At this many cancellations the client is blacklisted and can't book again.
CANCELLATION_LIMIT = 3
# A booking auto-cancelled for a missed downpayment counts toward the limit.
# Set to False if the adviser/client decides a missed payment shouldn't count.
COUNT_MISSED_DOWNPAYMENT = True
# An admin cancelling a booking (e.g. on the client's request by phone) counts
# only when the admin ticks "client requested" in the request.
# Refund of the VERIFIED amount paid, by days before the event
# (manuscript, "Cancellation and Refund Policy"):
#   over 30 days  -> 100% of the downpayment, no deductions
#   15 to 30 days -> 50% of the downpayment
#   under 15 days -> forfeited (no refund)
# Force majeure (Livestream Manila cancels) -> 100%, and it never counts against the client.
REFUND_RULES = (
    (31, 1.00, "Over 30 days before the event: 100% refund of the downpayment, no deductions"),
    (15, 0.50, "15 to 30 days before the event: 50% of the downpayment refunded"),
    (0, 0.00, "Less than 15 days before the event: downpayment forfeited"),
)
FORCE_MAJEURE_RULE = "Force majeure: full refund of the downpayment within 5 business days"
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
        .select("id, client_id, event_name, event_date, notes, total_amount")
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
            .update({
                "status": "cancelled",
                "notes": notes,
                "updated_at": now,
                "cancelled_at": now,
                "cancellation_reason": "No downpayment received within 48 hours of approval",
            })
            .eq("id", b["id"])
            .eq("status", "approved")
            .execute()
        )
        if not res.data:
            continue

        released += 1
        try:
            record_cancellation(
                b,
                source="auto_no_downpayment",
                reason="No downpayment received within 48 hours of approval",
                cancelled_by=None,
                counts=COUNT_MISSED_DOWNPAYMENT,
            )
        except Exception as e:  # noqa: BLE001
            print(f"[lifecycle] could not log auto-cancellation for booking {b['id']}: {e}")
        release_staff(b["id"])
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

# ---------------------------------------------------------------- cancellations & blacklist

def _verified_paid(booking_id: int) -> float:
    rows = (
        supabase.table("payments")
        .select("amount_paid, proof_status, status")
        .eq("booking_id", booking_id)
        .execute()
        .data
        or []
    )
    return sum(
        float(r.get("amount_paid") or 0)
        for r in rows
        if r.get("proof_status") == "verified" or str(r.get("status") or "").lower() in ("paid", "verified")
    )


verified_paid = _verified_paid


def compute_refund(amount_paid: float, event_date: Optional[str], cancelled_at: datetime,
                   force_majeure: bool = False) -> dict:
    """Refund owed under the cancellation policy, from the verified amount paid."""
    days = None
    try:
        days = (datetime.fromisoformat(str(event_date)[:10]).date() - (cancelled_at + timedelta(hours=8)).date()).days
    except (TypeError, ValueError):
        pass
    if force_majeure and amount_paid > 0:
        return {"days_before_event": days, "refund_amount": round(amount_paid, 2),
                "refund_status": "pending", "rule": FORCE_MAJEURE_RULE}
    if amount_paid <= 0:
        return {"days_before_event": days, "refund_amount": 0.0, "refund_status": "not_applicable",
                "rule": "Nothing was paid, so nothing is refunded"}
    if days is None:
        return {"days_before_event": None, "refund_amount": 0.0, "refund_status": "pending",
                "rule": "Event date unknown - check manually"}
    for min_days, share, rule in REFUND_RULES:
        if days >= min_days:
            amount = round(amount_paid * share, 2)
            return {"days_before_event": days, "refund_amount": amount,
                    "refund_status": "pending" if amount > 0 else "not_applicable", "rule": rule}
    return {"days_before_event": days, "refund_amount": 0.0, "refund_status": "not_applicable",
            "rule": REFUND_RULES[-1][2]}


def record_cancellation(booking: dict, *, source: str, reason: Optional[str],
                        cancelled_by: Optional[str], counts: bool, force_majeure: bool = False) -> dict:
    """
    Write the Cancellation Logs row and apply the client policy:
    each counted cancellation adds 1 to clients.cancellation_count, and at
    CANCELLATION_LIMIT the client is blacklisted (new bookings are blocked).
    Returns {"cancellation": row, "cancellation_count": n, "blacklisted": bool}.
    """
    now = datetime.utcnow()
    paid = _verified_paid(booking["id"])
    refund = compute_refund(paid, booking.get("event_date"), now, force_majeure=force_majeure)
    if force_majeure:
        counts = False  # never the client's fault
        reason = f"Force majeure: {reason}" if reason and not reason.lower().startswith("force majeure") else (reason or "Force majeure")

    row = {
        "booking_id": booking["id"],
        "client_id": booking.get("client_id"),
        "source": source,
        "reason": (reason or "").strip() or None,
        "cancelled_by": cancelled_by,
        "cancelled_at": now.isoformat(),
        "event_date": str(booking.get("event_date"))[:10] if booking.get("event_date") else None,
        "days_before_event": refund["days_before_event"],
        "total_amount": float(booking.get("total_amount") or 0),
        "amount_paid": paid,
        "refund_amount": refund["refund_amount"],
        "refund_status": refund["refund_status"],
        "counts_toward_policy": bool(counts),
    }
    saved = supabase.table("booking_cancellations").insert(row).execute().data
    result = {"cancellation": saved[0] if saved else row, "cancellation_count": None, "blacklisted": False,
              "refund_rule": refund["rule"]}

    client_id = booking.get("client_id")
    if counts and client_id:
        crow = supabase.table("clients").select("cancellation_count, is_blacklisted").eq("id", client_id).execute().data
        current = int((crow[0].get("cancellation_count") if crow else 0) or 0)
        new_count = current + 1
        update = {"cancellation_count": new_count}
        newly_blacklisted = False
        if new_count >= CANCELLATION_LIMIT and not (crow and crow[0].get("is_blacklisted")):
            update.update({
                "is_blacklisted": True,
                "blacklisted_at": now.isoformat(),
                "blacklist_reason": f"Reached {CANCELLATION_LIMIT} cancellations",
            })
            newly_blacklisted = True
        supabase.table("clients").update(update).eq("id", client_id).execute()
        result["cancellation_count"] = new_count
        result["blacklisted"] = new_count >= CANCELLATION_LIMIT
        if newly_blacklisted:
            _email_blacklisted(client_id)
    return result


def client_block_reason(client_id: str) -> Optional[str]:
    """A clear message when this client may not book, else None."""
    rows = (
        supabase.table("clients")
        .select("is_blacklisted, cancellation_count, is_archived")
        .eq("id", client_id)
        .execute()
        .data
    )
    if not rows:
        return None
    c = rows[0]
    if c.get("is_blacklisted"):
        return (
            f"Your account can't make new bookings because it has reached {CANCELLATION_LIMIT} "
            f"cancellations (including bookings released for a missed downpayment). "
            f"Please contact Livestream Manila at deiriogeneth@gmail.com or 09655783971 to review your account."
        )
    if c.get("is_archived"):
        return "This account is archived. Please contact Livestream Manila to reactivate it."
    return None


def _email_blacklisted(client_id: str) -> None:
    try:
        user = supabase.table("users").select("email, name").eq("id", client_id).execute()
        if not user.data or not user.data[0].get("email"):
            return
        name = user.data[0].get("name", "there")
        send_email(
            to=user.data[0]["email"],
            subject="Your StreamSync account can no longer make bookings",
            html=(
                f"<p>Hi {name},</p>"
                f"<p>Your account has reached {CANCELLATION_LIMIT} cancellations, so under our client policy "
                f"new bookings are on hold.</p>"
                f"<p>If you think this is a mistake, reply to this email or call 09655783971.</p>"
            ),
        )
    except Exception as e:  # noqa: BLE001
        print(f"[lifecycle] blacklist email failed: {e}")


# ---------------------------------------------------------------- after a cancellation

def release_staff(booking_id: int) -> None:
    """Manuscript: staff assigned to a cancelled booking become available again."""
    try:
        supabase.table("staff_assignments").update({"status": "cancelled"}).eq("booking_id", booking_id).execute()
    except Exception as e:  # noqa: BLE001
        print(f"[lifecycle] could not release staff for booking {booking_id}: {e}")


def email_cancellation(booking: dict, cancellation: dict, refund_rule: str) -> None:
    """Manuscript: automated cancellation email to the client and the admin."""
    try:
        when = (datetime.utcnow() + timedelta(hours=8)).strftime("%B %d, %Y %I:%M %p")
        refund = float(cancellation.get("refund_amount") or 0)
        body = (
            f"<p><strong>{booking.get('event_name')}</strong> (booking BK-{booking['id']}, event date "
            f"{booking.get('event_date')}) was cancelled on {when} (Philippine time).</p>"
            f"<p>Reason: {cancellation.get('reason') or 'not given'}</p>"
            f"<p>Refund: PHP {refund:,.2f} &mdash; {refund_rule}.</p>"
        )
        user = supabase.table("users").select("email, name").eq("id", booking.get("client_id")).execute().data
        if user and user[0].get("email"):
            send_email(
                to=user[0]["email"],
                subject=f"Booking cancelled: {booking.get('event_name')}",
                html=f"<p>Hi {user[0].get('name') or 'there'},</p>{body}"
                     + ("<p>We'll send your refund through your original payment method within 5 business days.</p>"
                        if refund > 0 else ""),
            )
        admin_inbox = os.getenv("CONTACT_INBOX") or os.getenv("GMAIL_USER")
        if admin_inbox:
            send_email(to=admin_inbox, subject=f"[StreamSync] Booking BK-{booking['id']} cancelled", html=body)
    except Exception as e:  # noqa: BLE001
        print(f"[lifecycle] cancellation email failed: {e}")
