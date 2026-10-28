"""
Public "Send Us a Message" form on the Home / Contact section.
Messages are emailed to CONTACT_INBOX (default: deiriogeneth@gmail.com) through
Brevo (BREVO_API_KEY), or Gmail SMTP when Brevo isn't set up (see app/utils/mailer.py).
Reply-To is set to the visitor's email, so pressing "Reply" in Gmail answers them directly.
"""
import html
import os
import re
import threading
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from app.utils.mailer import send_mail

router = APIRouter(prefix="/contact", tags=["contact"])

DEFAULT_INBOX = "deiriogeneth@gmail.com"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Simple spam protection: at most 5 messages per visitor (IP) every 10 minutes.
RATE_LIMIT, RATE_WINDOW = 5, 600
_recent: dict[str, list[float]] = {}
_recent_lock = threading.Lock()


class ContactMessage(BaseModel):
    first_name: str = Field(min_length=1, max_length=80)
    last_name: str = Field(default="", max_length=80)
    email: str = Field(min_length=3, max_length=200)
    phone: str = Field(default="", max_length=40)
    event_type: str = Field(default="", max_length=120)
    message: str = Field(min_length=5, max_length=5000)


def _too_many(ip: str) -> bool:
    now = time.time()
    with _recent_lock:
        hits = [t for t in _recent.get(ip, []) if now - t < RATE_WINDOW]
        if len(hits) >= RATE_LIMIT:
            _recent[ip] = hits
            return True
        hits.append(now)
        _recent[ip] = hits
        return False


def _send(body: ContactMessage) -> None:
    inbox = os.getenv("CONTACT_INBOX") or DEFAULT_INBOX
    name = f"{body.first_name} {body.last_name}".strip()
    e = html.escape
    rows = "".join(
        f"<tr><td style='padding:4px 12px 4px 0;color:#666'>{label}</td><td><b>{e(value) or '—'}</b></td></tr>"
        for label, value in [("Name", name), ("Email", body.email), ("Phone", body.phone), ("Event type", body.event_type)]
    )
    html_body = (
        "<div style='font-family:Arial,sans-serif'>"
        "<h2 style='color:#c8102e;margin:0 0 12px'>New message from the StreamSync website</h2>"
        f"<table>{rows}</table>"
        "<p style='margin:16px 0 4px;color:#666'>Message:</p>"
        f"<div style='white-space:pre-wrap;border-left:3px solid #c8102e;padding-left:10px'>{e(body.message)}</div>"
        "<p style='margin-top:16px;color:#999;font-size:12px'>Press Reply to answer the sender directly.</p>"
        "</div>"
    )
    # Brevo (or Gmail SMTP on your laptop) - see app/utils/mailer.py
    send_mail(
        inbox,
        f"[StreamSync Contact] {name}" + (f" – {body.event_type}" if body.event_type else ""),
        html_body,
        text=f"Name: {name}\nEmail: {body.email}\nPhone: {body.phone}\nEvent type: {body.event_type}\n\n{body.message}",
        reply_to=(name, body.email),
        from_name="StreamSync Website",
    )


@router.post("")
async def send_contact_message(body: ContactMessage, request: Request):
    if not EMAIL_RE.match(body.email.strip()):
        raise HTTPException(400, "Please enter a valid email address.")
    ip = request.client.host if request.client else "unknown"
    if _too_many(ip):
        raise HTTPException(429, "Too many messages. Please try again in a few minutes.")
    try:
        await run_in_threadpool(_send, body)
    except Exception as exc:
        print(f"[contact] could not send message: {exc}")
        raise HTTPException(502, "Your message could not be sent right now. Please try again later.")
    return {"sent": True}