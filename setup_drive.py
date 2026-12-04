"""Monta el piloto en la unidad de Drive del usuario autenticado.

Crea "Agentic RPA PoC/{Inbox,Processed,Reports}", deja en Inbox las facturas dummy del
piloto (descargadas de su enlace público) y escribe los IDs de las carpetas en .env.

  python setup_drive.py            # crea (o reutiliza) carpetas y sube las facturas
  python setup_drive.py --reset    # devuelve a Inbox lo procesado, con su nombre original

La app solo tiene permiso drive.file: ve exclusivamente lo que ella misma ha creado.
"""
from __future__ import annotations

import argparse
import re

import requests

from agent.config import ROOT, Settings
from agent.google_services import Google, get_credentials

# Facturas dummy del piloto (carpeta Inbox original de Ilerna, compartida por enlace)
SOURCE_INVOICES = {
    "factura_GADS_500.pdf": "1QLuyGnqHd4FIA_w_3DIedNG26xCD195T",
    "factura_GADS_501.pdf": "1zmbqbFDRV7GCS1_HtlqPLPYIyN_nvYUu",
    "factura_GADS_502.pdf": "1oJ6b00BALlIFK2337BUwqmvoJl3-CRbw",
    "factura_GADS_503.pdf": "1sxuvqpfMzmZxMeJFfF3-KOi6FjZLyawp",
    "factura_GADS_504.pdf": "1c584XpAt9_3Ar8cFu6qURx_emC3DlaF3",
}
BATCH_PREFIX = re.compile(r"^JOB-\d{8}-\d{6}-")


def set_env(key: str, value: str) -> None:
    env = ROOT / ".env"
    text = env.read_text(encoding="utf-8") if env.exists() else ""
    line = f"{key}={value}"
    if re.search(rf"^{key}=", text, re.M):
        text = re.sub(rf"^{key}=.*$", line, text, flags=re.M)
    else:
        text = text.rstrip("\n") + f"\n{line}\n"
    env.write_text(text, encoding="utf-8")


def public_pdf(file_id: str) -> bytes:
    r = requests.get("https://drive.google.com/uc", params={"export": "download", "id": file_id}, timeout=60)
    r.raise_for_status()
    if not r.content.startswith(b"%PDF"):
        raise RuntimeError(f"{file_id} no devolvió un PDF (¿sigue compartido por enlace?)")
    return r.content


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", action="store_true", help="devolver a Inbox las facturas procesadas")
    args = ap.parse_args()
    s = Settings.load()
    g = Google(get_credentials(s.google_client_secret, s.google_token))
    print("Cuenta:", g.whoami())
    root = g.find_or_create_folder("Agentic RPA PoC")
    ids = {name: g.find_or_create_folder(name, root) for name in ("Inbox", "Processed", "Reports")}
    for name, fid in ids.items():
        set_env(f"DRIVE_{name.upper()}_FOLDER_ID", fid)
        print(f"{name}: {g.folder_link(fid)}")

    if args.reset:
        for f in g.list_pdfs(ids["Processed"]):
            original = BATCH_PREFIX.sub("", f["name"])
            g.move_and_rename(f["id"], original, ids["Processed"], ids["Inbox"])
            print(f"Devuelta a Inbox: {f['name']} -> {original}")
        return

    existing = {f["name"] for f in g.list_pdfs(ids["Inbox"])}
    for name, file_id in SOURCE_INVOICES.items():
        if name in existing:
            print("Ya está en Inbox:", name)
            continue
        g.upload_pdf(ids["Inbox"], name, public_pdf(file_id))
        print("Subida a Inbox:", name)


if __name__ == "__main__":
    main()
