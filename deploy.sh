#!/usr/bin/env bash
# Deploy personalized-content-sourcing to the DigitalOcean server and (re)start
# the content dashboard on port 8090 (8080=parent, 8090 taken; using project's dashboard).
#
#   bash deploy.sh
#
set -euo pipefail

SSH_HOST="${SSH_HOST:-digitalOceanVPN}"
REMOTE_DIR="${REMOTE_DIR:-~/personalized-content-sourcing}"
PORT="${PORT:-8095}"

echo "==> rsync project to $SSH_HOST:$REMOTE_DIR"
rsync -az --delete \
  --exclude '.venv/' --exclude '.git/' --exclude '__pycache__/' \
  --exclude '*.pyc' --exclude '.DS_Store' --exclude 'tests/' \
  ./ "$SSH_HOST:$REMOTE_DIR/"

echo "==> remote: venv + deps + restart dashboard"
ssh "$SSH_HOST" "PORT=$PORT bash -s" <<'REMOTE'
set -euo pipefail
cd ~/personalized-content-sourcing
python3 -m venv .venv 2>/dev/null || true
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt
# download_urls.py needs ffmpeg (system binary) to remux HLS -> mp4. Warn, don't fail:
# the dashboard doesn't need it, but bulk downloads will error without it.
command -v ffmpeg >/dev/null || echo "  [warn] ffmpeg not found — 'apt-get install -y ffmpeg' before running sourcing.download_urls"
# restart dashboard — pkill is PORT-SPECIFIC so it never touches the parent
# project's dashboard (also 'uvicorn dashboard.app', on :8080).
pkill -f "uvicorn dashboard.app:app --host 0.0.0.0 --port ${PORT:-8095}" 2>/dev/null || true
sleep 1
nohup setsid .venv/bin/python -m uvicorn dashboard.app:app --host 0.0.0.0 --port "${PORT:-8095}" \
  > dashboard.log 2>&1 </dev/null &
disown 2>/dev/null || true
sleep 4
echo "local health:"; curl -s -o /dev/null -w "  /  -> %{http_code}\n" "http://127.0.0.1:${PORT:-8095}/" || true
REMOTE

echo "==> done. Dashboard should be at http://<server-public-ip>:$PORT/"
echo "    (data appears once MongoDB Atlas Network Access allows the server IP)"
