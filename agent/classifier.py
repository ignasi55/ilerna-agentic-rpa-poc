"""Razonamiento contextual con Claude sobre la Knowledge Base (la "R" y la "G" del RAG).

Una llamada por factura: el contexto (manual + equivalencias + maestro) va en el system
prompt con caché, y la factura con las pistas de las reglas deterministas va en el mensaje.
La salida está forzada a un esquema JSON con CC_CODE restringido al maestro oficial, así
el modelo no puede inventar un centro de coste.
"""
from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass

import anthropic

from .extractor import Invoice, InvoiceLine, run_checks
from .knowledge import Knowledge, RuleResult

log = logging.getLogger(__name__)

SYSTEM_TEMPLATE = """Eres el agente de imputación de costes publicitarios del departamento de Finanzas.
Recibes las líneas de una factura de Google Ads ya extraídas y debes asignar a cada una su
Centro de Coste siguiendo EXCLUSIVAMENTE la Knowledge Base de abajo.

Cómo trabajar:
- Descompón el nombre de campaña según el Campaign Framework:
  [ID]_[PAÍS]_[MODALIDAD]_[CANAL]_[OBJETIVO]_[TIPO]_[CIUDAD]_[CÓDIGO_REFERENCIA].
- El CÓDIGO_REFERENCIA es la llave: búscalo en REF_CODE1 o REF_CODE2 del repositorio de
  equivalencias (asociación muchos-a-uno). Si un mismo código apunta a varios CC, decide con
  el resto de segmentos (TIPO/estrategia) comparando con los ejemplos.
- CC_COUNTRY sale del segmento PAÍS y CC_SEGMENT del segmento MODALIDAD.
- Solo puedes devolver CC_CODE que existan en el maestro. Si no hay base suficiente, usa
  "NONE" y marca needs_review.
- Excepciones que SIEMPRE requieren revisión humana (needs_review=true): nomenclaturas no
  estandarizadas, conceptos que no son inversión en campañas (ajustes, abonos, impuestos,
  servicios), y códigos de referencia que no están en el repositorio de equivalencias (aunque
  el código coincida con un CC_CODE del maestro: en ese caso propónlo como sugerencia).
  Para conceptos que no son campaña, propón normalmente un CC genérico.
- También marca needs_review si los segmentos se contradicen (p. ej. una campaña de tipo
  "Generica" con un código de un ciclo concreto) y explica la duda.
- confidence (0-100) es tu confianza en que el CC_CODE es correcto SIN revisión humana:
  >=90 solo si el código está registrado y nada se contradice.
- rationale: una frase corta en castellano, concreta, para el revisor de Finanzas.

<knowledge_base>
{kb}
</knowledge_base>"""


@dataclass
class LineDecision:
    line_index: int
    line_type: str
    cc_code: str | None
    cc_country: str
    cc_segment: str
    confidence: int
    needs_review: bool
    rationale: str
    source: str  # claude | rules


def _schema(kb: Knowledge) -> dict:
    return {
        "type": "object",
        "properties": {
            "lines": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "line_index": {"type": "integer"},
                        "line_type": {"type": "string", "enum": ["campaign", "adjustment", "service", "tax", "other"]},
                        "cc_code": {"type": "string", "enum": sorted(kb.cost_centers) + ["NONE"]},
                        "cc_country": {"type": "string", "enum": ["ES", "FR", "IT", "Others"]},
                        "cc_segment": {"type": "string", "enum": ["ONLINE", "ONSITE", "GENERIC", "UNKNOWN"]},
                        "confidence": {"type": "integer"},
                        "needs_review": {"type": "boolean"},
                        "rationale": {"type": "string"},
                    },
                    "required": ["line_index", "line_type", "cc_code", "cc_country", "cc_segment",
                                 "confidence", "needs_review", "rationale"],
                    "additionalProperties": False,
                },
            },
            "invoice_notes": {"type": "string"},
        },
        "required": ["lines", "invoice_notes"],
        "additionalProperties": False,
    }


def rules_only(inv: Invoice, rules: dict[int, RuleResult]) -> tuple[list[LineDecision], str]:
    """Modo degradado (sin Claude): las reglas deciden y todo lo dudoso va a revisión."""
    out = []
    for line in inv.lines:
        r = rules[line.index]
        seg = r.segments
        out.append(LineDecision(
            line_index=line.index,
            line_type="campaign" if r.line_type == "campaign" else "other",
            cc_code=r.candidates[0] if len(r.candidates) == 1 else None,
            cc_country=seg.get("PAIS", "Others").upper() if seg.get("PAIS", "").upper() in {"ES", "FR", "IT"} else "Others",
            cc_segment=seg.get("MODALIDAD", "UNKNOWN").upper(),
            confidence=r.confidence,
            needs_review=r.match_method != "alias_unique",
            rationale="; ".join(r.notes),
            source="rules",
        ))
    return out, "Clasificado solo con reglas (Claude no disponible)."


