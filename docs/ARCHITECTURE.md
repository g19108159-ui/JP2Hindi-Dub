# Architecture

Four processes, one database, no paid services.

```
                     ┌────────────────────────────┐
  browser  ─────────►│ backend (Node/Express)     │
  (React SPA)        │  · public API              │
                     │  · PostgreSQL job queue    │
                     │  · GPU scheduler           │
                     │  · encrypted worker tokens │
                     └───────┬────────────┬───────┘
                             │            │
             pull claim      │            │  files on disk (storage/)
                             ▼            ▼
        ┌──────────────────────────┐   ┌──────────────────────────┐
        │ worker (Python, GPU)     │   │ worker (Python, GPU)     │
        │  ai-engine/jp2h          │   │  ai-engine/jp2h          │
        │  Whisper → diarise →     │   │  Colab GPU 2 / Kaggle    │
        │  translate → TTS → sync  │   └──────────────────────────┘
        └──────────────────────────┘
```

## 1. Frontend (`frontend/`)

React 18 + Vite, no UI framework, one screen. `App.jsx` holds the state machine
`idle → uploading → processing → done | error`. It talks to four endpoints only:
create job, subscribe to job events (SSE, polling fallback), cancel job, download.

The UI is intentionally minimal: upload card, optional BGM, optional consented voice
cloning, one large **DUB TO HINDI** button, live stage list, then the download panel.
English and Bengali labels are both shipped (`src/i18n.js`).

## 2. Backend (`backend/src`)

| File | Responsibility |
| --- | --- |
| `server.js` | Express app: helmet, CORS, rate limit, static SPA, routers |
| `jobs.js` | job CRUD, atomic claim, progress, checkpoint, retry accounting |
| `workers.js` | worker registry, AES-256-GCM token storage, heartbeat, health |
| `scheduler.js` | periodic health probes, offline detection, re-queueing |
| `storage.js` | per-job directory layout, upload validation, artefact paths |
| `events.js` | in-process event broker feeding the SSE stream |
| `routes/public.js` | `POST /api/jobs`, `GET /api/jobs/:id`, `/events`, `/download/*` |
| `routes/internal.js` | worker-facing: claim, progress, checkpoint, complete, fail |
| `routes/admin.js` | worker registration, stats, requeue |

### Job lifecycle

```
queued ──claim──► assigned ──progress──► processing ──complete──► completed
   ▲                  │                     │
   └──fail/lease──────┴─────────────────────┴──► failed (after max_attempts)
```

* `claim` is a single `UPDATE … WHERE status = 'queued' … RETURNING *` — atomic, so two
  workers can never take the same job.
* A claim is a lease (`LEASE_SECONDS`, default 120 s). Every progress report extends it.
  If the lease expires, the scheduler puts the job back in `queued` with `attempts + 1`.
* `fail` stores the error, keeps the checkpoint, and re-queues while attempts remain.
* `job_attempts` keeps an audit trail: which worker, which stage, why it died.

### Scheduler

`providerPriorities` drives everything: `colab1=10, colab2=20, kaggle=30, local=100`.
A claim is refused (`204`) when a *better* worker is online, so a Kaggle session never
steals work from an idle Colab worker. Health probes hit `/health` on workers that
advertise a public URL; pull-only workers are kept alive by their heartbeat instead.

## 3. AI engine (`ai-engine/jp2h`)

Nine checkpointed stages. Each stage writes real artefacts under
`WORK_DIR/<job>/artifacts` and appends to `checkpoint.json`, so a killed Colab session
resumes instead of redoing 20 minutes of work.

| Stage | Module | What it does |
| --- | --- | --- |
| `ingest` | `audio.py` | ffprobe metadata, 16 kHz mono extraction, VAD-friendly decode |
| `transcribe` | `asr.py` | faster-whisper, Japanese, word timestamps, VAD, punctuation prompt (Whisper only punctuates when the prompt shows punctuation, and punctuation measurably improves the Hindi) |
| `diarize` | `diarize.py` | ECAPA embeddings per line + agglomerative clustering with silhouette-chosen speaker count, then faint-speaker merge |
| `translate` | `grouping.py`, `translation.py`, `nllb.py` | merge Whisper fragments into sentence units (same speaker, <0.7 s pause, <=60 chars), translate whole sentences with NLLB-200 distilled 600M (batched, beam search) or a local/HTTP LLM |
| `cast` | `voicecast.py` | gender from median F0, one distinct Piper/XTTS voice per character, consistent across the film |
| `synthesize` | `tts.py`, `emotion.py` | one clip per sentence unit, so the voice performs a whole utterance; per-unit prosody (energy + pitch → emotion), Piper or XTTS, disk cache keyed by text+voice+prosody |
| `sync` | `timeline.py` | place each line on the original timeline, time-stretch within `MAX_SPEEDUP`/`MAX_SLOWDOWN`, duck overlapping lines, add BGM |
| `render` | `render.py` | FFmpeg: original audio muted, Hindi track muxed, H.264 + AAC, SRT generated. Only H.264 is stream-copied; every other codec is transcoded so the download plays everywhere |
| `package` | `pipeline.py` | result manifest: speakers, segments, metrics |

### Why the Hindi sounds natural

1. Whisper is prompted to punctuate Japanese, because NLLB translates punctuated
   sentences noticeably better than one long run-on fragment.
2. `grouping.py` rebuilds sentences from Whisper's pause-based fragments. Translating
   fragments is where literal, subject-less Hindi comes from; whole sentences keep the
   context NLLB needs. Each unit is also synthesised as one utterance, so the voice does
   not restart mid-sentence.
3. NLLB translates the sentence, then `naturalize.py` turns written Hindi into spoken
   Hindi: Devanagari-safe word boundaries, known NLLB calques rewritten
   (`बुलबुले के समय` → `बबल के ज़माने`), verb-form colloquialisation, casual pronouns
   (`आप` → `तुम` when the Japanese source is informal).
4. An optional LLM pass (`JP2H_LLM_URL` or `JP2H_LLM_MODEL`) rewrites the line for speech;
   every line is validated and falls back to the NLLB text when it comes back broken.
5. Prosody tags from `emotion.py` drive pitch and rate, so angry lines are faster and
   higher, sad lines slower and lower.

### Emotion and voice consistency

`emotion.estimate()` compares each line's RMS and F0 to the clip's speech baseline and
labels the line `angry | sad | happy | neutral`. `voicecast` assigns voices once per
speaker, so a character keeps the same Hindi voice for the whole video, while prosody
varies line by line.

## 4. Workers (`workers/`)

The engine exposes the same FastAPI app in two modes:

* **push** (`PULL_MODE=0`): the backend calls the worker directly (used when the worker has
  a public URL, e.g. behind nginx).
* **pull** (default): the worker heartbeats, claims jobs, downloads the input, runs the
  pipeline, uploads artefacts and reports progress. This is what Colab and Kaggle use,
  because they cannot accept inbound connections.

Both modes share `worker.py`; the notebooks only set environment variables and start
`python -m jp2h.cli serve`.

## Data and storage

```
storage/
  jobs/<job-id>/input/…        uploaded video + optional BGM + voice reference
  jobs/<job-id>/output/…       dubbed.mp4, hindi.srt, hindi.wav
  jobs/<job-id>/events.log     job event history (also in PostgreSQL)
```

Uploads are validated by extension and MIME type, capped at `MAX_UPLOAD_BYTES`
(default 512 MB), and served back only through authenticated download routes.
