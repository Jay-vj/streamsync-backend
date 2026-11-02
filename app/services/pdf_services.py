"""
Booking Confirmation & Service Agreement PDF (the "receipt as contract").

Flow: who the parties are -> what was booked -> equipment -> charges ->
payment schedule -> terms -> acceptance and signatures.
"""
from datetime import date, datetime, time

from app.services.pdf_brand import (
    ADDRESS, AMBER, CONTACT, GREEN, INK, LINE, MUTED, RED, SOFT, TEXT, WHITE, BrandPDF, peso,
)

# Same policy as the Register page, the Booking Form and app/utils/booking_lifecycle.py.
TERMS_AND_CONDITIONS = [
    ("Booking and confirmation",
     "A booking is confirmed only when Livestream Manila has approved it and the downpayment has been "
     "verified. The downpayment must be paid within 48 hours of approval; otherwise the booking is "
     "automatically cancelled and the equipment is released to other clients."),
    ("Payment",
     "The downpayment in the payment schedule is due by the stated deadline, and the remaining balance on "
     "or before the event date. Payments are made through the StreamSync Billing & Payments page and are "
     "valid only once verified by Livestream Manila."),
    ("Cancellation and refunds",
     "Refunds are based on the verified downpayment: cancelled more than 30 days before the event – 100% "
     "refund with no deductions; 15 to 30 days before – 50% refund; less than 15 days before – the "
     "downpayment is forfeited. A client who neither cancels nor attends (no-show) forfeits the entire "
     "downpayment."),
    ("Cancellation limit",
     "Every cancelled booking, including one released for a missed downpayment, is recorded on the "
     "client's account. After three (3) cancellations, new bookings are put on hold until reviewed by "
     "Livestream Manila."),
    ("Equipment care",
     "The client is responsible for the rented equipment while it is at the venue. Loss of or damage to "
     "equipment caused by the client, its guests or the venue will be charged at repair or replacement cost."),
    ("Venue and access",
     "The client provides safe access, a stable power supply and setup space at the venue. The transport "
     "fee is computed from the road distance between the Livestream Manila office and the venue."),
    ("Force majeure",
     "If Livestream Manila must cancel for reasons beyond its control (severe weather, natural disaster, "
     "government-declared quarantine, or critical equipment failure with no available backup), the full "
     "downpayment is refunded through the original payment method within five (5) business days and the "
     "client receives rebooking priority at no extra cost. This does not count against the client."),
]

STATUS_COLORS = {
    "confirmed": GREEN, "approved": AMBER, "completed": GREEN, "pending": AMBER,
    "cancelled": RED, "declined": RED,
}


def _nice_date(value) -> str:
    try:
        d = value if isinstance(value, date) else datetime.fromisoformat(str(value)[:10]).date()
        return d.strftime("%A, %B %d, %Y").replace(" 0", " ")
    except (TypeError, ValueError):
        return str(value or "-")


def _nice_time_range(value: str) -> str:
    """'09:00 - 17:00' -> '9:00 AM – 5:00 PM'"""
    try:
        parts = [p.strip() for p in str(value).split("-")]
        out = [time.fromisoformat(p[:5]).strftime("%I:%M %p").lstrip("0") for p in parts if p]
        return " – ".join(out) if out else "-"
    except ValueError:
        return str(value or "-")


def _short_deadline(text) -> str:
    """'November 4, 2026, 04:48 PM (Philippine time)' -> 'November 4, 2026, 4:48 PM (PHT)'"""
    t = str(text or "").replace("(Philippine time)", "(PHT)")
    return t.replace(" 0", " ")


def _status_color(text: str):
    t = (text or "").lower()
    for key, color in STATUS_COLORS.items():
        if key in t:
            return color
    return MUTED


