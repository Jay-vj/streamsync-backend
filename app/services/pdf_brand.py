"""
Shared look for every StreamSync PDF (booking contract, reports): Livestream Manila
logo and letterhead, Montserrat font (same as the website, and it has the peso sign),
red accent, page numbers and a company footer.
"""
from pathlib import Path

from fpdf import FPDF

ASSETS = Path(__file__).resolve().parents[1] / "assets"
FONTS = ASSETS / "fonts"
LOGO = ASSETS / "logo.png"

COMPANY = "LIVESTREAM MANILA"
TAGLINE = "Livestream  ·  Projector  ·  Lights & Sounds Rental"
ADDRESS = "444 Sta. Felicia St., San Antonio Homes, Culiat, Quezon City 1128"
CONTACT = "deiriogeneth@gmail.com  ·  0965 578 3971"

# Brand colours (RGB)
RED = (220, 38, 38)
INK = (17, 17, 17)
TEXT = (55, 55, 60)
MUTED = (120, 120, 128)
LINE = (225, 225, 230)
SOFT = (246, 246, 248)
GREEN = (22, 163, 74)
AMBER = (217, 119, 6)
WHITE = (255, 255, 255)


def peso(amount) -> str:
    try:
        return f"₱{float(amount or 0):,.2f}"
    except (TypeError, ValueError):
        return "₱0.00"


