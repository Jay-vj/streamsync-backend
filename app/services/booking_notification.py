from datetime import datetime, timedelta, timezone
from typing import Optional

from app.config import supabase
from app.utils.email import send_email
from app.services.pdf_services import build_booking_pdf
from app.services.email_service import send_email_with_pdf

DEFAULT_DOWNPAYMENT_PERCENT = 50
PHT = timezone(timedelta(hours=8))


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


def _downpayment_percent(booking_id: int) -> float:
    """Uses the admin's Quotation Review setting when that table exists."""
    try:
        rows = (
            supabase.table("booking_quotations")
            .select("downpayment_percent")
            .eq("booking_id", booking_id)
            .execute()
            .data
        )
        if rows and rows[0].get("downpayment_percent") is not None:
            return float(rows[0]["downpayment_percent"])
    except Exception:  # noqa: BLE001  (table not created yet)
        pass
    return DEFAULT_DOWNPAYMENT_PERCENT


def booking_contract_data(booking: dict, client_name: Optional[str] = None,
                          client_email: Optional[str] = None, status_text: Optional[str] = None,
                          deadline_text: Optional[str] = None) -> dict:
    """Everything the receipt / contract PDF needs, from one bookings row."""
    items = (
        supabase.table("booking_equipment")
        .select("quantity, equipment(name)")
        .eq("booking_id", booking["id"])
        .execute()
        .data
        or []
    )
    client_phone = None
    u = supabase.table("users").select("name, email, phone").eq("id", booking.get("client_id")).execute().data
    if u:
        client_name = client_name or u[0].get("name")
        client_email = client_email or u[0].get("email")
        client_phone = u[0].get("phone")

    total = float(booking.get("total_amount") or 0)
    transport = float(booking.get("transport_fee") or 0)
    discount = float(booking.get("discount_applied") or 0)
    pct = _downpayment_percent(booking["id"])
    down = round(total * pct / 100, 2)
    accepted = None
    try:
        ts = datetime.fromisoformat(str(booking.get("created_at")).replace("Z", "+00:00"))
        ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
        accepted = ts.astimezone(PHT).strftime("%B %d, %Y, %I:%M %p").replace(" 0", " ") + " (PHT)"
    except (TypeError, ValueError):
        pass

    return {
        "booking_ref": f"BK-{booking['id']}",
        "client_name": client_name or "Client",
        "client_email": client_email,
        "client_phone": client_phone,
        "event_name": booking.get("event_name"),
        "event_type": str(booking.get("event_type") or "").title(),
        "event_date": booking.get("event_date"),
        "time": f"{str(booking.get('start_time') or '')[:5]} - {str(booking.get('end_time') or '')[:5]}",
        "venue": booking.get("venue") or "-",
        "status": status_text or str(booking.get("status") or "").replace("_", " ").title(),
        "payment_deadline": deadline_text,
        "equipment": [
            {"name": i["equipment"]["name"], "qty": i.get("quantity") or 1}
            for i in items if i.get("equipment")
        ],
        "subtotal": max(0.0, total - transport + discount),
        "transport_fee": transport,
        "distance_km": booking.get("distance_km"),
        "discount_amount": discount,
        "total_amount": total,
        "downpayment_percent": pct,
        "downpayment_amount": down,
        "balance_amount": round(total - down, 2),
        "amount_paid": _verified_paid(booking["id"]),
        "accepted_at": accepted,
        "generated_at": datetime.now(PHT).strftime("%B %d, %Y, %I:%M %p").replace(" 0", " ") + " (PHT)",
    }


def send_approval_email(to_email: str, subject: str, html: str, booking: dict,
                        client_name: str, confirmed: bool, deadline_text: str):
    """Sends the approval email with the booking contract PDF attached.
    If the PDF/Gmail step fails, falls back to the original plain email."""
    try:
        data = booking_contract_data(
            booking,
            client_name=client_name,
            client_email=to_email,
            status_text="Confirmed" if confirmed else "Approved - awaiting downpayment",
            deadline_text=None if confirmed else deadline_text,
        )
        pdf = build_booking_pdf(data)
        send_email_with_pdf(to_email, subject, html, pdf, f"StreamSync-Booking-{booking['id']}.pdf")
    except Exception as e:
        print(f"[bookings] PDF email failed, sending plain email instead: {e}")
        try:
            send_email(to=to_email, subject=subject, html=html)
        except Exception as e2:
            print(f"[bookings] approval email failed: {e2}")
