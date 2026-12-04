"""Orquestación de una ejecución (un batch): Inbox -> extracción -> RAG -> score -> Coda ->
informe -> correo -> Processed. Cada paso deja rastro en el Job Log."""
from __future__ import annotations

import csv
import io
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from .classifier import ClaudeClassifier, rules_only
from .coda import Coda
from .config import ROOT, Settings
from .extractor import parse_invoice
from .knowledge import Knowledge, apply_rules
from .report import build_report
from .scoring import GREEN, RED, YELLOW, ScoredInvoice, score_invoice, score_line

log = logging.getLogger("agent")
TZ = ZoneInfo("Europe/Madrid")
AGENT_NAME = "Agent RPA"


@dataclass
class RunOptions:
    dry_run: bool = False            # no escribe en Coda/Drive ni envía correo
    local_inbox: Path | None = None  # lee PDFs de una carpeta local en vez de Drive
    use_claude: bool = True


@dataclass
class RunResult:
    job_id: str
    invoices: list[ScoredInvoice] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    report_path: Path | None = None
    report_url: str = ""
    status: str = "Completed"


# ---------------- Knowledge Base ----------------
def _public_doc_text(doc_id: str) -> str:
    r = requests.get(f"https://docs.google.com/document/d/{doc_id}/export?format=txt", timeout=30)
    r.raise_for_status()
    return r.content.decode("utf-8-sig")


def _public_sheet(sheet_id: str, name: str) -> list[dict]:
    r = requests.get(f"https://docs.google.com/spreadsheets/d/{sheet_id}/gviz/tq",
                     params={"tqx": "out:csv", "sheet": name}, timeout=30)
    r.raise_for_status()
    return [{k: v for k, v in row.items() if k} for row in csv.DictReader(io.StringIO(r.content.decode("utf-8")))]


def load_knowledge(s: Settings, coda: Coda | None = None) -> Knowledge:
    # El manual y las tablas están compartidos por enlace: se leen en vivo por su exportación
    # pública, así el agente no necesita ningún permiso sobre el Drive de Ilerna.
    manual = _public_doc_text(s.rag_doc_id)
    examples = _public_sheet(s.rag_sheet_id, "Ejemplos de Campañas")
    master = _public_sheet(s.rag_sheet_id, "Maestro CC")
    ccs = {r["CC_CODE"].strip(): r.get("CC_NAME", "").strip() for r in master if r.get("CC_CODE", "").strip()}
    if coda:  # el maestro oficial de destino es la tabla Cost Centers de Coda (la usa el lookup)
        coda_ccs = coda.cost_centers()
        missing = set(ccs) ^ set(coda_ccs)
        if missing:
            log.warning("Maestro GSheet y Cost Centers de Coda difieren en: %s", sorted(missing))
        ccs = coda_ccs or ccs
    kb = Knowledge(manual_text=manual, examples=[e for e in examples if e.get("CAMPAIGN_NAME_EXAMPLE")],
                   cost_centers=ccs)
    log.info("Knowledge Base: manual %s caracteres, %s ejemplos, %s alias, %s centros de coste",
             len(manual), len(kb.examples), len(kb.alias_index), len(kb.cost_centers))
    return kb


