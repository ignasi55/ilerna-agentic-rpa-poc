"""Monta el piloto en la unidad de Drive del usuario autenticado.

Crea "Agentic RPA PoC/{Inbox,Processed,Reports}", copia las facturas dummy de la carpeta
Inbox original de Ilerna y escribe los IDs de las carpetas en .env.

  python setup_drive.py            # crea (o reutiliza) carpetas y copia las facturas
  python setup_drive.py --reset    # vuelve a copiar las facturas a Inbox (para otra demo)
"""
from __future__ import annotations

import argparse
import re

from agent.config import ROOT, Settings
from agent.google_services import Google, get_credentials

SOURCE_INBOX = "1JkBc726PkMceMYNZDFfHWbqNAUjpmDl8"  # Inbox del piloto (Ilerna, solo lectura)


def set_env(key: str, value: str) -> None:
    env = ROOT / ".env"
    text = env.read_text(encoding="utf-8") if env.exists() else ""
    line = f"{key}={value}"
    text = re.sub(rf"^{key}=.*$", line, text, flags=re.M) if re.search(rf"^{key}=", text, re.M) else text.rstrip("\n") + f"\n{line}\n"
    env.write_text(text, encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", action="store_true", help="copiar de nuevo las facturas a Inbox")
    args = ap.parse_args()
    s = Settings.load()
    g = Google(get_credentials(s.google_client_secret, s.google_token))
    print("Cuenta:", g.whoami())
    root = g.find_or_create_folder("Agentic RPA PoC")
    ids = {name: g.find_or_create_folder(name, root) for name in ("Inbox", "Processed", "Reports")}
    for name, fid in ids.items():
        set_env(f"DRIVE_{name.upper()}_FOLDER_ID", fid)
        print(f"{name}: {g.folder_link(fid)}")

    existing = {f["name"] for f in g.list_pdfs(ids["Inbox"])}
    if existing and not args.reset:
        print(f"Inbox ya tiene {len(existing)} PDF: no se copia nada (usa --reset para otra demo)")
        return
    for f in g.list_pdfs(SOURCE_INBOX):
        if f["name"] not in existing:
            g.copy_file(f["id"], f["name"], ids["Inbox"])
            print("Copiada:", f["name"])


if __name__ == "__main__":
    main()
