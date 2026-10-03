from app.config import supabase
from app.utils.email import send_email
from app.services.pdf_services import build_booking_pdf
from app.services.email_service import send_email_with_pdf


def send_approval_email(to_email: str, subject: str, html: str, booking: dict,
                        client_name: str, confirmed: bool, deadline_text: str):
    """Sends the approval email with the booking PDF attached.
    If the PDF/Gmail step fails, falls back to the original plain email."""
    try:
        items = (
            supabase.table("booking_equipment")
            .select("quantity, equipment(name)")
            .eq("booking_id", booking["id"])
            .execute()
            .data
        )
        data = {
            "booking_ref": f"BK-{booking['id']}",
            "client_name": client_name,
            "event_name": booking["event_name"],
            "event_type": str(booking.get("event_type") or "").title(),
            "event_date": booking["event_date"],
            "time": f"{str(booking.get('start_time') or '')[:5]} - {str(booking.get('end_time') or '')[:5]}",
            "venue": booking.get("venue") or "-",
            "status": "Confirmed" if confirmed else "Approved - awaiting downpayment",
            "payment_deadline": None if confirmed else deadline_text,
            "equipment": [
                {"name": i["equipment"]["name"], "qty": i["quantity"]}
                for i in items if i.get("equipment")
            ],
            "total_amount": booking.get("total_amount"),
        }
        pdf = build_booking_pdf(data)
        send_email_with_pdf(to_email, subject, html, pdf, f"StreamSync-Booking-{booking['id']}.pdf")
    except Exception as e:
        print(f"[bookings] PDF email failed, sending plain email instead: {e}")
        try:
            send_email(to=to_email, subject=subject, html=html)
        except Exception as e2:
            print(f"[bookings] approval email failed: {e2}")