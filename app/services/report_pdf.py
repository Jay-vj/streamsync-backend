"""Analytics report PDF (Export Report button on the admin Analytics page).

build_analytics_report(data) takes the live figures gathered in app/routers/analytics.py and
returns the PDF as bytes. Every page carries the Livestream Manila logo as a faint background
and a footer reminding the reader that forecasts only support the admin's decisions.
"""

import io
from functools import lru_cache
from pathlib import Path

from fpdf import FPDF
from fpdf.fonts import FontFace

_APP_DIR = Path(__file__).resolve().parents[1]          # .../streamsync-backend/app
LOGO_PATH = _APP_DIR / "assets" / "livestream-logo.png"
# Other places the logo is accepted, in case it was saved somewhere else or renamed by the browser
_LOGO_SEARCH = [
    (_APP_DIR / "assets", "*livestream*logo*.png"),
    (Path(__file__).resolve().parent, "*livestream*logo*.png"),
    (_APP_DIR.parent / "data", "*livestream*logo*.png"),
    (_APP_DIR.parent, "*livestream*logo*.png"),
]


def _find_logo() -> Path | None:
    if LOGO_PATH.exists():
        return LOGO_PATH
    for folder, pattern in _LOGO_SEARCH:
        if folder.is_dir():
            found = sorted(folder.glob(pattern))
            if found:
                return found[0]
    return None

RED = (200, 16, 30)
DARK = (25, 25, 25)
GREY = (110, 110, 110)
LIGHT = (235, 235, 235)

DISCLAIMER = (
    "Forecasts are estimates for decision support only. All decisions on purchasing, rentals, "
    "maintenance and staffing remain with the owner and the administrator."
)

_CHAR_SWAPS = {"₱": "PHP ", "–": "-", "—": "-", "‘": "'", "’": "'",
               "“": '"', "”": '"', "≤": "<=", "≥": ">=", "…": "..."}


def _t(value) -> str:
    """Built-in PDF fonts only support Latin-1: swap common symbols, replace anything else with '?'."""
    text = "-" if value is None else str(value)
    for k, v in _CHAR_SWAPS.items():
        text = text.replace(k, v)
    return text.encode("latin-1", "replace").decode("latin-1")


def _peso(value) -> str:
    return f"PHP {float(value or 0):,.0f}"


def _month(period: str) -> str:
    """'2026-11' -> 'Nov 2026'."""
    names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    try:
        year, month = period.split("-")
        return f"{names[int(month) - 1]} {year}"
    except (ValueError, IndexError, AttributeError):
        return str(period)


def _units(v) -> str:
    if v is None:
        return "-"
    return f"~{round(v)}" if v >= 10 else f"~{v:.1f}" if v >= 1 else "<1"


def _logo_bytes(faded: bool) -> bytes | None:
    """The logo as PNG bytes: full colour, or very light (for the page background)."""
    path = _find_logo()
    if path is None:
        if not faded:  # the title logo is drawn once per report, so the message prints once
                print(f"[report] logo not found - put livestream-logo.png in {LOGO_PATH.parent} (the PDF is made without it)")
        return None
    return _render_logo(str(path), path.stat().st_mtime, faded)


