import os
import smtplib
from email.message import EmailMessage


def send_email(to: str, subject: str, html: str) -> bool:
    """Fire-and-forget email via Gmail SMTP.
    Never raises, so a failed email can't break the request. Returns True if sent."""
    user = os.getenv("GMAIL_USER")
    password = (os.getenv("GMAIL_APP_PASSWORD") or "").replace(" ", "")
    if not user or not password:
        print("Email send failed: GMAIL_USER / GMAIL_APP_PASSWORD are not set")
        return False

    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = f"StreamSync <{user}>"
        msg["To"] = to
        msg.set_content("Please view this email in an HTML-capable email client.")
        msg.add_alternative(html, subtype="html")

        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
            smtp.login(user, password)
            smtp.send_message(msg)

        print(f"Email sent successfully to {to}")
        return True
    except Exception as e:
        print(f"Email send failed: {e}")
        return False