# ---------------- Ejecución ----------------
def run(s: Settings, opts: RunOptions, google=None) -> RunResult:
    start = datetime.now(TZ)
    job_id = f"JOB-{start:%Y%m%d-%H%M%S}"
    res = RunResult(job_id=job_id)
    log.info("=== %s · inicio %s ===", job_id, start.isoformat(timespec="seconds"))

    coda = Coda(s.coda_token, s.coda_doc_id, s.coda_invoice_table, s.coda_detail_table, s.coda_joblog_table)
    kb = load_knowledge(s, coda)

    # 1. Recepción: facturas nuevas en Inbox
    if opts.local_inbox:
        files = [{"id": str(p), "name": p.name, "webViewLink": p.as_uri()} for p in sorted(opts.local_inbox.glob("*.pdf"))]
    else:
        files = google.list_pdfs(s.drive_inbox_id)
    log.info("Inbox: %s PDF", len(files))
    if not files:
        res.status = "Completed"
        res.warnings.append("Inbox vacío: nada que procesar")
        return res

    if not opts.dry_run:
        coda.upsert_job({"job_id": job_id, "start": f"{start:%Y-%m-%d %H:%M:%S}", "invoices": 0,
                         "green": 0, "yellow": 0, "red": 0})

    classifier = None
    if opts.use_claude:
        try:
            classifier = ClaudeClassifier(kb, s.anthropic_model)
        except Exception as e:  # sin credenciales de Anthropic
            res.warnings.append(f"Claude no disponible ({e}); se clasifica solo con reglas")

    # 2. Extracción + RAG + score
    for f in files:
        data = Path(f["id"]).read_bytes() if opts.local_inbox else google.download(f["id"])
        inv = parse_invoice(f["name"], data)
        if not inv.is_google_ads:
            res.warnings.append(f"{f['name']}: no es una factura de Google Ads; se deja en Inbox sin procesar")
            continue
        if not inv.lines and classifier:
            log.info("%s: el parser no reconoce la estructura, se extrae con Claude", f["name"])
            try:
                inv = classifier.extract(f["name"], data)
            except Exception as e:
                res.warnings.append(f"{f['name']}: extracción con Claude fallida: {e}")
        rules = {l.index: apply_rules(l.description, kb) for l in inv.lines}
        notes = ""
        try:
            decisions, notes = classifier.classify(inv, rules) if classifier else rules_only(inv, rules)
        except Exception as e:
            log.exception("Clasificación con Claude fallida")
            res.warnings.append(f"{inv.invoice_number or f['name']}: Claude falló ({e}); se usan solo reglas")
            decisions, notes = rules_only(inv, rules)
        scored = [score_line(l, rules[l.index], d, s.green_threshold, s.yellow_threshold)
                  for l, d in zip(inv.lines, decisions)]
        si = score_invoice(inv, scored, notes)
        si.file = f  # type: ignore[attr-defined]
        res.invoices.append(si)
        res.warnings += [f"{inv.invoice_number}: {w}" for w in inv.warnings]
        log.info("%s %s · score %s · %s · V/A/R %s/%s/%s", f["name"], inv.invoice_number, si.score, si.status,
                 si.count(GREEN), si.count(YELLOW), si.count(RED))

    # 2b. Controles entre facturas: duplicados dentro del lote y contra el histórico de Coda
    _cross_invoice_checks(res, coda)

    # 3. Coda: cabeceras y detalle
    now = datetime.now(TZ)
    done = [si for si in res.invoices if si.status != "Error"]
    for si in res.invoices:
        if si.status == "Error":
            res.warnings.append(f"{si.invoice.file_name}: no se pudo procesar con garantías; se deja en Inbox")
    new_names = {si.invoice.file_name: f"{job_id}-{si.invoice.file_name}" for si in done}
    inv_rows, det_rows = [], []
    for si in res.invoices:
        i, f = si.invoice, si.file  # type: ignore[attr-defined]
        inv_rows.append({
            "invoice_id": i.invoice_number or i.file_name, "date": i.invoice_date, "company": i.company_name,
            "vat": i.company_vat, "total": f"{i.total_amount:.2f}" if i.total_amount is not None else "",
            "currency": i.currency, "status": si.status, "score": si.score, "processed_by": AGENT_NAME,
            "processed_at": now.isoformat(timespec="seconds"), "job": job_id,
            "original_url": f"{f['webViewLink']} ({i.file_name})",
            "processed_url": f"{f['webViewLink']} ({new_names[i.file_name]})" if i.file_name in new_names else "",
        })
        for sl in si.lines:
            det_rows.append({
                "invoice_id": i.invoice_number, "campaign": sl.line.description, "cost": sl.line.net_cost,
                "currency": sl.line.currency if sl.line.currency in ("EUR", "USD") else None,
                "cc_code": sl.decision.cc_code or "", "rag_score": sl.score, "review": sl.review_required,
                "processed_at": f"{now:%Y-%m-%d %H:%M}", "cc_country": sl.decision.cc_country,
                "resolution": {GREEN: "Processed", YELLOW: "Warning", RED: "Error"}[sl.status],
            })
    if not opts.dry_run:
        coda.upsert_invoices(inv_rows)
        coda.upsert_details(det_rows)
        log.info("Coda: %s facturas, %s líneas", len(inv_rows), len(det_rows))

    # 4. Gestión de archivos: Inbox -> Processed con marca de batch
    if not opts.dry_run and not opts.local_inbox:
        for si in done:
            f = si.file  # type: ignore[attr-defined]
            google.move_and_rename(f["id"], new_names[si.invoice.file_name], s.drive_inbox_id, s.drive_processed_id)
        log.info("Drive: %s facturas movidas a Processed", len(done))

    # 5. Informe PDF -> Reports, correo y cierre del Job Log
    end = datetime.now(TZ)
    counts = {c: sum(si.count(c) for si in res.invoices) for c in (GREEN, YELLOW, RED)}
    res.status = ("Errored" if any(si.status == "Error" for si in res.invoices)
                  else "Revision Needed" if counts[YELLOW] or counts[RED] else "Completed")
    coda_link = "" if opts.dry_run else coda.job_row_link(job_id)
    coda_link = coda_link or s.coda_doc_url
    job = {"job_id": job_id, "start": f"{start:%Y-%m-%d %H:%M:%S}", "end": f"{end:%Y-%m-%d %H:%M:%S}",
           "status": res.status, "green": counts[GREEN], "yellow": counts[YELLOW], "red": counts[RED]}
    pdf = build_report(job, res.invoices, res.warnings, coda_link)
    out_dir = ROOT / "out"
    out_dir.mkdir(exist_ok=True)
    res.report_path = out_dir / f"{job_id}-informe.pdf"
    res.report_path.write_bytes(pdf)
    _write_audit(out_dir / f"{job_id}-auditoria.json", job, res)

    if not opts.dry_run:
        if not opts.local_inbox:
            res.report_url = google.upload_pdf(s.drive_reports_id, res.report_path.name, pdf)
            if s.notify_to:
                google.send_email(s.notify_to, _subject(job, res), _email_html(job, res, coda_link),
                                  (res.report_path.name, pdf), s.notify_from)
                log.info("Correo enviado a %s", s.notify_to)
        review = counts[YELLOW] + counts[RED]
        summary = [f"{review} líneas requieren revisión humana (Review Required en Invoice Detail; "
                   f"motivos en el informe PDF)"] if review else []
        coda.upsert_job({**{k: job[k] for k in ("job_id", "end", "status", "green", "yellow", "red")},
                         "invoices": len(done), "report_url": res.report_url,
                         "errors": "\n".join(summary + res.warnings) or "Sin incidencias"})
    log.info("=== %s · %s · %s facturas · V/A/R %s/%s/%s ===", job_id, res.status, len(done),
             counts[GREEN], counts[YELLOW], counts[RED])
    return res


