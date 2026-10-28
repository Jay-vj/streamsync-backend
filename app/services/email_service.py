from app.utils.mailer import send_mail


def send_email_with_pdf(to_email: str, subject: str, html: str, pdf_bytes: bytes, filename: str) -> None:
    """Email with the booking contract PDF attached (Brevo, or Gmail SMTP when Brevo isn't set up).
    Raises if it could not be sent, so the caller can fall back to a plain email."""
    send_mail(
        to_email,
        subject,
        html,
        text="Your booking details are attached as a PDF.",
        attachments=[(filename, pdf_bytes)],
    )
