"""Cliente mínimo de la API de Coda (v1) para las tablas Invoice, Invoice Detail y Job Log.

Se escribe por ID de columna (no por nombre) para que renombrar una columna en Coda no
rompa el agente. Las escrituras son upserts: reprocesar una factura actualiza sus filas en
lugar de duplicarlas.
"""
from __future__ import annotations

import logging
import time

import requests

log = logging.getLogger(__name__)
API = "https://coda.io/apis/v1"

# Columnas (IDs reales del doc "Agentic RPA PoC")
INV = {
    "invoice_id": "c-hX3xBIHYu-", "date": "c-9oFbtOO-Iy", "company": "c-UMKIH2xrXo",
    "vat": "c-qQ9PL3mSdR", "total": "c-4FHDaF6ff-", "currency": "c-1SaNzkI7zA",
    "status": "c-sDDxQ2SjI1", "score": "c-GPsZFHaBCn", "processed_by": "c-9uREVQgO7S",
    "processed_at": "c-ua9yM-6svP", "job": "c-F5jMeaWHV-", "original_url": "c-fSX_WkIJ6R",
    "processed_url": "c-mbUj8HSlEX",
}
DET = {
    "invoice_id": "c-Yasm8HlYkU", "campaign": "c-_4qwt85_HP", "cost": "c-JjARcPKwuB",
    "currency": "c-LEZYFiLWML", "cc_code": "c-ZmL8FnOTnN", "rag_score": "c-UOaPzk-_jG",
    "review": "c-BUVU7ZddK-", "processed_at": "c-UYIw4e_S0C", "cc_country": "c-JRV6PgO2jy",
    "resolution": "c-kFpIGghvmV",
}
JOB = {
    "job_id": "c-JYmW4NvYTe", "start": "c-D8b0qmqkAp", "end": "c-HDlCCvysia",
    "invoices": "c-riAjaUPTjJ", "green": "c-yFNvAwI31X", "yellow": "c-JZdrRoq3i8",
    "red": "c-SZd2uGYjRC", "status": "c-bfta9mIdA1", "report_url": "c-ibxrV-4Jz1",
    "errors": "c-9NbaQk7f1l",
}


class Coda:
    def __init__(self, token: str, doc_id: str, invoice_table: str, detail_table: str, joblog_table: str):
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {token}"
        self.doc = doc_id
        self.t_inv, self.t_det, self.t_job = invoice_table, detail_table, joblog_table

    def _req(self, method: str, path: str, **kw) -> dict:
        for attempt in range(5):
            url = f"{API}{path[1:]}" if path.startswith("~/") else f"{API}/docs/{self.doc}{path}"
            r = self.s.request(method, url, timeout=60, **kw)
            if r.status_code == 429:
                time.sleep(2 * (attempt + 1))
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"Coda {method} {path} -> {r.status_code}: {r.text[:300]}")
            return r.json() if r.content else {}
        raise RuntimeError(f"Coda {method} {path}: límite de peticiones")

    def wait(self, request_id: str, timeout: float = 90) -> None:
        """Las escrituras de Coda son asíncronas: espera a que se apliquen."""
        t0 = time.time()
        while time.time() - t0 < timeout:
            if self._req("GET", f"~/mutationStatus/{request_id}").get("completed"):
                return
            time.sleep(1.5)
        log.warning("Coda: la mutación %s sigue pendiente tras %ss", request_id, timeout)

    def upsert(self, table: str, rows: list[dict[str, object]], keys: list[str]) -> str:
        body = {
            "rows": [{"cells": [{"column": c, "value": v} for c, v in row.items() if v is not None]} for row in rows],
            "keyColumns": keys,
        }
        res = self._req("POST", f"/tables/{table}/rows", json=body)
        return res.get("requestId", "")

    # ----- alto nivel -----
    def upsert_job(self, values: dict[str, object]) -> None:
        rid = self.upsert(self.t_job, [{JOB[k]: v for k, v in values.items()}], [JOB["job_id"]])
        self.wait(rid)

    def upsert_invoices(self, rows: list[dict[str, object]]) -> None:
        if rows:
            self.wait(self.upsert(self.t_inv, [{INV[k]: v for k, v in r.items()} for r in rows], [INV["invoice_id"]]))

    def upsert_details(self, rows: list[dict[str, object]]) -> None:
        if rows:
            keys = [DET["invoice_id"], DET["campaign"], DET["cost"]]
            for i in range(0, len(rows), 100):
                chunk = [{DET[k]: v for k, v in r.items()} for r in rows[i:i + 100]]
                self.wait(self.upsert(self.t_det, chunk, keys))

    def cost_centers(self, table: str = "grid-KIFObs7VR9") -> dict[str, str]:
        res = self._req("GET", f"/tables/{table}/rows", params={"useColumnNames": "true", "limit": 500})
        return {r["values"]["CC_CODE"].strip(): str(r["values"].get("CC_NAME", "")).strip()
                for r in res.get("items", []) if str(r["values"].get("CC_CODE", "")).strip()}

    def _all_rows(self, table: str) -> list[dict]:
        out, token = [], None
        while True:
            params = {"limit": 500, "valueFormat": "rich"}
            if token:
                params["pageToken"] = token
            res = self._req("GET", f"/tables/{table}/rows", params=params)
            out += res.get("items", [])
            token = res.get("nextPageToken")
            if not token:
                return out

    @staticmethod
    def _plain(v) -> str:
        if isinstance(v, dict):
            return str(v.get("name") or v.get("amount") or "")
        if isinstance(v, list):
            return ", ".join(Coda._plain(x) for x in v)
        return str(v or "").strip("`")

    def invoice_history(self) -> dict[str, str]:
        """Invoice ID -> Job Log ID de las facturas que ya están en Coda."""
        return {self._plain(r["values"].get(INV["invoice_id"])): self._plain(r["values"].get(INV["job"]))
                for r in self._all_rows(self.t_inv)}

    def detail_history(self) -> list[tuple[str, str, float]]:
        """(Invoice ID, concepto, coste) de todas las líneas ya registradas."""
        out = []
        for r in self._all_rows(self.t_det):
            v = r["values"]
            cost = v.get(DET["cost"])
            amount = cost.get("amount") if isinstance(cost, dict) else cost
            try:
                out.append((self._plain(v.get(DET["invoice_id"])), self._plain(v.get(DET["campaign"])), float(amount)))
            except (TypeError, ValueError):
                continue
        return out

    def job_row_link(self, job_id: str) -> str:
        res = self._req("GET", f"/tables/{self.t_job}/rows", params={"query": f'{JOB["job_id"]}:"{job_id}"'})
        items = res.get("items", [])
        return items[0].get("browserLink", "") if items else ""
