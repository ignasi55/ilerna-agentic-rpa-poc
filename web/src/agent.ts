// Port a TypeScript del agente de Python (agent/*.py) para la demo web.
// Misma lógica: parser determinista -> reglas del Campaign Framework -> Claude sobre la
// Knowledge Base -> score y semáforo -> controles entre facturas. Si cambias una regla,
// cámbiala en los dos sitios.
import Anthropic from "@anthropic-ai/sdk";

// ---------------------------------------------------------------- extracción
export interface Line { index: number; description: string; quantity: number | null; units: string; netCost: number; currency: string }
export interface Invoice {
  fileName: string; isGoogleAds: boolean; issuer: string; invoiceNumber: string; invoiceDate: string;
  companyName: string; companyVat: string; netAmount: number | null; taxAmount: number | null;
  taxRate: number | null; totalAmount: number | null; currency: string; lines: Line[];
  fieldConfidence: Record<string, number>; checks: Record<string, boolean>; warnings: string[];
}

const MONTHS: Record<string, number> = { jan: 1, ene: 1, feb: 2, mar: 3, apr: 4, abr: 4, may: 5, jun: 6, jul: 7, aug: 8, ago: 8, sep: 9, oct: 10, nov: 11, dec: 12, dic: 12 };
const EXPECTED_ISSUER = "Google Ireland Limited";
const AMOUNT = String.raw`-?[\d.,]+`;
const LINE_RE = new RegExp(String.raw`^(.+?)\s+([\d.,]+)\s+([^\d\s]\S*)\s+(${AMOUNT})\s*([A-Z]{3})$`);

export function parseAmount(text: string): number {
  let t = text.trim().replace(/\s/g, "");
  if (t.includes(",") && t.includes(".")) {
    t = t.lastIndexOf(".") > t.lastIndexOf(",") ? t.replace(/,/g, "") : t.replace(/\./g, "").replace(",", ".");
  } else if (t.includes(",")) {
    t = t.split(",").pop()!.length === 2 ? t.replace(",", ".") : t.replace(/,/g, "");
  }
  return Number(t);
}

function dateIso(raw: string): string {
  const m = raw.trim().match(/^(\d{1,2})\s+([A-Za-zé]{3})[a-z]*\.?\s+(\d{4})/);
  if (m && MONTHS[m[2].toLowerCase()]) {
    return `${m[3]}-${String(MONTHS[m[2].toLowerCase()]).padStart(2, "0")}-${m[1].padStart(2, "0")}`;
  }
  const d = raw.match(/^(\d{1,2})\/(\d{1,2})\/(\d{4})$/);
  if (d) return `${d[3]}-${d[2].padStart(2, "0")}-${d[1].padStart(2, "0")}`;
  return /^\d{4}-\d{2}-\d{2}$/.test(raw.trim()) ? raw.trim() : "";
}

export function extractionScore(inv: Invoice): number {
  const vals = Object.values(inv.fieldConfidence);
  if (!vals.length) return 0;
  const failed = Object.values(inv.checks).filter((ok) => !ok).length;
  return Math.max(0, Math.round(vals.reduce((a, b) => a + b, 0) / vals.length - 15 * failed));
}

