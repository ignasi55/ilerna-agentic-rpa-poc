"""Score de calidad y semáforo (green / yellow / red) con human-in-the-loop.

Línea:  score = 0.3 * confianza_extracción + 0.7 * confianza_RAG
        confianza_RAG combina reglas deterministas y Claude:
          - coinciden en el CC  -> media de ambas (+5 si el alias está registrado)
          - discrepan           -> la menor de las dos - 15, y siempre a revisión
Semáforo: green >= umbral_verde y sin motivo de revisión · red < umbral_amarillo o sin CC ·
          yellow el resto. Toda línea no verde lleva Review Required = true.
Factura: 0.4 * score_extracción + 0.6 * media de líneas ponderada por |coste|;
         cada comprobación de coherencia fallida resta 15 a la extracción.
"""
from __future__ import annotations

from dataclasses import dataclass

from .classifier import LineDecision
from .extractor import Invoice, InvoiceLine
from .knowledge import RuleResult

GREEN, YELLOW, RED = "green", "yellow", "red"


@dataclass
class ScoredLine:
    line: InvoiceLine
    rule: RuleResult
    decision: LineDecision
    rag_confidence: int
    score: int
    status: str
    review_required: bool
    reasons: list[str]


@dataclass
class ScoredInvoice:
    invoice: Invoice
    lines: list[ScoredLine]
    score: int
    status: str  # Processed | Warning | Error
    notes: str

    def count(self, status: str) -> int:
        return sum(1 for l in self.lines if l.status == status)


def score_line(line: InvoiceLine, rule: RuleResult, d: LineDecision, green: int, yellow: int) -> ScoredLine:
    reasons: list[str] = []
    rule_cc = rule.candidates[0] if len(rule.candidates) == 1 else None
    if d.source == "rules":
        rag = rule.confidence
    elif d.cc_code and rule_cc and d.cc_code == rule_cc:
        rag = round((rule.confidence + d.confidence) / 2) + (5 if rule.match_method == "alias_unique" else 0)
    elif d.cc_code and d.cc_code in rule.candidates:  # alias ambiguo resuelto por Claude
        rag = round((rule.confidence + d.confidence) / 2)
    elif d.cc_code and rule_cc and d.cc_code != rule_cc:
        rag = min(rule.confidence, d.confidence) - 15
        reasons.append(f"Reglas proponen {rule_cc} y Claude {d.cc_code}")
    else:
        rag = min(rule.confidence, d.confidence) if rule.candidates else d.confidence
    rag = max(0, min(100, rag))

    extraction = 100  # la línea cumplió el patrón estricto del parser
    score = round(0.3 * extraction + 0.7 * rag)

    if d.needs_review:
        reasons.append("Claude pide revisión")
    if rule.match_method != "alias_unique":
        reasons.append(f"Regla: {rule.match_method}")
    if not d.cc_code:
        reasons.append("Sin centro de coste asignable")

    if not d.cc_code or score < yellow:
        status = RED
    elif score >= green and not d.needs_review and rule.match_method == "alias_unique":
        status = GREEN
    else:
        status = YELLOW
    return ScoredLine(line, rule, d, rag, score, status, status != GREEN, reasons)


def score_invoice(inv: Invoice, scored: list[ScoredLine], notes: str) -> ScoredInvoice:
    if not inv.lines:
        return ScoredInvoice(inv, scored, inv.extraction_score // 2, "Error", notes)
    weight = sum(abs(l.line.net_cost) for l in scored) or 1
    lines_avg = sum(l.score * abs(l.line.net_cost) for l in scored) / weight
    score = round(0.4 * inv.extraction_score + 0.6 * lines_avg)
    critical = not inv.checks.get("lines_sum_equals_net", False) or not inv.invoice_number
    if critical:
        status = "Error"
    elif any(l.status != GREEN for l in scored) or not all(inv.checks.values()):
        status = "Warning"
    else:
        status = "Processed"
    return ScoredInvoice(inv, scored, score, status, notes)