class ClaudeClassifier:
    def __init__(self, kb: Knowledge, model: str):
        self.kb = kb
        self.model = model
        import os
        if not (os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN")):
            raise RuntimeError("falta ANTHROPIC_API_KEY en .env")
        self.client = anthropic.Anthropic()
        self.system = SYSTEM_TEMPLATE.format(kb=kb.as_prompt())
        self.schema = _schema(kb)

    def extract(self, file_name: str, pdf_bytes: bytes) -> Invoice:
        """Respaldo: si el parser no reconoce la factura, Claude lee el PDF directamente."""
        schema = {
            "type": "object",
            "properties": {
                "is_google_ads": {"type": "boolean"}, "issuer": {"type": "string"},
                "invoice_number": {"type": "string"}, "invoice_date_iso": {"type": "string"},
                "company_name": {"type": "string"}, "company_vat": {"type": "string"},
                "net_amount": {"type": "number"}, "tax_amount": {"type": "number"},
                "total_amount": {"type": "number"}, "currency": {"type": "string"},
                "lines": {"type": "array", "items": {
                    "type": "object",
                    "properties": {"description": {"type": "string"}, "quantity": {"type": "number"},
                                   "units": {"type": "string"}, "net_cost": {"type": "number"}},
                    "required": ["description", "quantity", "units", "net_cost"], "additionalProperties": False}},
            },
            "required": ["is_google_ads", "issuer", "invoice_number", "invoice_date_iso", "company_name",
                         "company_vat", "net_amount", "tax_amount", "total_amount", "currency", "lines"],
            "additionalProperties": False,
        }
        response = self.client.beta.messages.create(
            model=self.model, max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            output_config={"effort": "high", "format": {"type": "json_schema", "schema": schema}},
            messages=[{"role": "user", "content": [
                {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                "data": base64.standard_b64encode(pdf_bytes).decode()}},
                {"type": "text", "text": "Extrae la cabecera y TODAS las líneas del desglose de esta factura. "
                                         "Importes como número (punto decimal), fecha en ISO yyyy-mm-dd. "
                                         "No inventes: deja vacío lo que no aparezca."},
            ]}],
        )
        if response.stop_reason in ("refusal", "max_tokens"):
            raise RuntimeError(f"extracción no completada ({response.stop_reason})")
        d = json.loads(next(b.text for b in response.content if b.type == "text"))
        inv = Invoice(file_name=file_name, is_google_ads=d["is_google_ads"], issuer=d["issuer"],
                      invoice_number=d["invoice_number"], invoice_date=d["invoice_date_iso"],
                      company_name=d["company_name"], company_vat=d["company_vat"], net_amount=d["net_amount"],
                      tax_amount=d["tax_amount"], total_amount=d["total_amount"], currency=d["currency"],
                      extraction_method="claude")
        inv.lines = [InvoiceLine(k + 1, l["description"], l["quantity"], l["units"], l["net_cost"], d["currency"])
                     for k, l in enumerate(d["lines"])]
        # Lo extraído por IA nunca vale lo mismo que el parser: confianza máxima 80 por campo
        inv.field_confidence = {k: (80 if v else 0) for k, v in {
            "issuer": inv.issuer, "invoice_number": inv.invoice_number, "invoice_date": inv.invoice_date,
            "company_name": inv.company_name, "company_vat": inv.company_vat, "total_amount": inv.total_amount,
            "currency": inv.currency, "lines": inv.lines}.items()}
        inv.warnings.append("Extraída con Claude (el parser no reconoció la estructura): revisar cabecera")
        run_checks(inv)
        return inv

    def classify(self, inv: Invoice, rules: dict[int, RuleResult]) -> tuple[list[LineDecision], str]:
        payload = {
            "factura": {
                "numero": inv.invoice_number, "fecha": inv.invoice_date, "emisor": inv.issuer,
                "compania": inv.company_name, "moneda": inv.currency,
            },
            "lineas": [
                {
                    "line_index": l.index, "descripcion": l.description, "cantidad": l.quantity,
                    "unidades": l.units, "coste_neto": l.net_cost,
                    "pistas_reglas": {
                        "tipo": rules[l.index].line_type, "segmentos": rules[l.index].segments,
                        "candidatos_cc": rules[l.index].candidates, "metodo": rules[l.index].match_method,
                        "notas": rules[l.index].notes,
                    },
                }
                for l in inv.lines
            ],
        }
        response = self.client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            # Breakpoint explícito al final del system (la KB, idéntica en todas las facturas):
            # la 2.ª factura en adelante lee la KB de caché en vez de pagarla entera.
            system=[{"type": "text", "text": self.system, "cache_control": {"type": "ephemeral"}}],
            output_config={"effort": "high", "format": {"type": "json_schema", "schema": self.schema}},
            messages=[{
                "role": "user",
                "content": "Clasifica todas las líneas de esta factura. Devuelve una entrada por line_index.\n\n"
                           + json.dumps(payload, ensure_ascii=False, indent=1),
            }],
        )
        if response.stop_reason == "refusal":
            raise RuntimeError(f"Claude rechazó la factura {inv.invoice_number}")
        if response.stop_reason == "max_tokens":
            raise RuntimeError(f"Respuesta truncada para la factura {inv.invoice_number}")
        text = next(b.text for b in response.content if b.type == "text")
        data = json.loads(text)
        u = response.usage
        log.info("Claude %s: in %s (caché escrita %s, leída %s) / out %s · req=%s", inv.invoice_number,
                 u.input_tokens, getattr(u, "cache_creation_input_tokens", 0),
                 getattr(u, "cache_read_input_tokens", 0), u.output_tokens, response._request_id)
        by_index = {d["line_index"]: d for d in data["lines"]}
        out = []
        for line in inv.lines:
            d = by_index.get(line.index)
            if d is None:
                out.append(LineDecision(line.index, "other", None, "Others", "UNKNOWN", 0, True,
                                        "Claude no devolvió esta línea", "claude"))
                continue
            out.append(LineDecision(
                line_index=line.index, line_type=d["line_type"],
                cc_code=None if d["cc_code"] == "NONE" else d["cc_code"],
                cc_country=d["cc_country"], cc_segment=d["cc_segment"],
                confidence=max(0, min(100, int(d["confidence"]))),
                needs_review=bool(d["needs_review"]), rationale=d["rationale"], source="claude",
            ))
        return out, data.get("invoice_notes", "")
