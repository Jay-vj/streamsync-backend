from fpdf import FPDF

# Terms printed on every receipt / booking contract. The cancellation part matches
# the policy shown on the Register page and in app/utils/booking_lifecycle.py.
TERMS_AND_CONDITIONS = [
    ("Booking and confirmation",
     "A booking is confirmed only when Livestream Manila has approved it AND the downpayment has "
     "been verified. The client must pay the downpayment within 48 hours of approval; otherwise the "
     "booking is automatically cancelled and the equipment is released to other clients."),
    ("Payment",
     "The downpayment shown in the payment schedule is due by the stated deadline. The remaining "
     "balance must be settled on or before the event date. Payments are made through the StreamSync "
     "Billing & Payments page and are valid only once verified by the admin."),
    ("Cancellation and refunds",
     "Refunds are based on the verified downpayment: cancelled over 30 days before the event - 100% "
     "refund with no deductions; 15 to 30 days before - 50% refund; less than 15 days before - the "
     "downpayment is forfeited. A client who does not cancel and does not attend (no-show) forfeits the "
     "entire downpayment."),
    ("Client cancellation limit",
     "Every cancelled booking, including a booking released for a missed downpayment, is recorded "
     "on the client's account. After 3 cancellations the account is blacklisted and cannot make new "
     "bookings until reviewed by Livestream Manila."),
    ("Equipment care",
     "The client is responsible for the rented equipment while it is at the venue. Loss of or damage "
     "to equipment caused by the client, its guests or the venue will be charged at repair or "
     "replacement cost."),
    ("Venue and access",
     "The client must provide safe access, power supply and setup space at the venue. Transport fees "
     "are computed from the road distance between the Livestream Manila office and the venue."),
    ("Force majeure",
     "If Livestream Manila must cancel for reasons beyond its control (severe weather, natural disaster, "
     "government-declared quarantine, or critical equipment failure with no available backup), the full "
     "downpayment is refunded through the original payment method within 5 business days and the client "
     "gets rebooking priority at no extra cost. This does not count against the client."),
]


def _t(value) -> str:
    """Built-in PDF fonts only support Latin-1, so swap anything else (e.g. emoji) for '?'."""
    return str(value if value is not None else "-").encode("latin-1", "replace").decode("latin-1")


def _peso(amount) -> str:
    # "PHP" because the built-in PDF fonts don't include the peso sign
    try:
        return f"PHP {float(amount or 0):,.2f}"
    except (TypeError, ValueError):
        return "PHP 0.00"