def _cross_invoice_checks(res: RunResult, coda: Coda) -> None:
    """Lo que no se ve mirando una factura sola:
    - una factura que ya se procesó en otro batch (se reprocesa, pero se avisa);
    - un ajuste/abono/servicio con el mismo concepto e importe en otra factura (posible
      abono o cargo duplicado): la línea va a revisión aunque su clasificación sea buena.
    Las campañas pueden repetirse legítimamente entre facturas, así que solo se vigilan los
    conceptos que no son campaña."""
    try:
        history = coda.invoice_history()
        past_lines = coda.detail_history()
    except Exception as e:
        res.warnings.append(f"No se pudo leer el histórico de Coda para detectar duplicados: {e}")
        history, past_lines = {}, []

    batch_ids = {si.invoice.invoice_number for si in res.invoices}
    for si in res.invoices:
        prev_job = history.get(si.invoice.invoice_number)
        if prev_job:
            res.warnings.append(f"{si.invoice.invoice_number}: ya estaba registrada en Coda ({prev_job}); "
                                "se reprocesa y se actualizan sus filas")

    seen: dict[tuple[str, float], set[str]] = {}
    for inv_id, concept, cost in past_lines:
        if inv_id not in batch_ids:
            seen.setdefault((concept, round(cost, 2)), set()).add(inv_id)
    for si in res.invoices:
        for sl in si.lines:
            if sl.rule.line_type == "campaign":
                continue
            seen.setdefault((sl.line.description, round(sl.line.net_cost, 2)), set()).add(si.invoice.invoice_number)

    for si in res.invoices:
        for sl in si.lines:
            if sl.rule.line_type == "campaign":
                continue
            others = sorted(seen.get((sl.line.description, round(sl.line.net_cost, 2)), set())
                            - {si.invoice.invoice_number})
            if not others:
                continue
            msg = (f"Posible duplicado: el mismo concepto e importe ({sl.line.net_cost:.2f} €) aparece también "
                   f"en {', '.join(others)}")
            sl.reasons.append(msg)
            sl.decision.rationale = f"{msg}. {sl.decision.rationale}"
            sl.review_required = True
            if sl.status == GREEN:
                sl.status = YELLOW
            res.warnings.append(f"{si.invoice.invoice_number} línea {sl.line.index}: {msg}")
        if si.status == "Processed" and any(l.status != GREEN for l in si.lines):
            si.status = "Warning"


