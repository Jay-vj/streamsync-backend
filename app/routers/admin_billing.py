import calendar
import datetime as dt
import os
import re
from typing import List

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.config import supabase
from app.dependencies.auth import get_current_user

from typing import Any, cast

# Re-use the client-payments logic so there is ONE set of verify rules
# (proof_status / status / amount_paid / booking confirmation / client email).
from .payments import VerifyBody, _signed_url
from .payments import verify_payment as _verify_payment

router = APIRouter(prefix="/admin/billing", tags=["admin-billing"])

PHT = dt.timezone(dt.timedelta(hours=8))  # Philippines time (UTC+8)

LOYALTY_NOTE = re.compile(r"Loyalty Discount Applied:\s*(\d+(?:\.\d+)?)%")

# Bookings in these states never produce an invoice or payroll.
# (Filtered in Python so an unknown enum value can never crash a query.)
NON_BILLABLE = {"pending", "declined", "cancelled", "canceled", "rejected", "expired"}

# Pay only for events the staff member actually checked in to (QR scan).
REQUIRE_CHECK_IN = True

DEFAULT_PAY_RATE = 4500
FALLBACK_RATES = {
    "technical director": 8000,
    "camera operator": 4500,
    "audio engineer": 4500,
}


# ---------------------------------------------------------------- helpers

def _today() -> dt.date:
    """Today's date in Philippine time (servers such as Render run on UTC)."""
    return dt.datetime.now(PHT).date()


def require_admin(user: dict) -> None:
    if (user.get("role") or "").lower() != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")


def _run(query, label: str = "Database query") -> list[dict[str, Any]]:

    """Execute a Supabase query; turn any failure into a clean HTTP error.

    Without this, a database error crashes the route and the browser reports it
    as a confusing CORS / "Failed to fetch" error. The real error is logged on
    the server (Render > Logs) instead of being sent to the browser.
    """
    try:
        res = query.execute()
        return cast(list[dict[str, Any]], res.data or [])
    except Exception as e:  # noqa: BLE001
        print(f"[admin_billing] {label} failed: {e}")
        raise HTTPException(status_code=500, detail=f"{label} failed. Please try again.")


def _is_billable(booking: dict) -> bool:
    return str(booking.get("status") or "").lower() not in NON_BILLABLE


def _parse_ts(value):
    if not value:
        return None
    try:
        ts = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=dt.timezone.utc)


def _payment_state(p: dict) -> str:
    """Normalise the two payment columns into: verified | rejected | pending."""
    proof = p.get("proof_status")
    status = str(p.get("status") or "").lower()
    if proof == "verified" or status in ("paid", "verified"):
        return "verified"
    if proof == "rejected" or status in ("failed", "rejected"):
        return "rejected"
    return "pending"


# ---------------------------------------------------------------- client payments

