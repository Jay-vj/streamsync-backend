""" ARIMA predictive analytics module

Data sources, combined into one monthly booking-count series:
1. Historical quotation dataset (data/StreamSync_Datasets.csv), one event per quotation_ref.
   Every quotation is used:
        - dated quotations in months that are already over  -> training history
        - dated quotations in the current or future months -> "already booked" next to the forecast
        - undated quotations (no event_date)                -> equipment-category shares and totals
          (they cannot be placed on a month, so they cannot be part of a time series)
2. Monthly equipment totals per category (data/StreamSync_Monthly_Category.csv): units borrowed and
   number of events per category per month. Used to forecast equipment units per category.
   Months the file does not cover are filled from the quotation line items, so no quotation is lost.
3. Successful bookings recorded in StreamSync itself, so every new successful event
   feeds the model automatically. "Successful" means:
        - status == "completed", or
        - status in ("approved", "ongoing") AND the downpayment is verified (loyalty_counted = true).

Event types are taken exactly as they appear in the dataset (no "Other" bucket). Every event type
gets its own forecast, and a new event type added to the dataset appears automatically.

Model:
- monthly (season 12): drives the chart and month-by-month planning
- quarterly totals (season 4): the headline accuracy figure
- monthly units per equipment category: the equipment demand outlook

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
import re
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
MODEL_VERSION = 7               # bump this after changing the model code, so the saved forecast is refitted

_DATA_DIR = Path(__file__).resolve().parents[2] / "data"

DATASET_PATH = Path(os.getenv("ARIMA_DATASET_PATH") or _DATA_DIR / "Quotation_Datasets.csv")
MONTHLY_CATEGORY_PATH = Path(
    os.getenv("ARIMA_MONTHLY_CATEGORY_PATH") or DATASET_PATH.parent / "StreamSync_Monthly_Category.csv"
)

TOP_ITEMS = 10                  # items listed per category in the item-level outlook
ITEM_SHARE_MONTHS = 24          # item shares are taken from the most recent N months of history

UNSPECIFIED_TYPE = "Unspecified"    # only used if a quotation has a blank event_type

# StreamSync bookings store a short event_type (database enum). Each one is matched to the dataset's
# event type with the same meaning, so system bookings join the right forecast instead of an "Other" group.
# "other" comes from the booking form's Webinar and Sports / Esports Broadcast options, which are
# livestreamed events.
SYSTEM_TO_DATASET_TYPE = {
    "corporate": "Corporate Event",
    "conference": "Seminar / Conference",
    "wedding": "Wedding",
    "concert": "Concert / Live Show",
    "birthday": "Birthday / Debut",
    "other": "Livestream / Hybrid Event",
}
SYSTEM_DEFAULT_TYPE = "Livestream / Hybrid Event"

# Dataset event type -> database enum, only for the event_type column of demand_forecasts
# (the full dataset event type is stored in model_params.group).
DATASET_TO_DB_ENUM = {
    "Corporate Event": "corporate",
    "Product Launch": "corporate",
    "Christmas Party": "corporate",
    "Seminar / Conference": "conference",
    "Wedding": "wedding",
    "Concert / Live Show": "concert",
    "Birthday / Debut": "birthday",
}

ALL_LABEL = "All events"

#AIC search grids. The aggregate series gets a wider search; per-type and per-category series are
# smaller and noisier, so a compact grid keeps refits fast.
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
_dataset_cache: dict[str, Any] = {"key": None, "data": None}

# for data loading --------------------------------------------------------------------------------------------------------------
def _month_start(d) -> pd.Timestamp:
    return pd.Timestamp(d).to_period("M").to_timestamp()


def _mtime(path: Path):
    return path.stat().st_mtime if path.exists() else None


def _parse_dates(values: pd.Series) -> pd.Series:
    """Dates are DD/MM/YYYY (the format the monthly summary was built from). Any other format is
    read day-first as a fallback. Blank -> NaT."""
    text = values.astype(str).str.strip()
    parsed = pd.to_datetime(text, format="%d/%m/%Y", errors="coerce")
    other = parsed.isna() & (text != "")
    if other.any():
        parsed[other] = pd.to_datetime(text[other], dayfirst=True, errors="coerce")
    return parsed


def _read_line_items() -> pd.DataFrame:
    """The quotation line items: the first 9 columns (the columns after the blank one are a pivot summary)."""
    raw = pd.read_csv(DATASET_PATH, encoding="utf-8-sig", usecols=range(9), dtype=str, keep_default_na=False)
    raw.columns = [c.strip() for c in raw.columns]
    for col in raw.columns:
        raw[col] = raw[col].str.strip()
    raw = raw[raw["quotation_ref"] != ""].copy()
    raw["date"] = _parse_dates(raw["event_date"])
    raw["month"] = raw["date"].dt.to_period("M").dt.to_timestamp()
    raw["units"] = pd.to_numeric(raw["Quantity_Borrowed"], errors="coerce").fillna(0)
    raw["event_type"] = raw["event_type"].replace("", UNSPECIFIED_TYPE)
    return raw


def _read_monthly_category(line_items: pd.DataFrame) -> tuple[pd.DataFrame, str]:
    """
    Units borrowed and events per equipment category per month, as DataFrame[month, category, units, events].
    The monthly summary file is used for the months it covers; any other month that has dated quotations
    (for example quotations added after the summary was made) is computed from the line items, so every
    quotation is counted. Returns (table, description of the source).
    """
    items = line_items[(line_items["Category"] != "") & line_items["month"].notna()]
    from_items = (
        items.groupby(["month", "Category"])
        .agg(units=("units", "sum"), events=("quotation_ref", "nunique"))
        .reset_index()
        .rename(columns={"Category": "category"})
    )

    if not MONTHLY_CATEGORY_PATH.exists():
        print(f"[arima] {MONTHLY_CATEGORY_PATH.name} not found - equipment totals computed from the quotation line items")
        return from_items, "quotation line items"

    summary = pd.read_csv(MONTHLY_CATEGORY_PATH, encoding="utf-8-sig", dtype=str, keep_default_na=False)
    summary.columns = [c.strip() for c in summary.columns]
    summary = pd.DataFrame({
        "month": pd.to_datetime(summary["month"].str.strip(), format="%Y-%m", errors="coerce"),
        "category": summary["Category"].str.strip(),
        "units": pd.to_numeric(summary["Total_Quantity"], errors="coerce").fillna(0),
        "events": pd.to_numeric(summary["Number_of_Events"], errors="coerce").fillna(0),
    })
    summary = summary[summary["month"].notna() & (summary["category"] != "")]

    covered = set(summary["month"])
    extra = from_items[~from_items["month"].isin(covered)]
    table = pd.concat([summary, extra], ignore_index=True)
    source = f"{MONTHLY_CATEGORY_PATH.name}"
    if len(extra):
        source += f" + {extra['month'].nunique()} month(s) from the quotation line items"
    return table, source


def _name_key(text) -> str:
    """Matching key for equipment names: case, spacing, punctuation and simple plurals are ignored,
    so "HDMI Splitters" and "hdmi splitter" are the same item."""
    words = re.sub(r"[^a-z0-9]+", " ", str(text).lower()).split()
    return " ".join(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in words)


def _clean_name(text) -> str:
    return re.sub(r"\s+", " ", str(text)).strip()


def _item_usage(line_items: pd.DataFrame) -> pd.DataFrame:
    """
    Dated line items with an item name, as DataFrame[month, category, quotation_ref, units, item_name].
    Names that differ only in case, spacing, punctuation or plural ("HDMI Splitter" / "hdmi splitters")
    are one item, shown with its most common spelling in the dataset.
    """
    items = line_items[
        (line_items["Equipment_Name"] != "") & (line_items["Category"] != "") & line_items["month"].notna()
    ].copy()
    items["key"] = items["Equipment_Name"].map(_name_key)
    items = items[items["key"] != ""]
    items["clean"] = items["Equipment_Name"].map(_clean_name)
    spelling = items.groupby(["Category", "key"])["clean"].agg(lambda s: s.value_counts().index[0])
    items["item_name"] = [spelling[(c, k)] for c, k in zip(items["Category"], items["key"])]
    return items.rename(columns={"Category": "category"})[
        ["month", "category", "quotation_ref", "units", "item_name"]
    ].reset_index(drop=True)


def _item_breakdown(usage: pd.DataFrame, category: str, end: pd.Timestamp, peak_units, total_units) -> dict:
    """Top items of one category over the last ITEM_SHARE_MONTHS months, with each item's share of the
    category's units applied to the category's ARIMA unit forecast."""
    win_start = end - pd.DateOffset(months=ITEM_SHARE_MONTHS - 1)
    u = usage[(usage["category"] == category) & (usage["month"] >= win_start) & (usage["month"] <= end)]
    cat_units = float(u["units"].sum())
    grouped = (
        u.groupby("item_name")
        .agg(units=("units", "sum"), events=("quotation_ref", "nunique"))
        .reset_index()
        .sort_values("units", ascending=False)
    )
    grouped = grouped[grouped["units"] > 0]

    def row(r):
        share = r["units"] / cat_units if cat_units else 0.0
        return {
            "name": r["item_name"],
            "units_recent": int(r["units"]),
            "events_recent": int(r["events"]),
            "share_of_category_pct": round(share * 100, 1),
            "avg_units_per_event": round(r["units"] / r["events"], 1) if r["events"] else 0.0,
            "forecast_units_peak": round(peak_units * share, 1) if peak_units is not None else None,
            "forecast_units_total": round(total_units * share, 1) if total_units is not None else None,
        }

    return {
        "item_window": f"{win_start.strftime('%Y-%m')} to {end.strftime('%Y-%m')}",
        "item_events": int(u["quotation_ref"].nunique()),
        "items": [row(r) for _, r in grouped.head(TOP_ITEMS).iterrows()],
    }


def _load_dataset():
    """
    Returns a dict with:
      events            one row per quotation: [quotation_ref, month (NaT if undated), event_type]
      category_share    share of ALL quotations (dated and undated) that used each equipment category
      category_monthly  [month, category, units, events]
      category_upcoming units already quoted per category for each month (dated quotations)
      category_source   where the monthly equipment totals came from
    Cached until either file changes.
    """
    if not DATASET_PATH.exists():
        raise FileNotFoundError(
            f"Quotation dataset not found at {DATASET_PATH}. "
            f"Put {DATASET_PATH.name} in the backend's data/ folder."
        )

    key = (_mtime(DATASET_PATH), _mtime(MONTHLY_CATEGORY_PATH))
    if _dataset_cache["key"] == key:
        return _dataset_cache["data"]

    raw = _read_line_items()

    # One event per quotation. A quotation keeps its first non-blank date and event type.
    quotes = raw.sort_values("date", na_position="last").drop_duplicates("quotation_ref")
    events = quotes[["quotation_ref", "month", "event_type"]].reset_index(drop=True)

    #Share of events that needed each equipment category (for the equipment demand outlook).
    # All quotations count here, including the undated ones.
    per_quote = raw.groupby("quotation_ref")["Category"].apply(lambda s: {c for c in s if c})
    total = len(per_quote)
    categories = sorted({c for cats in per_quote for c in cats})
    category_share = {c: sum(c in cats for cats in per_quote) / total for c in categories} if total else {}

    category_monthly, category_source = _read_monthly_category(raw)

    data = {
        "events": events,
        "category_share": category_share,
        "category_monthly": category_monthly,
        "category_source": category_source,
    }
    data["item_usage"] = _item_usage(raw)
    _dataset_cache.update(key=key, data=data)
    return data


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
                "event_type": SYSTEM_TO_DATASET_TYPE.get(b.get("event_type"), SYSTEM_DEFAULT_TYPE),
            })
    if skipped:
        print(f"[arima] ignored {skipped} booking(s) with an impossible event date - check the bookings table")

    df = pd.DataFrame(successful, columns=["month", "event_type"])
    df["month"] = pd.to_datetime(df["month"])  # keeps a datetime dtype even when there are no rows
    return df


def _gather_inputs():
    data = _load_dataset()
    dataset_events = data["events"]
    system_events = _fetch_system_bookings()
    current_month = _month_start(date.today())

    dated = dataset_events[dataset_events["month"].notna()][["month", "event_type"]]
    undated_count = int(dataset_events["month"].isna().sum())

    #History = months that are already over. Dated quotations and successful bookings in the current
    # or future months are "already booked" and are shown next to the forecast instead.
    combined = pd.concat([
        dated[dated["month"] < current_month],
        system_events[system_events["month"] < current_month],
    ], ignore_index=True)
    upcoming = pd.concat([
        dated[dated["month"] >= current_month],
        system_events[system_events["month"] >= current_month],
    ], ignore_index=True)

    # Every event type found in the data, most common first.
    all_types = pd.concat([dataset_events["event_type"], system_events["event_type"]])
    event_types = all_types.value_counts().index.tolist()

    fingerprint_src = json.dumps({
        "settings": {"history_months": HISTORY_MONTHS, "version": MODEL_VERSION},
        "current": str(current_month.date()),
        "dataset_mtime": _mtime(DATASET_PATH),
        "monthly_category_mtime": _mtime(MONTHLY_CATEGORY_PATH),
        "system" : sorted(f"{m.date()}|{t}" for m, t in zip(system_events["month"], system_events["event_type"]))
    })

    return {
        "combined": combined,
        "upcoming": upcoming,
        "event_types": event_types,
        "category_share": data["category_share"],
        "category_monthly": data["category_monthly"],
        "category_source": data["category_source"],
        "item_usage": data["item_usage"],
        "current_month": current_month,
        "dataset_quotations": int(len(dataset_events)),
        "dataset_history": int((dated["month"] < current_month).sum()),
        "dataset_upcoming": int((dated["month"] >= current_month).sum()),
        "dataset_undated": undated_count,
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
        except ImportError:
            raise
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
    Rolling-origin back-test. Steps further back past empty/zero test windows
    until BACKTEST_ORIGINS valid tests are collected.
    """
    tests = []
    n = len(values)
    k = 0
    while len(tests) < BACKTEST_ORIGINS:
        cut = n - horizon - k * spacing
        k += 1
        if cut < min_train:
            break
        actual = values[cut:cut + horizon]
        if not (actual > 0).any():
            continue
        try:
            pred = np.clip(np.asarray(predict(values[:cut], horizon), float), 0, None)
        except Exception:
            continue
        mape = _mape(actual, pred)
        if mape is not None:
            tests.append({"train_size": int(cut), "mape": round(mape, 2),
                          "actual": [int(a) for a in actual], "predicted": [int(round(x)) for x in pred]})
    if not tests:
        return None, []
    tests.reverse()  # oldest cut-off first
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



