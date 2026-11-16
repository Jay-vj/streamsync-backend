"""
Admin reports (revision 6). One endpoint per report, each filterable by period:

  GET /reports/{report}?period=quarterly&year=2026&quarter=3
  GET /reports/{report}?period=yearly&year=2025
  GET /reports/{report}?period=current_year
  GET /reports/{report}?period=custom&start=2026-01-01&end=2026-06-30

  GET /reports/{report}/export?format=pdf|xlsx|csv&<same period params>

Reports: sales-billing, equipment-condition, frequently-damaged,
         most-demanded, busiest-months
"""
import calendar
import csv
import io
import datetime as dt
import re
import traceback
from typing import Callable, Dict, List, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.config import supabase
from app.dependencies.auth import get_current_user
from app.utils.inventory import FREQUENT_DAMAGE_THRESHOLD, availability_info

router = APIRouter(prefix="/reports", tags=["reports"])

PHT = dt.timezone(dt.timedelta(hours=8))
NOT_A_SALE = {"pending", "declined", "cancelled", "canceled", "rejected", "expired"}
CANCELLED = {"cancelled", "canceled"}


# ---------------------------------------------------------------- helpers

def _require_admin(user: dict) -> None:
    if (user.get("role") or "").lower() != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")


def _today() -> dt.date:
    return dt.datetime.now(PHT).date()


def _fetch(table: str, columns: str, apply: Optional[Callable] = None) -> List[dict]:
    """All rows (Supabase returns at most 1000 per request, so page through)."""
    out: List[dict] = []
    start = 0
    while True:
        q = supabase.table(table).select(columns)
        if apply:
            q = apply(q)
        batch = q.range(start, start + 999).execute().data or []
        out.extend(batch)
        if len(batch) < 1000:
            return out
        start += 1000


def _period(period: str, year: Optional[int], quarter: Optional[int],
            start: Optional[dt.date], end: Optional[dt.date]) -> tuple:
    """(start_date, end_date_inclusive, label)"""
    today = _today()
    year = year or today.year
    if period == "quarterly":
        q = quarter or (today.month - 1) // 3 + 1
        if q not in (1, 2, 3, 4):
            raise HTTPException(status_code=400, detail="quarter must be 1-4")
        s = dt.date(year, 3 * (q - 1) + 1, 1)
        last_month = 3 * q
        e = dt.date(year, last_month, calendar.monthrange(year, last_month)[1])
        return s, e, f"Q{q} {year} ({s:%b %d} - {e:%b %d, %Y})"
    if period == "yearly":
        return dt.date(year, 1, 1), dt.date(year, 12, 31), f"Year {year}"
    if period == "current_year":
        return dt.date(today.year, 1, 1), today, f"{today.year} to date (Jan 01 - {today:%b %d, %Y})"
    if period == "custom":
        if not start or not end:
            raise HTTPException(status_code=400, detail="A custom range needs start and end dates")
        if end < start:
            raise HTTPException(status_code=400, detail="The end date is before the start date")
        return start, end, f"{start:%b %d, %Y} - {end:%b %d, %Y}"
    raise HTTPException(status_code=400, detail="period must be quarterly, yearly, current_year or custom")


def _in_range(value, s: dt.date, e: dt.date) -> bool:
    if not value:
        return False
    d = str(value)[:10]
    return s.isoformat() <= d <= e.isoformat()


def _ts_range(s: dt.date, e: dt.date) -> tuple:
    """ISO timestamps covering whole Philippine days s..e."""
    start = dt.datetime.combine(s, dt.time.min, tzinfo=PHT)
    end = dt.datetime.combine(e + dt.timedelta(days=1), dt.time.min, tzinfo=PHT)
    return start.isoformat(), end.isoformat()


def _paid_state(p: dict) -> bool:
    return p.get("proof_status") == "verified" or str(p.get("status") or "").lower() in ("paid", "verified")


def _names(ids) -> Dict[str, str]:
    ids = [i for i in {*ids} if i]
    if not ids:
        return {}
    rows = supabase.table("users").select("id, name").in_("id", ids).execute().data or []
    return {u["id"]: u.get("name") or "Unknown" for u in rows}


def _equipment() -> List[dict]:
    return _fetch(
        "equipment",
        "id, name, total_quantity, available_quantity, damaged_qty, under_repair_qty, lost_qty, "
        "last_maintained_at, equipment_categories(name)",
    )


