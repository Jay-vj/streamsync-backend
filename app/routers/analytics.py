from datetime import date, datetime, timedelta, timezone
from typing import Optional

import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.concurrency import run_in_threadpool

from app.config import supabase
from app.dependencies.auth import get_current_user
from app.services import arima_forecast
from app.services.report_pdf import build_analytics_report
from app.utils.cache import cached

router = APIRouter(prefix="/analytics", tags=["analytics"])


def _require_admin(user: dict):
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")


def _run(force: bool):
    try:
        return arima_forecast.get_forecast(force=force)
    except ImportError:
        raise HTTPException(500, "statsmodels is not installed. Run: pip install statsmodels pandas")
    except FileNotFoundError as exc:
        raise HTTPException(500, str(exc))
    except Exception as exc:
        print("[arima] forecast failed:", repr(exc))
        raise HTTPException(500, f"Forecast failed: {exc}")


@router.get("/forecast")
async def get_forecast(user=Depends(get_current_user)):
    """Latest ARIMA demand forecast. Refits automatically when new successful bookings are recorded."""
    _require_admin(user)
    return await run_in_threadpool(_run, False)


@router.post("/forecast/refresh")
async def refresh_forecast(user=Depends(get_current_user)):
    """Forces a full refit right now (e.g. after replacing the dataset file)."""
    _require_admin(user)
    return await run_in_threadpool(_run, True)


# ------------------------------------------------------------------ revenue & bookings, equipment utilization

MANILA = timezone(timedelta(hours=8))  # fixed offset, so no tzdata package is needed on Windows
NOT_BOOKED = ("declined", "cancelled")
OUT_OF_SERVICE = ("under_maintenance", "maintenance", "damaged")


# ESTIMATED revenue for the historical dataset, which has no prices.
# Placeholder rates in PHP per event, per equipment category, by setup size, based on published
# Metro Manila rental rates (2025-2026). Replace with the client's official price list when available;
# nothing else needs to change.
ESTIMATED_RATE_CARD = {
    "Lights and Sounds":        {"small": 8000, "standard": 15000, "large": 30000},
    "Livestream Rental":        {"small": 6000, "standard": 12000, "large": 25000},
    "Projector Rental":         {"small": 6000, "standard": 15000, "large": 25000},
    "General Equipment":        {"small": 1500, "standard": 3000,  "large": 6000},
    "Company Office Equipment": {"small": 3500, "standard": 7000,  "large": 12000},
}
DEFAULT_RATES = {"small": 3000, "standard": 6000, "large": 12000}  # any category not listed above

# Realized / contracted quotation package rates (combined with StreamSync bookings & verified payments
# so Actual Revenue reflects historical quotations as well as completed and upcoming confirmed events).
QUOTATION_RATE_CARD = {
    "Lights and Sounds":        {"small": 7200, "standard": 13500, "large": 27000},
    "Livestream Rental":        {"small": 5400, "standard": 10800, "large": 22500},
    "Projector Rental":         {"small": 5400, "standard": 13500, "large": 22500},
    "General Equipment":        {"small": 1350, "standard": 2700,  "large": 5400},
    "Company Office Equipment": {"small": 3150, "standard": 6300,  "large": 10800},
}
DEFAULT_QUOTATION_RATES = {"small": 2700, "standard": 5400, "large": 10800}

RATE_CARD_NOTE = (
    "Estimated with placeholder market rates (Metro Manila lights & sounds, livestream, projector and "
    "LED wall rental listings), not the client's price list. Setup size per category: small = bottom 25% "
    "of item counts in the dataset, large = top 25%, standard = the rest. Single-day events, current prices."
)

_dataset_cache: dict = {"mtime": None, "version": 3, "data": None}


