import os
import smtplib
from email.message import EmailMessage


def send_email_with_pdf(to_email: str, subject: str, html: str, pdf_bytes: bytes, filename: str) -> None:
    user = os.getenv("GMAIL_USER")
    password = (os.getenv("GMAIL_APP_PASSWORD") or "").replace(" ", "")
    if not user or not password:
        raise RuntimeError("Gmail credentials are not configured")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"StreamSync <{user}>"
    msg["To"] = to_email
    msg.set_content("Your booking details are attached as a PDF.")
    msg.add_alternative(html, subtype="html")
    msg.add_attachment(pdf_bytes, maintype="application", subtype="pdf", filename=filename)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
        smtp.login(user, password)
        smtp.send_message(msg)