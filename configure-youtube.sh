#!/usr/bin/env bash
set -euo pipefail

ENV_FILE="$HOME/.config/media-production.env"
SERVICE="media-production.service"

if [[ ! -f "$ENV_FILE" ]]; then
  echo "Media Production is not installed. Run install-local.sh first." >&2
  exit 1
fi
if [[ ! -r /dev/tty ]]; then
  echo "Run this setup from a terminal." >&2
  exit 1
fi

printf "\nConfigure direct YouTube authorization for Media Production\n"
printf "Google OAuth Desktop client ID: "
IFS= read -r CLIENT_ID </dev/tty
printf "Google OAuth Desktop client secret: "
IFS= read -r -s CLIENT_SECRET </dev/tty
printf "\n"
if [[ -z "$CLIENT_ID" || -z "$CLIENT_SECRET" ]]; then
  echo "Both Google OAuth values are required." >&2
  exit 1
fi

python3 - "$ENV_FILE" "$CLIENT_ID" "$CLIENT_SECRET" <<'PY'
import pathlib, sys
path = pathlib.Path(sys.argv[1])
values = {
    "MEDIA_PRODUCTION_GOOGLE_CLIENT_ID": sys.argv[2],
    "MEDIA_PRODUCTION_GOOGLE_CLIENT_SECRET": sys.argv[3],
    "MEDIA_PRODUCTION_YOUTUBE_REDIRECT_URI": "http://127.0.0.1:8080/oauth/youtube/callback",
}
lines = path.read_text().splitlines() if path.exists() else []
for key, value in values.items():
    lines = [line for line in lines if not line.startswith(key + "=")]
    lines.append(key + "=" + value)
path.write_text("\n".join(lines) + "\n")
path.chmod(0o600)
PY

systemctl --user restart "$SERVICE"
echo "YouTube OAuth credentials saved privately and Media Production restarted."
echo "Open the dashboard and choose Connect YouTube."
