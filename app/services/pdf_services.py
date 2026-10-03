from fpdf import FPDF


def _t(value) -> str:
    """Built-in PDF fonts only support Latin-1, so swap anything else (e.g. emoji) for '?'."""
    return str(value if value is not None else "-").encode("latin-1", "replace").decode("latin-1")


def build_booking_pdf(data: dict) -> bytes:
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    pdf.set_font("Helvetica", "B", 20)
    pdf.cell(0, 12, "StreamSync Booking Details", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(110, 110, 110)
    pdf.cell(0, 6, "Livestream Manila", new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)
    pdf.ln(6)

    rows = [
        ("Booking ID", data.get("booking_ref")),
        ("Client", data.get("client_name")),
        ("Event", data.get("event_name")),
        ("Event type", data.get("event_type")),
        ("Date", data.get("event_date")),
        ("Time", data.get("time")),
        ("Venue", data.get("venue")),
        ("Status", data.get("status")),
    ]
    if data.get("payment_deadline"):
        rows.append(("Downpayment due", data["payment_deadline"]))

    for label, value in rows:
        pdf.set_font("Helvetica", "B", 11)
        pdf.cell(48, 8, _t(label))
        pdf.set_font("Helvetica", "", 11)
        pdf.multi_cell(0, 8, _t(value), new_x="LMARGIN", new_y="NEXT")

    equipment = data.get("equipment") or []
    if equipment:
        pdf.ln(4)
        pdf.set_font("Helvetica", "B", 12)
        pdf.cell(0, 8, "Equipment", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(130, 8, "Item", border="B")
        pdf.cell(30, 8, "Qty", border="B", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 10)
        for item in equipment:
            pdf.cell(130, 8, _t(item.get("name")))
            pdf.cell(30, 8, _t(item.get("qty")), new_x="LMARGIN", new_y="NEXT")

    if data.get("total_amount") is not None:
        pdf.ln(4)
        pdf.set_font("Helvetica", "B", 12)
        # "PHP" because the built-in PDF fonts don't include the peso sign
        pdf.cell(0, 8, f"Total: PHP {float(data['total_amount']):,.2f}", new_x="LMARGIN", new_y="NEXT")

    pdf.ln(8)
    pdf.set_font("Helvetica", "I", 9)
    pdf.set_text_color(110, 110, 110)
    pdf.multi_cell(0, 5, "This is a system-generated document from StreamSync. Please keep it for your records.")

    return bytes(pdf.output())