def _report(title: str, label: str, columns: list, rows: list, summary: list, notes: str = "") -> dict:
    return {"title": title, "period_label": label, "columns": columns, "rows": rows,
            "summary": summary, "notes": notes, "generated_at": dt.datetime.now(PHT).strftime("%Y-%m-%d %H:%M PHT")}


def C(key, label, kind="text"):
    return {"key": key, "label": label, "type": kind}


# ---------------------------------------------------------------- the reports

def sales_billing(s: dt.date, e: dt.date, label: str) -> dict:
    """Every billable booking whose event falls in the period, with what was collected."""
    bookings = [
        b for b in _fetch("bookings", "id, client_id, event_name, event_date, status, total_amount, created_at")
        if _in_range(b.get("event_date"), s, e) and str(b.get("status") or "").lower() not in NOT_A_SALE
    ]
    ids = [b["id"] for b in bookings]
    pays: Dict[int, list] = {}
    if ids:
        for i in range(0, len(ids), 200):
            for p in supabase.table("payments").select("booking_id, amount_paid, proof_status, status, paid_at") \
                    .in_("booking_id", ids[i:i + 200]).execute().data or []:
                pays.setdefault(p["booking_id"], []).append(p)
    names = _names(b.get("client_id") for b in bookings)

    rows = []
    for b in sorted(bookings, key=lambda x: str(x.get("event_date"))):
        total = float(b.get("total_amount") or 0)
        paid = sum(float(p.get("amount_paid") or 0) for p in pays.get(b["id"], []) if _paid_state(p))
        balance = max(0.0, total - paid)
        rows.append({
            "invoice": f"INV-{str(b.get('created_at') or '')[:4]}-{int(b['id']):03d}",
            "event_date": str(b.get("event_date"))[:10],
            "client": names.get(b.get("client_id"), "Unknown"),
            "event": b.get("event_name") or "",
            "status": str(b.get("status") or "").title(),
            "billed": round(total, 2),
            "collected": round(paid, 2),
            "balance": round(balance, 2),
            "payment_status": "Paid" if total > 0 and balance == 0 else ("Partial" if paid > 0 else "Unpaid"),
        })

    # Cash actually received during the period (by payment date), regardless of event date.
    t0, t1 = _ts_range(s, e)
    received = sum(
        float(p.get("amount_paid") or 0)
        for p in _fetch("payments", "amount_paid, proof_status, status, paid_at",
                        lambda q: q.gte("paid_at", t0).lt("paid_at", t1))
        if _paid_state(p)
    )
    billed = sum(r["billed"] for r in rows)
    collected = sum(r["collected"] for r in rows)
    return _report(
        "Sales and Billing Report", label,
        [C("invoice", "Invoice"), C("event_date", "Event date"), C("client", "Client"), C("event", "Event"),
         C("status", "Booking status"), C("billed", "Billed", "money"), C("collected", "Collected", "money"),
         C("balance", "Balance", "money"), C("payment_status", "Payment")],
        rows,
        [
            {"label": "Bookings", "value": len(rows), "type": "number"},
            {"label": "Total billed", "value": round(billed, 2), "type": "money"},
            {"label": "Collected on these bookings", "value": round(collected, 2), "type": "money"},
            {"label": "Outstanding balance", "value": round(billed - collected, 2), "type": "money"},
            {"label": "Cash received in period", "value": round(received, 2), "type": "money"},
            {"label": "Collection rate", "value": f"{collected / billed * 100:.1f}%" if billed else "-", "type": "text"},
        ],
        "Billed and collected use bookings whose EVENT date is in the period. "
        "'Cash received in period' counts verified payments by PAYMENT date.",
    )


