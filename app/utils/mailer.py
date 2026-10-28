"""
One place that sends every StreamSync email (booking emails with the PDF contract,
payment updates, cancellations, the website contact form).

Brevo (recommended on Render, whose free plan blocks Gmail's SMTP ports):
  BREVO_API_KEY=xkeysib-...            Brevo > SMTP & API > API Keys
  BREVO_SENDER_EMAIL=you@gmail.com     must be a verified sender in Brevo (Senders, Domains & Dedicated IPs)
  BREVO_SENDER_NAME=StreamSync         optional

If BREVO_API_KEY is not set, Gmail SMTP is used as before (GMAIL_USER / GMAIL_APP_PASSWORD),
which works on your laptop.
"""
import base64
import os
import smtplib
from email.message import EmailMessage
from typing import Iterable, Optional, Tuple

import httpx

BREVO_URL = "https://api.brevo.com/v3/smtp/email"


class MailError(RuntimeError):
    pass


def provider() -> str:
    return "brevo" if os.getenv("BREVO_API_KEY", "").strip() else "gmail"


def _sender() -> Tuple[str, str]:
    email = (os.getenv("BREVO_SENDER_EMAIL") or os.getenv("GMAIL_USER") or "").strip()
    name = os.getenv("BREVO_SENDER_NAME", "StreamSync").strip() or "StreamSync"
    return name, email


def _send_brevo(to: str, subject: str, html: str, text: Optional[str], reply_to: Optional[Tuple[str, str]],
                attachments: Iterable[Tuple[str, bytes]], from_name: Optional[str]) -> None:
    name, email = _sender()
    if not email:
        raise MailError("Set BREVO_SENDER_EMAIL (a sender verified in Brevo) in the backend environment")
    payload = {
        "sender": {"name": from_name or name, "email": email},
        "to": [{"email": to}],
        "subject": subject,
        "htmlContent": html,
    }
    if text:
        payload["textContent"] = text
    if reply_to and reply_to[1]:
        payload["replyTo"] = {"name": reply_to[0] or reply_to[1], "email": reply_to[1]}
    files = [{"name": fname, "content": base64.b64encode(data).decode()} for fname, data in attachments]
    if files:
        payload["attachment"] = files
    try:
        r = httpx.post(
            BREVO_URL,
            headers={"api-key": os.environ["BREVO_API_KEY"].strip(), "accept": "application/json",
                     "content-type": "application/json"},
            json=payload,
            timeout=30,
        )
    except httpx.HTTPError as e:
        raise MailError(f"Could not reach Brevo: {e!r}") from e
    if r.status_code >= 300:
        # Brevo explains the problem, e.g. "sender not valid" or "Key not found".
        raise MailError(f"Brevo refused the email (HTTP {r.status_code}): {r.text[:300]}")


def _send_gmail(to: str, subject: str, html: str, text: Optional[str], reply_to: Optional[Tuple[str, str]],
                attachments: Iterable[Tuple[str, bytes]], from_name: Optional[str]) -> None:
    user = os.getenv("GMAIL_USER")
    password = (os.getenv("GMAIL_APP_PASSWORD") or "").replace(" ", "")
    if not user or not password:
        raise MailError("No email service set up: add BREVO_API_KEY (or GMAIL_USER / GMAIL_APP_PASSWORD)")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{from_name or 'StreamSync'} <{user}>"
    msg["To"] = to
    if reply_to and reply_to[1]:
        msg["Reply-To"] = f"{reply_to[0]} <{reply_to[1]}>" if reply_to[0] else reply_to[1]
    msg.set_content(text or "Please view this email in an HTML-capable email client.")
    msg.add_alternative(html, subtype="html")
    for fname, data in attachments:
        sub = "pdf" if fname.lower().endswith(".pdf") else "octet-stream"
        msg.add_attachment(data, maintype="application", subtype=sub, filename=fname)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
        smtp.login(user, password)
        smtp.send_message(msg)


def send_mail(to: str, subject: str, html: str, *, text: Optional[str] = None,
              reply_to: Optional[Tuple[str, str]] = None,
              attachments: Iterable[Tuple[str, bytes]] = (),
              from_name: Optional[str] = None) -> None:
    """Send one email. Raises MailError (or the SMTP error) if it could not be sent."""
    attachments = list(attachments)
    if provider() == "brevo":
        _send_brevo(to, subject, html, text, reply_to, attachments, from_name)
    else:
        _send_gmail(to, subject, html, text, reply_to, attachments, from_name)
    print(f"[mail] sent via {provider()} to {to}: {subject}")