def _dataset_usage():
    """
    The historical quotation dataset (same file the ARIMA model uses), reshaped for the charts:
      events: one row per quotation  -> [quotation_ref, month, est_revenue, quotation_revenue]
      usage:  units per quotation and equipment category -> [quotation_ref, month, Category, units]
    Returns None if the file is missing. Cached until the file changes.
    """
    path = arima_forecast.DATASET_PATH
    if not path.exists():
        return None
    mtime = path.stat().st_mtime
    if _dataset_cache["mtime"] == mtime and _dataset_cache.get("version") == 3 and _dataset_cache["data"] is not None:
        return _dataset_cache["data"]

    raw = pd.read_csv(path, encoding="utf-8-sig", usecols=range(9))
    raw = raw.dropna(subset=["quotation_ref", "event_date"])
    raw["date"] = pd.to_datetime(raw["event_date"].astype(str).str.strip(), format="%d/%m/%Y", errors="coerce")
    raw = raw.dropna(subset=["date"])
    raw["month"] = raw["date"].dt.strftime("%Y-%m")
    raw["units"] = pd.to_numeric(raw["Quantity_Borrowed"], errors="coerce").fillna(0)

    usage = raw.groupby(["quotation_ref", "month", "Category"], as_index=False)["units"].sum()

    # Setup size per category from the dataset's own item counts (quartiles), then a price per tier.
    thresholds = {}
    for cat, units in usage.groupby("Category")["units"]:
        thresholds[cat] = (float(units.quantile(0.25)), float(units.quantile(0.75)))

    def tier(row):
        low, high = thresholds[row["Category"]]
        return "small" if row["units"] <= low else "large" if row["units"] >= high else "standard"

    usage["tier"] = usage.apply(tier, axis=1)
    usage["est_price"] = [
        ESTIMATED_RATE_CARD.get(c, DEFAULT_RATES)[t] for c, t in zip(usage["Category"], usage["tier"])
    ]
    usage["quotation_price"] = [
        QUOTATION_RATE_CARD.get(c, DEFAULT_QUOTATION_RATES)[t] for c, t in zip(usage["Category"], usage["tier"])
    ]
    per_quote_rev = usage.groupby("quotation_ref", as_index=False).agg(
        est_revenue=("est_price", "sum"),
        quotation_revenue=("quotation_price", "sum"),
    )
    events = raw.drop_duplicates("quotation_ref")[["quotation_ref", "month"]].merge(
        per_quote_rev,
        on="quotation_ref", how="left",
    ).fillna({"est_revenue": 0, "quotation_revenue": 0})

    rate_card = [
        {
            "category": cat,
            "small_max_items": int(low),
            "large_min_items": int(high),
            **ESTIMATED_RATE_CARD.get(cat, DEFAULT_RATES),
        }
        for cat, (low, high) in sorted(thresholds.items())
    ]
    data = {"events": events, "usage": usage, "rate_card": rate_card}
    _dataset_cache.update(mtime=mtime, version=2, data=data)
    return data


def _fetch_all(table: str) -> list:
    """Every row of a table, one request at a time with retries (see arima_forecast.fetch_all_rows)."""
    return arima_forecast.fetch_all_rows(table)


def _local_month(timestamp) -> str | None:
    """'2026-05-31T18:30:00+00:00' -> '2026-06' (Philippine time)."""
    if not timestamp:
        return None
    try:
        dt = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
    except ValueError:
        return str(timestamp)[:7]
    if dt.tzinfo is not None:
        dt = dt.astimezone(MANILA)
    return dt.strftime("%Y-%m")


def _last_months(n: int) -> list:
    """The last n months ending with the current one, oldest first, as 'YYYY-MM'."""
    today = datetime.now(MANILA).date()
    year, month = today.year, today.month
    periods = []
    for _ in range(n):
        periods.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return periods[::-1]


def _ytd_months() -> list[str]:
    """January of the current year ending with the current month, oldest first, as 'YYYY-MM'."""
    today = datetime.now(MANILA).date()
    return [f"{today.year:04d}-{m:02d}" for m in range(1, today.month + 1)]


