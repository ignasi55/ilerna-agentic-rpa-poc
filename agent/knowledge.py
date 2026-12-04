"""Knowledge Base (RAG): manual de directrices + tablas de equivalencias + maestro de CC.

Se lee EN VIVO en cada ejecución (Google Doc, Google Sheet y la tabla Cost Centers de
Coda), de modo que si Finanzas actualiza una equivalencia, la siguiente ejecución ya la
aplica sin tocar código. Además del texto para Claude, construye un índice determinista
para resolver los casos claros sin depender del modelo.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

CAMPAIGN_SEGMENTS = ["ID", "PAIS", "MODALIDAD", "CANAL", "OBJETIVO", "TIPO", "CIUDAD", "CODIGO_REFERENCIA"]
COUNTRIES = {"ES", "FR", "IT"}
SEGMENTS = {"ONLINE", "ONSITE", "GENERIC"}
CHANNELS = {"search", "pmax", "display", "demandgen"}
NON_CAMPAIGN_HINTS = re.compile(r"ajuste|abono|devoluci|impuesto|iva|tasa|consultor|soporte|servicio|cr[ée]dito", re.I)


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", s).strip().upper()


@dataclass
class Knowledge:
    manual_text: str
    examples: list[dict]          # hoja "Ejemplos de Campañas"
    cost_centers: dict[str, str]  # CC_CODE -> CC_NAME (maestro oficial, tabla Coda)
    alias_index: dict[str, set[str]] = field(default_factory=dict)  # REF_CODE -> {CC_CODE}
    cc_index: dict[str, str] = field(default_factory=dict)          # norm(CC_CODE) -> CC_CODE

    def __post_init__(self) -> None:
        for row in self.examples:
            cc = row.get("CC_CODE", "").strip()
            for key in ("REF_CODE1", "REF_CODE2"):
                ref = row.get(key, "").strip()
                if ref and cc:
                    self.alias_index.setdefault(norm(ref), set()).add(cc)
        self.cc_index = {norm(code): code for code in self.cost_centers}

    # ---------- texto para el prompt ----------
    def as_prompt(self) -> str:
        ex_cols = ["CAMPAIGN_NAME_EXAMPLE", "REF_CODE1", "REF_CODE2", "CAMPAIGN_TYPE", "STRATEGY",
                   "ZONE", "LEVEL", "CC_COUNTRY", "CC_SEGMENT", "CC_CODE"]
        ex = "\n".join("\t".join(r.get(c, "") for c in ex_cols) for r in self.examples)
        cc = "\n".join(f"{code}\t{name}" for code, name in self.cost_centers.items())
        return (
            "<manual_de_directrices>\n" + self.manual_text.strip() + "\n</manual_de_directrices>\n\n"
            "<repositorio_de_equivalencias hoja=\"Ejemplos de Campañas\">\n" + "\t".join(ex_cols) + "\n" + ex +
            "\n</repositorio_de_equivalencias>\n\n"
            "<maestro_centros_de_coste>\nCC_CODE\tCC_NAME\n" + cc + "\n</maestro_centros_de_coste>"
        )


@dataclass
class RuleResult:
    """Lo que las reglas deterministas deducen de una línea, antes de consultar a Claude."""
    line_type: str                     # campaign | non_campaign | non_standard
    segments: dict[str, str]
    candidates: list[str]              # CC_CODE posibles
    match_method: str                  # alias_unique | alias_ambiguous | cc_code_direct | unknown_ref | none
    confidence: int
    notes: list[str]


def apply_rules(description: str, kb: Knowledge) -> RuleResult:
    parts = description.split("_")
    notes: list[str] = []
    if len(parts) != len(CAMPAIGN_SEGMENTS) or not parts[0].isdigit():
        if NON_CAMPAIGN_HINTS.search(description) or len(parts) == 1:
            return RuleResult("non_campaign", {}, ["Genérico"], "none", 55,
                              ["Concepto que no es inversión en campaña: asignación supervisada (Manual, Gestión de Excepciones)"])
        return RuleResult("non_standard", {}, [], "none", 20,
                          [f"Nomenclatura no estándar ({len(parts)} segmentos, se esperaban {len(CAMPAIGN_SEGMENTS)})"])

    seg = dict(zip(CAMPAIGN_SEGMENTS, parts))
    if seg["PAIS"].upper() not in COUNTRIES:
        notes.append(f"País desconocido: {seg['PAIS']}")
    if seg["MODALIDAD"].upper() not in SEGMENTS:
        notes.append(f"Modalidad desconocida: {seg['MODALIDAD']}")
    if seg["CANAL"].lower() not in CHANNELS:
        notes.append(f"Canal desconocido: {seg['CANAL']}")

    ref = norm(seg["CODIGO_REFERENCIA"])
    penalty = 10 * len(notes)
    if ref in kb.alias_index:
        ccs = sorted(kb.alias_index[ref])
        if len(ccs) == 1:
            return RuleResult("campaign", seg, ccs, "alias_unique", 95 - penalty,
                              notes + [f"REF '{seg['CODIGO_REFERENCIA']}' registrado en REF_CODE1/REF_CODE2 -> {ccs[0]}"])
        return RuleResult("campaign", seg, ccs, "alias_ambiguous", 65 - penalty,
                          notes + [f"REF '{seg['CODIGO_REFERENCIA']}' apunta a varios CC: {', '.join(ccs)}; decide la estrategia"])
    if ref in kb.cc_index:
        cc = kb.cc_index[ref]
        return RuleResult("campaign", seg, [cc], "cc_code_direct", 75 - penalty,
                          notes + [f"REF '{seg['CODIGO_REFERENCIA']}' no está en el repositorio de equivalencias, "
                                   f"pero coincide con el CC_CODE oficial '{cc}'"])
    return RuleResult("campaign", seg, [], "unknown_ref", 30 - penalty,
                      notes + [f"REF '{seg['CODIGO_REFERENCIA']}' no existe ni como alias ni como CC_CODE"])
