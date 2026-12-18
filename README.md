# Sean WhatsApp Bot (Antigravity Bridge)

Bot WhatsApp lokal untuk mengendalikan **Google Antigravity** langsung dari WhatsApp, lengkap dengan Second Brain bersama, akses multi-project, Google Workspace (Drive, Docs, Sheets, Gmail), Browser Automation (Chrome), dan kirim/terima media.

## Fitur Utama
- **WhatsApp QR Bridge (`src/index.js`)**: Login via QR terminal (`@whiskeysockets/baileys`), mendukung whitelist nomor (`ALLOWED_NUMBERS`) dan chat ke diri sendiri (`ALLOW_SELF_CHAT=true`), serta reaksi progres (`⏳`, `✅`, `❌`).
- **Google Workspace Tools (`python/google_workspace_tools.py`)**: Cari, download (otomatis terkirim ke WA via `outbox/`), upload file Google Drive, baca Google Docs/Sheets, dan cari/baca/kirim Gmail.
- **Browser Automation MCP (`@playwright/mcp`)**: Menggerakkan Google Chrome dengan profil persisten (`browser-profile/`) atau menyambung ke Chrome lewat CDP (`BROWSER_CDP_ENDPOINT`).
- **Second Brain Bersama (Obsidian-compatible)**: Folder `second-brain` terhubung ke Bot WA sekaligus `%USERPROFILE%\.gemini\GEMINI.md` milik Antigravity Desktop.
- **Multi-Workspace & Global Skills**: Otomatis mendeteksi folder `scratch`, `AndroidStudioProjects`, serta skills lokal Antigravity.
- **Kirim & Terima Media WA**: Foto, voice note/audio, video pendek (maks 15 MB), dan dokumen dari WA masuk ke `inbox/`, dan file/gambar/audio yang ditaruh agen di `outbox/` otomatis dikirim balik ke WA.

## Persiapan Awal
1. Salin `.env.example` menjadi `.env`, lalu isi `GEMINI_API_KEY` dari [Google AI Studio](https://aistudio.google.com/apikey).
2. **Aktifkan Akses Google Drive, Docs, Sheets, Gmail (Opsi A — API/OAuth):**
   - Di Google Cloud Console (`https://console.cloud.google.com/apis/credentials`), aktifkan **Google Drive API**, **Google Docs API**, **Google Sheets API**, dan **Gmail API**.
   - Buat **OAuth client ID** tipe **Desktop app**, download JSON-nya, dan simpan sebagai `google_credentials.json` di folder project ini.
   - Jalankan `.\auth-google.ps1` di PowerShell dan login 1x di browser.
3. **Login Chrome untuk Browser Automation (Opsi B — Drive, YouTube, Sosmed):**
   - Jalankan `.\open-bot-chrome.ps1` untuk membuka Chrome profil bot (`browser-profile/`), lalu login ke akun Google/YouTube/sosmed kamu dan tutup jendelanya.
   - Atau jalankan `.\open-debug-chrome.ps1` dan isi `BROWSER_CDP_ENDPOINT=http://localhost:9222` di `.env`.

## Menjalankan Bot
```powershell
cd <path-ke-folder-repo>
.\start.ps1
```

## Perintah di WhatsApp
- `/help` — Daftar perintah
- `/status` — Cek kondisi, model, Browser MCP, Google Workspace, & workspace aktif
- `/jobs` — Cek daftar tugas background yang sedang berjalan
- `/projects` — Daftar folder project di PC
- `/memory` — Baca catatan Second Brain bersama
- `/ws <path>` — Pindah workspace utama (mis. `/ws C:\path\ke\project`)
- `/model <nama>` — Ganti model (mis. `/model gemini-3.5-flash-lite`)
- `/backend <gemini|openai>` — Ganti backend API
- `/new [perintah]` atau `/reset` — Hentikan tugas aktif & mulai sesi baru
- `/stop` — Hentikan tugas yang sedang berjalan

## Deploy ke VPS Linux (24/7)
Folder `deploy/` sudah berisi script setup otomatis untuk Ubuntu/Debian:
1. Upload/clone repository ini ke VPS.
2. Jalankan di VPS:
   ```bash
   chmod +x deploy/setup-vps.sh
   ./deploy/setup-vps.sh
   ```
3. Salin `.env`, `auth_info_baileys/`, `google_credentials.json`, dan `google_token.json` dari laptop ke VPS (atau isi `.env` di VPS — pastikan `BROWSER_CHANNEL=chromium` & `BROWSER_HEADLESS=true` di VPS).
4. Jalankan `sudo systemctl enable --now wa-antigravity-bot` agar aktif 24/7 dan otomatis menyala saat VPS reboot.