@lru_cache(maxsize=4)
def _render_logo(path: str, _mtime: float, faded: bool) -> bytes:
    from PIL import Image

    logo = Image.open(path).convert("RGBA")
    logo.thumbnail((700, 700))
    white = Image.new("RGBA", logo.size, (255, 255, 255, 255))
    img = Image.alpha_composite(white, logo).convert("RGB")
    if faded:
        img = Image.blend(img, Image.new("RGB", img.size, (255, 255, 255)), 0.95)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _ReportPDF(FPDF):
    def __init__(self, generated_text: str):
        super().__init__(orientation="P", unit="mm", format="A4")
        self.generated_text = generated_text
        self.set_auto_page_break(auto=True, margin=22)
        self.set_margins(15, 15, 15)

    def header(self):
        logo = _logo_bytes(True)
        if logo:
            size = 130
            self.image(io.BytesIO(logo), x=(self.w - size) / 2, y=(self.h - size) / 2, w=size)
        if self.page_no() > 1:
            self.set_font("Helvetica", "B", 8)
            self.set_text_color(*GREY)
            self.cell(0, 5, "Livestream Manila  |  StreamSync Analytics Report", new_x="LMARGIN", new_y="NEXT")
            self.set_draw_color(*RED)
            self.set_line_width(0.4)
            self.line(15, self.get_y() + 1, self.w - 15, self.get_y() + 1)
            self.ln(5)
        self.set_text_color(*DARK)

    def footer(self):
        self.set_y(-18)
        self.set_draw_color(*LIGHT)
        self.set_line_width(0.2)
        self.line(15, self.get_y(), self.w - 15, self.get_y())
        self.ln(1.5)
        self.set_font("Helvetica", "I", 7)
        self.set_text_color(*GREY)
        self.multi_cell(self.w - 50, 3.4, _t(DISCLAIMER), new_x="RIGHT", new_y="TOP")
        self.set_font("Helvetica", "", 7)
        self.cell(0, 3.4, f"Page {self.page_no()} of {{nb}}", align="R", new_x="LMARGIN", new_y="NEXT")
        self.cell(0, 3.4, _t(self.generated_text), align="R")

    # -------------------------------------------------------------- building blocks
    def section(self, title: str, subtitle: str | None = None):
        if self.get_y() > self.h - 60:
            self.add_page()
        self.ln(3)
        self.set_fill_color(*RED)
        self.rect(15, self.get_y() + 0.8, 1.6, 5.4, style="F")
        self.set_x(19)
        self.set_font("Helvetica", "B", 12.5)
        self.set_text_color(*DARK)
        self.cell(0, 7, _t(title.upper()), new_x="LMARGIN", new_y="NEXT")
        if subtitle:
            self.set_font("Helvetica", "", 8.5)
            self.set_text_color(*GREY)
            self.multi_cell(0, 4.2, _t(subtitle), new_x="LMARGIN", new_y="NEXT")
        self.set_text_color(*DARK)
        self.ln(2)

    def paragraph(self, text: str, size: float = 9, style: str = "", color=DARK):
        self.set_font("Helvetica", style, size)
        self.set_text_color(*color)
        self.multi_cell(0, size * 0.5, _t(text), new_x="LMARGIN", new_y="NEXT")
        self.set_text_color(*DARK)

    def bullets(self, items: list[str]):
        self.set_font("Helvetica", "", 9)
        for item in items:
            y = self.get_y()
            self.set_fill_color(*RED)
            self.rect(17, y + 1.6, 1.4, 1.4, style="F")
            self.set_x(21)
            self.multi_cell(0, 4.6, _t(item), new_x="LMARGIN", new_y="NEXT")
            self.ln(0.8)

    def table(self, headings: list[str], rows: list[list], widths: tuple, align: tuple | None = None):
        if not rows:
            self.paragraph("No records for this period.", 8.5, "I", GREY)
            return
        self.set_font("Helvetica", "", 8.5)
        self.set_draw_color(*LIGHT)
        self.set_fill_color(255, 255, 255)
        heading_style = FontFace(emphasis="BOLD", color=(255, 255, 255), fill_color=DARK)
        with super().table(
            col_widths=widths,
            text_align=align or ("LEFT",) + ("RIGHT",) * (len(headings) - 1),
            borders_layout="HORIZONTAL_LINES",
            headings_style=heading_style,
            line_height=5.2,
            padding=(1.2, 1.5),
            width=self.w - 30,
            cell_fill_mode="NONE",
        ) as t:
            head = t.row()
            for h in headings:
                head.cell(_t(h))
            for r in rows:
                row = t.row()
                for value in r:
                    row.cell(_t(value))
        self.ln(2)

    def kpis(self, items: list[tuple[str, str, str]]):
        """Boxes of (label, value, note), three per row."""
        per_row, gap = 3, 4
        box_w = (self.w - 30 - gap * (per_row - 1)) / per_row
        box_h = 23
        y = self.get_y()
        for i, (label, value, note) in enumerate(items):
            if i % per_row == 0 and i:
                y += box_h + gap
            x = 15 + (i % per_row) * (box_w + gap)
            self.set_draw_color(*LIGHT)
            self.set_line_width(0.3)
            self.rect(x, y, box_w, box_h)
            self.set_fill_color(*RED)
            self.rect(x, y, box_w, 0.9, style="F")
            self.set_xy(x + 3, y + 3)
            self.set_font("Helvetica", "B", 7)
            self.set_text_color(*GREY)
            self.cell(box_w - 6, 4, _t(label.upper()))
            self.set_xy(x + 3, y + 8)
            self.set_font("Helvetica", "B", 14)
            self.set_text_color(*DARK)
            self.cell(box_w - 6, 7, _t(value))
            self.set_xy(x + 3, y + 15.5)
            self.set_font("Helvetica", "", 7)
            self.set_text_color(*GREY)
            self.multi_cell(box_w - 6, 3.2, _t(note), max_line_height=3.2, align="L")
        self.set_y(y + box_h + 3)
        self.set_text_color(*DARK)

    def forecast_chart(self, history: list[dict], forecast: list[dict]):
        """Bars: last 12 months actual (dark), next months forecast (red) with the 80% range."""
        points = [(h["period"], h["value"], None, None, None) for h in history] + \
                 [(f["period"], f["predicted"], f["lower"], f["upper"], f.get("booked")) for f in forecast]
        if not points:
            return
        x0, y0, w, h = 25, self.get_y() + 2, self.w - 40, 48
        top = max(max(p[1] for p in points), max((p[3] or 0) for p in points), 1)
        top = int(top * 1.15) + 1
        self.set_draw_color(*LIGHT)
        self.set_line_width(0.2)
        self.set_font("Helvetica", "", 6.5)
        self.set_text_color(*GREY)
        for k in range(5):
            val = top * k / 4
            yy = y0 + h - h * k / 4
            self.line(x0, yy, x0 + w, yy)
            self.set_xy(x0 - 9, yy - 1.8)
            self.cell(8, 3.6, f"{val:.0f}", align="R")
        slot = w / len(points)
        bar = slot * 0.62
        for i, (period, value, low, high, booked) in enumerate(points):
            bx = x0 + i * slot + (slot - bar) / 2
            bh = h * value / top
            self.set_fill_color(*(RED if low is not None else (70, 70, 70)))
            self.rect(bx, y0 + h - bh, bar, bh, style="F")
            if low is not None and high is not None:
                self.set_draw_color(*DARK)
                self.set_line_width(0.3)
                cx = bx + bar / 2
                y_high = y0 + h - h * high / top
                y_low = y0 + h - h * low / top
                self.line(cx, y_high, cx, y_low)
                self.line(cx - 1, y_high, cx + 1, y_high)
                self.line(cx - 1, y_low, cx + 1, y_low)
            self.set_text_color(*DARK)
            self.set_font("Helvetica", "B", 6)
            self.set_xy(bx - 2, y0 + h - bh - 4)
            self.cell(bar + 4, 3.5, str(value), align="C")
            self.set_font("Helvetica", "", 6)
            self.set_text_color(*GREY)
            self.set_xy(x0 + i * slot, y0 + h + 0.8)
            self.cell(slot, 3.5, _t(_month(period)[:3] + " '" + period[2:4]), align="C")
        # legend
        ly = y0 + h + 6
        self.set_fill_color(70, 70, 70)
        self.rect(x0, ly + 0.8, 3, 2.4, style="F")
        self.set_xy(x0 + 4, ly)
        self.cell(32, 4, "Actual events")
        self.set_fill_color(*RED)
        self.rect(x0 + 36, ly + 0.8, 3, 2.4, style="F")
        self.set_xy(x0 + 40, ly)
        self.cell(70, 4, "ARIMA forecast (line = 80% likely range)")
        self.set_text_color(*DARK)
        self.set_y(ly + 7)


