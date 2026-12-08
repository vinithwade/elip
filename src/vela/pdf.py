"""Minimal deterministic PDF rendering for an approved resume version."""

from __future__ import annotations

from io import BytesIO

from fpdf import FPDF


def _safe(text: object) -> str:
    return str(text or "").encode("latin-1", "replace").decode("latin-1")


def render_resume_pdf(text: str, name: str = "Resume") -> bytes:
    pdf = FPDF(format="A4", unit="mm")
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()
    pdf.set_font("Helvetica", size=10)
    for line in text.splitlines():
        safe = _safe(line)
        if safe.strip():
            pdf.multi_cell(0, 5, safe, new_x="LMARGIN", new_y="NEXT")
        else:
            pdf.ln(2)
    out = BytesIO()
    pdf.output(out)
    return out.getvalue()


def render_invoice_pdf(invoice: dict) -> bytes:
    """Deterministic invoice PDF so billing never depends on a third-party renderer."""
    pdf = FPDF(format="A4", unit="mm")
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 20)
    pdf.cell(0, 12, "Vela", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", size=10)
    pdf.set_text_color(90, 90, 90)
    pdf.cell(0, 5, "Placement fee invoice", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(6)

    pdf.set_text_color(20, 20, 20)
    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(0, 6, f"Invoice {_safe(invoice.get('id'))}", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", size=10)
    rows = [
        ("Billed to", invoice.get("org_name")),
        ("Role", invoice.get("role")),
        ("Candidate", invoice.get("candidate_name") or "Candidate"),
        ("Status", invoice.get("status")),
        ("Issued", invoice.get("issued_at")),
        ("Due", invoice.get("due_at")),
        ("Paid", invoice.get("paid_at") or "-"),
    ]
    for label, value in rows:
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(38, 6, _safe(label), new_x="RIGHT")
        pdf.set_font("Helvetica", size=10)
        pdf.cell(0, 6, _safe(value), new_x="LMARGIN", new_y="NEXT")

    pdf.ln(8)
    amount = invoice.get("amount") or 0
    currency = invoice.get("currency") or "USD"
    try:
        amount_text = f"{currency} {float(amount):,.2f}"
    except (TypeError, ValueError):
        amount_text = f"{currency} {amount}"
    pdf.set_font("Helvetica", "B", 14)
    pdf.cell(0, 8, f"Amount due: {amount_text}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(6)
    pdf.set_font("Helvetica", size=9)
    pdf.set_text_color(90, 90, 90)
    terms = (
        "Terms: 10% of first-year base salary, or $3,300 flat for internships and "
        "equity-only roles. Full refund available for 90 days if the hire does not start. "
        "Contact billing@tryvela.ai with questions."
    )
    pdf.multi_cell(0, 5, _safe(terms), new_x="LMARGIN", new_y="NEXT")
    out = BytesIO()
    pdf.output(out)
    return out.getvalue()