export function parseInvoice(fileName: string, text: string): Invoice {
  const inv: Invoice = {
    fileName, isGoogleAds: /google\s*ads/i.test(text), issuer: "", invoiceNumber: "", invoiceDate: "",
    companyName: "", companyVat: "", netAmount: null, taxAmount: null, taxRate: null, totalAmount: null,
    currency: "", lines: [], fieldConfidence: {}, checks: {}, warnings: [],
  };
  const lines = text.split("\n").map((l) => l.trim()).filter(Boolean);
  const conf = inv.fieldConfidence;

  let m = text.match(/^(Google [A-Za-z ]+(?:Limited|LLC|Ltd\.?|S\.L\.))\s*$/m);
  inv.issuer = m ? m[1].trim() : ""; conf.issuer = m ? 100 : 0;
  m = text.match(/N[úu]mero de factura:\s*([A-Z0-9-]+)/i);
  inv.invoiceNumber = m ? m[1] : ""; conf.invoice_number = m ? 100 : 0;
  m = text.match(/Fecha:\s*([0-9]{1,2}\s+\S+\.?\s+\d{4}|\d{1,2}\/\d{1,2}\/\d{4}|\d{4}-\d{2}-\d{2})/i);
  inv.invoiceDate = m ? dateIso(m[1]) : ""; conf.invoice_date = inv.invoiceDate ? 100 : 0;

  const i = lines.findIndex((l) => l.toLowerCase().startsWith("facturar a"));
  if (i >= 0) {
    const rest = lines[i].split(":").slice(1).join(":").trim();
    inv.companyName = rest || lines[i + 1] || ""; conf.company_name = inv.companyName ? 95 : 0;
  } else conf.company_name = 0;
  m = text.match(/(?:CIF|NIF|VAT(?: ID)?)\s*:\s*([A-Z0-9-]+)/i);
  inv.companyVat = m ? m[1] : ""; conf.company_vat = m ? 100 : 0;

  const net = text.match(new RegExp(String.raw`Importe neto[^\n]*?\s(${AMOUNT})\s*([A-Z]{3})`, "i"));
  inv.netAmount = net ? parseAmount(net[1]) : null;
  const tax = text.match(new RegExp(String.raw`(?:Coste de operaciones normativas|IVA|Impuestos?)([^\n]*?)\s(${AMOUNT})\s*([A-Z]{3})`, "i"));
  inv.taxAmount = tax ? parseAmount(tax[2]) : 0;
  const rate = tax ? tax[1].match(/\((\d+(?:[.,]\d+)?)\s*%\)/) : null;
  inv.taxRate = rate ? Number(rate[1].replace(",", ".")) : null;
  const total = text.match(new RegExp(String.raw`TOTAL FACTURADO\s*(${AMOUNT})\s*([A-Z]{3})`, "i"));
  inv.totalAmount = total ? parseAmount(total[1]) : null;
  inv.currency = (total ?? net)?.[2] ?? "";
  conf.total_amount = total ? 100 : 0; conf.currency = inv.currency ? 100 : 0;

  let inDetail = false;
  for (const l of lines) {
    if (/^Descripci[óo]n\s+Cantidad/i.test(l)) { inDetail = true; continue; }
    if (!inDetail) continue;
    if (/^P[áa]gina\s+\d+/i.test(l)) { inDetail = false; continue; }
    const lm = l.match(LINE_RE);
    if (lm) {
      inv.lines.push({ index: inv.lines.length + 1, description: lm[1].trim(), quantity: parseAmount(lm[2]), units: lm[3], netCost: parseAmount(lm[4]), currency: lm[5] });
    } else inv.warnings.push(`Línea de detalle no reconocida: «${l}»`);
  }
  conf.lines = inv.lines.length && !inv.warnings.length ? 100 : inv.lines.length ? 60 : 0;
  runChecks(inv);
  return inv;
}

export function runChecks(inv: Invoice): void {
  const c = inv.checks;
  c.is_google_ads = inv.isGoogleAds;
  c.issuer_is_google_ireland = inv.issuer.toLowerCase() === EXPECTED_ISSUER.toLowerCase();
  if (!c.issuer_is_google_ireland) inv.warnings.push(`Emisor inesperado: ${inv.issuer || "no encontrado"} (se esperaba ${EXPECTED_ISSUER})`);
  const sum = Math.round(inv.lines.reduce((a, l) => a + l.netCost, 0) * 100) / 100;
  if (inv.netAmount !== null) {
    c.lines_sum_equals_net = Math.abs(sum - inv.netAmount) < 0.02;
    if (!c.lines_sum_equals_net) inv.warnings.push(`La suma de líneas (${sum.toFixed(2)}) no cuadra con el neto (${inv.netAmount.toFixed(2)})`);
  }
  if (inv.netAmount !== null && inv.totalAmount !== null) {
    c.net_plus_tax_equals_total = Math.abs(inv.netAmount + (inv.taxAmount ?? 0) - inv.totalAmount) < 0.02;
    if (!c.net_plus_tax_equals_total) inv.warnings.push("Neto + tasas no cuadra con el total facturado");
  }
  if (inv.taxRate !== null && inv.netAmount !== null && inv.taxAmount !== null) {
    const expected = Math.round(inv.netAmount * inv.taxRate) / 100;
    c.tax_matches_declared_rate = Math.abs(expected - inv.taxAmount) < 0.02;
    if (!c.tax_matches_declared_rate) inv.warnings.push(`La tasa (${inv.taxAmount.toFixed(2)}) no es el ${inv.taxRate}% del neto (${expected.toFixed(2)})`);
  }
  const seen = new Map<string, number>();
  for (const l of inv.lines) {
    const key = `${l.description}|${l.netCost}`;
    if (seen.has(key)) inv.warnings.push(`Línea ${l.index} idéntica a la línea ${seen.get(key)} (mismo concepto e importe): posible duplicado`);
    else seen.set(key, l.index);
  }
  c.has_lines = inv.lines.length > 0;
  c.currency_consistent = inv.lines.length > 0 && inv.lines.every((l) => l.currency === inv.currency);
}

