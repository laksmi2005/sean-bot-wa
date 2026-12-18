#!/usr/bin/env bash
set -euo pipefail

# Setup script for Ubuntu / Debian VPS (24/7 Antigravity WhatsApp Bot)
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CURRENT_USER="${SUDO_USER:-$USER}"

echo "==> Installing system dependencies..."
sudo apt-get update -y
sudo apt-get install -y curl git ca-certificates python3 python3-venv python3-pip

if ! command -v node >/dev/null 2>&1 || [ "$(node -v | sed 's/v//' | cut -d. -f1)" -lt 20 ]; then
  echo "==> Installing Node.js 22 LTS..."
  curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
  sudo apt-get install -y nodejs
fi

cd "$APP_DIR"

echo "==> Installing Node.js packages..."
npm install

echo "==> Creating Python virtualenv & installing SDK + Google Workspace..."
python3 -m venv .venv
"$APP_DIR/.venv/bin/pip" install --upgrade pip
"$APP_DIR/.venv/bin/pip" install -r requirements.txt

echo "==> Installing Playwright Chromium & Linux dependencies..."
npx playwright install chromium
sudo "$APP_DIR/node_modules/.bin/playwright" install-deps chromium || true

mkdir -p "$APP_DIR/workspaces" "$APP_DIR/projects" "$APP_DIR/workspaces/second-brain" "$APP_DIR/inbox" "$APP_DIR/outbox" "$APP_DIR/logs"

if [ ! -f "$APP_DIR/.env" ]; then
  cp "$APP_DIR/deploy/.env.vps.example" "$APP_DIR/.env"
  echo "==> Created .env from deploy/.env.vps.example (JANGAN LUPA ISI GEMINI_API_KEY!)"
fi

SERVICE_FILE="/etc/systemd/system/wa-antigravity-bot.service"
echo "==> Creating systemd service at $SERVICE_FILE..."
sudo tee "$SERVICE_FILE" >/dev/null <<EOF
[Unit]
Description=Antigravity WhatsApp Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$CURRENT_USER
WorkingDirectory=$APP_DIR
ExecStart=/usr/bin/env node $APP_DIR/src/index.js
Restart=always
RestartSec=5
Environment=NODE_ENV=production

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload

echo ""
echo "=== SETUP VPS SELESAI ==="
echo "Langkah berikutnya:"
echo "1. Edit $APP_DIR/.env (isi GEMINI_API_KEY, ALLOWED_NUMBERS, dll.)"
echo "2. (Opsional) Copy auth_info_baileys/, google_credentials.json, dan google_token.json dari laptop ke $APP_DIR/"
echo "3. Jalankan sekali untuk scan QR WA (jika belum copy auth_info_baileys):"
echo "   cd $APP_DIR && npm start"
echo "4. Setelah WA terhubung, tekan Ctrl+C lalu aktifkan 24/7:"
echo "   sudo systemctl enable --now wa-antigravity-bot"
echo "   sudo journalctl -u wa-antigravity-bot -f"