def equipment_condition(s: dt.date, e: dt.date, label: str) -> dict:
    """Current stock status per item, plus damage reports and inspections in the period."""
    t0, t1 = _ts_range(s, e)
    maint = _fetch("maintenance_logs", "equipment_id, quantity, status, reported_at",
                   lambda q: q.gte("reported_at", t0).lt("reported_at", t1))
    conds = _fetch("equipment_condition_logs", "equipment_id, condition, created_at",
                   lambda q: q.gte("created_at", t0).lt("created_at", t1).order("created_at", desc=True))
    lost = _fetch("equipment_lost_logs", "equipment_id, quantity, lost_date",
                  lambda q: q.gte("lost_date", s.isoformat()).lte("lost_date", e.isoformat()))

    dmg: Dict[int, int] = {}
    for m in maint:
        dmg[m["equipment_id"]] = dmg.get(m["equipment_id"], 0) + int(m.get("quantity") or 1)
    lost_n: Dict[int, int] = {}
    for l in lost:
        lost_n[l["equipment_id"]] = lost_n.get(l["equipment_id"], 0) + int(l.get("quantity") or 1)
    last_cond: Dict[int, str] = {}
    poor: Dict[int, int] = {}
    for c in conds:
        last_cond.setdefault(c["equipment_id"], str(c.get("condition") or "").title())
        if str(c.get("condition") or "").lower() == "poor":
            poor[c["equipment_id"]] = poor.get(c["equipment_id"], 0) + 1

    rows = []
    for eq in sorted(_equipment(), key=lambda x: x["name"]):
        info = availability_info(eq)
        rows.append({
            "equipment": eq["name"],
            "category": (eq.get("equipment_categories") or {}).get("name") or "-",
            "total": int(eq.get("total_quantity") or 0),
            "usable": info["usable_quantity"],
            "damaged": int(eq.get("damaged_qty") or 0),
            "under_repair": int(eq.get("under_repair_qty") or 0),
            "lost": int(eq.get("lost_qty") or 0),
            "status": info["availability_status"],
            "damage_reports": dmg.get(eq["id"], 0),
            "poor_inspections": poor.get(eq["id"], 0),
            "lost_in_period": lost_n.get(eq["id"], 0),
            "last_condition": last_cond.get(eq["id"], "-"),
            "last_maintained": str(eq.get("last_maintained_at") or "-")[:10],
        })
    return _report(
        "Equipment Condition Report", label,
        [C("equipment", "Equipment"), C("category", "Category"), C("total", "Total", "number"),
         C("usable", "Usable", "number"), C("damaged", "Damaged", "number"),
         C("under_repair", "Under repair", "number"), C("lost", "Lost", "number"), C("status", "Status"),
         C("damage_reports", "Damage reports*", "number"), C("poor_inspections", "Poor inspections*", "number"),
         C("lost_in_period", "Lost reports*", "number"), C("last_condition", "Last condition*"),
         C("last_maintained", "Last maintained")],
        rows,
        [
            {"label": "Items", "value": len(rows), "type": "number"},
            {"label": "Units owned", "value": sum(r["total"] for r in rows), "type": "number"},
            {"label": "Units unavailable now", "value": sum(r["damaged"] + r["under_repair"] + r["lost"] for r in rows), "type": "number"},
            {"label": "Damage reports in period", "value": sum(r["damage_reports"] for r in rows), "type": "number"},
            {"label": "Units reported lost in period", "value": sum(r["lost_in_period"] for r in rows), "type": "number"},
        ],
        "Stock columns show the current status. Columns marked * count only entries within the period.",
    )


def frequently_damaged(s: dt.date, e: dt.date, label: str) -> dict:
    """Items ranked by damage reports (each maintenance log is one damage record)."""
    t0, t1 = _ts_range(s, e)
    maint = _fetch("maintenance_logs", "equipment_id, quantity, issue_description, reported_at",
                   lambda q: q.gte("reported_at", t0).lt("reported_at", t1).order("reported_at", desc=True))
    by_eq: Dict[int, dict] = {}
    for m in maint:
        d = by_eq.setdefault(m["equipment_id"], {"reports": 0, "units": 0, "last": None, "issue": ""})
        d["reports"] += 1
        d["units"] += int(m.get("quantity") or 1)
        if not d["last"]:
            d["last"] = str(m.get("reported_at") or "")[:10]
            d["issue"] = (m.get("issue_description") or "")[:120]
    eqs = {x["id"]: x for x in _equipment()}
    rows = []
    for eid, d in sorted(by_eq.items(), key=lambda kv: (-kv[1]["units"], -kv[1]["reports"])):
        eq = eqs.get(eid, {"name": f"Equipment #{eid}", "total_quantity": 0})
        total = int(eq.get("total_quantity") or 0)
        rows.append({
            "rank": len(rows) + 1,
            "equipment": eq["name"],
            "reports": d["reports"],
            "damaged_units": d["units"],
            "damage_rate": f"{d['units'] / total * 100:.0f}%" if total else "-",
            "flag": "FREQUENTLY DAMAGED" if d["units"] >= FREQUENT_DAMAGE_THRESHOLD else "",
            "last_report": d["last"],
            "last_issue": d["issue"],
        })
    flagged = sum(1 for r in rows if r["flag"])
    return _report(
        "Frequently Damaged Equipment", label,
        [C("rank", "#", "number"), C("equipment", "Equipment"), C("reports", "Reports", "number"),
         C("damaged_units", "Damaged units", "number"), C("damage_rate", "Units damaged vs owned"),
         C("flag", "Flag"), C("last_report", "Last report"), C("last_issue", "Last issue")],
        rows,
        [
            {"label": "Damage reports", "value": len(maint), "type": "number"},
            {"label": "Items with damage", "value": len(rows), "type": "number"},
            {"label": f"Flagged (>= {FREQUENT_DAMAGE_THRESHOLD} damaged units)", "value": flagged, "type": "number"},
        ],
        f"An item is flagged when {FREQUENT_DAMAGE_THRESHOLD} or more units were reported damaged in the period. "
        f"The Inventory badge uses the same threshold over the last 12 months.",
    )