// ---------------------------------------------------------------- Knowledge Base
const SEGMENTS = ["ID", "PAIS", "MODALIDAD", "CANAL", "OBJETIVO", "TIPO", "CIUDAD", "CODIGO_REFERENCIA"];
const COUNTRIES = new Set(["ES", "FR", "IT"]);
const MODALITIES = new Set(["ONLINE", "ONSITE", "GENERIC"]);
const CHANNELS = new Set(["search", "pmax", "display", "demandgen"]);
const NON_CAMPAIGN = /ajuste|abono|devoluci|impuesto|iva|tasa|consultor|soporte|servicio|cr[ée]dito/i;

export const norm = (s: string) => s.normalize("NFKD").replace(/[̀-ͯ]/g, "").replace(/\s+/g, " ").trim().toUpperCase();

export interface Knowledge {
  manual: string; examples: Record<string, string>[]; costCenters: Record<string, string>;
  alias: Map<string, Set<string>>; ccIndex: Map<string, string>;
}

function parseCsv(text: string): Record<string, string>[] {
  const rows: string[][] = [];
  let row: string[] = [], cell = "", q = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (q) {
      if (ch === '"' && text[i + 1] === '"') { cell += '"'; i++; } else if (ch === '"') q = false; else cell += ch;
    } else if (ch === '"') q = true;
    else if (ch === ",") { row.push(cell); cell = ""; }
    else if (ch === "\n") { row.push(cell); rows.push(row); row = []; cell = ""; }
    else if (ch !== "\r") cell += ch;
  }
  if (cell || row.length) { row.push(cell); rows.push(row); }
  const [header, ...body] = rows;
  return body.filter((r) => r.some((c) => c.trim())).map((r) => Object.fromEntries(header.map((h, k) => [h, r[k] ?? ""]).filter(([h]) => h)));
}

export async function loadKnowledge(docId: string, sheetId: string): Promise<Knowledge> {
  const [manualRes, exRes, ccRes] = await Promise.all([
    fetch(`https://docs.google.com/document/d/${docId}/export?format=txt`),
    fetch(`https://docs.google.com/spreadsheets/d/${sheetId}/gviz/tq?tqx=out:csv&sheet=${encodeURIComponent("Ejemplos de Campañas")}`),
    fetch(`https://docs.google.com/spreadsheets/d/${sheetId}/gviz/tq?tqx=out:csv&sheet=${encodeURIComponent("Maestro CC")}`),
  ]);
  if (!manualRes.ok || !exRes.ok || !ccRes.ok) throw new Error("No se pudo leer la Knowledge Base de Google");
  const manual = (await manualRes.text()).replace(/^﻿/, "");
  const examples = parseCsv(await exRes.text()).filter((r) => r.CAMPAIGN_NAME_EXAMPLE);
  const costCenters: Record<string, string> = {};
  for (const r of parseCsv(await ccRes.text())) if (r.CC_CODE?.trim()) costCenters[r.CC_CODE.trim()] = (r.CC_NAME ?? "").trim();
  const alias = new Map<string, Set<string>>();
  for (const r of examples) for (const k of ["REF_CODE1", "REF_CODE2"]) {
    const ref = r[k]?.trim(), cc = r.CC_CODE?.trim();
    if (ref && cc) { if (!alias.has(norm(ref))) alias.set(norm(ref), new Set()); alias.get(norm(ref))!.add(cc); }
  }
  const ccIndex = new Map(Object.keys(costCenters).map((c) => [norm(c), c]));
  return { manual, examples, costCenters, alias, ccIndex };
}

