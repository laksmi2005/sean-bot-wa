"""Google Workspace (Drive, Docs, Sheets, Gmail) custom tools for Antigravity SDK."""

from __future__ import annotations

import base64
from email.message import EmailMessage
import io
import os
import pathlib
import re
from typing import Any

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
OUTBOX_DIR = PROJECT_ROOT / "outbox"

SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
]

EXPORT_MAP: dict[str, tuple[str, str]] = {
    "application/vnd.google-apps.document": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".docx",
    ),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsx",
    ),
    "application/vnd.google-apps.presentation": (
        "application/pdf",
        ".pdf",
    ),
}


def get_credentials_path() -> pathlib.Path:
  raw = os.getenv("GOOGLE_CREDENTIALS_FILE")
  if raw and raw.strip():
    p = pathlib.Path(raw.strip()).expanduser()
    return p if p.is_absolute() else (PROJECT_ROOT / p)
  return PROJECT_ROOT / "google_credentials.json"


def get_token_path() -> pathlib.Path:
  raw = os.getenv("GOOGLE_TOKEN_FILE")
  if raw and raw.strip():
    p = pathlib.Path(raw.strip()).expanduser()
    return p if p.is_absolute() else (PROJECT_ROOT / p)
  return PROJECT_ROOT / "google_token.json"


def is_google_authorized() -> bool:
  return get_token_path().is_file()


def _get_credentials() -> Credentials:
  cred_path = get_credentials_path()
  token_path = get_token_path()

  if not token_path.is_file():
    if not cred_path.is_file():
      raise RuntimeError(
          f"File OAuth belum ada: `{cred_path}`. "
          "Download OAuth Client ID (Desktop app) JSON dari Google Cloud Console, "
          f"simpan sebagai `{cred_path.name}`, lalu jalankan `.\\auth-google.ps1` di PowerShell."
      )
    raise RuntimeError(
        "Token login Google belum dibuat. Jalankan `.\\auth-google.ps1` di PowerShell "
        "untuk login 1x via browser."
    )

  creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
  if creds.expired and creds.refresh_token:
    creds.refresh(Request())
    token_path.write_text(creds.to_json(), encoding="utf-8")
  if not creds.valid:
    raise RuntimeError(
        "Token Google tidak valid atau kedaluwarsa. Jalankan ulang `.\\auth-google.ps1`."
    )
  return creds


def _build_service(api_name: str, version: str) -> Any:
  return build(api_name, version, credentials=_get_credentials(), cache_discovery=False)


def gdrive_list_files(query: str = "", page_size: int = 15) -> str:
  """Lists or searches files and folders in the user's Google Drive.

  Args:
    query: Search keyword (e.g. 'proposal') or raw Drive query syntax (e.g.
      "mimeType='application/pdf'"). Leave empty to list recent files.
    page_size: Maximum number of files to return (1 to 50).
  """
  service = _build_service("drive", "v3")
  limit = max(1, min(int(page_size), 50))
  cleaned = query.strip()
  if not cleaned:
    q_expr = "trashed = false"
  elif any(op in cleaned for op in ("=", " contains ", " in ", "trashed")):
    q_expr = cleaned
  else:
    escaped = cleaned.replace("'", "\\'")
    q_expr = f"name contains '{escaped}' and trashed = false"

  res = (
      service.files()
      .list(
          q=q_expr,
          pageSize=limit,
          orderBy="modifiedTime desc",
          fields="files(id, name, mimeType, modifiedTime, webViewLink)",
      )
      .execute()
  )
  files = res.get("files", [])
  if not files:
    return "Tidak ada file Google Drive yang cocok."

  lines = []
  for f in files:
    lines.append(
        f"- {f.get('name')} | id: `{f.get('id')}` | type: `{f.get('mimeType')}` | "
        f"link: {f.get('webViewLink', '-')}"
    )
  return "\n".join(lines)


