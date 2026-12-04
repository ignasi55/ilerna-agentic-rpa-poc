// Worker de la demo web: subir facturas (o usar las del piloto) y ver el análisis en directo.
// Solo analiza: NO escribe en Coda ni en Drive (eso es cosa del agente principal).
import Anthropic from "@anthropic-ai/sdk";
import {
  applyRules, classify, crossInvoiceChecks, loadKnowledge, parseInvoice, scoreInvoice, scoreLine,
  type Knowledge, type RuleResult, type ScoredInvoice,
} from "./agent";
import { pdfText } from "./pdf";

interface Env {
  ASSETS: Fetcher;
  ANTHROPIC_API_KEY: string;
  ANTHROPIC_MODEL?: string;
  RAG_DOC_ID: string;
  RAG_SHEET_ID: string;
}

const SAMPLES: Record<string, string> = {
  "factura_GADS_500.pdf": "1QLuyGnqHd4FIA_w_3DIedNG26xCD195T",
  "factura_GADS_501.pdf": "1zmbqbFDRV7GCS1_HtlqPLPYIyN_nvYUu",
  "factura_GADS_502.pdf": "1oJ6b00BALlIFK2337BUwqmvoJl3-CRbw",
  "factura_GADS_503.pdf": "1sxuvqpfMzmZxMeJFfF3-KOi6FjZLyawp",
  "factura_GADS_504.pdf": "1c584XpAt9_3Ar8cFu6qURx_emC3DlaF3",
};
const MAX_FILES = 10;
const MAX_BYTES = 5 * 1024 * 1024;
const MAX_PAGES = 20;

let kbCache: { kb: Knowledge; at: number } | null = null;
async function knowledge(env: Env): Promise<Knowledge> {
  if (kbCache && Date.now() - kbCache.at < 10 * 60 * 1000) return kbCache.kb;
  const kb = await loadKnowledge(env.RAG_DOC_ID, env.RAG_SHEET_ID);
  kbCache = { kb, at: Date.now() };
  return kb;
}

async function samplePdf(id: string): Promise<Uint8Array> {
  const r = await fetch(`https://drive.google.com/uc?export=download&id=${id}`);
  if (!r.ok) throw new Error(`No se pudo descargar la factura de ejemplo (${r.status})`);
  return new Uint8Array(await r.arrayBuffer());
}

const isPdf = (b: Uint8Array) => b.length > 4 && b[0] === 0x25 && b[1] === 0x50 && b[2] === 0x44 && b[3] === 0x46;

function serialize(si: ScoredInvoice) {
  const i = si.invoice;
  return {
    fileName: i.fileName, invoiceNumber: i.invoiceNumber, invoiceDate: i.invoiceDate, issuer: i.issuer,
    companyName: i.companyName, companyVat: i.companyVat, netAmount: i.netAmount, taxAmount: i.taxAmount,
    taxRate: i.taxRate, totalAmount: i.totalAmount, currency: i.currency, checks: i.checks, warnings: i.warnings,
    extraction: si.extraction, score: si.score, status: si.status, notes: si.notes,
    lines: si.lines.map((sl) => ({
      index: sl.line.index, description: sl.line.description, quantity: sl.line.quantity, units: sl.line.units,
      netCost: sl.line.netCost, currency: sl.line.currency, ccCode: sl.decision.ccCode, ccCountry: sl.decision.ccCountry,
      ccSegment: sl.decision.ccSegment, rationale: sl.decision.rationale, ruleMethod: sl.rule.method,
      ruleNotes: sl.rule.notes, claudeConfidence: sl.decision.confidence, ruleConfidence: sl.rule.confidence,
      score: sl.score, status: sl.status, reviewRequired: sl.reviewRequired, reasons: sl.reasons,
    })),
  };
}