function kbPrompt(kb: Knowledge): string {
  const cols = ["CAMPAIGN_NAME_EXAMPLE", "REF_CODE1", "REF_CODE2", "CAMPAIGN_TYPE", "STRATEGY", "ZONE", "LEVEL", "CC_COUNTRY", "CC_SEGMENT", "CC_CODE"];
  const ex = kb.examples.map((r) => cols.map((c) => r[c] ?? "").join("\t")).join("\n");
  const cc = Object.entries(kb.costCenters).map(([c, n]) => `${c}\t${n}`).join("\n");
  return `<manual_de_directrices>\n${kb.manual.trim()}\n</manual_de_directrices>\n\n` +
    `<repositorio_de_equivalencias hoja="Ejemplos de Campañas">\n${cols.join("\t")}\n${ex}\n</repositorio_de_equivalencias>\n\n` +
    `<maestro_centros_de_coste>\nCC_CODE\tCC_NAME\n${cc}\n</maestro_centros_de_coste>`;
}

export interface RuleResult { lineType: "campaign" | "non_campaign" | "non_standard"; segments: Record<string, string>; candidates: string[]; method: string; confidence: number; notes: string[] }

export function applyRules(description: string, kb: Knowledge): RuleResult {
  const parts = description.split("_");
  if (parts.length !== SEGMENTS.length || !/^\d+$/.test(parts[0])) {
    if (NON_CAMPAIGN.test(description) || parts.length === 1) {
      return { lineType: "non_campaign", segments: {}, candidates: ["Genérico"], method: "none", confidence: 55, notes: ["Concepto que no es inversión en campaña: asignación supervisada (Manual, Gestión de Excepciones)"] };
    }
    return { lineType: "non_standard", segments: {}, candidates: [], method: "none", confidence: 20, notes: [`Nomenclatura no estándar (${parts.length} segmentos, se esperaban ${SEGMENTS.length})`] };
  }
  const seg = Object.fromEntries(SEGMENTS.map((s, k) => [s, parts[k]]));
  const notes: string[] = [];
  if (!COUNTRIES.has(seg.PAIS.toUpperCase())) notes.push(`País desconocido: ${seg.PAIS}`);
  if (!MODALITIES.has(seg.MODALIDAD.toUpperCase())) notes.push(`Modalidad desconocida: ${seg.MODALIDAD}`);
  if (!CHANNELS.has(seg.CANAL.toLowerCase())) notes.push(`Canal desconocido: ${seg.CANAL}`);
  const penalty = 10 * notes.length;
  const ref = norm(seg.CODIGO_REFERENCIA);
  const ccs = kb.alias.get(ref);
  if (ccs) {
    const list = [...ccs].sort();
    if (list.length === 1) return { lineType: "campaign", segments: seg, candidates: list, method: "alias_unique", confidence: 95 - penalty, notes: [...notes, `REF '${seg.CODIGO_REFERENCIA}' registrado en REF_CODE1/REF_CODE2 -> ${list[0]}`] };
    return { lineType: "campaign", segments: seg, candidates: list, method: "alias_ambiguous", confidence: 65 - penalty, notes: [...notes, `REF '${seg.CODIGO_REFERENCIA}' apunta a varios CC: ${list.join(", ")}; decide la estrategia`] };
  }
  const cc = kb.ccIndex.get(ref);
  if (cc) return { lineType: "campaign", segments: seg, candidates: [cc], method: "cc_code_direct", confidence: 75 - penalty, notes: [...notes, `REF '${seg.CODIGO_REFERENCIA}' no está en el repositorio de equivalencias, pero coincide con el CC_CODE oficial '${cc}'`] };
  return { lineType: "campaign", segments: seg, candidates: [], method: "unknown_ref", confidence: 30 - penalty, notes: [...notes, `REF '${seg.CODIGO_REFERENCIA}' no existe ni como alias ni como CC_CODE`] };
}

// ---------------------------------------------------------------- Claude
const SYSTEM_TEMPLATE = `Eres el agente de imputación de costes publicitarios del departamento de Finanzas.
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
</knowledge_base>`;

