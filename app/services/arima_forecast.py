""" ARIMA predictive analytics module

Data sources, combined into one monthly booking-count series:
1. Historical quotation dataset (data/Quotation_Datasets.csv), one event per quotation_ref.
2. Successful bookings recorded in StreamSync itself, so every new successful event 
   feeds the model automatically. "Successful" means:
        - status == "completed", or
        - status in ("approved", "ongoing") AND the downpayment is verified (loyalty_counted = true).

Model: 
- monthly (season 12): drives the chart and month-by-month planning
- quarterly totals (season 4): the headline accuracy figure

Accuracy (MAPE, target < 15%) uses a rolling-origin back-test: the model is refitted at
several past cut-off points and scored on the periods that followed, instead of one test
window. For the quarterly model the AIC order search is repeated at every cut-off, so each
test is fully out-of-sample.

Results are cached in memory, refitted in the background whenever the input data changes,
and saved to the demand_forecasts table.

"""

import hashlib 
import json
import os
import threading 
import time
import warnings

from datetime import date, datetime, timezone
from itertools import product 
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pandas as pd

from app.config import supabase

HORIZON = 6                     # MONTHS TO FORECAST, STARTING WITH THE CURRENT MONTH
SEASON = 12                     # MONTHLY DATA, YEARLY SEASONAILITY
Q_HORIZON = 2                   # QUARTERS TO FORECAST (SAME TO 6 MONTHS)
Q_SEASON = 4                    # QUARTERLY DATA, YEARLY SEASONALITY
BACKTEST_ORIGINS = 6            # NUMBER OF ROLLING BACK-TEST CUT-OFFS
MONTHLY_ORIGIN_SPACING = 3      # MONTHLY CUT-OFFS ARE 3 MONTHS APART
MAPE_TARGET = 15.0              # MANUSCRIPT SUCCESS CRITERION 
INTERVAL_ALPHA = 0.2            # 80% PREDICTION INTERVAL SHOWN ON THE DASHBOARD
HISTORY_MONTHS = None           # None = train on all the quotations provided; a number = only the most recent N months
MODEL_VERSION = 4               # bump this after changing the model code, so the saved forecast is refitted


DATASET_PATH = Path(
    os.getenv("ARIMA_DATASET_PATH")
    or Path(__file__).resolve().parents[2] /"data" / "Quotation_Datasets.csv"
)

#Dataset event types -> the system's event_type enum (wedding, corporate, concert, birthday, conference, other)
DATASET_EVENT_TYPE_MAP = {
    "Corporate Event" : "corporate", 
    "Product Launch" : "corporate",
    "Christmas Party" : "corporate", 
    "Seminar / Conference": "conference",
    "Wedding" : "wedding",
    "Concert / Live Show" : "concert",
    "Birthday / Debut" : "birthday",
    "Livestream / Hybrid Event" : "other",
    "Fiesta / Sports Event" : "other",
    "Graduation / School Event" : "other",
    "Church Event": "other",
}

EVENT_TYPES = ["corporate", "conference", "wedding", "concert", "birthday", "other"]
EVENT_TYPE_LABELS = {
    "all": "All events",
    "corporate": "Corporate",
    "conference": "Conference / Seminar",
    "wedding": "Wedding",
    "concert": "Concert",
    "birthday": "Birthday",
    "other": "Other Events",
}

#AIC search grids. The aggregate series gets a wider search; pre-type series are
# smaller and noisier, so a compact grind keeps refits fast. 
GRID_ALL = {"p": range(0,3), "d": range(0,2), "q": range(0,3),
            "seasonal": [(0, 0, 0), (1, 0, 0), (0, 1, 1)]}
GRID_TYPE = {"p": range(0, 2), "d": range(0, 1), "q": range(0, 2),
             "seasonal": [(0, 0, 0), (1, 0, 0)]}
