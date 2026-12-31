#!/usr/bin/env bash
set -euo pipefail

# Automated setup and systemd registration for ElysiaAI Mode 1 on a Linux VPS.
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_USER="$(whoami)"
SERVICE_NAME="elysiaai"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"

echo "=== ElysiaAI Mode 1 VPS Setup ==="
echo "Project dir : ${APP_DIR}"
echo "Run user    : ${APP_USER}"

if [ ! -f "${APP_DIR}/.env" ]; then
  echo ""
  echo "[ERROR] .env file not found in ${APP_DIR}."
  echo "Create ${APP_DIR}/.env first with your DISCORD_BOT_TOKEN, GEMINI_API_KEY, and:"
  echo "  BOT_MODE=1"
  echo "  WHISPER_WAKE_MODEL=tiny"
  echo "  WHISPER_CPU_THREADS=1"
  echo "  LIVE_VAD_RMS_THRESHOLD=450"
  echo "  VOICE_MUSIC_SILENCE_FLUSH_SEC=0.55"
  exit 1
fi

# Normalize Windows CRLF line endings in .env if uploaded from Windows.
sed -i 's/\r$//' "${APP_DIR}/.env"

echo ""
echo "[1/4] Installing system dependencies (ffmpeg, libopus0, python3-venv)..."
sudo apt-get update -y
sudo apt-get install -y ffmpeg libopus0 python3-venv

echo ""
echo "[2/4] Setting up Python virtual environment (.venv)..."
if [ ! -d "${APP_DIR}/.venv" ]; then
  python3 -m venv "${APP_DIR}/.venv"
fi
"${APP_DIR}/.venv/bin/pip" install --upgrade pip
"${APP_DIR}/.venv/bin/pip" install -r "${APP_DIR}/requirements-vps.txt"

echo ""
echo "[3/4] Installing systemd service (${SERVICE_FILE})..."
sudo tee "${SERVICE_FILE}" > /dev/null <<EOF
[Unit]
Description=ElysiaAI Discord Bot (Mode 1)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${APP_USER}
WorkingDirectory=${APP_DIR}
ExecStart=${APP_DIR}/.venv/bin/python main.py --mode 1
Restart=on-failure
RestartSec=5
Nice=5
MemoryHigh=380M
MemoryMax=480M

[Install]
WantedBy=multi-user.target
EOF

echo ""
echo "[4/4] Enabling and starting ${SERVICE_NAME} service..."
sudo systemctl daemon-reload
sudo systemctl enable "${SERVICE_NAME}"
sudo systemctl restart "${SERVICE_NAME}"

echo ""
echo "=== Setup Complete! ==="
echo "Useful commands:"
echo "  Status  : sudo systemctl status ${SERVICE_NAME}"
echo "  Logs    : journalctl -u ${SERVICE_NAME} -f"
echo "  Restart : sudo systemctl restart ${SERVICE_NAME}"
echo "  Stop    : sudo systemctl stop ${SERVICE_NAME}"