export interface Decision { lineIndex: number; lineType: string; ccCode: string | null; ccCountry: string; ccSegment: string; confidence: number; needsReview: boolean; rationale: string }

function schema(kb: Knowledge) {
  return {
    type: "object",
    properties: {
      lines: { type: "array", items: {
        type: "object",
        properties: {
          line_index: { type: "integer" },
          line_type: { type: "string", enum: ["campaign", "adjustment", "service", "tax", "other"] },
          cc_code: { type: "string", enum: [...Object.keys(kb.costCenters).sort(), "NONE"] },
          cc_country: { type: "string", enum: ["ES", "FR", "IT", "Others"] },
          cc_segment: { type: "string", enum: ["ONLINE", "ONSITE", "GENERIC", "UNKNOWN"] },
          confidence: { type: "integer" },
          needs_review: { type: "boolean" },
          rationale: { type: "string" },
        },
        required: ["line_index", "line_type", "cc_code", "cc_country", "cc_segment", "confidence", "needs_review", "rationale"],
        additionalProperties: false,
      } },
      invoice_notes: { type: "string" },
    },
    required: ["lines", "invoice_notes"],
    additionalProperties: false,
  };
}

export async function classify(client: Anthropic, model: string, kb: Knowledge, inv: Invoice, rules: Map<number, RuleResult>) {
  const payload = {
    factura: { numero: inv.invoiceNumber, fecha: inv.invoiceDate, emisor: inv.issuer, compania: inv.companyName, moneda: inv.currency },
    lineas: inv.lines.map((l) => {
      const r = rules.get(l.index)!;
      return { line_index: l.index, descripcion: l.description, cantidad: l.quantity, unidades: l.units, coste_neto: l.netCost,
        pistas_reglas: { tipo: r.lineType, segmentos: r.segments, candidatos_cc: r.candidates, metodo: r.method, notas: r.notes } };
    }),
  };
  const params = {
    model,
    max_tokens: 16000,
    betas: ["server-side-fallback-2026-07-01"],
    fallbacks: "default",
    system: [{ type: "text", text: SYSTEM_TEMPLATE.replace("{kb}", kbPrompt(kb)), cache_control: { type: "ephemeral" } }],
    output_config: { effort: "high", format: { type: "json_schema", schema: schema(kb) } },
    messages: [{ role: "user", content: "Clasifica todas las líneas de esta factura. Devuelve una entrada por line_index.\n\n" + JSON.stringify(payload, null, 1) }],
  };
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const response: any = await client.beta.messages.create(params as any);
  if (response.stop_reason === "refusal") throw new Error(`Claude rechazó la factura ${inv.invoiceNumber}`);
  if (response.stop_reason === "max_tokens") throw new Error(`Respuesta truncada para la factura ${inv.invoiceNumber}`);
  const text = response.content.find((b: { type: string }) => b.type === "text")?.text ?? "{}";
  const data = JSON.parse(text);
  const byIndex = new Map<number, Record<string, unknown>>(data.lines.map((d: { line_index: number }) => [d.line_index, d]));
  const decisions: Decision[] = inv.lines.map((l) => {
    const d = byIndex.get(l.index) as Record<string, string | number | boolean> | undefined;
    if (!d) return { lineIndex: l.index, lineType: "other", ccCode: null, ccCountry: "Others", ccSegment: "UNKNOWN", confidence: 0, needsReview: true, rationale: "Claude no devolvió esta línea" };
    return { lineIndex: l.index, lineType: String(d.line_type), ccCode: d.cc_code === "NONE" ? null : String(d.cc_code),
      ccCountry: String(d.cc_country), ccSegment: String(d.cc_segment), confidence: Math.max(0, Math.min(100, Number(d.confidence))),
      needsReview: Boolean(d.needs_review), rationale: String(d.rationale) };
  });
  return { decisions, notes: String(data.invoice_notes ?? ""), usage: response.usage };
}

// ---------------------------------------------------------------- score
export type Light = "green" | "yellow" | "red";
export interface ScoredLine { line: Line; rule: RuleResult; decision: Decision; ragConfidence: number; score: number; status: Light; reviewRequired: boolean; reasons: string[] }