def _booking_lines(s: dt.date, e: dt.date) -> List[dict]:
    rows = _fetch(
        "booking_equipment",
        "quantity, equipment_id, equipment(name), bookings!inner(id, event_date, status)",
        lambda q: q.gte("bookings.event_date", s.isoformat()).lte("bookings.event_date", e.isoformat()),
    )
    return [r for r in rows if str((r.get("bookings") or {}).get("status") or "").lower() not in CANCELLED | {"declined"}]


def most_demanded(s: dt.date, e: dt.date, label: str) -> dict:
    lines = _booking_lines(s, e)
    by_eq: Dict[int, dict] = {}
    for r in lines:
        d = by_eq.setdefault(r["equipment_id"], {"name": (r.get("equipment") or {}).get("name") or "?",
                                                 "units": 0, "bookings": set()})
        d["units"] += int(r.get("quantity") or 1)
        d["bookings"].add(r["bookings"]["id"])
    total_bookings = len({r["bookings"]["id"] for r in lines})
    eqs = {x["id"]: x for x in _equipment()}
    rows = []
    for eid, d in sorted(by_eq.items(), key=lambda kv: (-len(kv[1]["bookings"]), -kv[1]["units"])):
        rows.append({
            "rank": len(rows) + 1,
            "equipment": d["name"],
            "bookings": len(d["bookings"]),
            "units_requested": d["units"],
            "share": f"{len(d['bookings']) / total_bookings * 100:.0f}%" if total_bookings else "-",
            "owned": int((eqs.get(eid) or {}).get("total_quantity") or 0),
        })
    return _report(
        "Most-Demanded Equipment", label,
        [C("rank", "#", "number"), C("equipment", "Equipment"), C("bookings", "Bookings", "number"),
         C("units_requested", "Units requested", "number"), C("share", "% of bookings"),
         C("owned", "Units owned", "number")],
        rows,
        [
            {"label": "Bookings with equipment", "value": total_bookings, "type": "number"},
            {"label": "Different items requested", "value": len(rows), "type": "number"},
            {"label": "Top item", "value": rows[0]["equipment"] if rows else "-", "type": "text"},
        ],
        "Counts pending, approved, ongoing and completed bookings whose event date is in the period.",
    )


