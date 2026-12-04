"""Agente AI-RPA de facturas Google Ads.

Uso:
  python run_agent.py                 # una pasada: procesa lo que haya en Inbox
  python run_agent.py --watch 60      # vigila Inbox cada 60 s y procesa al llegar facturas
  python run_agent.py --dry-run       # todo menos escribir (sin Coda, Drive ni correo)
  python run_agent.py --local-inbox carpeta --dry-run   # prueba con PDFs locales
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

from agent.config import ROOT, Settings
from agent.pipeline import RunOptions, run


def setup_logging() -> None:
    (ROOT / "logs").mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s · %(message)s",
        handlers=[logging.StreamHandler(sys.stdout),
                  logging.FileHandler(ROOT / "logs" / "agent.log", encoding="utf-8")])
    for noisy in ("googleapiclient", "httpx", "httpx2", "urllib3", "pdfminer"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--watch", type=int, metavar="SEGUNDOS", help="vigilar Inbox cada N segundos")
    ap.add_argument("--dry-run", action="store_true", help="no escribe en Coda/Drive ni envía correo")
    ap.add_argument("--local-inbox", type=Path, help="carpeta local con PDFs (pruebas sin Drive)")
    ap.add_argument("--no-claude", action="store_true", help="clasificar solo con reglas")
    args = ap.parse_args()
    setup_logging()
    s = Settings.load()
    google = None
    if not args.local_inbox or not args.dry_run:
        from agent.google_services import Google, get_credentials
        google = Google(get_credentials(s.google_client_secret, s.google_token))
        logging.getLogger("agent").info("Google: autenticado como %s", google.whoami())
    opts = RunOptions(dry_run=args.dry_run, local_inbox=args.local_inbox, use_claude=not args.no_claude)

    if not args.watch:
        res = run(s, opts, google)
        print(f"\n{res.job_id}: {res.status} · informe en {res.report_path}")
        return 0 if res.status != "Errored" else 1

    log = logging.getLogger("agent")
    log.info("Vigilando Inbox cada %s s (Ctrl+C para parar)", args.watch)
    while True:
        try:
            if google.list_pdfs(s.drive_inbox_id):
                run(s, opts, google)
        except Exception:
            log.exception("Fallo en la ejecución; se reintenta en la siguiente vuelta")
        time.sleep(args.watch)


if __name__ == "__main__":
    sys.exit(main())
