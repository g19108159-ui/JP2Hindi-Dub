# Setup and deployment

## Requirements

| Piece | Version | Notes |
| --- | --- | --- |
| Node.js | 20+ | backend + frontend build |
| PostgreSQL | 14+ | job queue, workers, events |
| Python | 3.10+ | engine (3.11/3.12 recommended on GPU hosts) |
| FFmpeg | 5+ | must include `libx264`, `aac` |
| GPU | optional | T4 (free Colab) is enough; CPU works but slowly |

## 1. Database

```bash
sudo -u postgres psql <<'SQL'
CREATE ROLE jp2h LOGIN PASSWORD 'change-me';
CREATE DATABASE jp2h OWNER jp2h;
SQL
```

Schema lives in `backend/src/migrations/001_init.sql` and is applied by:

```bash
cd backend && DATABASE_URL=postgresql://jp2h:change-me@127.0.0.1:5432/jp2h npm run migrate
```

## 2. Engine (Python)

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e "ai-engine[full]"

# optional: voice cloning (XTTS)
pip install -e "ai-engine[clone]"
```

Models are downloaded on first use into `JP2H_MODEL_DIR` (default `./models`):
Whisper, NLLB-200-distilled-600M, the ECAPA speaker embedder and three Hindi Piper
voices. Budget ~8 GB of disk; everything is cached between jobs.

## 3. Backend

```bash
cd backend
npm install
npm run migrate
npm start          # serves the API and, if built, the SPA on PORT (default 8080)
```

`npm start`, `npm run dev` and `npm run migrate` load the root `.env`
(`node --env-file-if-exists=../.env`), so `cp .env.example .env` at the repository root
is all the backend needs. Real environment variables always win over the file.

## 4. Frontend

```bash
cd frontend
npm install
npm run build      # writes dist/, which the backend serves automatically
# or, during development:
npm run dev        # vite on :5173 with /api proxied to :8080
```

## 5. Worker

```bash
# on any machine with Python + FFmpeg (GPU strongly recommended)
export BACKEND_URL=http://127.0.0.1:8080
export WORKER_TOKEN=<from the admin API>
export WORKER_ID=local-1
export WORKER_PROVIDER=local
python -m jp2h.cli serve
```

For Colab/Kaggle see [WORKERS.md](WORKERS.md).

## Configuration

### Backend environment

| Variable | Default | Purpose |
| --- | --- | --- |
| `PORT` / `HOST` | `8080` / `0.0.0.0` | HTTP listener |
| `DATABASE_URL` | `postgresql://jp2h:jp2h_dev_pw@127.0.0.1:5432/jp2h` | PostgreSQL |
| `STORAGE_ROOT` | `<repo>/storage` | uploads and artefacts |
| `JP2H_SECRET` | dev hash | AES-256-GCM key for stored worker tokens — **set this in production** |
| `ADMIN_TOKEN` | *(empty)* | bearer token for `/api/admin/*`; admin routes are disabled when empty |
| `WORKER_TOKEN` | *(empty)* | shared bootstrap token accepted for worker registration |
| `PUBLIC_BASE_URL` | *(empty)* | absolute URL used in download links handed to workers |
| `CORS_ORIGINS` | *(empty = allow all)* | comma-separated allowlist; same-origin is always allowed |
| `TRUST_PROXY` | `1` | number of reverse proxies; keeps rate limiting honest |
| `MAX_UPLOAD_BYTES` | `536870912` | 512 MB upload cap |
| `MAX_BGM_BYTES` | `67108864` | 64 MB background-music cap |
| `LEASE_SECONDS` | `120` | how long a claim stays valid without progress |
| `WORKER_OFFLINE_SECONDS` | `45` | heartbeat age after which a worker is offline |
| `SCHEDULER_INTERVAL_MS` | `3000` | re-queue / lease sweep interval |
| `HEALTH_PROBE_INTERVAL_MS` | `20000` | `/health` probe interval for push workers |
| `JOB_MAX_ATTEMPTS` | `5` | retries before a job is marked failed |
| `PRIORITY_COLAB1` / `COLAB2` / `KAGGLE` / `LOCAL` | `10/20/30/100` | scheduler order |
| `AUTO_REGISTER_WORKERS` | `true` | register unknown workers on heartbeat |