def busiest_months(s: dt.date, e: dt.date, label: str) -> dict:
    bookings = [
        b for b in _fetch("bookings", "id, event_date, status, total_amount")
        if _in_range(b.get("event_date"), s, e)
    ]
    months: Dict[str, dict] = {}
    # Every month in the range appears, even with zero bookings.
    cur = dt.date(s.year, s.month, 1)
    while cur <= e:
        months[cur.strftime("%Y-%m")] = {"bookings": 0, "confirmed": 0, "cancelled": 0, "value": 0.0}
        cur = dt.date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)
    for b in bookings:
        key = str(b["event_date"])[:7]
        m = months.setdefault(key, {"bookings": 0, "confirmed": 0, "cancelled": 0, "value": 0.0})
        st = str(b.get("status") or "").lower()
        if st in CANCELLED or st == "declined":
            m["cancelled"] += 1
            continue
        m["bookings"] += 1
        if st not in ("pending",):
            m["confirmed"] += 1
            m["value"] += float(b.get("total_amount") or 0)
    ranked = sorted(months.items(), key=lambda kv: -kv[1]["bookings"])
    rank_of = {k: i + 1 for i, (k, v) in enumerate(ranked) if v["bookings"] > 0}
    rows = [
        {
            "month": dt.datetime.strptime(k, "%Y-%m").strftime("%B %Y"),
            "bookings": v["bookings"],
            "confirmed": v["confirmed"],
            "cancelled_declined": v["cancelled"],
            "booking_value": round(v["value"], 2),
            "rank": rank_of.get(k, "-"),
        }
        for k, v in sorted(months.items())
    ]
    busiest = ranked[0] if ranked and ranked[0][1]["bookings"] > 0 else None
    return _report(
        "Busiest Booking Months", label,
        [C("month", "Month"), C("bookings", "Bookings", "number"), C("confirmed", "Confirmed", "number"),
         C("cancelled_declined", "Cancelled / declined", "number"),
         C("booking_value", "Confirmed value", "money"), C("rank", "Rank")],
        rows,
        [
            {"label": "Bookings in period", "value": sum(r["bookings"] for r in rows), "type": "number"},
            {"label": "Busiest month",
             "value": dt.datetime.strptime(busiest[0], "%Y-%m").strftime("%B %Y") if busiest else "-", "type": "text"},
            {"label": "Average per month",
             "value": round(sum(r["bookings"] for r in rows) / max(1, len(rows)), 1), "type": "number"},
        ],
        "Bookings are counted by event date; cancelled and declined requests are shown separately.",
    )


REPORTS = {
    "sales-billing": sales_billing,
    "equipment-condition": equipment_condition,
    "frequently-damaged": frequently_damaged,
    "most-demanded": most_demanded,
    "busiest-months": busiest_months,
}


def _build(report: str, period: str, year, quarter, start, end) -> dict:
    fn = REPORTS.get(report)
    if not fn:
        raise HTTPException(status_code=404, detail=f"Unknown report. Use one of: {', '.join(REPORTS)}")
    s, e, label = _period(period, year, quarter, start, end)
    try:
        return fn(s, e, label)
    except HTTPException:
        raise
    except Exception as ex:  # noqa: BLE001
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Could not build the report: {ex}")


@router.get("")
def list_reports(user=Depends(get_current_user)):
    _require_admin(user)
    return [{"id": k, "title": v.__doc__.strip().split("\n")[0] if v.__doc__ else k} for k, v in REPORTS.items()]


# ---------------------------------------------------------------- export

def _cell(value, kind: str) -> str:
    if kind == "money":
        try:
            return f"PHP {float(value):,.2f}"
        except (TypeError, ValueError):
            return str(value)
    return "" if value is None else str(value)


def _csv(rep: dict) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([rep["title"]])
    w.writerow([f"Period: {rep['period_label']}"])
    w.writerow([])
    w.writerow([c["label"] for c in rep["columns"]])
    for r in rep["rows"]:
        w.writerow([r.get(c["key"], "") for c in rep["columns"]])
    w.writerow([])
    for sm in rep["summary"]:
        w.writerow([sm["label"], sm["value"]])
    return buf.getvalue().encode("utf-8-sig")   # BOM so Excel opens it in UTF-8


