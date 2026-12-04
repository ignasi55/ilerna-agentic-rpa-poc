"""Informe resumen de la ejecución en PDF (se envía por correo y se guarda en Reports)."""
from __future__ import annotations

import io
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from .scoring import GREEN, RED, YELLOW, ScoredInvoice

COLOR = {GREEN: colors.HexColor("#E2F8E8"), YELLOW: colors.HexColor("#FFF4CE"), RED: colors.HexColor("#FDE2E2")}
STATUS_ES = {GREEN: "verde", YELLOW: "amarillo", RED: "rojo"}


def eur(x: float | None) -> str:
    return "—" if x is None else f"{x:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")


def build_report(job: dict, invoices: list[ScoredInvoice], warnings: list[str], coda_link: str) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=14 * mm, rightMargin=14 * mm,
                            topMargin=12 * mm, bottomMargin=12 * mm,
                            title=f"Informe {job['job_id']}", author="Agent RPA")
    ss = getSampleStyleSheet()
    small = ParagraphStyle("small", parent=ss["BodyText"], fontSize=8, leading=10)
    h = ss["Heading2"]
    story = [
        Paragraph(f"Informe de procesamiento de facturas Google Ads · {escape(job['job_id'])}", ss["Title"]),
        Paragraph(f"Inicio {job['start']} · Fin {job['end']} · Estado: <b>{job['status']}</b>", ss["BodyText"]),
        Paragraph(f'Job Log en Coda: <link href="{escape(coda_link)}" color="blue">{escape(coda_link)}</link>', small),
        Spacer(1, 6),
    ]
    n_lines = sum(len(i.lines) for i in invoices)
    total = sum(i.invoice.total_amount or 0 for i in invoices)
    kpi = Table([
        ["Facturas", "Líneas", "Verde", "Amarillo (revisión)", "Rojo (error)", "Importe total"],
        [len(invoices), n_lines, job["green"], job["yellow"], job["red"], eur(total)],
    ], hAlign="LEFT")
    kpi.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0F58BD")), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("BACKGROUND", (2, 1), (2, 1), COLOR[GREEN]), ("BACKGROUND", (3, 1), (3, 1), COLOR[YELLOW]),
        ("BACKGROUND", (4, 1), (4, 1), COLOR[RED]), ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
    ]))
    story += [kpi, Spacer(1, 8), Paragraph("Facturas", h)]

    rows = [["Factura", "Archivo", "Fecha", "Compañía", "Total", "Score", "Estado", "V / A / R"]]
    for si in invoices:
        i = si.invoice
        rows.append([i.invoice_number, i.file_name, i.invoice_date, i.company_name, eur(i.total_amount),
                     si.score, si.status, f"{si.count(GREEN)} / {si.count(YELLOW)} / {si.count(RED)}"])
    t = Table(rows, repeatRows=1, hAlign="LEFT")
    t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#DDEDFD")),
                           ("GRID", (0, 0), (-1, -1), 0.3, colors.grey), ("FONTSIZE", (0, 0), (-1, -1), 8)]))
    story += [t, Spacer(1, 8), Paragraph("Líneas que requieren revisión humana", h)]

    rows = [["Factura", "#", "Concepto / campaña", "Coste", "CC propuesto", "Score", "Semáforo", "Motivo"]]
    styles = [("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#DDEDFD")),
              ("GRID", (0, 0), (-1, -1), 0.3, colors.grey), ("VALIGN", (0, 0), (-1, -1), "TOP"),
              ("FONTSIZE", (0, 0), (-1, -1), 7.5)]
    for si in invoices:
        for sl in si.lines:
            if not sl.review_required:
                continue
            rows.append([si.invoice.invoice_number, sl.line.index, Paragraph(escape(sl.line.description), small),
                         eur(sl.line.net_cost), sl.decision.cc_code or "—", sl.score, STATUS_ES[sl.status],
                         Paragraph(escape(sl.decision.rationale), small)])
            styles.append(("BACKGROUND", (6, len(rows) - 1), (6, len(rows) - 1), COLOR[sl.status]))
    if len(rows) == 1:
        rows.append(["—", "", "Ninguna línea requiere revisión", "", "", "", "", ""])
    t = Table(rows, repeatRows=1, hAlign="LEFT",
              colWidths=[24 * mm, 8 * mm, 78 * mm, 22 * mm, 30 * mm, 12 * mm, 18 * mm, 75 * mm])
    t.setStyle(TableStyle(styles))
    story.append(t)

    if warnings:
        story += [Spacer(1, 8), Paragraph("Errores y advertencias", h)]
        story += [Paragraph("• " + escape(w), small) for w in warnings]
    story += [Spacer(1, 10), Paragraph(
        "Semáforo: verde = imputación automática fiable (código registrado en el repositorio de equivalencias, "
        "sin contradicciones); amarillo = propuesta que debe validar Finanzas; rojo = sin centro de coste "
        "asignable o error. Las líneas no verdes quedan con Review Required en Coda.", small)]
    doc.build(story)
    return buf.getvalue()
