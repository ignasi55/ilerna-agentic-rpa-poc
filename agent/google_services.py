"""Google Drive, Sheets y Gmail con OAuth de usuario (cliente de escritorio).

Se usa OAuth de usuario y no una cuenta de servicio porque las cuentas de servicio no tienen
cuota de almacenamiento en "Mi unidad": no podrían subir el informe PDF a la carpeta Reports.
La primera ejecución abre el navegador para autorizar; el token se guarda en _privado/.
"""
from __future__ import annotations

import base64
import io
from email.message import EmailMessage
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaIoBaseUpload

SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/gmail.send",
]
FOLDER_MIME = "application/vnd.google-apps.folder"


def get_credentials(client_file: Path, token_file: Path) -> Credentials:
    creds = None
    if token_file.exists():
        creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    else:
        if not client_file.exists():
            raise RuntimeError(f"Falta el cliente OAuth en {client_file} (ver README, 'Preparar Google Cloud')")
        flow = InstalledAppFlow.from_client_secrets_file(str(client_file), SCOPES)
        creds = flow.run_local_server(port=0, prompt="consent")
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(creds.to_json(), encoding="utf-8")
    return creds


class Google:
    def __init__(self, creds: Credentials):
        self.drive = build("drive", "v3", credentials=creds, cache_discovery=False)
        self.sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)
        self.gmail = build("gmail", "v1", credentials=creds, cache_discovery=False)

    # ---------- Drive ----------
    def whoami(self) -> str:
        return self.drive.about().get(fields="user(emailAddress)").execute()["user"]["emailAddress"]

    def list_pdfs(self, folder_id: str) -> list[dict]:
        q = f"'{folder_id}' in parents and mimeType='application/pdf' and trashed=false"
        res = self.drive.files().list(q=q, fields="files(id,name,webViewLink,createdTime)",
                                      orderBy="name", pageSize=200, supportsAllDrives=True,
                                      includeItemsFromAllDrives=True).execute()
        return res.get("files", [])

    def download(self, file_id: str) -> bytes:
        buf = io.BytesIO()
        dl = MediaIoBaseDownload(buf, self.drive.files().get_media(fileId=file_id, supportsAllDrives=True))
        done = False
        while not done:
            _, done = dl.next_chunk()
        return buf.getvalue()

    def move_and_rename(self, file_id: str, new_name: str, from_folder: str, to_folder: str) -> str:
        f = self.drive.files().update(fileId=file_id, addParents=to_folder, removeParents=from_folder,
                                      body={"name": new_name}, fields="id,webViewLink",
                                      supportsAllDrives=True).execute()
        return f["webViewLink"]

    def upload_pdf(self, folder_id: str, name: str, data: bytes) -> str:
        media = MediaIoBaseUpload(io.BytesIO(data), mimetype="application/pdf")
        f = self.drive.files().create(body={"name": name, "parents": [folder_id]}, media_body=media,
                                      fields="id,webViewLink", supportsAllDrives=True).execute()
        return f["webViewLink"]

    def export_doc_text(self, doc_id: str) -> str:
        data = self.drive.files().export(fileId=doc_id, mimeType="text/plain").execute()
        return data.decode("utf-8") if isinstance(data, bytes) else str(data)

    def find_or_create_folder(self, name: str, parent: str = "root") -> str:
        q = f"name='{name}' and mimeType='{FOLDER_MIME}' and '{parent}' in parents and trashed=false"
        found = self.drive.files().list(q=q, fields="files(id)").execute().get("files", [])
        if found:
            return found[0]["id"]
        return self.drive.files().create(body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent]},
                                         fields="id").execute()["id"]

    def copy_file(self, file_id: str, name: str, parent: str) -> str:
        return self.drive.files().copy(fileId=file_id, body={"name": name, "parents": [parent]},
                                       fields="id", supportsAllDrives=True).execute()["id"]

    def folder_link(self, folder_id: str) -> str:
        return f"https://drive.google.com/drive/folders/{folder_id}"

    # ---------- Sheets ----------
    def sheet_records(self, sheet_id: str, sheet_name: str) -> list[dict]:
        values = self.sheets.spreadsheets().values().get(spreadsheetId=sheet_id, range=f"'{sheet_name}'").execute()
        rows = values.get("values", [])
        if not rows:
            return []
        header = rows[0]
        return [{h: (r[i] if i < len(r) else "") for i, h in enumerate(header) if h} for r in rows[1:] if any(r)]

    # ---------- Gmail ----------
    def send_email(self, to: str, subject: str, html: str, attachment: tuple[str, bytes] | None = None,
                   sender: str = "me") -> str:
        msg = EmailMessage()
        msg["To"] = to
        msg["Subject"] = subject
        if sender != "me":
            msg["From"] = sender
        msg.set_content("Este correo necesita un cliente con HTML.")
        msg.add_alternative(html, subtype="html")
        if attachment:
            msg.add_attachment(attachment[1], maintype="application", subtype="pdf", filename=attachment[0])
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        return self.gmail.users().messages().send(userId="me", body={"raw": raw}).execute()["id"]
