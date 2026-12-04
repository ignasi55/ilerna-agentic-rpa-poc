"""Extracción de facturas de Google Ads (PDF -> datos estructurados).

Estrategia: parser determinista sobre el texto del PDF (pdfplumber). Cada campo lleva su
propia confianza y la factura entera pasa unas comprobaciones de coherencia (suma de
líneas = neto, neto + tasa = total, emisor = Google Ireland Limited). Si el parser no
reconoce la estructura, el agente pide la extracción a Claude como respaldo.
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import datetime

import pdfplumber

MONTHS = {
    "jan": 1, "ene": 1, "feb": 2, "mar": 3, "apr": 4, "abr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "ago": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12, "dic": 12,
}
EXPECTED_ISSUER = "Google Ireland Limited"

AMOUNT = r"-?[\d.,]+"
LINE_RE = re.compile(
    rf"^(?P<desc>.+?)\s+(?P<qty>[\d.,]+)\s+(?P<unit>[^\d\s][^\s]*)\s+(?P<cost>{AMOUNT})\s*(?P<cur>[A-Z]{{3}})$"
)


def parse_amount(text: str) -> float:
    """'1,728.05' -> 1728.05 ; '-150.00' -> -150.0 (formato de las facturas: coma de miles)."""
    t = text.strip().replace(" ", "")
    if "," in t and "." in t:
        t = t.replace(",", "") if t.rfind(".") > t.rfind(",") else t.replace(".", "").replace(",", ".")
    elif "," in t:
        t = t.replace(",", ".") if len(t.split(",")[-1]) == 2 else t.replace(",", "")
    return float(t)


@dataclass
class InvoiceLine:
    index: int
    description: str
    quantity: float | None
    units: str
    net_cost: float
    currency: str


@dataclass
class Invoice:
    file_name: str
    is_google_ads: bool = False
    issuer: str = ""
    invoice_number: str = ""
    invoice_date: str = ""  # ISO yyyy-mm-dd
    company_name: str = ""
    company_vat: str = ""
    net_amount: float | None = None
    tax_amount: float | None = None
    tax_rate: float | None = None  # % declarado en la factura, p. ej. 3.0
    total_amount: float | None = None
    currency: str = ""
    lines: list[InvoiceLine] = field(default_factory=list)
    field_confidence: dict[str, int] = field(default_factory=dict)
    checks: dict[str, bool] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    extraction_method: str = "parser"
    raw_text: str = ""

    @property
    def extraction_score(self) -> int:
        """0-100: media de confianzas de campo penalizada por comprobaciones fallidas."""
        if not self.field_confidence:
            return 0
        base = sum(self.field_confidence.values()) / len(self.field_confidence)
        failed = sum(1 for ok in self.checks.values() if not ok)
        return max(0, round(base - 15 * failed))


def pdf_text(pdf_bytes: bytes) -> str:
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        return "\n".join((page.extract_text() or "") for page in pdf.pages)


def _date_iso(raw: str) -> str | None:
    m = re.match(r"(\d{1,2})\s+([A-Za-zé]{3})[a-z]*\.?\s+(\d{4})", raw.strip())
    if m and m.group(2).lower()[:3] in MONTHS:
        return datetime(int(m.group(3)), MONTHS[m.group(2).lower()[:3]], int(m.group(1))).date().isoformat()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw.strip(), fmt).date().isoformat()
        except ValueError:
            pass
    return None


def parse_invoice(file_name: str, pdf_bytes: bytes) -> Invoice:
    text = pdf_text(pdf_bytes)
    inv = Invoice(file_name=file_name, raw_text=text)
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    conf = inv.field_confidence

    inv.is_google_ads = bool(re.search(r"google\s*ads", text, re.I))

    # Emisor: la línea que sigue al título, o cualquier "Google ... Limited"
    m = re.search(r"^(Google [A-Za-z ]+(?:Limited|LLC|Ltd\.?|S\.L\.))\s*$", text, re.M)
    if m:
        inv.issuer = m.group(1).strip()
        conf["issuer"] = 100
    else:
        conf["issuer"] = 0

    m = re.search(r"N[úu]mero de factura:\s*([A-Z0-9-]+)", text, re.I)
    inv.invoice_number = m.group(1) if m else ""
    conf["invoice_number"] = 100 if m else 0

    m = re.search(r"Fecha:\s*([0-9]{1,2}\s+\w+\.?\s+\d{4}|\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2})", text, re.I)
    iso = _date_iso(m.group(1)) if m else None
    inv.invoice_date = iso or ""
    conf["invoice_date"] = 100 if iso else 0

    # Bloque "Facturar a:" -> compañía (línea siguiente) y CIF
    try:
        i = next(k for k, l in enumerate(lines) if l.lower().startswith("facturar a"))
        rest = lines[i].split(":", 1)[1].strip()
        inv.company_name = rest or lines[i + 1]
        conf["company_name"] = 95
    except (StopIteration, IndexError):
        conf["company_name"] = 0
    m = re.search(r"(?:CIF|NIF|VAT(?: ID)?)\s*:\s*([A-Z0-9-]+)", text, re.I)
    inv.company_vat = m.group(1) if m else ""
    conf["company_vat"] = 100 if m else 0

    m = re.search(rf"Importe neto[^\n]*?\s({AMOUNT})\s*([A-Z]{{3}})", text, re.I)
    inv.net_amount = parse_amount(m.group(1)) if m else None
    m2 = re.search(rf"(?:Coste de operaciones normativas|IVA|Impuestos?)([^\n]*?)\s({AMOUNT})\s*([A-Z]{{3}})", text, re.I)
    inv.tax_amount = parse_amount(m2.group(2)) if m2 else 0.0
    rate = re.search(r"\((\d+(?:[.,]\d+)?)\s*%\)", m2.group(1)) if m2 else None
    inv.tax_rate = float(rate.group(1).replace(",", ".")) if rate else None
    m3 = re.search(rf"TOTAL FACTURADO\s*({AMOUNT})\s*([A-Z]{{3}})", text, re.I)
    inv.total_amount = parse_amount(m3.group(1)) if m3 else None
    inv.currency = (m3 or m).group(2) if (m3 or m) else ""
    conf["total_amount"] = 100 if m3 else 0
    conf["currency"] = 100 if inv.currency else 0

    # Desglose: desde la cabecera de tabla del detalle hasta "Página N"
    in_detail = False
    for l in lines:
        if re.match(r"Descripci[óo]n\s+Cantidad", l, re.I):
            in_detail = True
            continue
        if not in_detail:
            continue
        if re.match(r"P[áa]gina\s+\d+", l, re.I):
            in_detail = False
            continue
        lm = LINE_RE.match(l)
        if lm:
            inv.lines.append(InvoiceLine(
                index=len(inv.lines) + 1,
                description=lm.group("desc").strip(),
                quantity=parse_amount(lm.group("qty")),
                units=lm.group("unit"),
                net_cost=parse_amount(lm.group("cost")),
                currency=lm.group("cur"),
            ))
        else:
            inv.warnings.append(f"Línea de detalle no reconocida: {l!r}")
    conf["lines"] = 100 if inv.lines and not inv.warnings else (60 if inv.lines else 0)

    run_checks(inv)
    return inv


def run_checks(inv: Invoice) -> None:
    """Comprobaciones de coherencia: alimentan el score de calidad de la factura."""
    c = inv.checks
    c["is_google_ads"] = inv.is_google_ads
    c["issuer_is_google_ireland"] = inv.issuer.lower() == EXPECTED_ISSUER.lower()
    if not c["issuer_is_google_ireland"]:
        inv.warnings.append(f"Emisor inesperado: {inv.issuer or 'no encontrado'} (se esperaba {EXPECTED_ISSUER})")
    lines_sum = round(sum(l.net_cost for l in inv.lines), 2)
    if inv.net_amount is not None:
        c["lines_sum_equals_net"] = abs(lines_sum - inv.net_amount) < 0.02
        if not c["lines_sum_equals_net"]:
            inv.warnings.append(f"La suma de líneas ({lines_sum:.2f}) no cuadra con el neto ({inv.net_amount:.2f})")
    if inv.net_amount is not None and inv.total_amount is not None:
        c["net_plus_tax_equals_total"] = abs(inv.net_amount + (inv.tax_amount or 0) - inv.total_amount) < 0.02
        if not c["net_plus_tax_equals_total"]:
            inv.warnings.append("Neto + tasas no cuadra con el total facturado")
    if inv.tax_rate is not None and inv.net_amount is not None and inv.tax_amount is not None:
        expected = round(inv.net_amount * inv.tax_rate / 100, 2)
        c["tax_matches_declared_rate"] = abs(expected - inv.tax_amount) < 0.02
        if not c["tax_matches_declared_rate"]:
            inv.warnings.append(f"La tasa ({inv.tax_amount:.2f}) no es el {inv.tax_rate:g}% del neto ({expected:.2f})")
    seen: dict[tuple[str, float], int] = {}
    for l in inv.lines:
        key = (l.description, l.net_cost)
        if key in seen:
            inv.warnings.append(f"Línea {l.index} idéntica a la línea {seen[key]} (mismo concepto e importe): "
                                "posible duplicado")
        seen.setdefault(key, l.index)
    c["has_lines"] = bool(inv.lines)
    c["currency_consistent"] = all(l.currency == inv.currency for l in inv.lines) if inv.lines else False
