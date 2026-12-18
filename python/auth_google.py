"""One-time OAuth browser login helper for Google Drive, Docs, Sheets, and Gmail."""

from __future__ import annotations

import pathlib
import sys

from dotenv import load_dotenv
from google_auth_oauthlib.flow import InstalledAppFlow

from google_workspace_tools import (
    SCOPES,
    get_credentials_path,
    get_token_path,
)

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent


def main() -> int:
  load_dotenv(PROJECT_ROOT / ".env")
  cred_path = get_credentials_path()
  token_path = get_token_path()

  if not cred_path.is_file():
    print(f"[ERROR] File OAuth credentials tidak ditemukan: {cred_path}")
    print("\nLangkah membuat google_credentials.json:")
    print("1. Buka https://console.cloud.google.com/apis/credentials (pakai project kamu)")
    print("2. Pastikan API berikut sudah di-enable di Library:")
    print("   - Google Drive API")
    print("   - Google Docs API")
    print("   - Google Sheets API")
    print("   - Gmail API")
    print("3. Klik '+ CREATE CREDENTIALS' -> 'OAuth client ID' -> Application type: 'Desktop app'")
    print(f"4. Download file JSON-nya dan simpan ke:\n   {cred_path}")
    print("5. Jalankan ulang script ini: .\\auth-google.ps1")
    return 1

  flow = InstalledAppFlow.from_client_secrets_file(str(cred_path), SCOPES)
  creds = flow.run_local_server(port=0)
  token_path.write_text(creds.to_json(), encoding="utf-8")
  print(f"\n[OK] Login Google berhasil! Token disimpan ke:\n{token_path}")
  return 0


if __name__ == "__main__":
  sys.exit(main())