class BrandPDF(FPDF):
    """FPDF with the Livestream Manila letterhead on every page."""

    def __init__(self, doc_title: str, doc_ref: str = "", orientation: str = "P"):
        super().__init__(orientation=orientation, unit="mm", format="A4")
        self.doc_title = doc_title
        self.doc_ref = doc_ref
        self.set_margins(16, 16, 16)
        self.set_auto_page_break(auto=True, margin=22)
        self.alias_nb_pages()
        self.c_margin = 2.2  # inner left/right padding of every cell
        self._fonts_ok = self._load_fonts()
        self.set_title(f"{doc_title} {doc_ref}".strip())
        self.set_author("Livestream Manila - StreamSync")
        self.set_creator("StreamSync")

    # ------------------------------------------------------------ fonts
    def _load_fonts(self) -> bool:
        try:
            self.add_font("Brand", "", str(FONTS / "Montserrat-Regular.ttf"))
            self.add_font("Brand", "B", str(FONTS / "Montserrat-Bold.ttf"))
            self.add_font("Brand", "I", str(FONTS / "Montserrat-Italic.ttf"))
            self.add_font("BrandSemi", "", str(FONTS / "Montserrat-SemiBold.ttf"))
            self.add_font("BrandBlack", "", str(FONTS / "Montserrat-ExtraBold.ttf"))
            return True
        except Exception as e:  # noqa: BLE001  (fonts missing: fall back to Helvetica)
            print(f"[pdf] Montserrat not found, using Helvetica: {e}")
            return False

    def font(self, style: str = "", size: float = 9, color=TEXT) -> None:
        """style: '' regular, 'B' bold, 'I' italic, 'S' semibold, 'X' extra bold."""
        if self._fonts_ok:
            family, st = {"S": ("BrandSemi", ""), "X": ("BrandBlack", "")}.get(style, ("Brand", style))
        else:
            family, st = "Helvetica", {"S": "B", "X": "B"}.get(style, style)
        self.set_font(family, st, size)
        self.set_text_color(*color)

    def txt(self, value) -> str:
        s = "-" if value is None or value == "" else str(value)
        if self._fonts_ok:
            return s
        # Helvetica fallback only knows Latin-1
        return s.replace("₱", "PHP ").encode("latin-1", "replace").decode("latin-1")

    # ------------------------------------------------------------ letterhead
    def header(self):
        top = 10
        if LOGO.exists():
            self.image(str(LOGO), x=self.l_margin, y=top, h=13)
        x = self.l_margin + 16
        self.set_xy(x, top + 0.8)
        self.font("X", 13, INK)
        self.cell(0, 6, COMPANY)
        self.set_xy(x, top + 7)
        self.font("", 7, MUTED)
        self.cell(0, 4, self.txt(TAGLINE))

        # Document name + reference on the right
        right_w = 90
        self.set_xy(self.w - self.r_margin - right_w, top + 0.8)
        self.font("X", 9.5, RED)
        self.cell(right_w, 6, self.txt(self.doc_title.upper()), align="R")
        if self.doc_ref:
            self.set_xy(self.w - self.r_margin - right_w, top + 7)
            self.font("S", 8, TEXT)
            self.cell(right_w, 4, self.txt(self.doc_ref), align="R")

        self.set_draw_color(*RED)
        self.set_line_width(0.8)
        self.line(self.l_margin, top + 16, self.w - self.r_margin, top + 16)
        self.set_line_width(0.2)
        self.set_y(top + 21)

    def footer(self):
        self.set_y(-15)
        self.set_draw_color(*LINE)
        self.line(self.l_margin, self.get_y(), self.w - self.r_margin, self.get_y())
        self.ln(1.8)
        self.font("", 6.8, MUTED)
        self.cell(0, 3.6, self.txt(f"Livestream Manila  ·  {ADDRESS}  ·  {CONTACT}"))
        self.set_x(self.l_margin)
        self.cell(0, 3.6, f"Page {self.page_no()} of {{nb}}", align="R")

    # ------------------------------------------------------------ building blocks
    @property
    def content_w(self) -> float:
        return self.w - self.l_margin - self.r_margin

    def section(self, number: str, title: str, space_needed: float = 30) -> None:
        """Numbered section heading with a red marker; starts a new page if the
        section wouldn't fit (keeps headings with their content)."""
        if self.get_y() + space_needed > self.h - self.b_margin:
            self.add_page()
        self.ln(3)
        y = self.get_y()
        self.set_fill_color(*RED)
        self.rect(self.l_margin, y + 0.8, 1.4, 4.6, style="F")
        self.set_xy(self.l_margin + 4, y)
        self.font("X", 10, INK)
        self.cell(0, 6, self.txt(f"{number}  {title.upper()}" if number else title.upper()))
        self.ln(8)

    def pill(self, x: float, y: float, text: str, color) -> float:
        """Small rounded status label; returns its width."""
        self.font("X", 7, WHITE)
        w = self.get_string_width(self.txt(text)) + 6
        self.set_fill_color(*color)
        self.rect(x, y, w, 5.2, style="F", round_corners=True, corner_radius=1.6)
        self.set_xy(x, y + 0.1)
        self.cell(w, 5, self.txt(text), align="C")
        return w

    def info_card(self, x: float, y: float, w: float, title: str, rows: list, h: float = None) -> float:
        """Light card with a small heading and label/value rows. Returns the card height."""
        pad = 4
        label_w = min(30, w * 0.36)
        # measure
        self.font("", 8.5)
        heights = []
        for _, value in rows:
            lines = self.multi_cell(w - 2 * pad - label_w, 4.4, self.txt(value), dry_run=True, output="LINES")
            heights.append(max(1, len(lines)) * 4.4 + 1.4)
        needed = pad + 6 + sum(heights) + pad - 1
        h = max(h or 0, needed)

        self.set_fill_color(*SOFT)
        self.set_draw_color(*LINE)
        self.rect(x, y, w, h, style="DF", round_corners=True, corner_radius=2)
        self.set_xy(x + pad, y + pad - 0.5)
        self.font("X", 7.2, RED)
        self.cell(w - 2 * pad, 4.5, self.txt(title.upper()))
        cy = y + pad + 6
        for (label, value), rh in zip(rows, heights):
            self.set_xy(x + pad, cy)
            self.font("S", 7.6, MUTED)
            self.cell(label_w, 4.4, self.txt(label))
            self.set_xy(x + pad + label_w, cy)
            self.font("S", 8.5, INK)
            self.multi_cell(w - 2 * pad - label_w, 4.4, self.txt(value), align="L")
            cy += rh
        return h

    def table(self, columns: list, rows: list, widths: list, aligns: list = None,
              font_size: float = 8.2, row_h: float = 7, header_h: float = 7.5,
              zebra: bool = True, max_chars: list = None) -> None:
        """Dark header row, zebra rows, repeats the header on new pages."""
        aligns = aligns or ["L"] * len(columns)

        def head():
            self.set_fill_color(*INK)
            self.font("X", 7, WHITE)
            x0 = self.l_margin
            for c, w, a in zip(columns, widths, aligns):
                self.set_xy(x0, self.get_y())
                self.cell(w, header_h, self.txt(c.upper()), fill=True, align=a)
                x0 += w
            self.ln(header_h)

        head()
        for i, row in enumerate(rows):
            if self.get_y() + row_h > self.h - self.b_margin:
                self.add_page()
                head()
            fill = zebra and i % 2 == 1
            self.set_fill_color(*SOFT)
            x0 = self.l_margin
            y0 = self.get_y()
            for j, (val, w, a) in enumerate(zip(row, widths, aligns)):
                text = self.txt(val)
                limit = (max_chars or [None] * len(columns))[j]
                self.font("S" if j == 0 else "", font_size, INK if j == 0 else TEXT)
                if limit is None:
                    limit = max(4, int((w - 4) / (font_size * 0.2)))
                if len(text) > limit:
                    text = text[: limit - 1] + "…" if self._fonts_ok else text[: limit - 2] + ".."
                self.set_xy(x0, y0)
                self.cell(w, row_h, text, fill=fill, align=a)
                x0 += w
            self.set_draw_color(*LINE)
            self.line(self.l_margin, y0 + row_h, self.l_margin + sum(widths), y0 + row_h)
            self.set_y(y0 + row_h)
        if not rows:
            self.font("I", 8.5, MUTED)
            self.cell(sum(widths), 9, "No records for this period.", align="C")
            self.ln(9)

    def stat_boxes(self, items: list, per_row: int = 4) -> None:
        """KPI boxes: [(label, value_text)]."""
        gap = 3
        w = (self.content_w - gap * (per_row - 1)) / per_row
        h = 16
        row_y = self.get_y()
        for i, (label, value) in enumerate(items):
            col = i % per_row
            if col == 0 and i:
                row_y += h + gap
            x = self.l_margin + col * (w + gap)
            y = row_y
            self.set_fill_color(*SOFT)
            self.set_draw_color(*LINE)
            self.rect(x, y, w, h, style="DF", round_corners=True, corner_radius=2)
            self.set_fill_color(*RED)
            self.rect(x, y + 3, 1.1, h - 6, style="F")
            self.set_xy(x + 4, y + 2.6)
            self.font("S", 6.6, MUTED)
            label_txt = self.txt(label.upper())
            while self.get_string_width(label_txt) > w - 7 and len(label_txt) > 4:
                label_txt = label_txt[:-2] + "…" if self._fonts_ok else label_txt[:-3] + ".."
            self.cell(w - 6, 3.6, label_txt)
            self.set_xy(x + 4, y + 7.4)
            self.font("X", 11, INK)
            value_txt = self.txt(value)
            while self.get_string_width(value_txt) > w - 7 and len(value_txt) > 4:
                value_txt = value_txt[:-2] + "…" if self._fonts_ok else value_txt[:-3] + ".."
            self.cell(w - 6, 6, value_txt)
        self.set_xy(self.l_margin, row_y + h + 5)