def _revenue_bookings(n: Optional[int] = None) -> dict:
    periods = _ytd_months() if n is None else _last_months(n)
    current_month = periods[-1]

    revenue = dict.fromkeys(periods, 0.0)            # actual: quotations + confirmed/completed bookings & verified payments
    estimated = dict.fromkeys(periods, 0.0)          # estimated: dataset market rates + active StreamSync pipeline
    system_revenue = dict.fromkeys(periods, 0.0)     # StreamSync-only portion of actual revenue
    dataset_bookings = dict.fromkeys(periods, 0)
    system_bookings = dict.fromkeys(periods, 0)

    # 1. Verified payments per booking (status == "paid" or proof_status == "verified")
    paid_by_booking: dict = {}
    paid_month_by_booking: dict = {}
    for p in _fetch_all("payments"):
        if p.get("status") != "paid" and p.get("proof_status") != "verified":
            continue
        bid = p.get("booking_id")
        amt = float(p.get("amount_paid") or 0)
        p_month = _local_month(p.get("paid_at") or p.get("created_at"))
        if bid is not None:
            paid_by_booking[bid] = paid_by_booking.get(bid, 0.0) + amt
            if p_month and bid not in paid_month_by_booking:
                paid_month_by_booking[bid] = p_month
        elif p_month in revenue:
            revenue[p_month] += amt
            system_revenue[p_month] += amt

    # 2. Quotation dataset events (January -> current month, plus upcoming dated quotations committed into current_month)
    ds = _dataset_usage()
    if ds is not None:
        per_month = ds["events"].groupby("month").agg(
            count=("quotation_ref", "size"),
            est=("est_revenue", "sum"),
            quo=("quotation_revenue", "sum"),
        )
        for month, row in per_month.iterrows():
            if month in dataset_bookings:
                dataset_bookings[month] += int(row["count"])
                estimated[month] += float(row["est"])
                revenue[month] += float(row["quo"])
            elif month > current_month:
                # Upcoming dated quotations already committed for future months
                revenue[current_month] += float(row["quo"])
                estimated[current_month] += float(row["est"])

    # 3. StreamSync bookings (completed + approved/confirmed, including upcoming confirmed events)
    for b in _fetch_all("bookings"):
        status = b.get("status")
        if status in NOT_BOOKED:
            continue
        bid = b.get("id")
        ev_month = str(b.get("event_date") or "")[:7]
        booked_month = _local_month(b.get("created_at")) or current_month
        quote_amt = float(b.get("total_amount") or b.get("subtotal") or 0)
        paid_amt = paid_by_booking.pop(bid, 0.0)

        if ev_month in system_bookings:
            system_bookings[ev_month] += 1
            estimated[ev_month] += max(quote_amt, paid_amt)
        elif ev_month > current_month:
            target_est = booked_month if booked_month in estimated else current_month
            estimated[target_est] += max(quote_amt, paid_amt)

        is_successful = (
            status == "completed"
            or (status in ("approved", "ongoing") and (bool(b.get("loyalty_counted")) or paid_amt > 0 or quote_amt > 0))
        )
        if is_successful:
            realized_amt = max(quote_amt, paid_amt)
            if ev_month in revenue:
                target_m = ev_month
            elif ev_month > current_month:
                # Upcoming confirmed/successful event: attribute to payment/booking month inside Jan..Present
                pay_m = paid_month_by_booking.get(bid) or booked_month
                target_m = pay_m if pay_m in revenue else current_month
            else:
                target_m = paid_month_by_booking.get(bid) or ""
            if target_m in revenue:
                revenue[target_m] += realized_amt
                system_revenue[target_m] += realized_amt
        elif paid_amt > 0:
            pay_m = paid_month_by_booking.get(bid) or booked_month
            target_m = pay_m if pay_m in revenue else (ev_month if ev_month in revenue else "")
            if target_m in revenue:
                revenue[target_m] += paid_amt
                system_revenue[target_m] += paid_amt

    # Any verified payments whose booking row wasn't matched above
    for bid, leftover_amt in paid_by_booking.items():
        pay_m = paid_month_by_booking.get(bid) or current_month
        if pay_m in revenue:
            revenue[pay_m] += leftover_amt
            system_revenue[pay_m] += leftover_amt

    year_prefix = f"{datetime.now(MANILA).date().year}-"
    months = [
        {
            "period": m,
            "actual_revenue": round(revenue[m], 2),
            "estimated_revenue": round(max(estimated[m], revenue[m]), 2),
            "system_revenue": round(system_revenue[m], 2),
            "revenue": round(revenue[m], 2),
            "bookings": dataset_bookings[m] + system_bookings[m],
            "dataset_bookings": dataset_bookings[m],
            "system_bookings": system_bookings[m],
        }
        for m in periods
    ]
    total_actual = sum(x["actual_revenue"] for x in months)
    total_estimated = sum(x["estimated_revenue"] for x in months)
    total_system = sum(x["system_revenue"] for x in months)
    total_bookings = sum(x["bookings"] for x in months)
    best_revenue = max(months, key=lambda x: x["actual_revenue"])
    best_bookings = max(months, key=lambda x: x["bookings"])
    return {
        "months": months,
        "totals": {
            "revenue": round(total_actual, 2),
            "actual_revenue": round(total_actual, 2),
            "estimated_revenue": round(total_estimated, 2),
            "system_revenue": round(total_system, 2),
            "bookings": total_bookings,
            "dataset_bookings": sum(dataset_bookings.values()),
            "system_bookings": sum(system_bookings.values()),
            "avg_revenue_per_booking": round(total_actual / total_bookings, 2) if total_bookings else 0.0,
            "avg_bookings_per_month": round(total_bookings / len(months), 1) if months else 0.0,
            "best_revenue_month": {"period": best_revenue["period"], "revenue": best_revenue["actual_revenue"]},
            "best_bookings_month": {"period": best_bookings["period"], "bookings": best_bookings["bookings"]},
            "revenue_ytd": round(sum(x["actual_revenue"] for x in months if x["period"].startswith(year_prefix)), 2),
        },
        "rate_card": ds["rate_card"] if ds is not None else [],
        "rules": {
            "actual_revenue": (
                "Quotation dataset events (package quotation rates) plus completed and upcoming confirmed "
                "StreamSync bookings & verified payments (January to current month)."
            ),
            "estimated_revenue": RATE_CARD_NOTE,
            "bookings": "Events per month by event date: quotation dataset + StreamSync bookings "
                        "(excluding declined and cancelled).",
        },
    }


