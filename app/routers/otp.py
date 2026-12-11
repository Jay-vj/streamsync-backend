import os
import re
import hmac
import hashlib
import secrets
import threading
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.config import supabase
from app.dependencies.auth import get_current_user
from app.utils.mailer import send_mail

router = APIRouter(prefix="/otp", tags=["otp"])

IPROGSMS_URL = "https://sms.iprogtech.com/api/v1/sms_messages"
OTP_TTL_MINUTES = 5
RESEND_COOLDOWN_SECONDS = 60
MAX_ATTEMPTS = 5


class SendBody(BaseModel):
    phone: str


class VerifyBody(BaseModel):
    phone: str
    code: str


def normalize_ph(phone: str) -> str:
    """Accepts 09XXXXXXXXX, 639XXXXXXXXX or +639XXXXXXXXX and returns +639XXXXXXXXX."""
    p = re.sub(r"[\s\-()]", "", phone)
    if p.startswith("09") and len(p) == 11:
        return "+63" + p[1:]
    if p.startswith("639") and len(p) == 12:
        return "+" + p
    if p.startswith("+639") and len(p) == 13:
        return p
    raise HTTPException(400, "Invalid PH mobile number")


def hash_code(phone: str, code: str) -> str:
    pepper = os.getenv("OTP_PEPPER", "").encode()
    return hmac.new(pepper, f"{phone}:{code}".encode(), hashlib.sha256).hexdigest()


def parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@router.post("/send")
async def send_otp(body: SendBody):
    api_token = os.getenv("IPROGSMS_API_TOKEN")
    if not api_token:
        raise HTTPException(500, "SMS service is not configured")

    phone = normalize_ph(body.phone)
    now = datetime.now(timezone.utc)

    # Resend cooldown
    last = (
        supabase.table("otp_codes")
        .select("created_at")
        .eq("phone", phone)
        .order("created_at", desc=True)
        .limit(1)
        .execute()
        .data
    )
    if last and now - parse_ts(last[0]["created_at"]) < timedelta(seconds=RESEND_COOLDOWN_SECONDS):
        raise HTTPException(429, f"Please wait {RESEND_COOLDOWN_SECONDS} seconds before requesting another code")

    # Generate and store a hashed code
    code = f"{secrets.randbelow(10**6):06d}"
    inserted = (
        supabase.table("otp_codes")
        .insert({
            "phone": phone,
            "code_hash": hash_code(phone, code),
            "expires_at": (now + timedelta(minutes=OTP_TTL_MINUTES)).isoformat(),
        })
        .execute()
        .data
    )
    row_id = inserted[0]["id"]

    payload = {
        "api_token": api_token,
        "phone_number": phone.lstrip("+"),   # 639XXXXXXXXX
        "message": f"Your StreamSync verification code is {code}. Valid for {OTP_TTL_MINUTES} minutes. Do not share it.",
    }

    # If the SMS fails, remove the row so the user can retry without waiting out the cooldown
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(IPROGSMS_URL, json=payload)
    except httpx.HTTPError as exc:
        supabase.table("otp_codes").delete().eq("id", row_id).execute()
        print("IPROG SMS request failed:", exc)
        raise HTTPException(502, "Could not reach the SMS service")

    try:
        data = r.json()
    except ValueError:
        data = {}

    ok = r.status_code < 400 and data.get("status") in (200, "200", "success")
    if not ok:
        supabase.table("otp_codes").delete().eq("id", row_id).execute()
        print("IPROG SMS error:", r.status_code, r.text)
        raise HTTPException(502, "Failed to send SMS")

    return {"sent": True}


@router.post("/verify")
def verify_otp(body: VerifyBody):
    phone = normalize_ph(body.phone)
    now = datetime.now(timezone.utc)

    if not re.fullmatch(r"\d{6}", body.code):
        raise HTTPException(400, "Enter the 6-digit code")

    rows = (
        supabase.table("otp_codes")
        .select("*")
        .eq("phone", phone)
        .is_("verified_at", "null")
        .order("created_at", desc=True)
        .limit(1)
        .execute()
        .data
    )
    if not rows:
        raise HTTPException(400, "No active code. Request a new one")
    row = rows[0]

    if parse_ts(row["expires_at"]) < now:
        raise HTTPException(400, "Code expired. Request a new one")
    if row["attempts"] >= MAX_ATTEMPTS:
        raise HTTPException(429, "Too many attempts. Request a new code")

    if not hmac.compare_digest(row["code_hash"], hash_code(phone, body.code)):
        supabase.table("otp_codes").update({"attempts": row["attempts"] + 1}).eq("id", row["id"]).execute()
        raise HTTPException(400, "Incorrect code")

    supabase.table("otp_codes").update({"verified_at": now.isoformat()}).eq("id", row["id"]).execute()
    return {"verified": True}

