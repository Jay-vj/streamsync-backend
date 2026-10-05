from dotenv import load_dotenv
load_dotenv()

from app.services.pdf_services import build_booking_pdf
from app.services.email_service import send_email_with_pdf

data = {
    "booking_ref": "BK-TEST-001",
    "client_name": "Juan Dela Cruz",
    "event_name": "Company Anniversary",
    "event_type": "Corporate",
    "event_date": "2026-11-15",
    "time": "09:00 - 17:00",
    "venue": "Quezon City",
    "status": "Approved - awaiting downpayment",
    "payment_deadline": "Oct 5, 2026 3:00 PM",
    "equipment": [{"name": "Obsbot Camera", "qty": 2}, {"name": "DM3 Audio Mixer", "qty": 1}],
    "total_amount": 15000,
}

pdf = build_booking_pdf(data)
send_email_with_pdf("your-own@gmail.com", "Test: StreamSync booking PDF", "<p>Test email with the PDF attached.</p>", pdf, "test.pdf")
print("sent")