#!/usr/bin/env bash
set -euo pipefail

REPO_RAW="https://raw.githubusercontent.com/camelkazembe1-stack/media-production/main"
APP_DIR="$HOME/.local/lib/media-production"
CONFIG_DIR="$HOME/.config"
STATE_DIR="$HOME/.local/state/media-production"
SERVICE_DIR="$HOME/.config/systemd/user"
ENV_FILE="$CONFIG_DIR/media-production.env"
SERVICE_FILE="$SERVICE_DIR/media-production.service"
WATCH_DIR="$HOME/Videos/jamal"

if [[ ! -r /dev/tty ]]; then
  echo "Run this installer from a terminal so it can ask for your Vercel website address." >&2
  exit 1
fi

printf "\nMedia Production local background service installer\n"
printf "Enter the exact Vercel website origin (example: https://media-production.vercel.app): "
IFS= read -r VERCEL_ORIGIN </dev/tty
if [[ ! "$VERCEL_ORIGIN" =~ ^https://[A-Za-z0-9.-]+(:[0-9]+)?$ ]]; then
  echo "A valid HTTPS origin is required (no path or trailing slash)." >&2
  exit 1
fi

command -v python3 >/dev/null || { echo "Python 3 is required." >&2; exit 1; }
command -v curl >/dev/null || { echo "curl is required." >&2; exit 1; }
command -v systemctl >/dev/null || { echo "systemd is required on this Ubuntu computer." >&2; exit 1; }

mkdir -p "$APP_DIR" "$CONFIG_DIR" "$STATE_DIR" "$SERVICE_DIR" "$WATCH_DIR"
curl -fsSL "$REPO_RAW/media_production.py" -o "$APP_DIR/media_production.py"
curl -fsSL "$REPO_RAW/youtube_integration.py" -o "$APP_DIR/youtube_integration.py"

TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
cat > "$ENV_FILE" <<EOF
MEDIA_PRODUCTION_TOKEN=$TOKEN
MEDIA_PRODUCTION_DATA=$HOME/.local/share/media-production
MEDIA_PRODUCTION_FOLDER=$WATCH_DIR
MEDIA_PRODUCTION_HOST=127.0.0.1
MEDIA_PRODUCTION_PORT=8080
MEDIA_PRODUCTION_SERVER=http://127.0.0.1:8080
MEDIA_PRODUCTION_ALLOWED_ORIGINS=$VERCEL_ORIGIN
EOF
chmod 600 "$ENV_FILE"

cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=Media Production private bucket and publishing agent
After=default.target

[Service]
Type=simple
EnvironmentFile=$ENV_FILE
WorkingDirectory=$APP_DIR
ExecStart=/usr/bin/python3 $APP_DIR/media_production.py run
Restart=always
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=default.target
EOF

# Linger keeps the per-user service running after logout and starts it at boot.
if ! loginctl enable-linger "$USER" 2>/dev/null; then
  sudo loginctl enable-linger "$USER"
fi
systemctl --user daemon-reload
systemctl --user enable --now media-production.service

echo
echo "Media Production is installed and running in the background."
echo "Private bucket: $HOME/.local/share/media-production/bucket"
echo "Capacity: exactly 1,000,000,000 bytes (1 GB)"
echo "Local API: http://127.0.0.1:8080"
echo "Watched folder: $WATCH_DIR"
echo "The service is configured to restart after crashes and start after reboot."
echo "Keep this computer powered on and connected to the internet."
