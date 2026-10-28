from app.utils.mailer import send_mail


def send_email(to: str, subject: str, html: str) -> bool:
    """Fire-and-forget email (Brevo, or Gmail SMTP when Brevo isn't set up).
    Never raises, so a failed email can't break the request. Returns True if sent."""
    try:
        send_mail(to, subject, html)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"Email send failed: {e}")
        return False