def _heading(pdf: FPDF, text: str) -> None:
    pdf.ln(4)
    pdf.set_font("Helvetica", "B", 12)
    pdf.set_fill_color(240, 240, 240)
    pdf.cell(0, 8, _t(text), fill=True, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(1)


def build_booking_pdf(data: dict) -> bytes:
    """
    Receipt / booking contract.

    data keys: booking_ref, client_name, client_email, event_name, event_type, event_date,
    time, venue, status, payment_deadline, equipment [{name, qty}], total_amount,
    subtotal, transport_fee, distance_km, discount_amount, downpayment_percent,
    downpayment_amount, balance_amount, amount_paid, generated_at, accepted_at
    """
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    pdf.set_font("Helvetica", "B", 20)
    pdf.cell(0, 12, "StreamSync Booking Contract", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(110, 110, 110)
    pdf.cell(0, 6, "Livestream Manila  |  deiriogeneth@gmail.com  |  09655783971", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 6, _t(f"Receipt and rental agreement for booking {data.get('booking_ref', '')}"),
             new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)

    # ---------------------------------------------------------------- details
    _heading(pdf, "1. Booking details")
    rows = [
        ("Booking ID", data.get("booking_ref")),
        ("Client", data.get("client_name")),
        ("Client email", data.get("client_email")),
        ("Event", data.get("event_name")),
        ("Event type", data.get("event_type")),
        ("Date", data.get("event_date")),
        ("Time", data.get("time")),
        ("Venue", data.get("venue")),
        ("Status", data.get("status")),
    ]
    if data.get("distance_km"):
        rows.append(("Distance from office", f"{float(data['distance_km']):,.1f} km"))
    for label, value in rows:
        if value in (None, ""):
            continue
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(48, 7, _t(label))
        pdf.set_font("Helvetica", "", 10)
        pdf.multi_cell(0, 7, _t(value), new_x="LMARGIN", new_y="NEXT")

    # ---------------------------------------------------------------- equipment
    equipment = data.get("equipment") or []
    _heading(pdf, "2. Equipment list")
    if equipment:
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(150, 7, "Item", border="B")
        pdf.cell(30, 7, "Qty", border="B", align="R", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 10)
        for item in equipment:
            pdf.cell(150, 7, _t(item.get("name")))
            pdf.cell(30, 7, _t(item.get("qty")), align="R", new_x="LMARGIN", new_y="NEXT")
    else:
        pdf.set_font("Helvetica", "", 10)
        pdf.cell(0, 7, "Equipment to be confirmed by Livestream Manila.", new_x="LMARGIN", new_y="NEXT")

    # ---------------------------------------------------------------- amount
    _heading(pdf, "3. Amount")
    lines = []
    if data.get("subtotal") is not None:
        lines.append(("Equipment and services", _peso(data.get("subtotal"))))
    if data.get("transport_fee"):
        lines.append(("Transport fee", _peso(data.get("transport_fee"))))
    if data.get("discount_amount"):
        lines.append(("Loyalty discount", "- " + _peso(data.get("discount_amount"))))
    for label, value in lines:
        pdf.set_font("Helvetica", "", 10)
        pdf.cell(130, 7, _t(label))
        pdf.cell(50, 7, _t(value), align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(130, 9, "Total contract amount", border="T")
    pdf.cell(50, 9, _t(_peso(data.get("total_amount"))), border="T", align="R", new_x="LMARGIN", new_y="NEXT")

    # ---------------------------------------------------------------- schedule
    _heading(pdf, "4. Payment schedule")
    pct = data.get("downpayment_percent") or 50
    sched = [
        (f"Downpayment ({pct:g}%)", _peso(data.get("downpayment_amount")),
         data.get("payment_deadline") or "Within 48 hours of approval"),
        ("Remaining balance", _peso(data.get("balance_amount")), f"On or before {data.get('event_date') or 'the event date'}"),
    ]
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(60, 7, "Payment", border="B")
    pdf.cell(45, 7, "Amount", border="B", align="R")
    pdf.cell(75, 7, "Due", border="B", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 10)
    for label, amount, due in sched:
        pdf.cell(60, 7, _t(label))
        pdf.cell(45, 7, _t(amount), align="R")
        pdf.cell(75, 7, _t(due), new_x="LMARGIN", new_y="NEXT")
    if data.get("amount_paid"):
        pdf.set_font("Helvetica", "I", 10)
        pdf.cell(0, 7, _t(f"Verified payments received so far: {_peso(data.get('amount_paid'))}"),
                 new_x="LMARGIN", new_y="NEXT")

    # ---------------------------------------------------------------- terms
    _heading(pdf, "5. Terms and conditions")
    for i, (title, body) in enumerate(TERMS_AND_CONDITIONS, start=1):
        pdf.set_font("Helvetica", "B", 9)
        pdf.cell(0, 5, _t(f"5.{i} {title}"), new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 9)
        pdf.multi_cell(0, 4.5, _t(body), new_x="LMARGIN", new_y="NEXT")
        pdf.ln(1)

    # ---------------------------------------------------------------- acceptance
    if pdf.get_y() > 230:
        pdf.add_page()
    _heading(pdf, "6. Client acceptance")
    pdf.set_font("Helvetica", "", 9)
    accepted = data.get("accepted_at")
    pdf.multi_cell(
        0, 4.5,
        _t(
            "By submitting this booking on StreamSync and paying the downpayment, the client confirms that "
            "the details above are correct and agrees to these terms and conditions."
            + (f" The client agreed to the Cancellation Policy and Terms of Service online on {accepted}." if accepted else "")
        ),
        new_x="LMARGIN", new_y="NEXT",
    )
    pdf.ln(12)
    y = pdf.get_y()
    pdf.line(15, y, 95, y)
    pdf.line(115, y, 195, y)
    pdf.set_font("Helvetica", "", 9)
    pdf.set_xy(15, y + 1)
    pdf.cell(80, 5, _t(f"Client: {data.get('client_name') or ''}"))
    pdf.set_xy(115, y + 1)
    pdf.cell(80, 5, "For Livestream Manila", new_x="LMARGIN", new_y="NEXT")
    pdf.set_x(15)
    pdf.cell(80, 5, "Signature over printed name / Date")
    pdf.set_x(115)
    pdf.cell(80, 5, "Authorized representative / Date", new_x="LMARGIN", new_y="NEXT")

    pdf.ln(8)
    pdf.set_font("Helvetica", "I", 8)
    pdf.set_text_color(110, 110, 110)
    pdf.multi_cell(
        0, 4,
        _t(f"System-generated by StreamSync on {data.get('generated_at') or ''}. Keep this document for your records."),
    )

    return bytes(pdf.output())