def _forecast_series(y: pd.Series, grid, upcoming_counts: dict, group: str, label: str, metric: str = "bookings"):
    values = y.to_numpy()
    try:
        aic, order, seasonal, res = _auto_arima(values, grid)
    except RuntimeError:
        # A very sparse series (e.g. an event type with only one or two dated quotations) can be
        # impossible to fit. It is still shown, with its historical monthly average as the forecast.
        return _average_series(y, upcoming_counts, group, label, metric)

    fc = res.get_forecast(steps=HORIZON)
    mean = np.clip(np.asarray(fc.predicted_mean, float), 0, None)
    ci = np.clip(np.asarray(fc.conf_int(alpha=INTERVAL_ALPHA), float), 0, None)

    # Rolling back-test with the chosen configuration, refitted at each cut-off
    min_m_train = min(2 * SEASON, max(6, len(values) - HORIZON))
    mape, tests = _rolling_backtest(
    values, HORIZON, MONTHLY_ORIGIN_SPACING, min_train=min_m_train,
    predict=lambda train, h: _fit(train, order, seasonal).forecast(steps=h),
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
        "metric": metric,
        "group": group,
        "label": label,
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


def _average_series(y: pd.Series, upcoming_counts: dict, group: str, label: str, metric: str):
    """Fallback for a series ARIMA cannot fit: the historical monthly average, with a 0..max range."""
    values = y.to_numpy()
    avg = float(y.mean()) if len(y) else 0.0
    min_m_train = min(2 * SEASON, max(6, len(values) - HORIZON))
    mape, tests = (
    _rolling_backtest(
        values, HORIZON, MONTHLY_ORIGIN_SPACING, min_train=min_m_train,
        predict=lambda train, h: [float(np.mean(train))] * h,
    )
    if len(values) > HORIZON else (None, [])
)
    future_idx = pd.date_range(y.index[-1] + pd.offsets.MonthBegin(1), periods=HORIZON, freq="MS")
    forecast = [{
        "period": m.strftime("%Y-%m"),
        "predicted": int(round(avg)),
        "lower": 0,
        "upper": int(np.ceil(y.max())) if len(y) else 0,
        "booked": int(upcoming_counts.get(m.strftime("%Y-%m"), 0)),
    } for m in future_idx]
    return {
        "metric": metric,
        "group": group,
        "label": label,
        "granularity": "month",
        "model": {"order": None, "seasonal_order": None, "aic": None,
                  "name": "Historical average (too few dated events for ARIMA)"},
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


def _forecast_equipment(category_monthly: pd.DataFrame, start, end, current_month) -> list:
    """
    One ARIMA model per equipment category on the monthly units borrowed (StreamSync_Monthly_Category).
    Units already quoted for the current and future months are reported as "booked".
    """
    results = []
    for category in sorted(category_monthly["category"].unique()):
        rows = category_monthly[category_monthly["category"] == category]
        past = rows[rows["month"] < current_month]
        y = past.groupby("month")["units"].sum().reindex(pd.date_range(start, end, freq="MS"), fill_value=0).astype(float)
        upcoming = rows[rows["month"] >= current_month]
        booked = {m.strftime("%Y-%m"): int(u) for m, u in upcoming.groupby("month")["units"].sum().items()}
        print(f"[arima] fitting equipment units - {category}...")
        try:
            s = _forecast_series(y, GRID_TYPE, booked, category, category, metric="units")
        except Exception as exc:
            print(f"[arima] equipment {category} skipped: {exc}")
            continue
        events = past["events"].sum()
        s["avg_units_per_event"] = round(float(past["units"].sum() / events), 1) if events else 0.0
        results.append(s)
    return results



def _model_name(order, seasonal):
    name = f"ARIMA({order[0]},{order[1]},{order[2]})"
    if seasonal[3]:
        name += f"({seasonal[0]},{seasonal[1]},{seasonal[2]})[{seasonal[3]}]"
    return name


# ----------------------------------------------------------------------------------------------------------------------

def _month_label(period: str) -> str:
    return datetime.strptime(period, "%Y-%m").strftime("%b %Y")


def _build_insights(all_series, type_series, category_share, equipment_series):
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
    if recent_avg > 0 and peak["predicted"] > recent_avg * 1.2:
        insights.append(
            f"Peak rental period: {_month_label(peak['period'])} is expected to run "
            f"{(peak['predicted'] / recent_avg - 1) * 100:.0f}% above the 12-month average "
            f"({recent_avg:.1f} events/month). Schedule maintenance and staff leave before then."
        )

    if booked:
        insights.append(f"{booked} event(s) are already booked for this period (StreamSync bookings and dated quotations).")

    ranked = sorted(
        ((s["label"], sum(f["predicted"] for f in s["forecast"])) for s in type_series),
        key=lambda x: x[1], reverse=True,
    )

    if ranked and ranked[0][1] > 0:
        top = ", ".join(f"{name} (~{n})" for name, n in ranked[:2] if n > 0)
        insights.append(f"Highest expected demand by event type: {top}.")

    units_by_cat = {s["group"]: s for s in equipment_series}
    equipment = []
    for c, share in sorted(category_share.items(), key=lambda x: x[1], reverse=True):
        item = {"category": c, "share": round(share * 100, 1),
                "expected_events_peak": int(round(peak["predicted"] * share)),
                "expected_events_total": int(round(total * share))}
        s = units_by_cat.get(c)
        if s:
            peak_units = next((f for f in s["forecast"] if f["period"] == peak["period"]), s["forecast"][0])
            item.update({
                "units_forecast_peak": peak_units["predicted"],
                "units_lower_peak": peak_units["lower"],
                "units_upper_peak": peak_units["upper"],
                "units_forecast_total": sum(f["predicted"] for f in s["forecast"]),
                "units_booked_total": sum(f["booked"] for f in s["forecast"]),
                "avg_units_per_event": s.get("avg_units_per_event"),
                "units_model": s["model"]["name"],
                "units_mape": s["accuracy"]["mape"],
            })
        equipment.append(item)

    if equipment:
        e = equipment[0]
        text = (f"Equipment demand: {e['category']} is needed in {e['share']:.0f}% of events, "
                f"so expect ~{e['expected_events_peak']} {e['category']} jobs in {_month_label(peak['period'])}")
        if "units_forecast_peak" in e:
            text += f" (about {e['units_forecast_peak']} units borrowed)"
        insights.append(text + ".")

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

    monthly_all = _monthly_series(combined, start, end)
    print(f"[arima] fitting {len(monthly_all)} months of history - all events...")
    all_series = _forecast_series(monthly_all, GRID_ALL, upcoming_all, "all", ALL_LABEL)
    try:
        all_series["quarterly"] = _forecast_quarterly(monthly_all, upcoming_all)
    except Exception as exc:
        print(f"[arima] quarterly model skipped: {exc}")
        all_series["quarterly"] = None

    # Every event type in the data gets its own forecast (no minimum, no "Other" group).
    type_series = []
    for g in inputs["event_types"]:
        y = _monthly_series(combined[combined["event_type"] == g], start, end)
        booked = _counts_by_period(upcoming[upcoming["event_type"] == g])
        print(f"[arima] fitting {g}...")
        try:
            type_series.append(_forecast_series(y, GRID_TYPE, booked, g, g))
        except Exception as exc:
            print(f"[arima] {g}: ARIMA failed ({exc}) - showing its historical average instead")
            type_series.append(_average_series(y, booked, g, g, "bookings"))

    equipment_series = _forecast_equipment(inputs["category_monthly"], start, end, inputs["current_month"])

    headline, insights, equipment, summary = _build_insights(
        all_series, type_series, inputs["category_share"], equipment_series)
    # Item-level outlook per category (opened by clicking a category card on the dashboard)
    for item in equipment:
        item.update(_item_breakdown(inputs["item_usage"], item["category"], end,
                                    item.get("units_forecast_peak"), item.get("units_forecast_total")))
    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "headline": headline,
        "insights": insights,
        "summary": summary,
        "equipment_outlook": equipment,
        "equipment_series": equipment_series,
        "accuracy": _accuracy_summary(all_series),
        "sources": {
            # dataset_events = dated quotations used as training history (shown in Model Details)
            "dataset_events": inputs["dataset_history"],
            "dataset_quotations": inputs["dataset_quotations"],
            "dataset_upcoming": inputs["dataset_upcoming"],
            "dataset_undated": inputs["dataset_undated"],
            "system_events": inputs["system_count"],
            "event_types": len(inputs["event_types"]),
            "equipment_source": inputs["category_source"],
            "history_start": start.strftime("%Y-%m"),
            "history_end": end.strftime("%Y-%m"),
            "rule": (
                f"All {inputs['dataset_quotations']} dataset quotations are used: "
                f"{inputs['dataset_history']} dated in past months train the model, "
                f"{inputs['dataset_upcoming']} dated in upcoming months count as already booked, and "
                f"{inputs['dataset_undated']} without an event date count toward the equipment shares. "
                "Plus StreamSync bookings that are completed, or approved with a verified downpayment."
            ),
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
                    # the column is the database enum; the full dataset event type is in model_params.group
                    "event_type": None if s["group"] == "all" else DATASET_TO_DB_ENUM.get(s["group"], "other"),
                    "predicted_bookings": f["predicted"],
                    "confidence_score": s["accuracy"]["confidence"] if s["accuracy"]["confidence"] is not None else 0,
                    "model_params": {**s["model"], "group": s["group"], "mape": s["accuracy"]["mape"],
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