@router.get("/overview")
def billing_overview(user=Depends(get_current_user)):
    require_admin(user)

    all_bookings = _run(
        supabase.table("bookings").select("*").order("created_at", desc=True),
        "Load bookings",
    )
    bookings = [b for b in all_bookings if _is_billable(b)]
    payments = _run(supabase.table("payments").select("*"), "Load payments")
    clients = _run(
        supabase.table("clients").select("id, loyalty_discount_pct, total_bookings"),
        "Load clients",
    )

    client_ids = list({b["client_id"] for b in bookings if b.get("client_id")})
    users_by_id = {}
    if client_ids:
        rows = _run(
            supabase.table("users").select("id, name, email").in_("id", client_ids),
            "Load client names",
        )
        users_by_id = {u["id"]: u for u in rows}
    loyalty_by_client = {c["id"]: (c.get("loyalty_discount_pct") or 0) for c in clients}

    pays_by_booking = {}
    for p in payments:
        pays_by_booking.setdefault(p["booking_id"], []).append(p)

    now = dt.datetime.now(dt.timezone.utc)
    today = _today()

    invoices = []
    discount_given = 0.0
    for b in bookings:
        total = float(b.get("total_amount") or 0)
        pays = pays_by_booking.get(b["id"], [])
        verified = sum(float(p.get("amount_paid") or 0) for p in pays if _payment_state(p) == "verified")
        awaiting = [p for p in pays if p.get("proof_status") == "submitted"]
        balance = max(0.0, total - verified)

        due = _parse_ts(b.get("payment_due_at"))
        event_passed = str(b.get("event_date") or "") < today.isoformat()

        if total > 0 and verified >= total:
            status = "Paid"
        elif total > 0 and balance > 0 and (
            event_passed or (verified == 0 and not awaiting and due and due < now)
        ):
            status = "Overdue"
        elif verified > 0:
            status = "Partial"
        else:
            status = "Pending"

        m = LOYALTY_NOTE.search(b.get("notes") or "")
        if m and total > 0:
            pct = float(m.group(1))
            if 0 < pct < 100:
                discount_given += total / (1 - pct / 100) - total

        client = users_by_id.get(b.get("client_id")) or {}
        year = str(b.get("created_at") or today.year)[:4]
        invoices.append({
            "id": f"INV-{year}-{int(b['id']):03d}",
            "bookingId": b["id"],
            "client": client.get("name") or "Unknown",
            "clientEmail": client.get("email") or "",
            "isLoyal": loyalty_by_client.get(b.get("client_id"), 0) > 0,
            "event": b.get("event_name") or "",
            "date": str(b.get("approved_at") or b.get("created_at") or "")[:10],
            "total": total,
            "paid": verified,
            "balance": balance,
            "status": status,
            "pendingPaymentId": max(awaiting, key=lambda p: p["id"])["id"] if awaiting else None,
            "payments": [
                {
                    "id": p["id"],
                    "amount": float(p.get("amount_paid") or 0),
                    "method": p.get("method"),
                    "status": _payment_state(p),
                    "ref": p.get("transaction_ref"),
                    "receipt_url": p.get("receipt_url"),
                    "paid_at": p.get("paid_at"),
                }
                for p in sorted(pays, key=lambda p: p["id"])
            ],
        })

    this_month = today.strftime("%Y-%m")
    prev_month = (today.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
    revenue_mtd = revenue_prev = 0.0
    for p in payments:
        if _payment_state(p) != "verified":
            continue
        key = str(p.get("paid_at") or p.get("created_at") or "")[:7]
        amount = float(p.get("amount_paid") or 0)
        if key == this_month:
            revenue_mtd += amount
        elif key == prev_month:
            revenue_prev += amount

    waiting = [i for i in invoices if i["status"] in ("Pending", "Partial")]
    overdue = [i for i in invoices if i["status"] == "Overdue"]

    return {
        "invoices": invoices,
        "summary": {
            "revenue_mtd": revenue_mtd,
            "revenue_change_pct": round((revenue_mtd - revenue_prev) / revenue_prev * 100) if revenue_prev > 0 else None,
            "pending_amount": sum(i["balance"] for i in waiting),
            "pending_count": len(waiting),
            "overdue_amount": sum(i["balance"] for i in overdue),
            "overdue_count": len(overdue),
            "eligible_clients": sum(1 for c in clients if (c.get("loyalty_discount_pct") or 0) > 0),
            "total_discount_given": round(discount_given, 2),
        },
    }


@router.get("/payments/{payment_id}/proof-url")
def payment_proof_url(payment_id: int, user=Depends(get_current_user)):
    """Short-lived signed link to the screenshot the client uploaded (private bucket)."""
    require_admin(user)

    rows = _run(
        supabase.table("payments").select("id, receipt_url").eq("id", payment_id),
        "Load payment",
    )
    if not rows:
        raise HTTPException(status_code=404, detail="Payment not found")

    path = rows[0].get("receipt_url")
    if not path:
        raise HTTPException(status_code=404, detail="This payment has no screenshot (reference number only)")

    url = _signed_url(path)
    if not url:
        raise HTTPException(
            status_code=404,
            detail="Could not open the proof file. Check that it exists in the payment-proofs bucket.",
        )
    if url.startswith("/"):  # some supabase-py versions return a relative link
        url = f"{os.getenv('SUPABASE_URL', '').rstrip('/')}/storage/v1{url}"
    return {"url": url}


class VerifyPaymentBody(BaseModel):
    amount_paid: float


class RejectPaymentBody(BaseModel):
    reason: str


@router.post("/payments/{payment_id}/verify")
def verify_payment_route(payment_id: int, body: VerifyPaymentBody, user=Depends(get_current_user)):
    require_admin(user)
    _verify_payment(payment_id, VerifyBody(approved=True, amount_paid=body.amount_paid), user)
    return {"verified": True}


@router.post("/payments/{payment_id}/reject")
def reject_payment_route(payment_id: int, body: RejectPaymentBody, user=Depends(get_current_user)):
    require_admin(user)
    _verify_payment(payment_id, VerifyBody(approved=False, reason=body.reason), user)
    return {"rejected": True}


# ---------------------------------------------------------------- pay rates
# Table: staff_pay_rates (role text primary key, rate numeric). Roles are stored lower-case.

def _load_rates() -> dict:
    """role (lower-case) -> rate. Falls back to built-in rates if the table is missing."""
    try:
        rows = cast(
            list[dict[str, Any]],
            supabase.table("staff_pay_rates").select("role, rate").execute().data or [],
        )
    except Exception as e:  # noqa: BLE001
        print(f"[admin_billing] staff_pay_rates unavailable, using fallback rates: {e}")
        return dict(FALLBACK_RATES if False else FALLBACK_RATES)
    return {str(r.get("role") or "").strip().lower(): float(r.get("rate") or 0) for r in rows}


def _rate_for(role, rates: dict) -> float:
    return rates.get((role or "").strip().lower(), DEFAULT_PAY_RATE)


class RateItem(BaseModel):
    role: str
    rate: float


class RatesBody(BaseModel):
    rates: List[RateItem]


@router.get("/rates")
def get_rates(user=Depends(get_current_user)):
    require_admin(user)
    rates = _load_rates()
    return [{"role": role.title(), "rate": rate} for role, rate in sorted(rates.items())]


@router.put("/rates")
def save_rates(body: RatesBody, user=Depends(get_current_user)):
    require_admin(user)

    clean = {}
    for item in body.rates:
        role = item.role.strip().lower()
        if not role:
            continue
        if item.rate < 0:
            raise HTTPException(status_code=400, detail="Rates cannot be negative")
        clean[role] = round(item.rate, 2)

    try:
        role_rows = cast(
            list[dict[str, Any]],
            supabase.table("staff_pay_rates").select("role").execute().data or [],
        )
        existing = [r["role"] for r in role_rows]
        if clean:
            supabase.table("staff_pay_rates").upsert(
                [{"role": k, "rate": v} for k, v in clean.items()], on_conflict="role"
            ).execute()
        removed = [r for r in existing if r not in clean]
        if removed:
            supabase.table("staff_pay_rates").delete().in_("role", removed).execute()
    except Exception as e:  # noqa: BLE001
        print(f"[admin_billing] saving rates failed (does the staff_pay_rates table exist?): {e}")
        raise HTTPException(status_code=500, detail="Could not save pay rates. Please try again.")
    return {"saved": len(clean)}


# ---------------------------------------------------------------- staff payroll
# Table: staff_payouts (one row per staff member per half-month period).

class PayrollPeriod(BaseModel):
    year: int
    month: int
    half: int


def _period_bounds(year: int, month: int, half: int):
    if not (1 <= month <= 12) or half not in (1, 2):
        raise HTTPException(status_code=400, detail="Invalid payroll period")
    last_day = calendar.monthrange(year, month)[1]
    if half == 1:
        return dt.date(year, month, 1), dt.date(year, month, 15)
    return dt.date(year, month, 16), dt.date(year, month, last_day)


def _period_label(start: dt.date, end: dt.date) -> str:
    return f"{start.strftime('%b')} {start.day} - {end.strftime('%b')} {end.day}, {end.year}"


def _compute_period(start: dt.date, end: dt.date) -> dict:
    """staff_id -> {events, amount, roles} for events in the period that already happened."""
    cutoff = min(end, _today())
    if cutoff < start:
        return {}

    rows = _run(
        supabase.table("bookings")
        .select("id, event_name, event_date, status")
        .gte("event_date", start.isoformat())
        .lte("event_date", cutoff.isoformat()),
        "Load events for payroll",
    )
    by_id = {b["id"]: b for b in rows if _is_billable(b)}
    if not by_id:
        return {}

    assigns = _run(
        supabase.table("staff_assignments")
        .select("booking_id, staff_id, role_assigned, emergency_declared, checked_in_at")
        .in_("booking_id", list(by_id)),
        "Load staff assignments",
    )

    rates = _load_rates()
    result = {}
    for a in assigns:
        if a.get("emergency_declared"):
            continue
        if REQUIRE_CHECK_IN and not a.get("checked_in_at"):
            continue
        b = by_id[a["booking_id"]]
        role = a.get("role_assigned") or "Staff"
        rate = _rate_for(role, rates)
        entry = result.setdefault(a["staff_id"], {"events": [], "amount": 0.0, "roles": []})
        entry["events"].append({
            "event": b["event_name"],
            "date": str(b["event_date"]),
            "role": role,
            "rate": rate,
            "checkedInAt": a.get("checked_in_at"),
        })
        entry["amount"] += rate
        if role not in entry["roles"]:
            entry["roles"].append(role)
    return result


def _existing_payouts(start: dt.date, end: dt.date) -> dict:
    rows = _run(
        supabase.table("staff_payouts")
        .select("*")
        .eq("period_start", start.isoformat())
        .eq("period_end", end.isoformat()),
        "Load payouts",
    )
    return {r["staff_id"]: r for r in rows}


@router.get("/payroll")
def payroll_overview(year: int, month: int, half: int, user=Depends(get_current_user)):
    require_admin(user)
    start, end = _period_bounds(year, month, half)
    computed = _compute_period(start, end)
    payouts = _existing_payouts(start, end)

    staff_ids = list(set(computed) | set(payouts))
    names = {}
    if staff_ids:
        users = _run(supabase.table("users").select("id, name").in_("id", staff_ids), "Load staff names")
        names = {u["id"]: u["name"] for u in users}

    rows = []
    for sid in staff_ids:
        entry = computed.get(sid, {"events": [], "amount": 0.0, "roles": []})
        payout = payouts.get(sid)
        rows.append({
            "id": f"PR-{start.strftime('%y%m')}{half}-{str(sid)[:4].upper()}",
            "staffId": sid,
            "name": names.get(sid) or "Staff",
            "role": ", ".join(entry["roles"]) or "Staff",
            "events": payout["events_count"] if payout else len(entry["events"]),
            "amount": float(payout["amount"]) if payout else entry["amount"],
            "status": "Paid" if payout else "Pending",
            "paidAt": payout["paid_at"] if payout else None,
            "details": entry["events"],
        })
    rows.sort(key=lambda r: r["name"].lower())

    pending = [r for r in rows if r["status"] == "Pending"]
    return {
        "rows": rows,
        "summary": {
            "period_label": _period_label(start, end),
            "total_amount": sum(r["amount"] for r in rows),
            "staff_count": len(rows),
            "pending_amount": sum(r["amount"] for r in pending),
            "pending_count": len(pending),
        },
    }


def _record_payout(staff_id: str, start: dt.date, end: dt.date, entry: dict, admin_id: str) -> None:
    _run(
        supabase.table("staff_payouts").insert({
            "staff_id": staff_id,
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "events_count": len(entry["events"]),
            "amount": entry["amount"],
            "paid_by": admin_id,
        }),
        "Record payout",
    )


@router.post("/payroll/pay-all")
def pay_all(body: PayrollPeriod, user=Depends(get_current_user)):
    require_admin(user)
    start, end = _period_bounds(body.year, body.month, body.half)
    computed = _compute_period(start, end)
    already = _existing_payouts(start, end)

    paid = 0
    for sid, entry in computed.items():
        if sid in already or entry["amount"] <= 0:
            continue
        _record_payout(sid, start, end, entry, user["user_id"])
        paid += 1
    return {"paid": paid}


@router.post("/payroll/{staff_id}/pay")
def pay_staff(staff_id: str, body: PayrollPeriod, user=Depends(get_current_user)):
    require_admin(user)
    start, end = _period_bounds(body.year, body.month, body.half)
    entry = _compute_period(start, end).get(staff_id)
    if not entry or entry["amount"] <= 0:
        raise HTTPException(status_code=400, detail="Nothing to pay for this period")
    if staff_id in _existing_payouts(start, end):
        raise HTTPException(status_code=400, detail="Already paid for this period")

    _record_payout(staff_id, start, end, entry, user["user_id"])
    return {"paid": True}