# ---------------------------------------------------------------- Admin MFA (Email OTP)
_ADMIN_MFA_LOCK = threading.Lock()
_ADMIN_MFA_STORE: dict[str, dict] = {}


class AdminMfaVerifyBody(BaseModel):
    code: str


def _mfa_hash(user_id: str, code: str) -> str:
    pepper = (os.getenv("OTP_PEPPER") or os.getenv("CHECKIN_SECRET") or "streamsync-mfa").encode()
    return hmac.new(pepper, f"admin-mfa:{user_id}:{code}".encode(), hashlib.sha256).hexdigest()


@router.post("/admin-mfa/send")
def send_admin_mfa(user=Depends(get_current_user)):
    """Send a 6-digit MFA verification code to an authenticated admin's email."""
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    email = user.get("email")
    if not email:
        raise HTTPException(status_code=400, detail="Admin account has no email address")

    user_id = str(user["user_id"])
    now = datetime.now(timezone.utc)
    with _ADMIN_MFA_LOCK:
        existing = _ADMIN_MFA_STORE.get(user_id)
        if existing and now - existing["created_at"] < timedelta(seconds=RESEND_COOLDOWN_SECONDS):
            raise HTTPException(429, f"Please wait {RESEND_COOLDOWN_SECONDS} seconds before requesting another code")
        code = f"{secrets.randbelow(10**6):06d}"
        _ADMIN_MFA_STORE[user_id] = {
            "code_hash": _mfa_hash(user_id, code),
            "created_at": now,
            "expires_at": now + timedelta(minutes=OTP_TTL_MINUTES),
            "attempts": 0,
        }

    html = (
        "<p>Your StreamSync Administrator MFA verification code is:</p>"
        f"<h2 style='letter-spacing:4px;'>{code}</h2>"
        f"<p>This code expires in {OTP_TTL_MINUTES} minutes. If you did not sign in, reset your password immediately.</p>"
    )
    try:
        send_mail(
            email,
            "StreamSync Admin MFA Verification Code",
            html,
            text=f"Your StreamSync Admin MFA code is {code}. Valid for {OTP_TTL_MINUTES} minutes.",
        )
    except Exception as exc:
        with _ADMIN_MFA_LOCK:
            _ADMIN_MFA_STORE.pop(user_id, None)
        print("[admin-mfa] mail send failed:", repr(exc))
        raise HTTPException(status_code=502, detail="Could not send MFA email. Check mail configuration.")

    return {"sent": True, "email": email}


@router.post("/admin-mfa/verify")
def verify_admin_mfa(body: AdminMfaVerifyBody, user=Depends(get_current_user)):
    """Verify the 6-digit Admin MFA code."""
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    if not re.fullmatch(r"\d{6}", body.code.strip()):
        raise HTTPException(status_code=400, detail="Enter the 6-digit code")

    user_id = str(user["user_id"])
    now = datetime.now(timezone.utc)
    with _ADMIN_MFA_LOCK:
        entry = _ADMIN_MFA_STORE.get(user_id)
        if not entry:
            raise HTTPException(status_code=400, detail="No active MFA code. Request a new one.")
        if entry["expires_at"] < now:
            _ADMIN_MFA_STORE.pop(user_id, None)
            raise HTTPException(status_code=400, detail="MFA code expired. Request a new one.")
        if entry["attempts"] >= MAX_ATTEMPTS:
            raise HTTPException(status_code=429, detail="Too many attempts. Request a new code.")
        if not hmac.compare_digest(entry["code_hash"], _mfa_hash(user_id, body.code.strip())):
            entry["attempts"] += 1
            raise HTTPException(status_code=400, detail="Incorrect MFA code")
        _ADMIN_MFA_STORE.pop(user_id, None)

    return {"verified": True}