def gdrive_download_file(file_id: str, output_name: str = "") -> str:
  """Downloads a file from Google Drive into the WhatsApp outbox folder.

  Google Docs, Sheets, and Slides are automatically exported to .docx, .xlsx, or .pdf.

  Args:
    file_id: The Google Drive file ID.
    output_name: Optional custom filename for the saved file.
  """
  service = _build_service("drive", "v3")
  meta = service.files().get(fileId=file_id.strip(), fields="id, name, mimeType").execute()
  raw_name = output_name.strip() or meta.get("name") or f"drive_{file_id}"
  mime_type = meta.get("mimeType", "")

  OUTBOX_DIR.mkdir(parents=True, exist_ok=True)
  if mime_type in EXPORT_MAP:
    export_mime, ext = EXPORT_MAP[mime_type]
    if not raw_name.lower().endswith(ext):
      raw_name = f"{raw_name}{ext}"
    request = service.files().export_media(fileId=file_id.strip(), mimeType=export_mime)
  else:
    request = service.files().get_media(fileId=file_id.strip())

  safe_name = re.sub(r'[<>:"/\\|?*]', "_", pathlib.Path(raw_name).name)
  target_path = OUTBOX_DIR / safe_name

  buf = io.BytesIO()
  downloader = MediaIoBaseDownload(buf, request)
  done = False
  while not done:
    _, done = downloader.next_chunk()

  target_path.write_bytes(buf.getvalue())
  return (
      f"File berhasil diunduh ke `{target_path}` ({len(buf.getvalue())} bytes) "
      "dan akan otomatis dikirim ke WhatsApp."
  )


def gdrive_upload_file(local_path: str, folder_id: str = "") -> str:
  """Uploads a local file from the PC to Google Drive.

  Args:
    local_path: Absolute path to the local file to upload.
    folder_id: Optional Google Drive parent folder ID.
  """
  path_obj = pathlib.Path(local_path.strip()).expanduser()
  if not path_obj.is_file():
    raise FileNotFoundError(f"File lokal tidak ditemukan: {path_obj}")

  service = _build_service("drive", "v3")
  metadata: dict[str, Any] = {"name": path_obj.name}
  if folder_id.strip():
    metadata["parents"] = [folder_id.strip()]

  media = MediaFileUpload(str(path_obj), resumable=True)
  created = (
      service.files()
      .create(body=metadata, media_body=media, fields="id, name, webViewLink")
      .execute()
  )
  return (
      f"Upload berhasil: `{created.get('name')}` | id: `{created.get('id')}` | "
      f"link: {created.get('webViewLink', '-')}"
  )


def gdocs_read_text(document_id: str) -> str:
  """Reads the plain text contents of a Google Doc.

  Args:
    document_id: The Google Docs document ID (from its URL or Drive search).
  """
  service = _build_service("docs", "v1")
  doc = service.documents().get(documentId=document_id.strip()).execute()
  title = doc.get("title", "Untitled")
  chunks: list[str] = [f"# {title}\n"]

  for elem in doc.get("body", {}).get("content", []):
    para = elem.get("paragraph")
    if para:
      text_parts = [
          run.get("textRun", {}).get("content", "")
          for run in para.get("elements", [])
          if "textRun" in run
      ]
      line = "".join(text_parts)
      if line.strip():
        chunks.append(line.rstrip())
    table = elem.get("table")
    if table:
      for row in table.get("tableRows", []):
        cells_text = []
        for cell in row.get("tableCells", []):
          cell_parts = []
          for c_elem in cell.get("content", []):
            c_para = c_elem.get("paragraph")
            if c_para:
              cell_parts.append(
                  "".join(
                      r.get("textRun", {}).get("content", "").strip()
                      for r in c_para.get("elements", [])
                      if "textRun" in r
                  )
              )
          cells_text.append(" ".join(p for p in cell_parts if p))
        chunks.append(" | ".join(cells_text))

  return "\n".join(chunks)


def gsheets_read_range(spreadsheet_id: str, range_a1: str = "A1:Z50") -> str:
  """Reads cell values from a Google Sheet.

  Args:
    spreadsheet_id: The Google Sheets spreadsheet ID.
    range_a1: A1 notation range to read, e.g. 'Sheet1!A1:D20'.
  """
  service = _build_service("sheets", "v4")
  res = (
      service.spreadsheets()
      .values()
      .get(spreadsheetId=spreadsheet_id.strip(), range=range_a1.strip() or "A1:Z50")
      .execute()
  )
  rows = res.get("values", [])
  if not rows:
    return "Range kosong / tidak ada data."
  return "\n".join(" | ".join(str(cell) for cell in row) for row in rows)