async function analyze(req: Request, env: Env, send: (e: object) => Promise<void>): Promise<void> {
  const form = await req.formData();
  const inputs: { name: string; load: () => Promise<Uint8Array> }[] = [];
  for (const s of form.getAll("sample")) {
    const name = String(s);
    if (SAMPLES[name]) inputs.push({ name, load: () => samplePdf(SAMPLES[name]) });
  }
  for (const f of form.getAll("file")) {
    if (typeof f === "string") continue;
    const file = f as File;
    if (file.size > MAX_BYTES) { await send({ type: "warning", message: `${file.name}: supera 5 MB, se omite` }); continue; }
    inputs.push({ name: file.name, load: async () => new Uint8Array(await file.arrayBuffer()) });
  }
  if (!inputs.length) throw new Error("No has elegido ninguna factura");
  if (inputs.length > MAX_FILES) throw new Error(`Máximo ${MAX_FILES} facturas por análisis`);

  const now = new Date();
  const jobId = `WEB-${now.toISOString().slice(0, 19).replace(/[-:T]/g, "").replace(/(\d{8})(\d{6})/, "$1-$2")}`;
  await send({ type: "start", jobId, total: inputs.length, names: inputs.map((x) => x.name), startedAt: now.toISOString() });

  const kb = await knowledge(env);
  await send({ type: "kb", manualChars: kb.manual.length, examples: kb.examples.length, aliases: kb.alias.size, costCenters: kb.costCenters });

  const client = new Anthropic({ apiKey: env.ANTHROPIC_API_KEY });
  const model = env.ANTHROPIC_MODEL || "claude-opus-5-5";
  const results: (ScoredInvoice | null)[] = new Array(inputs.length).fill(null);

  const one = async (k: number) => {
    const { name, load } = inputs[k];
    try {
      await send({ type: "step", i: k, step: "extract", state: "running" });
      const bytes = await load();
      if (!isPdf(bytes)) throw new Error("el archivo no es un PDF");
      const { text, pages } = await pdfText(bytes);
      if (pages > MAX_PAGES) throw new Error(`demasiadas páginas (${pages})`);
      const inv = parseInvoice(name, text);
      if (!inv.isGoogleAds) throw new Error("no es una factura de Google Ads: no se procesa");
      if (!inv.lines.length) throw new Error("no se reconoce el desglose de campañas de la factura");
      await send({ type: "step", i: k, step: "extract", state: "done", detail: `${inv.invoiceNumber} · ${inv.lines.length} líneas` });

      await send({ type: "step", i: k, step: "rules", state: "running" });
      const rules = new Map<number, RuleResult>(inv.lines.map((l) => [l.index, applyRules(l.description, kb)]));
      const registered = [...rules.values()].filter((r) => r.method === "alias_unique").length;
      await send({ type: "step", i: k, step: "rules", state: "done", detail: `${registered}/${inv.lines.length} con alias registrado` });

      await send({ type: "step", i: k, step: "claude", state: "running" });
      const { decisions, notes } = await classify(client, model, kb, inv, rules);
      await send({ type: "step", i: k, step: "claude", state: "done" });

      const scored = inv.lines.map((l, j) => scoreLine(l, rules.get(l.index)!, decisions[j]));
      results[k] = scoreInvoice(inv, scored, notes);
      await send({ type: "step", i: k, step: "score", state: "done" });
      await send({ type: "invoice", i: k, data: serialize(results[k]!) });
    } catch (e) {
      const message = e instanceof Anthropic.APIError ? `Claude: ${e.message}` : e instanceof Error ? e.message : String(e);
      await send({ type: "invoice_error", i: k, name, message });
    }
  };

  // La primera factura sola (escribe la caché de la Knowledge Base); el resto en paralelo, leyéndola.
  await one(0);
  await Promise.all(inputs.slice(1).map((_, j) => one(j + 1)));

  const ok = results.filter((r): r is ScoredInvoice => r !== null);
  const warnings = crossInvoiceChecks(ok);
  for (const [k, r] of results.entries()) if (r && warnings.some((w) => w.startsWith(r.invoice.invoiceNumber))) {
    await send({ type: "invoice", i: k, data: serialize(r) });
  }
  const count = (s: string) => ok.reduce((a, si) => a + si.lines.filter((l) => l.status === s).length, 0);
  const green = count("green"), yellow = count("yellow"), red = count("red");
  const errors = results.filter((r) => r === null).length;
  await send({
    type: "batch", jobId, startedAt: now.toISOString(), endedAt: new Date().toISOString(), invoices: ok.length, errors,
    green, yellow, red, total: ok.reduce((a, si) => a + (si.invoice.totalAmount ?? 0), 0), warnings,
    status: errors ? "Errored" : yellow + red ? "Revision Needed" : "Completed",
  });
}

export default {
  async fetch(req: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    const url = new URL(req.url);
    if (url.pathname === "/api/samples") {
      return Response.json(Object.keys(SAMPLES));
    }
    if (url.pathname === "/api/analyze" && req.method === "POST") {
      const { readable, writable } = new TransformStream();
      const writer = writable.getWriter();
      const enc = new TextEncoder();
      let chain = Promise.resolve();
      const send = (e: object) => (chain = chain.then(() => writer.write(enc.encode(JSON.stringify(e) + "\n"))));
      ctx.waitUntil((async () => {
        try { await analyze(req, env, send); }
        catch (e) { await send({ type: "fatal", message: e instanceof Error ? e.message : String(e) }); }
        finally { await send({ type: "done" }); await chain; await writer.close(); }
      })());
      return new Response(readable, { headers: { "content-type": "application/x-ndjson; charset=utf-8", "cache-control": "no-store" } });
    }
    if (url.pathname.startsWith("/api/")) return new Response("Not found", { status: 404 });
    return env.ASSETS.fetch(req);
  },
} satisfies ExportedHandler<Env>;
