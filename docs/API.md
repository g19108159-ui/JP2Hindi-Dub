# HTTP API

Base URL: `http://<host>:8080`. Public routes are open; `/api/admin/*` needs
`Authorization: Bearer $ADMIN_TOKEN`; `/internal/*` needs a worker token.

## Public

### `GET /api/health`

```json
{
  "ok": true, "service": "jp2h-backend", "version": "1.0.0",
  "workersOnline": 2, "jobsActive": 1,
  "providers": { "colab1": 10, "colab2": 20, "kaggle": 30, "local": 100 },
  "time": "2026-12-16T14:31:00.000Z"
}
```

### `GET /api/config`

Upload limits for the SPA: `{ "maxUploadBytes": 536870912, "maxBgmBytes": 67108864 }`.

### `POST /api/jobs`

`multipart/form-data`:

| Field | Required | Notes |
| --- | --- | --- |
| `video` | yes | mp4/mov/webm/mkv/ogv/avi/m4v, ≤ `MAX_UPLOAD_BYTES` |
| `bgm` | no | mp3/wav/m4a/aac/ogg/flac/opus, ≤ `MAX_BGM_BYTES` |
| `voice_reference` | no | Hindi voice sample for cloning |
| `clone_consent` | with `voice_reference` | must be `true` |
| `max_speakers` | no | 1–6, default 4 |

```json
{ "job": { "id": "b8d1…", "status": "queued", "stage": "queued", "progress": 0, … } }
```

### `GET /api/jobs/:id`

Returns the job plus `speakers`, `segments`, `metrics` and `downloads` once finished:

```json
{
  "job": {
    "id": "b8d1…", "status": "completed", "stage": "package", "progress": 1,
    "speakers": { "S01": { "voice": "hi-female-priyamvada", "gender": "female", "segments": 4 } },
    "segments": [{ "start": 0.4, "end": 6.1, "speaker": "S01", "text": "सबसे पहले…", "emotion": "angry" }],
    "downloads": {
      "video": "/api/jobs/b8d1…/download/video",
      "srt": "/api/jobs/b8d1…/download/srt",
      "audio": "/api/jobs/b8d1…/download/audio"
    }
  }
}
```

### `GET /api/jobs/:id/events`

Server-sent events. Each frame is `data: {"stage","message","progress"}`; the stream
closes when the job reaches a terminal state. Clients should fall back to polling
`GET /api/jobs/:id` every few seconds if the stream drops.

### `GET /api/jobs/:id/download/{video|srt|audio}`

Attachment download of the dubbed MP4, the Hindi SRT or the dialogue-only WAV.
`GET /api/jobs/:id/preview/video` serves the same file inline for `<video>` playback.

### `DELETE /api/jobs/:id`

Cancels a queued/assigned/processing job. Workers see the cancellation on their next
progress report and stop at the next checkpoint.

## Worker (internal)

All routes require `Authorization: Bearer <worker-token>` and `X-Worker-Id: <id>`.

| Route | Purpose |
| --- | --- |
| `POST /internal/workers/heartbeat` | hardware, GPU, capacity, `base_url`, `provider` |
| `POST /internal/queue/claim` | atomically claim the next job for this provider |
| `GET /internal/jobs/:id/input` | download the source video |
| `GET /internal/jobs/:id/bgm` | download the background music |
| `GET /internal/jobs/:id/clone` | download the voice reference |
| `POST /internal/jobs/:id/progress` | `{progress, stage, message}`; response `{cancel: bool}` |
| `POST /internal/jobs/:id/checkpoint` | `{checkpoint, stage}` — persists resume state |
| `POST /internal/jobs/:id/complete` | multipart: `video`, `srt`, `audio`, `result` JSON |
| `POST /internal/jobs/:id/fail` | `{error, retryable, resume_stage}` |
| `GET /internal/jobs/:id/probe` | ownership check used by the health prober |

`POST /internal/queue/claim` returns `204 No Content` when there is nothing to do, or when
a higher-priority worker is online.

## Admin

| Route | Purpose |
| --- | --- |
| `GET /api/admin/workers` | worker list with health, GPU, capacity, active jobs |
| `POST /api/admin/workers` | register a worker `{id, name, provider, base_url, token, priority}` |
| `PATCH /api/admin/workers/:id` | update priority/capacity/status |
| `DELETE /api/admin/workers/:id` | remove a worker |
| `POST /api/admin/workers/:id/probe` | probe one worker now |
| `POST /api/admin/workers/probe-all` | probe every worker with a base URL |
| `GET /api/admin/stats` | job counts by status, worker stats, recent jobs |

Worker tokens are encrypted with AES-256-GCM (`JP2H_SECRET`) before they are written to
PostgreSQL; the API never returns the plaintext.

## Engine API (worker process)

The Python worker also exposes a small FastAPI surface on `JP2H_PORT` (default 8000),
useful for debugging a single worker:

| Route | Purpose |
| --- | --- |
| `GET /health` | hardware, capabilities, active jobs, backend connectivity |
| `GET /v1/hardware` | hardware + capability report |
| `POST /v1/jobs` | submit a local job (multipart `file`, `options`, `bgm`) |
| `GET /v1/jobs/{id}` | job state, stage, progress, log tail |
| `POST /v1/jobs/{id}/cancel` | cancel |
| `GET /v1/jobs/{id}/artifact/{name}` | `video`, `srt`, `audio` artefacts |