def build_analytics_report(d: dict) -> bytes:
    """d: the dict assembled by analytics._report_data()."""
    pdf = _ReportPDF(f"Generated {d['generated_at']}")
    pdf.add_page()

    # ---------------------------------------------------------------- title block
    logo = _logo_bytes(False)
    if logo:
        pdf.image(io.BytesIO(logo), x=15, y=14, w=18)
    pdf.set_xy(37, 14)
    pdf.set_font("Helvetica", "B", 19)
    pdf.cell(0, 9, "Analytics Report", new_x="LMARGIN", new_y="NEXT")
    pdf.set_x(37)
    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(*GREY)
    pdf.cell(0, 5, "Livestream Manila  |  StreamSync appointment and inventory system", new_x="LMARGIN", new_y="NEXT")
    pdf.set_y(36)
    pdf.set_draw_color(*RED)
    pdf.set_line_width(0.6)
    pdf.line(15, 35, pdf.w - 15, 35)
    meta = [
        ("Generated", d["generated_at"]),
        ("Exported by", d.get("exported_by") or "-"),
        ("Period covered", d.get("period") or "-"),
        ("Forecast horizon", d.get("forecast_period") or "-"),
    ]
    pdf.set_font("Helvetica", "", 8.5)
    for label, value in meta:
        pdf.set_text_color(*GREY)
        pdf.cell(32, 4.6, _t(label))
        pdf.set_text_color(*DARK)
        pdf.cell(0, 4.6, _t(value), new_x="LMARGIN", new_y="NEXT")

    # ---------------------------------------------------------------- 1. summary
    pdf.section("1. Summary at a glance", "Live figures at the time of export.")
    pdf.kpis(d["kpis"])

    # ---------------------------------------------------------------- 2. forecast
    fc = d.get("forecast")
    if fc:
        pdf.section("2. Demand forecast (all events)",
                    f"Model {fc['model']}, trained on {fc['history_start']} to {fc['history_end']}. "
                    "Already booked = StreamSync bookings and dated quotations for that month.")
        pdf.paragraph(fc["headline"], 9.5, "B")
        pdf.ln(1)
        pdf.forecast_chart(fc["history"], fc["months"])
        pdf.table(
            ["Month", "Forecast", "80% likely range", "Already booked"],
            [[_month(m["period"]), m["predicted"], f"{m['lower']} - {m['upper']}", m["booked"]] for m in fc["months"]],
            (40, 25, 35, 30),
        )
        if fc.get("quarters"):
            pdf.table(
                ["Quarter", "Forecast", "80% likely range", "Already booked"],
                [[q["period"].replace("-", " "), q["predicted"], f"{q['lower']} - {q['upper']}", q["booked"]] for q in fc["quarters"]],
                (40, 25, 35, 30),
            )

        # ------------------------------------------------------------ 3. accuracy
        acc = fc["accuracy"]
        pdf.section("3. Forecast accuracy",
                    "Rolling-origin back-test: the model is refitted at several past cut-off points and scored on the "
                    "quarters that followed. Lower MAPE is better.")
        met = "met" if acc.get("meets_target") else "not met"
        q_mape = acc.get("quarterly_mape")
        m_mape = acc.get("monthly_mape")
        pdf.paragraph(
            f"Quarterly MAPE: {q_mape:.1f}% (target below {acc['target']:.0f}%: {met})."
            if q_mape is not None else "Quarterly MAPE: not available.", 9.5, "B")
        if m_mape is not None:
            pdf.paragraph(f"Month-by-month MAPE: {m_mape:.1f}%.", 9)
        pdf.ln(1)
        if fc.get("benchmark"):
            pdf.table(
                ["Rank", "Method", "Average MAPE"],
                [[b.get("rank", "-"), b["name"], f"{b['mape']:.1f}%" if b["mape"] is not None else "-"] for b in fc["benchmark"]],
                (18, 120, 42), ("CENTER", "LEFT", "RIGHT"),
            )

        # ------------------------------------------------------------ 4. event types
        pdf.section("4. Expected demand by event type (next 6 months)",
                    "Each event type has its own model, so the types do not add up exactly to the total.")
        pdf.table(
            ["Event type", "Expected events", "Model", "MAPE"],
            [[t["label"], t["total"], t["model"], f"{t['mape']:.1f}%" if t["mape"] is not None else "n/a"] for t in fc["types"]],
            (62, 32, 60, 26),
        )

    # ---------------------------------------------------------------- 5. equipment
    eq = d.get("equipment") or []
    if eq:
        peak = _month(fc["peak_period"]) if fc else "the peak month"
        pdf.section(f"5. Equipment demand outlook (peak month: {peak})",
                    "Units per category come from an ARIMA model on monthly units borrowed. Item figures are the "
                    "category forecast multiplied by each item's share of units in the last 24 months.")
        pdf.table(
            ["Category", "Used in", "Events (peak)", "Units (peak)", "Likely range", "Units (6 mo)"],
            [[e["category"], f"{e['share']}%", e["expected_events_peak"], e.get("units_forecast_peak", "-"),
              f"{e.get('units_lower_peak', '-')} - {e.get('units_upper_peak', '-')}", e.get("units_forecast_total", "-")]
             for e in eq],
            (52, 20, 26, 26, 28, 28),
        )
        for e in eq:
            items = (e.get("items") or [])[:5]
            if not items:
                continue
            if pdf.get_y() > pdf.h - 55:
                pdf.add_page()
            pdf.set_font("Helvetica", "B", 9)
            pdf.cell(0, 6, _t(f"{e['category']}: top items ({e.get('item_window', '')})"), new_x="LMARGIN", new_y="NEXT")
            pdf.table(
                ["Item", "Share", "Peak month", "Next 6 mo", "Per event"],
                [[i["name"], f"{i['share_of_category_pct']}%", _units(i["forecast_units_peak"]),
                  _units(i["forecast_units_total"]), i["avg_units_per_event"]] for i in items],
                (86, 20, 24, 26, 24),
            )

    # ---------------------------------------------------------------- 6. live inventory
    inv = d.get("inventory")
    if inv and inv.get("categories"):
        pdf.section("6. Current inventory status",
                    f"Live stock at export time. Overall {inv['overall']['utilization_pct']}% of units are checked out "
                    f"({inv['overall']['in_use_units']} of {inv['overall']['total_units']}).")
        pdf.table(
            ["Category", "Total units", "In use", "Available", "Maintenance / damaged"],
            [[c["name"], c["total_units"], c["in_use_units"], c["available_units"], c["unavailable_units"]] for c in inv["categories"]],
            (60, 28, 26, 28, 38),
        )

    # ---------------------------------------------------------------- 7. payments
    pay = d.get("payments")
    if pay:
        pdf.section("7. Payments",
                    "From StreamSync payment records. Amounts are shown once the administrator has verified the proof.")
        pdf.kpis([
            ("Verified payments", _peso(pay["verified_total"]), f"{pay['verified_count']} payment(s)"),
            ("Awaiting review", str(pay["awaiting_count"]), "proof(s) waiting for verification"),
            ("Awaiting downpayment", str(pay["unpaid_count"]),
             f"approved booking(s), {pay['overdue_count']} past the 48-hour deadline"),
        ])
        if pay.get("balance_due"):
            pdf.paragraph(f"Balance still to collect on confirmed bookings: {_peso(pay['balance_due'])}.", 9, "B")
            pdf.ln(1)
        pdf.table(
            ["Date", "Event", "Client", "Type", "Status", "Amount"],
            [[p["date"], p["event"], p["client"], p["type"], p["status"], p["amount"]] for p in pay["recent"]],
            (22, 50, 36, 24, 26, 22),
            ("LEFT", "LEFT", "LEFT", "LEFT", "LEFT", "RIGHT"),
        )

    # ---------------------------------------------------------------- 8. insights
    if fc and fc.get("insights"):
        pdf.section("8. Key insights")
        pdf.bullets(fc["insights"])

    # ---------------------------------------------------------------- 9. data and method
    pdf.section("9. Data and method")
    pdf.bullets(d.get("method_notes") or [])
    if d.get("errors"):
        pdf.ln(1)
        pdf.paragraph("Sections not available at export time: " + "; ".join(d["errors"]), 8, "I", GREY)

    pdf.ln(3)
    pdf.set_fill_color(255, 246, 225)
    pdf.set_draw_color(230, 180, 80)
    y = pdf.get_y()
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_x(18)
    pdf.cell(0, 6, "Decision-support notice", new_x="LMARGIN", new_y="NEXT")
    pdf.set_x(18)
    pdf.set_font("Helvetica", "", 8.5)
    pdf.multi_cell(pdf.w - 36, 4.3, _t(
        "This report is produced automatically by StreamSync. Forecast figures are statistical estimates based on "
        "past quotations and bookings; actual demand can differ, especially for rarely used items and event types. "
        "They are meant to support planning. Every decision on purchasing, rentals, maintenance, staffing and "
        "pricing remains with the owner and the administrator of Livestream Manila."), new_x="LMARGIN", new_y="NEXT")
    pdf.rect(15, y - 1, pdf.w - 30, pdf.get_y() - y + 3)

    return bytes(pdf.output())