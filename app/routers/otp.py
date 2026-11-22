import os
import re
import hmac
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.config import supabase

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