GRID_QUARTER = {"p": range(0, 2), "d": range(0, 2), "q": range(0, 2),
                "seasonal": [(0, 0, 0), (1, 0, 0), (0, 1, 1)]}

# The last forecast is also saved to disk, so restarting the backend (or --reload after saving a
# .py file) shows it instantly instead of refitting every time.
CACHE_PATH = DATASET_PATH.parent / "arima_cache.json"

_state: dict[str, Any] = {"result": None, "fingerprint": None, "refreshing": False, "last_error": None}
_state_lock = threading.Lock()
_compute_lock = threading.Lock()
_dataset_cache: dict[str, Any] = {"mtime": None, "events": None, "category_share": None}

# for data loading --------------------------------------------------------------------------------------------------------------
def _month_start(d) -> pd.Timestamp:
    return pd.Timestamp(d).to_period("M").to_timestamp()

def _load_dataset():
    """Returns (events DataFrame[month, event_type], category share dict). Cached by file mtime."""
    if not DATASET_PATH.exists():
        raise FileNotFoundError(
            f"Quotation dataset not found at {DATASET_PATH}. "
            f"Put {DATASET_PATH.name} in the backend's data/ folder."
        )

    mtime = DATASET_PATH.stat().st_mtime
    if _dataset_cache["mtime"] == mtime:
        return _dataset_cache["events"], _dataset_cache["category_share"]


    # Only the fist 9 columns are the line-item table; the columns after the blank one are a pivot summary. 
    raw = pd.read_csv(DATASET_PATH, encoding="utf-8-sig", usecols=range(9))
    raw = raw.dropna(subset=["quotation_ref", "event_date"])

    #Dates are DD/MM/YYYY
    quotes = raw.drop_duplicates("quotation_ref").copy()
    quotes["date"] = pd.to_datetime(quotes["event_date"].astype(str). str.strip(), format="%d/%m/%Y", errors="coerce")
    quotes = quotes.dropna(subset=["date"])
    events = pd.DataFrame({
        "month" : quotes["date"].dt.to_period("M").dt.to_timestamp(),
        "event_type": quotes["event_type"].map(DATASET_EVENT_TYPE_MAP).fillna("other"),
    })

    #Share of events that needed each equipment category (for the equipment demand outlook)
    per_quote = raw.groupby("quotation_ref")["Category"].apply(lambda s: set(s.dropna()))
    total = len(per_quote)
    categories = sorted({c for cats in per_quote for c in cats})
    category_share = {c: sum(c in cats for cats in per_quote) / total for c in categories} if total else {}

    _dataset_cache.update(mtime=mtime, events=events, category_share=category_share)
    return events, category_share


# The shared Supabase client (HTTP/2) is not safe to use from several threads at the same time.
# On Windows that shows up as "ReadError: [WinError 10035]" when the Analytics page loads its
# three charts at once. Reads below go through this lock, and brief network errors are retried.
SUPABASE_LOCK = threading.Lock()
_RETRYABLE = (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError, httpx.ConnectError)


def fetch_all_rows(table: str) -> list:
    """Every row of a table (Supabase returns at most 1000 rows per request)."""
    rows, start, page = [], 0, 1000
    while True:
        for attempt in range(3):
            try:
                with SUPABASE_LOCK:
                    batch = supabase.table(table).select("*").range(start, start + page - 1).execute().data or []
                break
            except _RETRYABLE:
                if attempt == 2:
                    raise
                time.sleep(0.5 * (attempt + 1))
        rows.extend(batch)
        if len(batch) < page:
            return rows
        start += page