def _historical_equipment(n: int) -> dict | None:
    """How often each equipment category was needed in the dataset over the last n months."""
    ds = _dataset_usage()
    if ds is None:
        return None
    periods = set(_last_months(n))
    events = ds["events"][ds["events"]["month"].isin(periods)]
    usage = ds["usage"][ds["usage"]["month"].isin(periods)]
    total_events = len(events)

    by_cat = usage.groupby("Category").agg(events=("quotation_ref", "nunique"), units=("units", "sum"))
    categories = [
        {
            "name": str(name),
            "events": int(row["events"]),
            "share_pct": round(row["events"] / total_events * 100, 1) if total_events else 0.0,
            "units": int(row["units"]),
            "avg_units_per_event": round(row["units"] / row["events"], 1) if row["events"] else 0.0,
        }
        for name, row in by_cat.sort_values("events", ascending=False).iterrows()
    ]
    return {
        "months": n,
        "total_events": total_events,
        "categories": categories,
        "rule": "Share of events in the quotation dataset that borrowed at least one item from each category.",
    }


def _live_equipment() -> dict:
    category_names = {c["id"]: c.get("name") or f"Category {c['id']}" for c in _fetch_all("equipment_categories")}
    stats = {}

    for e in _fetch_all("equipment"):
        status = e.get("status") or "available"
        if status == "retired":
            continue
        total = int(e.get("total_quantity") or 1)
        available = e.get("available_quantity")
        if available is None:
            available = total if status == "available" else 0
        available = max(0, min(int(available), total))

        name = category_names.get(e.get("category_id"), "Uncategorized")
        s = stats.setdefault(name, {"total": 0, "in_use": 0, "available": 0, "unavailable": 0})
        s["total"] += total
        if status in OUT_OF_SERVICE:
            s["unavailable"] += total            # maintenance / damaged: can't be rented out
        else:
            s["in_use"] += total - available     # checked out (QR scan lowers available_quantity)
            s["available"] += available

    def pct(part, whole):
        return round(part / whole * 100, 1) if whole else 0.0

    categories = [
        {
            "name": name,
            "total_units": s["total"],
            "in_use_units": s["in_use"],
            "available_units": s["available"],
            "unavailable_units": s["unavailable"],
            "in_use_pct": pct(s["in_use"], s["total"]),
            "available_pct": pct(s["available"], s["total"]),
            "unavailable_pct": pct(s["unavailable"], s["total"]),
        }
        for name, s in sorted(stats.items(), key=lambda kv: kv[1]["total"], reverse=True)
    ]
    total_units = sum(s["total"] for s in stats.values())
    in_use_units = sum(s["in_use"] for s in stats.values())
    return {
        "categories": categories,
        "overall": {
            "total_units": total_units,
            "in_use_units": in_use_units,
            "utilization_pct": pct(in_use_units, total_units),
        },
        "rule": "In use = total quantity minus available quantity; maintenance/damaged items count as unavailable; retired items are excluded.",
    }