def _write_audit(path: Path, job: dict, res: RunResult) -> None:
    """Rastro completo de cada decisión (reglas, Claude, score) para auditoría."""
    data = {"job": job, "warnings": res.warnings, "invoices": [{
        "file": si.invoice.file_name, "invoice_number": si.invoice.invoice_number, "score": si.score,
        "status": si.status, "extraction_score": si.invoice.extraction_score, "checks": si.invoice.checks,
        "extraction_method": si.invoice.extraction_method, "claude_notes": si.notes,
        "lines": [{
            "index": sl.line.index, "description": sl.line.description, "net_cost": sl.line.net_cost,
            "rule": {"type": sl.rule.line_type, "method": sl.rule.match_method, "candidates": sl.rule.candidates,
                     "confidence": sl.rule.confidence, "notes": sl.rule.notes},
            "decision": {"source": sl.decision.source, "type": sl.decision.line_type, "cc_code": sl.decision.cc_code,
                         "cc_country": sl.decision.cc_country, "cc_segment": sl.decision.cc_segment,
                         "confidence": sl.decision.confidence, "needs_review": sl.decision.needs_review,
                         "rationale": sl.decision.rationale},
            "rag_confidence": sl.rag_confidence, "score": sl.score, "status": sl.status,
            "review_required": sl.review_required, "reasons": sl.reasons,
        } for sl in si.lines],
    } for si in res.invoices]}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def _subject(job: dict, res: RunResult) -> str:
    return (f"[Agent RPA] {job['job_id']} · {job['status']} · {len(res.invoices)} facturas · "
            f"{job['yellow'] + job['red']} líneas a revisar")


def _email_html(job: dict, res: RunResult, coda_link: str) -> str:
    rows = "".join(
        f"<tr><td>{si.invoice.invoice_number}</td><td>{si.invoice.total_amount:,.2f} {si.invoice.currency}</td>"
        f"<td>{si.score}</td><td>{si.status}</td><td>{si.count(GREEN)}/{si.count(YELLOW)}/{si.count(RED)}</td></tr>"
        for si in res.invoices)
    return f"""<p>Hola,</p>
<p>El agente ha terminado la ejecución <b>{job['job_id']}</b> ({job['start']} → {job['end']}).
Estado: <b>{job['status']}</b>.</p>
<p>Líneas: <b style="color:#187B34">{job['green']} verdes</b> ·
<b style="color:#9A6700">{job['yellow']} amarillas (revisión)</b> ·
<b style="color:#A91E1E">{job['red']} rojas</b>.</p>
<table border="1" cellpadding="4" cellspacing="0" style="border-collapse:collapse;font-size:13px">
<tr><th>Factura</th><th>Total</th><th>Score</th><th>Estado</th><th>V/A/R</th></tr>{rows}</table>
<p>Informe completo adjunto (PDF), también en la carpeta Reports:
<a href="{res.report_url}">{res.report_url}</a><br>
Job Log en Coda: <a href="{coda_link}">{coda_link}</a></p>
<p>— Agent RPA</p>"""