def _xlsx(rep: dict) -> bytes:
    from openpyxl import Workbook  # noqa: PLC0415
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side  # noqa: PLC0415
    from openpyxl.utils import get_column_letter  # noqa: PLC0415
    from openpyxl.worksheet.properties import PageSetupProperties  # noqa: PLC0415

    money_fmt = '"₱"#,##0.00'
    red, ink, soft = "DC2626", "111111", "F6F6F8"
    thin = Side(style="thin", color="E1E1E6")
    cols = rep["columns"]
    n = len(cols)

    wb = Workbook()
    ws = wb.active
    ws.title = re.sub(r"[\\/*?:\[\]]", "-", rep["title"])[:31]
    ws.sheet_view.showGridLines = False

    # Letterhead
    ws["A1"] = "LIVESTREAM MANILA"
    ws["A1"].font = Font(bold=True, size=16, color=ink)
    ws["A2"] = "Livestream · Projector · Lights & Sounds Rental  |  444 Sta. Felicia St., Culiat, Quezon City  |  deiriogeneth@gmail.com"
    ws["A2"].font = Font(size=9, color="78787F")
    ws["A4"] = rep["title"]
    ws["A4"].font = Font(bold=True, size=13, color=red)
    ws["A5"] = f"Period: {rep['period_label']}    Generated: {rep['generated_at']}"
    ws["A5"].font = Font(size=9, color="78787F")
    for r in (1, 2, 4, 5):
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=max(n, 4))

    # Summary as label / value pairs
    row = 7
    if rep["summary"]:
        for sm in rep["summary"]:
            ws.cell(row=row, column=1, value=sm["label"]).font = Font(size=9, color="78787F")
            c = ws.cell(row=row, column=2, value=sm["value"])
            c.font = Font(bold=True, size=10, color=ink)
            if sm.get("type") == "money":
                c.number_format = money_fmt
            c.alignment = Alignment(horizontal="left")
            row += 1
        row += 1

    head = row
    for i, c in enumerate(cols, start=1):
        cell = ws.cell(row=head, column=i, value=c["label"])
        cell.font = Font(bold=True, color="FFFFFF", size=9)
        cell.fill = PatternFill("solid", fgColor=ink)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.row_dimensions[head].height = 22
    for ri, r in enumerate(rep["rows"], start=head + 1):
        for ci, c in enumerate(cols, start=1):
            cell = ws.cell(row=ri, column=ci, value=r.get(c["key"], ""))
            cell.border = Border(bottom=thin)
            cell.font = Font(size=9, bold=(ci == 1))
            if (ri - head) % 2 == 0:
                cell.fill = PatternFill("solid", fgColor=soft)
            if c["type"] == "money":
                cell.number_format = money_fmt
            if c["type"] in ("money", "number"):
                cell.alignment = Alignment(horizontal="right")
    last = head + len(rep["rows"])
    if rep.get("notes"):
        note = ws.cell(row=last + 2, column=1, value=rep["notes"])
        note.font = Font(italic=True, size=8, color="78787F")
    for i, c in enumerate(cols, start=1):
        width = max([len(str(c["label"]))] + [len(_cell(r.get(c["key"]), c["type"])) for r in rep["rows"][:200]])
        ws.column_dimensions[get_column_letter(i)].width = min(45, max(11, width + 3))
    ws.column_dimensions["A"].width = max(ws.column_dimensions["A"].width or 0, 26)
    ws.freeze_panes = ws.cell(row=head + 1, column=1)
    if rep["rows"]:
        ws.auto_filter.ref = f"A{head}:{get_column_letter(n)}{last}"
    ws.page_setup.orientation = "landscape" if n > 6 else "portrait"
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _pdf(rep: dict) -> bytes:
    """Branded report: letterhead, period, KPI boxes, table, notes, page numbers."""
    from app.services.pdf_brand import MUTED, BrandPDF, peso  # noqa: PLC0415

    cols = rep["columns"]
    pdf = BrandPDF(rep["title"], rep["period_label"], orientation="L" if len(cols) > 6 else "P")
    pdf.add_page()
    W = pdf.content_w

    pdf.font("X", 16, (17, 17, 17))
    pdf.cell(0, 8, pdf.txt(rep["title"]))
    pdf.ln(8.5)
    pdf.font("", 8.4, MUTED)
    pdf.cell(0, 4.6, pdf.txt(f"Period: {rep['period_label']}   ·   Generated {rep['generated_at']}"))
    pdf.ln(8)

    def fmt(value, kind):
        if kind == "money":
            return peso(value)
        if kind == "number" and isinstance(value, (int, float)):
            return f"{value:,}" if isinstance(value, int) else f"{value:,.1f}"
        return "" if value is None else str(value)

    if rep["summary"]:
        per_row = max(1, min(4 if len(cols) <= 6 else 6, len(rep["summary"])))
        pdf.stat_boxes([(sm["label"], fmt(sm["value"], sm.get("type", "text"))) for sm in rep["summary"]],
                       per_row=per_row)

    # Column widths in proportion to their content, then scaled to the page
    sample = rep["rows"][:150]
    lens = []
    for c in cols:
        longest = max([len(c["label"])] + [len(fmt(r.get(c["key"]), c["type"])) for r in sample])
        lens.append(min(max(longest, 5), 38))
    widths = [W * n / sum(lens) for n in lens]
    aligns = ["R" if c["type"] in ("money", "number") else "L" for c in cols]
    pdf.table(
        [c["label"] for c in cols],
        [[fmt(r.get(c["key"]), c["type"]) for c in cols] for r in rep["rows"]],
        widths=widths,
        aligns=aligns,
        font_size=7.6 if len(cols) > 6 else 8.2,
        row_h=6.6,
    )
    if rep.get("notes"):
        pdf.ln(3)
        pdf.font("I", 7.4, MUTED)
        pdf.multi_cell(W, 3.8, pdf.txt(rep["notes"]), align="L")
    return bytes(pdf.output())


