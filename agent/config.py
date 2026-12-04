"""Configuración del agente: todo sale de .env (nunca del código)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _env(name: str, default: str | None = None, required: bool = False) -> str:
    value = os.getenv(name, default)
    if required and not value:
        raise RuntimeError(f"Falta la variable {name} en .env (ver .env.example)")
    return value or ""


@dataclass(frozen=True)
class Settings:
    # Google (OAuth de usuario: cliente de escritorio + token guardado en _privado/)
    google_client_secret: Path
    google_token: Path
    drive_inbox_id: str
    drive_processed_id: str
    drive_reports_id: str
    rag_doc_id: str
    rag_sheet_id: str
    # Coda
    coda_token: str
    coda_doc_id: str
    coda_invoice_table: str
    coda_detail_table: str
    coda_joblog_table: str
    coda_doc_url: str
    # Claude
    anthropic_model: str
    # Notificación
    notify_to: str
    notify_from: str
    # Umbrales de calidad
    green_threshold: int
    yellow_threshold: int

    @classmethod
    def load(cls) -> "Settings":
        return cls(
            google_client_secret=ROOT / _env("GOOGLE_OAUTH_CLIENT_FILE", "_privado/oauth-client.json"),
            google_token=ROOT / _env("GOOGLE_OAUTH_TOKEN_FILE", "_privado/token.json"),
            drive_inbox_id=_env("DRIVE_INBOX_FOLDER_ID"),
            drive_processed_id=_env("DRIVE_PROCESSED_FOLDER_ID"),
            drive_reports_id=_env("DRIVE_REPORTS_FOLDER_ID"),
            rag_doc_id=_env("RAG_DOC_ID", "1gry0wpeU9Gb1nuIbyfUc6GL3dg7_LzA5flBINys0cnc"),
            rag_sheet_id=_env("RAG_SHEET_ID", "16SgIDkzdipXTnvrK3qMXD0pQlYy_4kIzF-yBvMhYEUo"),
            coda_token=_env("CODA_API_TOKEN", required=True),
            coda_doc_id=_env("CODA_DOC_ID", "W0lBmJUZ6T"),
            coda_invoice_table=_env("CODA_INVOICE_TABLE", "grid-YvWxZ4sk9V"),
            coda_detail_table=_env("CODA_DETAIL_TABLE", "grid-habM0R9Fc4"),
            coda_joblog_table=_env("CODA_JOBLOG_TABLE", "grid-7JKsIp232S"),
            coda_doc_url=_env(
                "CODA_DOC_URL",
                "https://coda.io/d/Agentic-RPA-PoC_dW0lBmJUZ6T",
            ),
            anthropic_model=_env("ANTHROPIC_MODEL", "claude-opus-5-5"),
            notify_to=_env("NOTIFY_TO"),
            notify_from=_env("NOTIFY_FROM", "me"),
            green_threshold=int(_env("SCORE_GREEN", "85")),
            yellow_threshold=int(_env("SCORE_YELLOW", "60")),
        )
