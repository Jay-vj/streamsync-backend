import uuid
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel

from app.dependencies.auth import get_current_user
from app.config import supabase
from app.utils.email import send_email
from app.utils.booking_lifecycle import (
    finalize_confirmed_booking,
    has_verified_downpayment,
    maybe_expire_unpaid_bookings,
)

router = APIRouter(prefix="/payments", tags=["payments"])

BUCKET = "payment-proofs"
MAX_BYTES = 5 * 1024 * 1024  # 5 MB
ALLOWED_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
VALID_METHODS = {"gcash", "maya", "bdo", "cash", "other"}
VALID_TYPES = {"downpayment", "balance"}
SIGNED_URL_SECONDS = 3600  # admin proof links expire after 1 hour


# ---------------------------------------------------------------- helpers

def _require_admin(user: dict):
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")


def _looks_like_image(data: bytes, content_type: str) -> bool:
    """Check the file's real bytes, not just the type the browser claims."""
    if content_type == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if content_type == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if content_type == "image/webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


def _signed_url(path: str) -> Optional[str]:
    try:
        res = supabase.storage.from_(BUCKET).create_signed_url(path, SIGNED_URL_SECONDS)
        return res.get("signedURL") or res.get("signedUrl")
    except Exception as e:
        print(f"[payments] could not sign URL for {path}: {e}")
        return None


def _shape(row: dict) -> dict:
    """The table stores the reference as `transaction_ref`; the frontend calls it `reference_no`."""
    row["reference_no"] = row.get("transaction_ref")
    return row


# ---------------------------------------------------------------- client

@router.post("/{booking_id}/proof")
async def submit_payment_proof(
    booking_id: int,
    method: str = Form(...),
    payment_type: str = Form("downpayment"),
    reference_no: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
    user=Depends(get_current_user),
):
    """Client submits proof of payment (screenshot and/or reference number) for one of their bookings."""
    if method not in VALID_METHODS:
        raise HTTPException(status_code=400, detail="Invalid payment method")
    if payment_type not in VALID_TYPES:
        raise HTTPException(status_code=400, detail="Invalid payment type")

    reference_no = (reference_no or "").strip() or None
    if file is None and not reference_no:
        raise HTTPException(status_code=400, detail="Provide a payment screenshot or a reference number")

    # If this booking's 48-hour payment window already lapsed, release it first so the
    # status check below tells the client the truth.
    maybe_expire_unpaid_bookings()

    # The booking must belong to this client. 404 (not 403) so we don't reveal other clients' booking IDs.
    booking = (
        supabase.table("bookings")
        .select("id, client_id, status")
        .eq("id", booking_id)
        .execute()
    )
    if not booking.data or booking.data[0]["client_id"] != user["user_id"]:
        raise HTTPException(status_code=404, detail="Booking not found")
    if booking.data[0]["status"] in ("cancelled", "declined"):
        raise HTTPException(status_code=400, detail="This booking is no longer active")

    # The balance can only be paid after the downpayment has been verified.
    if payment_type == "balance" and not has_verified_downpayment(booking_id):
        raise HTTPException(
            status_code=400,
            detail="The balance can only be paid after your downpayment is verified",
        )

    # One proof awaiting review at a time (a rejected one can be resubmitted).
    already = (
        supabase.table("payments")
        .select("id")
        .eq("booking_id", booking_id)
        .eq("payment_type", payment_type)
        .eq("proof_status", "submitted")
        .execute()
    )
    if already.data:
        raise HTTPException(
            status_code=409,
            detail="A payment proof for this booking is already waiting for verification",
        )

    proof_path = None
    if file is not None:
        content_type = (file.content_type or "").lower()
        if content_type not in ALLOWED_TYPES:
            raise HTTPException(status_code=400, detail="Proof must be a JPG, PNG, or WEBP image")

        data = await file.read()
        if len(data) == 0:
            raise HTTPException(status_code=400, detail="The uploaded file is empty")
        if len(data) > MAX_BYTES:
            raise HTTPException(status_code=400, detail="Image is too large (max 5 MB)")
        if not _looks_like_image(data, content_type):
            raise HTTPException(status_code=400, detail="The file is not a valid image")

        # userId/bookingId/random.ext  -> never trust the client's filename
        proof_path = f"{user['user_id']}/{booking_id}/{uuid.uuid4().hex}.{ALLOWED_TYPES[content_type]}"
        try:
            supabase.storage.from_(BUCKET).upload(
                path=proof_path,
                file=data,
                file_options={"content-type": content_type, "upsert": "false"},
            )
        except Exception as e:
            print(f"[payments] upload failed: {e}")
            raise HTTPException(status_code=500, detail="Could not store the payment screenshot")

    try:
        result = supabase.table("payments").insert({
            "booking_id": booking_id,
            "payment_type": payment_type,
            "method": method,
            "transaction_ref": reference_no,
            "receipt_url": proof_path,  # storage path inside the private bucket, not a public URL
            "proof_status": "submitted",
            "status": "pending",
            "submitted_by": user["user_id"],
            "submitted_at": datetime.utcnow().isoformat(),
        }).execute()
    except Exception as e:
        # Don't leave an orphaned image in storage if the DB insert failed.
        if proof_path:
            try:
                supabase.storage.from_(BUCKET).remove([proof_path])
            except Exception:
                pass
        print(f"[payments] insert failed: {e}")
        raise HTTPException(status_code=500, detail="Could not record the payment")

    if not result.data:
        raise HTTPException(status_code=500, detail="Could not record the payment")

    payment = result.data[0]
    return {
        "id": payment["id"],
        "booking_id": booking_id,
        "proof_status": payment["proof_status"],
        "message": "Payment proof submitted. We'll verify it shortly.",
    }


