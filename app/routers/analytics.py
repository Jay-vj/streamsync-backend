from datetime import date, datetime, timedelta, timezone

import pandas as pd
from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from app.dependencies.auth import get_current_user
from app.services import arima_forecast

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
RATE_CARD_NOTE = (
    "Estimated with placeholder market rates (Metro Manila lights & sounds, livestream, projector and "
    "LED wall rental listings), not the client's price list. Setup size per category: small = bottom 25% "
    "of item counts in the dataset, large = top 25%, standard = the rest. Single-day events, current prices."
)

_dataset_cache: dict = {"mtime": None, "data": None}


def _dataset_usage():
    """
    The historical quotation dataset (same file the ARIMA model uses), reshaped for the charts:
      events: one row per quotation  -> [quotation_ref, month]
      usage:  units per quotation and equipment category -> [quotation_ref, month, Category, units]
    Returns None if the file is missing. Cached until the file changes.
    """
    path = arima_forecast.DATASET_PATH
    if not path.exists():
        return None
    mtime = path.stat().st_mtime
    if _dataset_cache["mtime"] == mtime:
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
    events = raw.drop_duplicates("quotation_ref")[["quotation_ref", "month"]].merge(
        usage.groupby("quotation_ref", as_index=False)["est_price"].sum().rename(columns={"est_price": "est_revenue"}),
        on="quotation_ref", how="left",
    ).fillna({"est_revenue": 0})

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
    _dataset_cache.update(mtime=mtime, data=data)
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


def _revenue_bookings(n: int) -> dict:
    periods = _last_months(n)
    revenue = dict.fromkeys(periods, 0.0)            # actual: verified StreamSync payments
    estimated = dict.fromkeys(periods, 0.0)          # estimated: dataset events x placeholder rate card
    dataset_bookings = dict.fromkeys(periods, 0)
    system_bookings = dict.fromkeys(periods, 0)

    # Revenue = verified payments (status "paid"), counted in the month they were verified.
    for p in _fetch_all("payments"):
        if p.get("status") != "paid":
            continue
        month = _local_month(p.get("paid_at") or p.get("created_at"))
        if month in revenue:
            revenue[month] += float(p.get("amount_paid") or 0)

    # Bookings = events per month (by event date): historical dataset + StreamSync bookings
    # that weren't declined or cancelled.
    ds = _dataset_usage()
    if ds is not None:
        per_month = ds["events"].groupby("month").agg(count=("quotation_ref", "size"), est=("est_revenue", "sum"))
        for month, row in per_month.iterrows():
            if month in dataset_bookings:
                dataset_bookings[month] += int(row["count"])
                estimated[month] += float(row["est"])
    for b in _fetch_all("bookings"):
        if b.get("status") in NOT_BOOKED:
            continue
        month = str(b.get("event_date") or "")[:7]
        if month in system_bookings:
            system_bookings[month] += 1

    year_prefix = f"{date.today().year}-"
    months = [
        {
            "period": m,
            "actual_revenue": round(revenue[m], 2),
            "estimated_revenue": round(estimated[m], 2),
            "revenue": round(revenue[m] + estimated[m], 2),
            "bookings": dataset_bookings[m] + system_bookings[m],
            "dataset_bookings": dataset_bookings[m],
            "system_bookings": system_bookings[m],
        }
        for m in periods
    ]
    total_revenue = sum(x["revenue"] for x in months)
    total_bookings = sum(x["bookings"] for x in months)
    best_revenue = max(months, key=lambda x: x["revenue"])
    best_bookings = max(months, key=lambda x: x["bookings"])
    return {
        "months": months,
        "totals": {
            "revenue": round(total_revenue, 2),
            "actual_revenue": round(sum(revenue.values()), 2),
            "estimated_revenue": round(sum(estimated.values()), 2),
            "bookings": total_bookings,
            "dataset_bookings": sum(dataset_bookings.values()),
            "system_bookings": sum(system_bookings.values()),
            "avg_revenue_per_booking": round(total_revenue / total_bookings, 2) if total_bookings else 0.0,
            "avg_bookings_per_month": round(total_bookings / len(months), 1) if months else 0.0,
            "best_revenue_month": {"period": best_revenue["period"], "revenue": best_revenue["revenue"]},
            "best_bookings_month": {"period": best_bookings["period"], "bookings": best_bookings["bookings"]},
            "revenue_ytd": round(sum(x["revenue"] for x in months if x["period"].startswith(year_prefix)), 2),
        },
        "rate_card": ds["rate_card"] if ds is not None else [],
        "rules": {
            "actual_revenue": "Verified StreamSync payments (status = paid), by month of verification.",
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
async def revenue_bookings(months: int = 12, user=Depends(get_current_user)):
    """Monthly revenue (verified payments) and bookings for the last `months` months."""
    _require_admin(user)
    return await run_in_threadpool(_revenue_bookings, max(1, min(months, 36)))


def _equipment_utilization(n: int) -> dict:
    return {"historical": _historical_equipment(n), "live": _live_equipment()}


@router.get("/equipment-utilization")
async def equipment_utilization(months: int = 12, user=Depends(get_current_user)):
    """Historical demand per category (dataset) and current stock status per category (StreamSync)."""
    _require_admin(user)
    return await run_in_threadpool(_equipment_utilization, max(1, min(months, 36)))