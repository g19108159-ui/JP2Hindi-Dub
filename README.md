# JP2Hindi Dub

Japanese → Hindi AI video dubbing. Upload a Japanese video, press **DUB TO HINDI**, get a
Hindi-dubbed MP4 plus a synchronised Hindi SRT.

Everything here is free and open source: Whisper (ASR), pyannote-style ECAPA embeddings
(diarisation), NLLB-200 or a local Qwen model (translation), Piper or XTTS (Hindi voices)
and FFmpeg (rendering). No paid API is required anywhere in the pipeline.

```
frontend/    React + Vite single page app (mobile first, one button)
backend/     Node.js/Express API, PostgreSQL job queue, GPU scheduler, storage
ai-engine/   Python dubbing engine (ASR → diarise → translate → cast → TTS → sync → render)
workers/     Colab / Kaggle worker notebooks + local worker launcher
tests/       Unit, integration and full end-to-end dubbing tests
docs/        Architecture, setup, worker and API documentation
deploy/      Docker Compose, nginx, systemd and env templates
```

## What actually works

Verified in this repository by `tests/e2e_dub.sh` (real models, real FFmpeg, no mocks):

| Step | Evidence |
| --- | --- |
| Upload + queue | job created, claimed by the highest-priority online worker |
| Japanese ASR | faster-whisper transcribes the source audio |
| Character detection | 2 speakers found on the test interview (223 Hz / 118 Hz) |
| Hindi translation | sentences rebuilt from ASR fragments, NLLB-200 distilled 600M, colloquial post-editing (see `docs/LIMITATIONS.md` for the measured ceiling) |
| Voice casting | S01 → `hi-female-priyamvada`, S02 → `hi-male-pratham` (distinct voices) |
| Emotion | per-line prosody tags (`angry`, `sad`, `happy`, `neutral`) drive pitch/rate |
| Timing sync | dub fits the original timeline, ±1.5 s on the full file |
| Render | H.264 + AAC MP4, original Japanese dialogue muted |
| Subtitles | Hindi SRT with ordered cues |
| Hindi check | the rendered dialogue track is re-transcribed by Whisper in Hindi |
| Failover | job re-queued to the next provider when a worker dies, checkpoint preserved |

## Quick start (local, CPU or GPU)

```bash
# 1. Postgres
sudo -u postgres psql -c "CREATE ROLE jp2h LOGIN PASSWORD 'jp2h_dev_pw';"
sudo -u postgres psql -c "CREATE DATABASE jp2h OWNER jp2h;"

# 2. Python engine
python -m venv .venv && . .venv/bin/activate
pip install -e ai-engine

# 3. Backend
cd backend && npm install && cd ..
cp .env.example .env        # then edit tokens
cd backend && npm run migrate && cd ..

# 4. Run the pieces
scripts/jp2h-dev.sh start                      # postgres + API/SPA + worker, auto-restarting
scripts/jp2h-dev.sh status
# or run them by hand:
#   cd backend  && npm start                   # API + SPA on :8080
#   cd ai-engine && python -m jp2h.cli serve   # worker, pulls jobs from :8080
#   cd frontend && npm install && npm run dev  # optional dev UI on :5173
```

`scripts/jp2h-dev.sh` keeps every process alive (a crashed or restarted backend comes back
in a few seconds) and writes `var/log/{backend,worker,supervisor}.log`.

Open <http://127.0.0.1:8080>, drop a Japanese video, press **DUB TO HINDI**.

Models are downloaded once into `JP2H_MODEL_DIR` (default `./models`) and cached:
Whisper `small`/`large-v3`, `facebook/nllb-200-distilled-600M`, three Hindi Piper voices
and the ECAPA speaker-embedding model.

## Uploads

Videos stream straight to disk (multer), 512 MB per job (`MAX_UPLOAD_BYTES`). The SPA
retries a dropped upload up to three times and reports the real HTTP status, and every
attempt is logged as `[upload] …` in the backend log:

```bash
scripts/jp2h-dev.sh logs 40 backend | grep upload
```

If uploads fail with a network error, check in this order:

1. `var/log/backend.log` — did the request arrive (`[upload] http 201`, `aborted by client`,
   `rejected …`)?
2. The reverse proxy body limit. nginx needs `client_max_body_size 600m`,
   `client_body_timeout 900s` and `proxy_request_buffering off` on `/api/jobs`
   (`deploy/nginx.conf` has all three). A proxy that closes the connection instead of
   answering 413 looks exactly like a network error in the browser.
3. `curl -sS -o /dev/null -w '%{http_code}\n' -F video=@clip.mp4 http://127.0.0.1:8080/api/jobs`
   — if curl works and the browser does not, the browser is on a stale connection or a
   different origin; reload once.

## GPU workers

The backend never calls out to a GPU directly. Workers **pull** work, so a free Colab or
Kaggle session behind NAT works without a public IP:

1. `workers/colab_worker_1.ipynb` — Colab GPU 1 (priority 10)
2. `workers/colab_worker_2.ipynb` — Colab GPU 2 (priority 20)
3. `workers/kaggle_worker.ipynb` — Kaggle GPU (priority 30)

The scheduler always prefers Colab 1, falls back to Colab 2, then Kaggle, and any local
worker last. Notebooks are generated from `workers/build_notebooks.py`.

See [docs/WORKERS.md](docs/WORKERS.md) for the full runbook and the free-tier limits the
design respects.

## Tests

```bash
# unit + integration (real models, small fixtures)
/workspace/.venv/bin/python -m pytest tests/ -q

# backend API, queue, scheduler, failover
cd backend && npm test

# full end-to-end dub: upload → worker → MP4 + SRT → Whisper verification
tests/e2e_dub.sh                       # uses tests/fixtures/himeji-interview.ogv
tests/e2e_dub.sh /path/to/japanese.mp4 # or any Japanese clip you own
```

The E2E script needs a Japanese clip with speech. The bundled fixtures are not
committed (they are third-party media), so drop your own file at
`tests/fixtures/himeji-interview.ogv` or pass a path as the first argument.

## Documentation

- [docs/SETUP.md](docs/SETUP.md) — installation, configuration, production deployment
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — how the pipeline, queue and scheduler fit together
- [docs/WORKERS.md](docs/WORKERS.md) — Colab/Kaggle runbook, failover and limits
- [docs/API.md](docs/API.md) — public and internal HTTP APIs
- [docs/LIMITATIONS.md](docs/LIMITATIONS.md) — what cannot be automated (and why)

## Security notes

- Worker tokens are stored AES-256-GCM encrypted with `JP2H_SECRET`; plaintext is never persisted.
- Admin endpoints require `ADMIN_TOKEN`; worker endpoints require a per-worker bearer token.
- Uploads are validated by extension *and* MIME type, size capped by `MAX_UPLOAD_BYTES`.
- Rate limiting uses a fixed `TRUST_PROXY` hop count so `X-Forwarded-For` cannot be spoofed.
- Voice cloning requires an explicit consent checkbox and is limited to voices you own.