export function scoreLine(line: Line, rule: RuleResult, d: Decision, green = 85, yellow = 60): ScoredLine {
  const reasons: string[] = [];
  const ruleCc = rule.candidates.length === 1 ? rule.candidates[0] : null;
  let rag: number;
  if (d.ccCode && ruleCc && d.ccCode === ruleCc) rag = Math.round((rule.confidence + d.confidence) / 2) + (rule.method === "alias_unique" ? 5 : 0);
  else if (d.ccCode && rule.candidates.includes(d.ccCode)) rag = Math.round((rule.confidence + d.confidence) / 2);
  else if (d.ccCode && ruleCc && d.ccCode !== ruleCc) { rag = Math.min(rule.confidence, d.confidence) - 15; reasons.push(`Reglas proponen ${ruleCc} y Claude ${d.ccCode}`); }
  else rag = rule.candidates.length ? Math.min(rule.confidence, d.confidence) : d.confidence;
  rag = Math.max(0, Math.min(100, rag));
  const score = Math.round(0.3 * 100 + 0.7 * rag);
  if (d.needsReview) reasons.push("Claude pide revisión");
  if (rule.method !== "alias_unique") reasons.push(`Regla: ${rule.method}`);
  if (!d.ccCode) reasons.push("Sin centro de coste asignable");
  const status: Light = !d.ccCode || score < yellow ? "red" : score >= green && !d.needsReview && rule.method === "alias_unique" ? "green" : "yellow";
  return { line, rule, decision: d, ragConfidence: rag, score, status, reviewRequired: status !== "green", reasons };
}

export interface ScoredInvoice { invoice: Invoice; lines: ScoredLine[]; score: number; status: "Processed" | "Warning" | "Error"; extraction: number; notes: string }

export function scoreInvoice(inv: Invoice, lines: ScoredLine[], notes: string): ScoredInvoice {
  const extraction = extractionScore(inv);
  if (!inv.lines.length) return { invoice: inv, lines, score: Math.floor(extraction / 2), status: "Error", extraction, notes };
  const w = lines.reduce((a, l) => a + Math.abs(l.line.netCost), 0) || 1;
  const avg = lines.reduce((a, l) => a + l.score * Math.abs(l.line.netCost), 0) / w;
  const score = Math.round(0.4 * extraction + 0.6 * avg);
  const critical = !inv.checks.lines_sum_equals_net || !inv.invoiceNumber;
  const status = critical ? "Error" : lines.some((l) => l.status !== "green") || !Object.values(inv.checks).every(Boolean) ? "Warning" : "Processed";
  return { invoice: inv, lines, score, status, extraction, notes };
}

/** Ajustes, abonos o servicios con el mismo concepto e importe en otra factura del lote. */
export function crossInvoiceChecks(invoices: ScoredInvoice[]): string[] {
  const warnings: string[] = [];
  const seen = new Map<string, Set<string>>();
  for (const si of invoices) for (const sl of si.lines) {
    if (sl.rule.lineType === "campaign") continue;
    const key = `${sl.line.description}|${sl.line.netCost.toFixed(2)}`;
    if (!seen.has(key)) seen.set(key, new Set());
    seen.get(key)!.add(si.invoice.invoiceNumber);
  }
  for (const si of invoices) {
    for (const sl of si.lines) {
      if (sl.rule.lineType === "campaign") continue;
      const others = [...(seen.get(`${sl.line.description}|${sl.line.netCost.toFixed(2)}`) ?? [])].filter((x) => x !== si.invoice.invoiceNumber).sort();
      if (!others.length) continue;
      const msg = `Posible duplicado: el mismo concepto e importe (${sl.line.netCost.toFixed(2)} €) aparece también en ${others.join(", ")}`;
      sl.reasons.push(msg);
      sl.decision.rationale = `${msg}. ${sl.decision.rationale}`;
      sl.reviewRequired = true;
      if (sl.status === "green") sl.status = "yellow";
      warnings.push(`${si.invoice.invoiceNumber} línea ${sl.line.index}: ${msg}`);
    }
    if (si.status === "Processed" && si.lines.some((l) => l.status !== "green")) si.status = "Warning";
  }
  return warnings;
}