def build_booking_pdf(data: dict) -> bytes:
    """
    data keys (see booking_notification.booking_contract_data): booking_ref, client_name,
    client_email, client_phone, event_name, event_type, event_date, time, venue, status,
    payment_deadline, equipment [{name, qty}], subtotal, transport_fee, distance_km,
    discount_amount, total_amount, downpayment_percent, downpayment_amount, balance_amount,
    amount_paid, generated_at, accepted_at
    """
    ref = data.get("booking_ref") or ""
    pdf = BrandPDF("Booking Confirmation & Service Agreement", f"Booking No. {ref}")
    pdf.add_page()
    W = pdf.content_w
    L = pdf.l_margin

    # ---------------------------------------------------------------- title block
    pdf.font("X", 17, INK)
    pdf.cell(0, 8, pdf.txt(data.get("event_name") or "Event booking"))
    pdf.ln(8.5)
    pdf.font("", 8.5, MUTED)
    pdf.cell(0, 4.6, pdf.txt(
        f"Prepared for {data.get('client_name') or 'the client'}  ·  Issued {data.get('generated_at') or ''}"
    ))
    pdf.ln(7)

    # Key facts strip: Booking no. | Event date | Total | Status
    y = pdf.get_y()
    facts = [
        ("BOOKING NO.", ref),
        ("EVENT DATE", _nice_date(data.get("event_date")).split(", ", 1)[-1]),
        ("CONTRACT TOTAL", peso(data.get("total_amount"))),
    ]
    box_w = (W - 3 * 3) / 4
    for i, (label, value) in enumerate(facts):
        x = L + i * (box_w + 3)
        pdf.set_fill_color(*SOFT)
        pdf.set_draw_color(*LINE)
        pdf.rect(x, y, box_w, 15, style="DF", round_corners=True, corner_radius=2)
        pdf.set_xy(x + 4, y + 2.6)
        pdf.font("S", 6.6, MUTED)
        pdf.cell(box_w - 6, 3.6, label)
        pdf.set_xy(x + 4, y + 7)
        pdf.font("X", 10.5, INK if i < 2 else RED)
        pdf.cell(box_w - 6, 5.5, pdf.txt(value))
    x = L + 3 * (box_w + 3)
    pdf.set_fill_color(*SOFT)
    pdf.rect(x, y, box_w, 15, style="DF", round_corners=True, corner_radius=2)
    pdf.set_xy(x + 4, y + 2.6)
    pdf.font("S", 6.6, MUTED)
    pdf.cell(box_w - 6, 3.6, "STATUS")
    status = str(data.get("status") or "-")
    short_status = status.split(" - ")[0]
    pdf.pill(x + 4, y + 7.6, short_status.upper(), _status_color(status))
    pdf.set_y(y + 19)

    if data.get("payment_deadline"):
        pdf.set_fill_color(255, 247, 237)
        pdf.set_draw_color(*AMBER)
        yy = pdf.get_y()
        msg = pdf.txt(
            f"Action needed: pay the {data.get('downpayment_percent') or 50:g}% downpayment of "
            f"{peso(data.get('downpayment_amount'))} by {_short_deadline(data['payment_deadline'])} "
            f"to confirm this booking."
        )
        pdf.font("S", 8.4, (154, 52, 18))
        n = len(pdf.multi_cell(W - 8, 4.4, msg, dry_run=True, output="LINES"))
        box_h = n * 4.4 + 5
        pdf.rect(L, yy, W, box_h, style="DF", round_corners=True, corner_radius=2)
        pdf.set_xy(L + 4, yy + 2.5)
        pdf.multi_cell(W - 8, 4.4, msg, align="L")
        pdf.set_y(yy + box_h + 3)

    # ---------------------------------------------------------------- 1. parties
    pdf.section("1", "Parties to this agreement", 40)
    y = pdf.get_y()
    half = (W - 5) / 2
    h1 = pdf.info_card(L, y, half, "Service provider", [
        ("Company", "Livestream Manila"),
        ("Address", ADDRESS),
        ("Contact", CONTACT.replace("  ·  ", "\n")),
    ])
    client_rows = [("Name", data.get("client_name")), ("Email", data.get("client_email"))]
    if data.get("client_phone"):
        client_rows.append(("Phone", data.get("client_phone")))
    h2 = pdf.info_card(L + half + 5, y, half, "Client", client_rows, h=h1)
    if h2 > h1:  # keep both cards the same height
        pdf.info_card(L, y, half, "Service provider", [
            ("Company", "Livestream Manila"), ("Address", ADDRESS), ("Contact", CONTACT.replace("  ·  ", "\n")),
        ], h=h2)
    pdf.set_y(y + max(h1, h2) + 2)

    # ---------------------------------------------------------------- 2. event details
    pdf.section("2", "Event details", 40)
    rows = [
        ("Event", data.get("event_name")),
        ("Event type", data.get("event_type")),
        ("Date", _nice_date(data.get("event_date"))),
        ("Time", _nice_time_range(data.get("time"))),
        ("Venue", data.get("venue")),
    ]
    if data.get("distance_km"):
        rows.append(("Distance", f"{float(data['distance_km']):,.1f} km by road from our Culiat, QC office"))
    y = pdf.get_y()
    h = pdf.info_card(L, y, W, "Booking information", rows)
    pdf.set_y(y + h + 2)

    # ---------------------------------------------------------------- 3. equipment
    equipment = data.get("equipment") or []
    pdf.section("3", "Equipment and services", 30)
    if equipment:
        pdf.table(
            ["#", "Item", "Qty"],
            [[str(i), e.get("name"), str(e.get("qty") or 1)] for i, e in enumerate(equipment, start=1)],
            widths=[12, W - 12 - 22, 22],
            aligns=["C", "L", "C"],
        )
    else:
        pdf.font("I", 8.5, MUTED)
        pdf.cell(0, 6, "The equipment list will be confirmed by Livestream Manila before the event.")
        pdf.ln(7)

    # ---------------------------------------------------------------- 4. charges
    pdf.section("4", "Charges", 40)
    lines = [("Equipment and services", peso(data.get("subtotal")))]
    if data.get("transport_fee"):
        km = f" ({float(data['distance_km']):,.1f} km)" if data.get("distance_km") else ""
        lines.append((f"Transport fee{km}", peso(data.get("transport_fee"))))
    if data.get("discount_amount"):
        lines.append(("Loyalty discount", "– " + peso(data.get("discount_amount"))))
    box_w = 96
    x = L + W - box_w
    for label, value in lines:
        pdf.set_x(x)
        pdf.font("", 8.8, TEXT)
        pdf.cell(box_w - 40, 6.4, pdf.txt(label))
        pdf.font("S", 8.8, INK)
        pdf.cell(40, 6.4, pdf.txt(value), align="R")
        pdf.ln(6.4)
    pdf.set_x(x)
    pdf.set_fill_color(*INK)
    pdf.font("X", 9.5, WHITE)
    pdf.cell(box_w - 40, 9, "TOTAL CONTRACT AMOUNT", fill=True)
    pdf.set_fill_color(*RED)
    pdf.cell(40, 9, pdf.txt(peso(data.get("total_amount"))), fill=True, align="R")
    pdf.ln(12)

    # ---------------------------------------------------------------- 5. payment schedule
    pdf.section("5", "Payment schedule", 36)
    paid = float(data.get("amount_paid") or 0)
    down = float(data.get("downpayment_amount") or 0)
    bal = float(data.get("balance_amount") or 0)
    pct = data.get("downpayment_percent") or 50
    down_status = "Paid" if paid >= down > 0 else ("Partly paid" if paid > 0 else "Unpaid")
    bal_status = "Paid" if paid >= down + bal > 0 else "Unpaid"
    schedule = [
        [f"Downpayment ({pct:g}%)", _short_deadline(data.get("payment_deadline")) or "Within 48 hours of approval",
         peso(down), down_status],
        ["Remaining balance", f"On or before {_nice_date(data.get('event_date'))}", peso(bal), bal_status],
    ]
    if paid:
        schedule.append(["Verified payments received", "As of this document", peso(paid), "—"])
    pdf.table(
        ["Installment", "Due", "Amount", "Status"],
        schedule,
        widths=[48, W - 48 - 30 - 22, 30, 22],
        aligns=["L", "L", "R", "C"],
    )
    pdf.ln(2)

    # ---------------------------------------------------------------- 6. terms
    pdf.section("6", "Terms and conditions", 40)
    for i, (title, body) in enumerate(TERMS_AND_CONDITIONS, start=1):
        pdf.font("", 7.6, TEXT)
        needed = 3.9 * len(pdf.multi_cell(W - 8, 3.9, pdf.txt(body), dry_run=True, output="LINES")) + 6
        if pdf.get_y() + needed > pdf.h - pdf.b_margin:
            pdf.add_page()
        y = pdf.get_y()
        pdf.set_xy(L, y)
        pdf.font("X", 8, RED)
        pdf.cell(8, 4.6, f"6.{i}")
        pdf.font("X", 8, INK)
        pdf.cell(0, 4.6, pdf.txt(title))
        pdf.ln(5)
        pdf.set_x(L + 8)
        pdf.font("", 7.6, TEXT)
        pdf.multi_cell(W - 8, 3.9, pdf.txt(body), align="L")
        pdf.ln(1.2)

    # ---------------------------------------------------------------- 7. acceptance
    pdf.section("7", "Acceptance", 52)
    # Recap of what is being agreed to, right above the signatures
    y = pdf.get_y()
    recap = [
        ("EVENT", data.get("event_name")),
        ("DATE", _nice_date(data.get("event_date")).split(", ", 1)[-1]),
        ("TOTAL", peso(data.get("total_amount"))),
        ("DOWNPAYMENT", peso(data.get("downpayment_amount"))),
    ]
    col = W / len(recap)
    pdf.set_fill_color(*SOFT)
    pdf.set_draw_color(*LINE)
    pdf.rect(L, y, W, 13, style="DF", round_corners=True, corner_radius=2)
    for i, (label, value) in enumerate(recap):
        pdf.set_xy(L + i * col + 3, y + 2.2)
        pdf.font("S", 6.4, MUTED)
        pdf.cell(col - 6, 3.4, label)
        pdf.set_xy(L + i * col + 3, y + 6.2)
        pdf.font("X", 8.6, INK)
        text = pdf.txt(value)
        while pdf.get_string_width(text) > col - 6 and len(text) > 4:
            text = text[:-2] + "…"
        pdf.cell(col - 6, 4.6, text)
    pdf.set_y(y + 17)
    pdf.font("", 8.2, TEXT)
    accepted = data.get("accepted_at")
    pdf.multi_cell(W, 4.4, align="L", text=pdf.txt(
        "By booking through StreamSync and paying the downpayment, the client confirms that the details above "
        "are correct and agrees to these terms and conditions."
        + (f" The client accepted the Cancellation Policy and Terms of Service online on {accepted}." if accepted else "")
    ))
    pdf.ln(12)
    y = pdf.get_y()
    sig_w = (W - 16) / 2
    for i, (who, name) in enumerate([("CLIENT", data.get("client_name") or ""),
                                     ("FOR LIVESTREAM MANILA", "Authorized representative")]):
        x = L + i * (sig_w + 16)
        pdf.set_draw_color(*INK)
        pdf.set_line_width(0.3)
        pdf.line(x, y, x + sig_w, y)
        pdf.set_xy(x, y + 1.5)
        pdf.font("X", 7, RED)
        pdf.cell(sig_w, 3.8, who)
        pdf.set_xy(x, y + 5.5)
        pdf.font("S", 8.5, INK)
        pdf.cell(sig_w, 4.4, pdf.txt(name))
        pdf.set_xy(x, y + 10)
        pdf.font("", 7.2, MUTED)
        pdf.cell(sig_w, 3.8, "Signature over printed name  ·  Date")
    pdf.set_line_width(0.2)
    pdf.set_y(y + 18)
    pdf.font("I", 7, MUTED)
    pdf.multi_cell(W, 3.8, align="L", text=pdf.txt(
        f"This document was generated by StreamSync on {data.get('generated_at') or ''}. "
        f"Please keep it for your records and present it on the event day."
    ))

    return bytes(pdf.output())