@router.get("/mine")
def my_payments(user=Depends(get_current_user)):
    """Client's own payment history and verification status (for Billing & Payments)."""
    bookings = supabase.table("bookings").select("id").eq("client_id", user["user_id"]).execute()
    booking_ids = [b["id"] for b in bookings.data]
    if not booking_ids:
        return []

    result = (
        supabase.table("payments")
        .select(
            "id, booking_id, payment_type, method, transaction_ref, proof_status, "
            "status, amount_paid, rejection_reason, submitted_at, reviewed_at"
        )
        .in_("booking_id", booking_ids)
        .order("submitted_at", desc=True)
        .execute()
    )
    return [_shape(r) for r in result.data]


# ---------------------------------------------------------------- admin

@router.get("/pending")
def pending_payments(user=Depends(get_current_user)):
    """Admin: every proof waiting for verification, with a short-lived link to view each screenshot."""
    _require_admin(user)

    result = (
        supabase.table("payments")
        .select("*, bookings(event_name, event_date, total_amount, client_id)")
        .eq("proof_status", "submitted")
        .order("submitted_at")
        .execute()
    )
    rows = result.data

    client_ids = list({
        r["bookings"]["client_id"]
        for r in rows
        if r.get("bookings") and r["bookings"].get("client_id")
    })
    users_by_id = {}
    if client_ids:
        users_result = supabase.table("users").select("id, name, email").in_("id", client_ids).execute()
        users_by_id = {u["id"]: u for u in users_result.data}

    for r in rows:
        booking = r.get("bookings") or {}
        client = users_by_id.get(booking.get("client_id"), {})
        r["client_name"] = client.get("name", "Unknown")
        r["client_email"] = client.get("email", "")
        r["proof_url"] = _signed_url(r["receipt_url"]) if r.get("receipt_url") else None
        _shape(r)
        r.pop("receipt_url", None)

    return rows


class VerifyBody(BaseModel):
    approved: bool
    amount_paid: Optional[float] = None
    reason: Optional[str] = None


@router.patch("/{payment_id}/verify")
def verify_payment(payment_id: int, body: VerifyBody, user=Depends(get_current_user)):
    """Admin approves (with the amount actually received) or rejects (with a reason) a submitted proof."""
    _require_admin(user)

    if body.approved:
        if body.amount_paid is None or body.amount_paid <= 0:
            raise HTTPException(status_code=400, detail="Enter the amount received")
    else:
        if not (body.reason or "").strip():
            raise HTTPException(status_code=400, detail="A reason is required when rejecting a proof")

    existing = (
        supabase.table("payments")
        .select("id, booking_id, proof_status, payment_type, bookings(event_name, client_id)")
        .eq("id", payment_id)
        .execute()
    )
    if not existing.data:
        raise HTTPException(status_code=404, detail="Payment not found")

    payment = existing.data[0]
    if payment["proof_status"] != "submitted":
        raise HTTPException(status_code=409, detail="This proof was already reviewed")

    now = datetime.utcnow().isoformat()
    if body.approved:
        update = {
            "proof_status": "verified",
            "status": "paid",
            "amount_paid": body.amount_paid,
            "reviewed_by": user["user_id"],
            "reviewed_at": now,
            "paid_at": now,
            "rejection_reason": None,
        }
    else:
        update = {
            "proof_status": "rejected",
            "status": "failed",
            "rejection_reason": body.reason.strip(),
            "reviewed_by": user["user_id"],
            "reviewed_at": now,
        }

    result = supabase.table("payments").update(update).eq("id", payment_id).execute()
    if not result.data:
        raise HTTPException(status_code=500, detail="Could not update the payment")

    # A verified downpayment on an approved booking CONFIRMS it (and counts it for loyalty, once).
    booking_confirmed = False
    if body.approved and payment["payment_type"] == "downpayment":
        booking_confirmed = finalize_confirmed_booking(payment["booking_id"])

    # FR-08: notify the client
    booking = payment.get("bookings") or {}
    client_id = booking.get("client_id")
    event_name = booking.get("event_name", "your booking")
    if client_id:
        client = supabase.table("users").select("email, name").eq("id", client_id).execute()
        if client.data and client.data[0].get("email"):
            name = client.data[0].get("name", "there")
            if body.approved:
                subject = f"Payment received for '{event_name}'"
                html = (
                    f"<p>Hi {name},</p>"
                    f"<p>We received your {payment['payment_type']} of "
                    f"<strong>₱{body.amount_paid:,.2f}</strong> for <strong>{event_name}</strong>. Thank you!</p>"
                    + (
                        "<p>Your booking is now <strong>confirmed</strong>.</p>"
                        if booking_confirmed
                        else ""
                    )
                )
            else:
                subject = f"Action needed: payment proof for '{event_name}'"
                html = (
                    f"<p>Hi {name},</p>"
                    f"<p>We couldn't verify your payment proof for <strong>{event_name}</strong>.</p>"
                    f"<p>Reason: {body.reason.strip()}</p>"
                    f"<p>Please upload a new proof from your Billing &amp; Payments page.</p>"
                )
            try:
                send_email(to=client.data[0]["email"], subject=subject, html=html)
            except Exception as e:
                print(f"[payments] email failed: {e}")

    return result.data[0]