def _fetch_system_bookings():
    """All bookings from Supabase, filtered in Python to the successful ones."""
    rows = fetch_all_rows("bookings")

    successful, skipped = [], 0
    earliest = pd.Timestamp("2000-01-01")
    latest = pd.Timestamp(date.today()) + pd.DateOffset(years=3)
    for b in rows:
        status = b.get("status")
        confirmed = status in ("approved", "ongoing") and bool(b.get("loyalty_counted"))
        if (status == "completed" or confirmed) and b.get("event_date"):
            try:
                month = _month_start(b["event_date"])
            except (ValueError, TypeError, OverflowError):
                skipped += 1
                continue
            if not (earliest <= month <= latest):
                skipped += 1  # typo dates like 0026-10-12 would stretch the timeline over centuries
                continue
            successful.append({
                "month": month,
                "event_type": b.get("event_type") if b.get("event_type") in EVENT_TYPES else "other",
            })
    if skipped:
        print(f"[arima] ignored {skipped} booking(s) with an impossible event date - check the bookings table")

    df = pd.DataFrame(successful, columns=["month", "event_type"])
    df["month"] = pd.to_datetime(df["month"])  # keeps a datetime dtype even when there are no rows
    return df


def _dataset_hash() -> str:
    """Content hash of the dataset (line endings ignored), so the saved forecast stays valid after
    uploading the project to GitHub, another laptop, or a server like Render."""
    return hashlib.sha256(DATASET_PATH.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _gather_inputs():
    dataset_events, category_share = _load_dataset()
    system_events = _fetch_system_bookings()
    current_month = _month_start(date.today())

    #History = months that are already over. Succesful bookings in the current or feature
    # months are "already booked" and are shown next to the forecast instead
    combined = pd.concat([dataset_events, system_events[system_events["month"] < current_month]], ignore_index=True)
    upcoming = system_events[system_events["month"] >= current_month]


    fingerprint_src = json.dumps({
        "settings": {"history_months": HISTORY_MONTHS, "version": MODEL_VERSION},
        "current": str(current_month.date()),
        "dataset_hash": _dataset_hash(), 
        "system" : sorted(f"{m.date()}|{t}" for m, t in zip(system_events["month"], system_events["event_type"]))
    })

    return {
        "combined": combined,
        "upcoming": upcoming,
        "category_share": category_share,
        "current_month": current_month,
        "dataset_count": len(dataset_events),
        "system_count": len(system_events),
        "fingerprint": hashlib.sha256(fingerprint_src.encode()).hexdigest(),
    }


def _monthly_series(events: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> pd.Series:
    idx = pd.date_range(start, end, freq="MS")
    counts = events.groupby("month").size() if len(events) else pd.Series(dtype=float)
    return counts.reindex(idx, fill_value = 0).astype(float)


def _fit(y: np.ndarray, order, seasonal_order) :
    from statsmodels.tsa.arima.model import ARIMA 

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return ARIMA(y, order=order, seasonal_order=seasonal_order).fit()


def _auto_arima(y: np.ndarray, grid, season: int = SEASON) :
    """Pick (p,d,q)(P,D,Q,s) with the lowest AIC, like pmdarima.auto_arima."""
    best = None
    min_len_for_season = 2 * season + 4
    for p, d, q, (P, D, Q) in product(grid["p"], grid["d"], grid["q"], grid["seasonal"]):
        if (P, D, Q) != (0, 0, 0) and len(y) < min_len_for_season:
            continue
        seasonal = (P, D, Q, season) if (P, D, Q) != (0, 0, 0) else (0, 0, 0, 0)
        try:
            res = _fit(y, (p, d, q), seasonal)
            aic = float(res.aic)
        except Exception:
            continue
        if np.isfinite(aic) and (best is None or aic < best[0]):
            best = (aic, (p, d, q), seasonal, res)
    if best is None:
        raise RuntimeError("No ARIMA configuration could be fitted to this series")
    return best

def _mape(actual, predicted):
    actual, predicted = np.asarray(actual, float), np.asarray(predicted, float)
    mask = actual > 0
    if not mask.any():
        return None
    return float(np.mean(np.abs((actual[mask] - predicted[mask]) / actual [mask])) * 100)


def _rolling_backtest(values: np.ndarray, horizon: int, spacing: int, min_train: int, predict):
    """
    Rolling-origin back-test. At each cut-off, 'predict(train, horizon)' forecasts the next
    'horizon' periods, which are compared with what actually happend.
    Returns (average MAPE, list of per-test results) or (None, []) if no test was possible.
    """
    tests = []
    n = len(values)
    for k in range(BACKTEST_ORIGINS):
        cut = n - horizon - k * spacing 
        if cut < min_train:
            break
        actual = values[cut:cut + horizon]
        try:
            pred = np.clip(np.asarray(predict(values[:cut], horizon), float), 0, None)
        except Exception:
            continue
        mape = _mape(actual, pred)
        if mape is not None:
            tests.append({"train_size" : int(cut), "mape": round(mape, 2), 
                          "actual": [int(a) for a in actual], "predicted": [int(round(x)) for x in pred]})
    if not tests:
        return None, []
    tests.reverse() # oldest cut-off first
    return float(np.mean([t["mape"] for t in tests])), tests



def _accuracy(mape, tests):
    return {
        "mape": round(mape, 2) if mape is not None else None, 
        "confidence": round(max(0.0, 1 - mape / 100), 4) if mape is not None else None,
        "method": "rolling-origin back-test", 
        "tests": len(tests),
        "test_details": tests,
        "meets_target": (mape is not None and mape < MAPE_TARGET),
    }



def _forecast_series(y: pd.Series, grid, upcoming_counts: dict, group: str):
    values = y.to_numpy()
    aic, order, seasonal, res = _auto_arima(values, grid)

    fc = res.get_forecast(steps=HORIZON)
    mean = np.clip(np.asarray(fc.predicted_mean, float), 0, None)
    ci = np.clip(np.asarray(fc.conf_int(alpha=INTERVAL_ALPHA), float), 0, None)

    # Rolling back-test with the chosen configuration, refitted at each cut-off
    mape, tests = _rolling_backtest (
        values, HORIZON, MONTHLY_ORIGIN_SPACING, min_train= 2 * SEASON, 
        predict = lambda train, h: _fit(train, order, seasonal).forecast(steps=h),
    )

    future_idx = pd.date_range(y.index[-1] + pd.offsets.MonthBegin(1), periods=HORIZON, freq="MS")
    forecast = []
    for i, month in enumerate(future_idx):
        period = month.strftime("%Y-%m")
        booked = int(upcoming_counts.get(period, 0))
        forecast.append({
            "period": period,
            "predicted": int(round(mean[i])),
            "lower": int(np.floor(ci[i][0])),
            "upper" : int(np.ceil(ci[i][1])),
            "booked": booked,
        })

    return {
        "metric": "bookings",
        "group": group,
        "label": EVENT_TYPE_LABELS[group], 
        "granularity": "month",
        "model": {
            "order": list(order),
            "seasonal_order": list(seasonal),
            "aic": round(aic, 2),
            "name": _model_name(order, seasonal), 
        }, 
        "accuracy": _accuracy(mape, tests),
        "history": [{"period": m.strftime("%Y-%m"), "value": int(v)} for m, v in zip(y.index, y)],
        "forecast": forecast,
    }



def _quarter_label(ts: pd.Timestamp) -> str:
    return f"{ts.year}-Q{ts.quarter}"


# Simple forecasting methods, scored on exactly the same rolling back-test as the quarterly
# ARIMA model, so the dashboard can show whether ARIMA adds accuracy over them.
BASELINES = [
    ("Same quarter last year", "Repeats the value from the same quarter one year earlier (seasonal naive).",
     lambda t, h: [t[len(t) - Q_SEASON + k] for k in range(h)]),
    ("Average of last 4 quarters", "Uses the average of the most recent four quarters for every future quarter.",
     lambda t, h: [float(np.mean(t[-Q_SEASON:]))] * h),
    ("Same quarter, last 2 years", "Averages the same quarter from the previous two years.",
     lambda t, h: [(t[len(t) - Q_SEASON + k] + t[len(t) - 2 * Q_SEASON + k]) / 2 for k in range(h)]),
]


def _baseline_comparison(values: np.ndarray, arima_mape, arima_tests) -> dict:
    methods = [{
        "name": "ARIMA (this model)",
        "description": "Seasonal ARIMA, settings re-selected by AIC at every cut-off.",
        "mape": round(arima_mape, 2) if arima_mape is not None else None,
        "test_mapes": [t["mape"] for t in arima_tests],
        "is_arima": True,
    }]
    for name, description, predict in BASELINES:
        mape, tests = _rolling_backtest(values, Q_HORIZON, spacing=1, min_train=3 * Q_SEASON, predict=predict)
        methods.append({
            "name": name,
            "description": description,
            "mape": round(mape, 2) if mape is not None else None,
            "test_mapes": [t["mape"] for t in tests],
            "is_arima": False,
        })
    scored = sorted((m for m in methods if m["mape"] is not None), key=lambda m: m["mape"])
    for rank, m in enumerate(scored, start=1):
        m["rank"] = rank
    arima_rank = next((m["rank"] for m in scored if m["is_arima"]), None)
    return {"methods": methods, "arima_rank": arima_rank, "best": scored[0]["name"] if scored else None}


def _forecast_quarterly(monthly: pd.Series, upcoming_counts: dict):
    """Quarterly totals model. Only complete quarters are used for training."""
    q = monthly.resample("QS").sum()
    counts = monthly.resample("QS").size()
    q = q[counts == 3] # drop a partial first/last quarter
    if len(q) < 8:
        raise RuntimeError("Not enough complete quarters for a quarterly model")
    values = q.to_numpy()

    aic, order, seasonal, res = _auto_arima(values, GRID_QUARTER, season=Q_SEASON)
    fc = res.get_forecast(steps=Q_HORIZON)
    mean = np.clip(np.asarray(fc.predicted_mean, float), 0, None)
    ci = np.clip(np.asarray(fc.conf_int(alpha=INTERVAL_ALPHA), float), 0, None)

    # Fully out-of-sample: the AIC order search is repeated using only the data before each cut-off.
    mape, tests = _rolling_backtest(
        values, Q_HORIZON, spacing=1, min_train=3 * Q_SEASON,
        predict = lambda train, h: _auto_arima(train, GRID_QUARTER, season=Q_SEASON)[3].forecast(steps=h), 
    )

    future_idx = pd.date_range(q.index[-1] + pd.offsets.QuarterBegin(1, startingMonth=1), periods=Q_HORIZON, freq="QS")
    forecast = []
    for i, start in enumerate(future_idx):
        months = pd.date_range(start, periods=3, freq="MS").strftime("%Y-%m")
        forecast.append({
            "period": _quarter_label(start),
            "months": list(months),
            "predicted": int(round(mean[i])),
            "lower": int(np.floor(ci[i][0])),
            "upper": int(np.ceil(ci[i][1])),
            "booked": int(sum(upcoming_counts.get(m, 0) for m in months)),
        })

    return {
        "granularity": "quarter", 
        "baselines": _baseline_comparison(values, mape, tests),
        "model": {"order": list(order), "seasonal_order": list(seasonal), 
                  "aic": round(aic, 2), "name": _model_name(order, seasonal)},
                  "accuracy": _accuracy(mape, tests),
                  "history": [{"period": _quarter_label(t), "value": int(v)} for t, v in zip(q.index, q)],
                  "forecast": forecast,
        }



def _model_name(order, seasonal):
    name = f"ARIMA({order[0]},{order[1]},{order[2]})"
    if seasonal[3]:
        name += f"({seasonal[0]},{seasonal[1]},{seasonal[2]})[{seasonal[3]}]"
    return name


# ----------------------------------------------------------------------------------------------------------------------

def _month_label(period: str) -> str: 
    return datetime.strptime(period, "%Y-%m").strftime("%b %Y")


def _build_insights(all_series, type_series, category_share):
    fc = all_series["forecast"]
    hist = {h["period"]: h["value"] for h in all_series["history"]}
    total = sum(f["predicted"] for f in fc)
    booked = sum(f["booked"] for f in fc)
    first, last = _month_label(fc[0]["period"]), _month_label(fc[-1]["period"])

    # Compare with the same months one year earlier (fair for seasonal demand). 
    last_year = [hist.get(f"{int(f['period'][:4]) -1}{f['period'][4:]}") for f in fc]
    known = [v for v in last_year if v is not None]
    yoy = None
    if len(known) == len(last_year) and sum(known) > 0:
        yoy = (total - sum(known)) / sum(known) * 100

    peak = max(fc, key=lambda f: f["predicted"])
    avg = total / len(fc)
    recent_avg = np.mean([h["value"] for h in all_series["history"][-12:]])

    headline = f"ARIMA projects about {total} events from {first} to {last}"
    if yoy is not None:
        headline += f" ({'+' if yoy >= 0 else ''}{yoy:.1f}% vs the same months last year)"
    headline += f", peaking in {_month_label(peak['period'])} at ~{peak['predicted']} events."

    insights = [headline]
    if peak["predicted"] > recent_avg * 1.2:
        insights.append(
            f"Peak rental period: {_month_label(peak['period'])} is expected to run "
            f"{(peak['predicted'] / recent_avg - 1) * 100:.0f}% above the 12-month average "
            f"({recent_avg:.1f} events/month). Schedule maintenance and staff leave before then."
        )

    if booked: 
        insights.append(f"{booked} successful booking(s) are already confirmed in StreamSync for this period.")

    ranked = sorted(
        ((s["label"], sum(f["predicted"] for f in s["forecast"])) for s in type_series),
        key=lambda x: x[1], reverse=True, 
    )

    if ranked and ranked[0][1] > 0:
        top = ", ".join(f"{name} (~{n})" for name, n in ranked[:2] if n > 0)
        insights.append(f"Highest expected demand by event type: {top}.")

    equipment = [
        {"category": c, "share": round(share * 100, 1),
         "expected_events_peak": int(round(peak["predicted"] * share)),
         "expected_events_total": int(round(total * share))}
         for c, share in sorted(category_share.items(), key=lambda x: x[1], reverse=True)
    ]

    if equipment:
        e = equipment[0]
        insights.append(
            f"Equipment demand: {e['category']} is needed in {e['share']:.0f}% of events, "
            f"so expect ~{e['expected_events_peak']} {e['category']} jobs in {_month_label(peak['period'])}."
        )

    quarterly = all_series.get("quarterly")
    if quarterly: 
        nq = quarterly["forecast"][0]
        insights.append(
            f"Next quarter ({nq['period'].replace('-', ' ')}): about {nq['predicted']} events expected "
            f"(likely range {nq['lower']}–{nq['upper']})."
        )

    m_acc = all_series["accuracy"]
    q_acc = quarterly["accuracy"] if quarterly else None
    if q_acc and q_acc["mape"] is not None:
        verdict = "within" if q_acc["meets_target"] else "above"
        text = (f"Forecast accuracy (rolling back-test, {q_acc['tests']} tests): quarterly MAPE "
                f"{q_acc['mape']:.1f}% ({verdict} the 15% target)")
        if m_acc["mape"] is not None:
            text += f"; month-by-month MAPE {m_acc['mape']:.1f}%"
        insights.append(text + ".")
        cmp = quarterly.get("baselines")
        if cmp and cmp["arima_rank"]:
            others = [m for m in cmp["methods"] if not m["is_arima"] and m["mape"] is not None]
            if others:
                best_other = min(others, key=lambda m: m["mape"])
                if cmp["arima_rank"] == 1:
                    insights.append(
                        f"ARIMA beats the simple methods on the same tests (best simple method: "
                        f"{best_other['name']}, {best_other['mape']:.1f}%)."
                    )
                else:
                    insights.append(
                        f"Benchmark: ARIMA ranks {cmp['arima_rank']} of {len(cmp['methods'])} methods on the same tests; "
                        f"{best_other['name']} scored {best_other['mape']:.1f}%."
                    )
    elif m_acc["mape"] is not None:
        verdict = "within" if m_acc["meets_target"] else "above"
        insights.append(f"Forecast accuracy (rolling back-test, {m_acc['tests']} tests): monthly MAPE "
                        f"{m_acc['mape']:.1f}% ({verdict} the 15% target).")
    return headline, insights, equipment, {
        "total": total, 
        "booked": booked,
        "yoy_pct": None if yoy is None else round(yoy, 1),
        "peak_period": peak["period"],
        "peak_value": peak["predicted"],
        "avg_per_month": round(avg, 1)}


# -----------------------------------------------------------------------------------------------------------------------------------------------

def _counts_by_period(events: pd.DataFrame) -> dict:
    if events.empty:
        return {}
    return events.groupby(events["month"].dt.strftime("%Y-%m")).size().to_dict()

def _compute(inputs):
    combined, upcoming = inputs["combined"], inputs["upcoming"]
    if combined.empty:
        raise RuntimeError("No historical bookings to forecast from")

    end = inputs["current_month"] - pd.offsets.MonthBegin(1)
    start = combined["month"].min()
    if HISTORY_MONTHS is not None:
        start = max(start, end - pd.DateOffset(months=HISTORY_MONTHS - 1))
    upcoming_all = _counts_by_period(upcoming)
    upcoming_by_type = {g: _counts_by_period(upcoming[upcoming["event_type"] == g]) for g in EVENT_TYPES}

    monthly_all = _monthly_series(combined, start, end)
    print(f"[arima] fitting {len(monthly_all)} months of history - all events...")
    all_series = _forecast_series(monthly_all, GRID_ALL, upcoming_all, "all")
    try: 
        all_series["quarterly"] = _forecast_quarterly(monthly_all, upcoming_all)
    except Exception as exc:
        print(f"[arima] quarterly model skipped: {exc}")
        all_series["quarterly"] = None

    type_series = []
    for g in EVENT_TYPES:
        y = _monthly_series(combined[combined["event_type"] == g], start, end)
        if y.sum() < 12:
            continue
        print(f"[arima] fitting {g}...")
        try: 
            type_series.append(_forecast_series(y, GRID_TYPE, upcoming_by_type.get(g, {}), g))
        except Exception as exc:
            print(f"[arima] skipped {g}: {exc}")

    headline, insights, equipment, summary = _build_insights(all_series, type_series, inputs["category_share"])
    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "headline": headline,
        "insights": insights,
        "summary": summary,
        "equipment_outlook": equipment,
        "accuracy": _accuracy_summary(all_series),
        "sources": {
            "dataset_events": inputs["dataset_count"],
            "system_events": inputs["system_count"],
            "history_start": start.strftime("%Y-%m"),
            "history_end": end.strftime("%Y-%m"),
            "rule": "Dataset quotations + StreamSync bookings that are completed, or approved with a verified downpayment.",
        },
        "series": [all_series] + type_series,
    }
    _save_to_db(result)
    return result


def _accuracy_summary(all_series):
    quarterly = all_series.get("quarterly")
    q_mape = quarterly["accuracy"]["mape"] if quarterly else None
    m_mape = all_series["accuracy"]["mape"]
    headline = q_mape if q_mape is not None else m_mape
    return {
        "target": MAPE_TARGET,
        "headline_metric": "quarterly" if q_mape is not None else "monthly",
        "headline_mape": headline, 
        "quarterly_mape": q_mape,
        "monthly_mape": m_mape,
        "meets_target": headline is not None and headline < MAPE_TARGET,
        "method": "Rolling-origin back-test (MAPE average over several past cut-off points)",
    }

def _save_to_db(result):
    """Replace the stored forecast in demand_forecasts. Failures are logged, not raised."""
    try:
        rows = []
        for s in result["series"]:
            for f in s["forecast"]:
                rows.append({
                    "forecast_month": f"{f['period']}-01",
                    "event_type": None if s["group"] == "all" else s["group"],
                    "predicted_bookings": f["predicted"],
                    "confidence_score": s["accuracy"]["confidence"] if s["accuracy"]["confidence"] is not None else 0,
                    "model_params": {**s["model"], "mape": s["accuracy"]["mape"],
                                     "quarterly_mape": result["accuracy"]["quarterly_mape"] if s["group"] == "all" else None, 
                                     "lower": f["lower"], "upper": f["upper"]},
                })

        with SUPABASE_LOCK:
            supabase.table("demand_forecasts").delete().gte("id", 0).execute()
            if rows:
                supabase.table("demand_forecasts").insert(rows).execute()
    except Exception as exc:
        print(f"[arima] could not save to demand_forecasts: {exc}")


def _load_disk_cache():
    """Returns (fingerprint, result) from the last saved forecast, or (None, None)."""
    try:
        with open(CACHE_PATH, encoding="utf-8") as f:
            saved = json.load(f)
        return saved["fingerprint"], saved["result"]
    except (OSError, ValueError, KeyError, TypeError):
        return None, None


def _save_disk_cache(fingerprint, result):
    try:
        tmp = CACHE_PATH.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"fingerprint": fingerprint, "result": result}, f)
        os.replace(tmp, CACHE_PATH)
    except OSError as exc:
        print(f"[arima] could not save forecast cache: {exc}")