EXPORTERS = {
    "csv": (_csv, "text/csv; charset=utf-8", "csv"),
    "xlsx": (_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx"),
    "pdf": (_pdf, "application/pdf", "pdf"),
}


def _export_response(rep: dict, fmt: str, filename: str) -> Response:
    """Build the file. Any failure becomes a readable JSON error (never a bare 500)."""
    fn, media, _ = EXPORTERS[fmt]
    try:
        content = fn(rep)
    except ImportError as ex:
        traceback.print_exc()
        raise HTTPException(
            status_code=500,
            detail=f"Missing Python package for {fmt.upper()} export: {ex.name or ex}. "
                   f"Install it with pip, then restart the server.",
        )
    except Exception as ex:  # noqa: BLE001
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Could not build the {fmt.upper()} file: {ex}")
    return Response(
        content=content,
        media_type=media,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Access-Control-Expose-Headers": "Content-Disposition",
        },
    )


class ExportColumn(BaseModel):
    key: str
    label: str
    type: str = "text"   # text | number | money


class ExportSummary(BaseModel):
    label: str
    value: Union[float, int, str, None] = None
    type: str = "text"


class ExportTableBody(BaseModel):
    title: str = Field(..., max_length=120)
    subtitle: str = Field("", max_length=200)
    columns: List[ExportColumn] = Field(..., min_length=1, max_length=20)
    rows: List[dict] = Field(default_factory=list, max_length=5000)
    summary: List[ExportSummary] = Field(default_factory=list, max_length=8)
    notes: str = Field("", max_length=600)
    format: str = "pdf"


@router.post("/export-table")
def export_table(body: ExportTableBody, user=Depends(get_current_user)):
    """Turn any table on an admin page (Billing, Analytics...) into a branded PDF, Excel or CSV."""
    _require_admin(user)
    if body.format not in EXPORTERS:
        raise HTTPException(status_code=400, detail="format must be pdf, xlsx or csv")
    rep = _report(
        body.title,
        body.subtitle or dt.datetime.now(PHT).strftime("As of %B %d, %Y"),
        [c.model_dump() for c in body.columns],
        body.rows,
        [sm.model_dump() for sm in body.summary],
        body.notes,
    )
    slug = re.sub(r"[^a-z0-9]+", "-", body.title.lower()).strip("-") or "export"
    ext = EXPORTERS[body.format][2]
    return _export_response(rep, body.format, f"StreamSync-{slug}-{_today().isoformat()}.{ext}")


@router.get("/{report}/export")
def export_report(
    report: str,
    format: str = Query("pdf"),
    period: str = Query("current_year"),
    year: Optional[int] = None,
    quarter: Optional[int] = None,
    start: Optional[dt.date] = None,
    end: Optional[dt.date] = None,
    user=Depends(get_current_user),
):
    _require_admin(user)
    if format not in EXPORTERS:
        raise HTTPException(status_code=400, detail="format must be pdf, xlsx or csv")
    rep = _build(report, period, year, quarter, start, end)
    ext = EXPORTERS[format][2]
    return _export_response(rep, format, f"StreamSync-{report}-{_today().isoformat()}.{ext}")


@router.get("/{report}")
def get_report(
    report: str,
    period: str = Query("current_year"),
    year: Optional[int] = None,
    quarter: Optional[int] = None,
    start: Optional[dt.date] = None,
    end: Optional[dt.date] = None,
    user=Depends(get_current_user),
):
    _require_admin(user)
    return _build(report, period, year, quarter, start, end)
