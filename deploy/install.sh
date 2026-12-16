#!/usr/bin/env bash
# Install JP2Hindi Dub on a Debian/Ubuntu VM with systemd.
# Usage: sudo deploy/install.sh /path/to/repo
set -euo pipefail

REPO="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
APP=/opt/jp2h
CONF=/etc/jp2h
DATA=/var/lib/jp2h

command -v node >/dev/null || { echo "install Node.js 20+ first"; exit 1; }
command -v psql >/dev/null || { echo "install PostgreSQL first"; exit 1; }
command -v ffmpeg >/dev/null || { echo "install FFmpeg first"; exit 1; }

id jp2h >/dev/null 2>&1 || useradd --system --home "$APP" --shell /usr/sbin/nologin jp2h

mkdir -p "$APP" "$CONF" "$DATA/storage" "$DATA/models" "$DATA/work"
rsync -a --delete --exclude node_modules --exclude .venv --exclude storage --exclude .git "$REPO/" "$APP/"

python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install --upgrade pip
"$APP/.venv/bin/pip" install -e "$APP/ai-engine[full]"

(cd "$APP/frontend" && npm ci --no-audit --no-fund && npm run build)
(cd "$APP/backend" && npm ci --omit=dev --no-audit --no-fund)

[ -f "$CONF/backend.env" ] || cat > "$CONF/backend.env" <<ENV
DATABASE_URL=postgresql://jp2h:CHANGE_ME@127.0.0.1:5432/jp2h
PORT=8080
STORAGE_ROOT=$DATA/storage
JP2H_SECRET=$(openssl rand -hex 32)
ADMIN_TOKEN=$(openssl rand -hex 24)
WORKER_TOKEN=$(openssl rand -hex 24)
PUBLIC_BASE_URL=https://dub.example.com
CORS_ORIGINS=https://dub.example.com
TRUST_PROXY=1
ENV

[ -f "$CONF/worker.env" ] || cat > "$CONF/worker.env" <<ENV
BACKEND_URL=http://127.0.0.1:8080
WORKER_TOKEN=CHANGE_ME
WORKER_ID=local-1
WORKER_PROVIDER=local
WORKER_PRIORITY=100
MODEL_DIR=$DATA/models
WORK_DIR=$DATA/work
WHISPER_MODEL=small
TRANSLATION_BACKEND=nllb
ENV

chown -R jp2h:jp2h "$APP" "$DATA"
chmod 640 "$CONF"/*.env && chown root:jp2h "$CONF"/*.env

install -m 644 "$APP/deploy/systemd/jp2h-backend.service" /etc/systemd/system/
install -m 644 "$APP/deploy/systemd/jp2h-worker.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now jp2h-backend.service jp2h-worker.service

echo "backend: systemctl status jp2h-backend"
echo "worker : systemctl status jp2h-worker"
echo "edit $CONF/backend.env and $CONF/worker.env, then: systemctl restart jp2h-backend jp2h-worker"