### Engine environment

Every variable below can be set either with the `JP2H_` prefix (`JP2H_WORKER_ID`) or
plain (`WORKER_ID`); the prefixed form wins. Compose, systemd and the notebooks use the
plain form.

| Variable | Default | Purpose |
| --- | --- | --- |
| `BACKEND_URL` | *(empty)* | enables pull mode when set |
| `WORKER_TOKEN` | *(empty)* | worker bearer token |
| `WORKER_ID` / `WORKER_NAME` | generated | identity shown in the admin UI |
| `WORKER_PROVIDER` | `local` | `colab1`, `colab2`, `kaggle` or `local` |
| `PUBLIC_URL` | *(empty)* | worker URL the backend may probe (ngrok/cloudflared) |
| `PULL_MODE` | `true` | pull jobs instead of waiting for pushes |
| `POLL_INTERVAL` | `5` | claim interval (seconds) |
| `HEARTBEAT_INTERVAL` | `15` | heartbeat interval (seconds) |
| `MAX_CONCURRENT_JOBS` | `1` | jobs per worker; keep 1 on free tiers |
| `MODEL_DIR` | `./models` | model cache |
| `WORK_DIR` | `./work` | per-job scratch space |
| `WHISPER_MODEL` | `small` | `small`, `medium`, `large-v3` |
| `WHISPER_COMPUTE` | auto | `float16` on GPU, `int8` on CPU |
| `TRANSLATION_BACKEND` | `auto` | `nllb`, `llm` or `auto` |
| `TRANSLATION_MODEL` | `facebook/nllb-200-distilled-600M` | NLLB checkpoint |
| `LLM_MODEL` | `Qwen/Qwen2.5-1.5B-Instruct` | local rewrite model |
| `LLM_URL` | *(empty)* | HTTP LLM endpoint instead of a local model |
| `TTS_BACKEND` | `auto` | `piper`, `xtts` or `auto` |
| `TTS_SAMPLE_RATE` | `22050` | dialogue sample rate |
| `MAX_SPEAKERS` | `4` | diarisation cap |
| `MAX_SPEEDUP` / `MAX_SLOWDOWN` | `1.45` / `0.72` | time-stretch bounds for sync |
| `DIALOGUE_LUFS` | `-18` | Hindi dialogue loudness |
| `DUCK_DB` / `BGM_GAIN_DB` | `-12` / `-6` | BGM ducking under dialogue |
| `DEVICE` | auto | `cuda` / `cpu` |

## Production deployment

```bash
cd deploy
cp .env.example .env        # fill in JP2H_SECRET, ADMIN_TOKEN, POSTGRES_PASSWORD
docker compose up -d --build
```

That brings up PostgreSQL, the backend (API + built SPA) and one CPU worker, behind the
backend port. The backend runs `src/migrate.js` before it starts, so a fresh volume is
provisioned automatically. Model downloads are cached in the `models` volume; mount an
existing cache into `/data/models` to skip the first-job download.

The stack in this repository was built and exercised end to end on a CPU host: a 39 s
Japanese clip produced a 38.88 s H.264/AAC MP4 with two Hindi voices and a Hindi SRT,
verified by re-transcribing the rendered audio with Whisper. Add nginx/TLS with `deploy/nginx.conf` or run `deploy/install.sh` on a bare
VM to install the systemd units.

Checklist before going live:

1. `JP2H_SECRET` set to a long random value and backed up (rotating it invalidates stored
   worker tokens).
2. `ADMIN_TOKEN` set; `WORKER_TOKEN` rotated and only shared with workers you control.
3. `PUBLIC_BASE_URL` set to the public HTTPS origin, `TRUST_PROXY` matching your proxy count.
4. `CORS_ORIGINS` limited to your real front-end origins.
5. Storage on a disk with room for uploads + rendered MP4s; add a cron/retention job if
   you need automatic cleanup (see `docs/LIMITATIONS.md`).