def gmail_search_messages(query: str = "in:inbox", max_results: int = 10) -> str:
  """Searches emails in the user's Gmail account.

  Args:
    query: Gmail search query (e.g. 'in:inbox', 'is:unread', 'from:someone@gmail.com').
    max_results: Maximum number of messages to return (1 to 25).
  """
  service = _build_service("gmail", "v1")
  limit = max(1, min(int(max_results), 25))
  listing = (
      service.users()
      .messages()
      .list(userId="me", q=query.strip() or "in:inbox", maxResults=limit)
      .execute()
  )
  msgs = listing.get("messages", [])
  if not msgs:
    return "Tidak ada email yang cocok."

  lines = []
  for item in msgs:
    detail = (
        service.users()
        .messages()
        .get(
            userId="me",
            id=item["id"],
            format="metadata",
            metadataHeaders=["From", "Subject", "Date"],
        )
        .execute()
    )
    headers = {
        h["name"]: h["value"]
        for h in detail.get("payload", {}).get("headers", [])
    }
    lines.append(
        f"- id: `{item['id']}` | {headers.get('Date', '')} | "
        f"From: {headers.get('From', '-')} | "
        f"Subject: {headers.get('Subject', '(tanpa subjek)')}\n"
        f"  Snippet: {detail.get('snippet', '')}"
    )
  return "\n".join(lines)


def _extract_email_body(payload: dict[str, Any]) -> str:
  if payload.get("body", {}).get("data"):
    raw = base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="replace")
    if payload.get("mimeType") == "text/html":
      return re.sub(r"<[^>]+>", " ", raw)
    return raw
  for part in payload.get("parts", []) or []:
    if part.get("mimeType") == "text/plain" and part.get("body", {}).get("data"):
      return base64.urlsafe_b64decode(part["body"]["data"]).decode("utf-8", errors="replace")
  for part in payload.get("parts", []) or []:
    nested = _extract_email_body(part)
    if nested:
      return nested
  return ""


def gmail_read_message(message_id: str) -> str:
  """Reads the full headers and body text of a Gmail message.

  Args:
    message_id: The Gmail message ID from `gmail_search_messages`.
  """
  service = _build_service("gmail", "v1")
  msg = (
      service.users()
      .messages()
      .get(userId="me", id=message_id.strip(), format="full")
      .execute()
  )
  payload = msg.get("payload", {})
  headers = {h["name"]: h["value"] for h in payload.get("headers", [])}
  body = _extract_email_body(payload).strip()
  return (
      f"From: {headers.get('From', '-')}\n"
      f"To: {headers.get('To', '-')}\n"
      f"Date: {headers.get('Date', '-')}\n"
      f"Subject: {headers.get('Subject', '-')}\n\n"
      f"{body[:8000]}"
  )


def gmail_send_message(to: str, subject: str, body: str) -> str:
  """Sends an email using the user's Gmail account.

  Args:
    to: Recipient email address.
    subject: Email subject line.
    body: Plain-text email body.
  """
  service = _build_service("gmail", "v1")
  email = EmailMessage()
  email["To"] = to.strip()
  email["Subject"] = subject.strip()
  email.set_content(body)
  encoded = base64.urlsafe_b64encode(email.as_bytes()).decode("utf-8")
  sent = (
      service.users()
      .messages()
      .send(userId="me", body={"raw": encoded})
      .execute()
  )
  return f"Email terkirim ke {to} (id: `{sent.get('id')}`)."


def get_workspace_tools() -> list[Any]:
  """Returns all Google Workspace custom tool callables for LocalAgentConfig."""
  return [
      gdrive_list_files,
      gdrive_download_file,
      gdrive_upload_file,
      gdocs_read_text,
      gsheets_read_range,
      gmail_search_messages,
      gmail_read_message,
      gmail_send_message,
  ]