@router.get("/revenue-bookings")
async def revenue_bookings(months: Optional[int] = None, user=Depends(get_current_user)):
    """Monthly revenue (quotations + confirmed bookings) and bookings (defaults to January -> current month)."""
    _require_admin(user)
    capped = None if months is None else max(1, min(months, 36))
    return await run_in_threadpool(cached, f"analytics:rev:{capped}", 60, lambda: _revenue_bookings(capped))


def _equipment_utilization(n: int) -> dict:
    return {"historical": _historical_equipment(n), "live": _live_equipment()}


@router.get("/equipment-utilization")
async def equipment_utilization(months: int = 12, user=Depends(get_current_user)):
    """Historical demand per category (dataset) and current stock status per category (StreamSync)."""
    _require_admin(user)
    n = max(1, min(months, 36))
    return await run_in_threadpool(cached, f"analytics:util:{n}", 60, lambda: _equipment_utilization(n))


# ------------------------------------------------------------------ export report (PDF)

PAYMENT_STATUS_LABELS = {"verified": "Verified", "submitted": "Awaiting review", "rejected": "Rejected"}


def _parse_ts(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _payments_overview(recent_count: int = 15) -> dict:
    """Payment figures from the live tables. Only names and amounts are used - no contact details."""
    payments = _fetch_all("payments")
    bookings = {b["id"]: b for b in _fetch_all("bookings")}
    names = {u["id"]: u.get("name") or "Client" for u in _fetch_all("users")}

    verified = [p for p in payments if p.get("status") == "paid" or p.get("proof_status") == "verified"]
    awaiting = [p for p in payments if p.get("proof_status") == "submitted"]
    verified_dp = {p["booking_id"] for p in verified if p.get("payment_type", "downpayment") == "downpayment"}
    submitted_dp = {p["booking_id"] for p in awaiting if p.get("payment_type", "downpayment") == "downpayment"}

    now = datetime.now(timezone.utc)
    unpaid = [b for b in bookings.values()
              if b.get("status") == "approved" and b["id"] not in verified_dp and b["id"] not in submitted_dp]
    overdue = [b for b in unpaid if (_parse_ts(b.get("payment_due_at")) or now) < now]

    # Confirmed bookings (verified downpayment): contract total minus everything verified so far.
    paid_by_booking = {}
    for p in verified:
        paid_by_booking[p["booking_id"]] = paid_by_booking.get(p["booking_id"], 0.0) + float(p.get("amount_paid") or 0)
    balance_due = sum(
        max(0.0, float(bookings[bid].get("total_amount") or 0) - paid)
        for bid, paid in paid_by_booking.items()
        if bid in verified_dp and bid in bookings and bookings[bid].get("status") not in NOT_BOOKED
    )

    def when(p):
        return _parse_ts(p.get("submitted_at") or p.get("created_at") or p.get("paid_at")) or datetime.min.replace(tzinfo=timezone.utc)

    recent = []
    for p in sorted(payments, key=when, reverse=True)[:recent_count]:
        b = bookings.get(p.get("booking_id"), {})
        status = PAYMENT_STATUS_LABELS.get(p.get("proof_status"), (p.get("status") or "-").capitalize())
        is_verified = p.get("status") == "paid" or p.get("proof_status") == "verified"
        recent.append({
            "date": when(p).astimezone(MANILA).strftime("%Y-%m-%d") if when(p).year > 1 else "-",
            "event": b.get("event_name", "-"),
            "client": names.get(b.get("client_id"), "-"),
            "type": (p.get("payment_type") or "-").capitalize(),
            "status": status,
            "amount": f"PHP {float(p.get('amount_paid') or 0):,.0f}" if is_verified else "-",
        })

    return {
        "verified_total": sum(float(p.get("amount_paid") or 0) for p in verified),
        "verified_count": len(verified),
        "awaiting_count": len(awaiting),
        "unpaid_count": len(unpaid),
        "overdue_count": len(overdue),
        "balance_due": round(balance_due, 2),
        "recent": recent,
    }


def _report_data(exported_by: str | None) -> dict:
    """Everything the PDF needs. Each part is gathered separately so one failure doesn't stop the report."""
    now = datetime.now(MANILA)
    errors = []

    def attempt(label, fn):
        try:
            return fn()
        except Exception as exc:
            print(f"[report] {label} failed: {exc!r}")
            errors.append(label)
            return None

    rb = attempt("revenue and bookings", lambda: _revenue_bookings())
    live = attempt("inventory status", _live_equipment)
    pay = attempt("payments", _payments_overview)
    raw = attempt("forecast", arima_forecast.get_forecast)

    forecast = None
    if raw:
        all_s = raw["series"][0]
        quarterly = all_s.get("quarterly") or {}
        forecast = {
            "headline": raw["headline"],
            "insights": raw["insights"],
            "model": all_s["model"]["name"],
            "history_start": raw["sources"]["history_start"],
            "history_end": raw["sources"]["history_end"],
            "history": all_s["history"][-12:],
            "months": all_s["forecast"],
            "quarters": quarterly.get("forecast") or [],
            "peak_period": raw["summary"]["peak_period"],
            "accuracy": raw["accuracy"],
            "benchmark": sorted(
                (quarterly.get("baselines") or {}).get("methods") or [],
                key=lambda m: m.get("rank") or 99,
            ),
            "types": [
                {"label": s["label"], "total": sum(f["predicted"] for f in s["forecast"]),
                 "model": s["model"]["name"], "mape": s["accuracy"]["mape"]}
                for s in raw["series"][1:]
            ],
        }

    kpis = []
    if rb:
        t = rb["totals"]
        first, last = rb["months"][0]["period"], rb["months"][-1]["period"]
        kpis += [
            ("Bookings (YTD)", f"{t['bookings']:,}",
             f"{t['dataset_bookings']} dataset + {t['system_bookings']} StreamSync"),
            ("Actual revenue (YTD)", f"PHP {t['actual_revenue']:,.0f}", "quotations + confirmed bookings"),
            ("Estimated revenue (YTD)", f"PHP {t['estimated_revenue']:,.0f}", "market rate benchmark"),
        ]
    else:
        first = last = None
    if forecast and raw:
        s = raw["summary"]
        kpis.append(("Next 6 months", f"~{s['total']} events",
                     f"peak {datetime.strptime(s['peak_period'], '%Y-%m').strftime('%b %Y')} (~{s['peak_value']}), {s['booked']} already booked"))
    if pay:
        kpis.append(("Payments to review", str(pay["awaiting_count"]),
                     f"{pay['unpaid_count']} approved booking(s) awaiting downpayment"))
    if live:
        kpis.append(("Equipment in use", f"{live['overall']['utilization_pct']}%",
                     f"{live['overall']['in_use_units']} of {live['overall']['total_units']} units checked out"))

    method_notes = []
    if raw:
        src = raw["sources"]
        method_notes += [
            f"Forecasts use ARIMA models chosen automatically by lowest AIC (Python statsmodels).",
            src.get("rule", ""),
            f"Training history: {src['history_start']} to {src['history_end']}; "
            f"{src.get('event_types', len(raw['series']) - 1)} event types, each with its own model.",
            f"Equipment units: {src.get('equipment_source', 'quotation dataset')}.",
            "Accuracy is the average MAPE of a rolling-origin back-test; the 80% range means the actual value "
            "should fall inside it about 8 times out of 10.",
        ]
    if rb:
        method_notes.append(
            "Estimated revenue uses placeholder Metro Manila market rates. "
            "Actual revenue combines historical quotation package rates with confirmed/completed StreamSync bookings and verified payments.")

    return {
        "generated_at": now.strftime("%B %d, %Y, %I:%M %p (Philippine time)"),
        "exported_by": exported_by,
        "period": f"{first} to {last} (year to date)" if first else None,
        "forecast_period": (f"{forecast['months'][0]['period']} to {forecast['months'][-1]['period']}"
                            if forecast else None),
        "kpis": kpis,
        "forecast": forecast,
        "equipment": (raw or {}).get("equipment_outlook") or [],
        "inventory": live,
        "payments": pay,
        "method_notes": [n for n in method_notes if n],
        "errors": errors,
    }


@router.get("/report")
async def export_report(user=Depends(get_current_user)):
    """Admin: the analytics report as a PDF download (Export Report button)."""
    _require_admin(user)
    data = await run_in_threadpool(_report_data, user.get("email"))
    pdf_bytes = await run_in_threadpool(build_analytics_report, data)
    filename = f"StreamSync_Analytics_Report_{datetime.now(MANILA).strftime('%Y-%m-%d')}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