def _refresh(inputs, force=False):
    with _compute_lock:
        # Another thread may have finished the same fit while this one waited for the lock.
        with _state_lock:
            if not force and _state["result"] is not None and _state["fingerprint"] == inputs["fingerprint"]:
                _state["refreshing"] = False
                return _state["result"]

        try: 
            result = _compute(inputs)
            _save_disk_cache(inputs["fingerprint"], result)
            with _state_lock:
                _state.update(result=result, fingerprint=inputs["fingerprint"], last_error=None)
                return result
        except Exception as exc:
            with _state_lock:
                _state["last_error"] = str(exc)
            raise
        finally:
            with _state_lock:
                _state["refreshing"] = False


def get_forecast(force: bool = False) -> dict:
    """
    Returns the latest forecast. If the input data changed since the last fit, the cached 
    forecast  is returned right away and a refit runs in the background (refreshing=True).
    The very first call (or force=True) fits synchronously.
    """

    inputs = _gather_inputs()
    with _state_lock:
        if _state["result"] is None and not force:
            # First call after a restart: reuse the forecast saved on disk, if any.
            disk_fingerprint, disk_result = _load_disk_cache()
            if disk_result is not None:
                _state.update(result=disk_result, fingerprint=disk_fingerprint)
        cached, fingerprint = _state["result"], _state["fingerprint"]
        up_to_date = cached is not None and fingerprint == inputs["fingerprint"]
        if cached is not None and up_to_date and not force:
            return {**cached, "refreshing": False}
        if cached is not None and not force:
            if not _state["refreshing"]:
                _state["refreshing"] = True
                threading.Thread(target=_background_refresh, args=(inputs,), daemon=True).start()
            return {**cached, "refreshing": True}
        _state["refreshing"] = True

    return {**_refresh(inputs, force=force), "refreshing": False}


def _background_refresh(inputs):
    try:
        _refresh(inputs)
    except Exception as exc:
        print(f"[arima] background refresh failed: {exc}")


def warm_up():
    """Called at server start so the first admin page load is fast"""
    try: 
        get_forecast()
        print("[arima] forecast ready")
    except Exception as exc:
        print(f"[arima] warm-up failed: {exc}")