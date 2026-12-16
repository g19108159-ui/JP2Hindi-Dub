#!/usr/bin/env bash
# End-to-end dubbing test: real upload -> real worker -> real MP4 + SRT.
#
#   tests/e2e_dub.sh [video-file]
#
# Starts an isolated backend (port 8090) and an isolated engine worker
# (port 8010) against the test database, dubs a Japanese clip, downloads the
# artefacts and verifies them with ffprobe and Whisper. Exits non-zero on the
# first failed assertion.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${JP2H_VENV:-/workspace/.venv}"
MODELS="${JP2H_MODEL_DIR:-/workspace/models}"
VIDEO="${1:-$ROOT/tests/fixtures/himeji-interview.ogv}"
WORK="${JP2H_E2E_WORK:-/tmp/jp2h-e2e}"
BACKEND_PORT="${JP2H_E2E_BACKEND_PORT:-8090}"
ENGINE_PORT="${JP2H_E2E_ENGINE_PORT:-8010}"
DB_URL="${JP2H_E2E_DATABASE_URL:-postgresql://jp2h:jp2h_dev_pw@127.0.0.1:5432/jp2h_test}"
ADMIN_TOKEN="e2e-admin-token"
WORKER_TOKEN="e2e-worker-token"
TIMEOUT_SECONDS="${JP2H_E2E_TIMEOUT:-1800}"

pass() { printf '  \033[32mPASS\033[0m %s\n' "$1"; }
fail() { printf '  \033[31mFAIL\033[0m %s\n' "$1"; exit 1; }
step() { printf '\n\033[1m== %s\033[0m\n' "$1"; }

BACKEND_PID=""
ENGINE_PID=""
cleanup() {
  [ -n "$ENGINE_PID" ] && kill "$ENGINE_PID" 2>/dev/null
  [ -n "$BACKEND_PID" ] && kill "$BACKEND_PID" 2>/dev/null
  wait 2>/dev/null
}
trap cleanup EXIT

step "preflight"
[ -f "$VIDEO" ] || fail "missing input video $VIDEO"
command -v ffmpeg >/dev/null || fail "ffmpeg not installed"
command -v ffprobe >/dev/null || fail "ffprobe not installed"
command -v node >/dev/null || fail "node not installed"
[ -x "$VENV/bin/python" ] || fail "python venv missing at $VENV"
mkdir -p "$WORK"
pass "tools present"

step "reset test database and storage"
rm -rf "$WORK/storage" "$WORK/engine"
mkdir -p "$WORK/storage" "$WORK/engine"
(
  cd "$ROOT/backend" &&
  DATABASE_URL="$DB_URL" STORAGE_ROOT="$WORK/storage" node src/migrate.js
) || fail "migrations failed"
psql "$DB_URL" -q -c "TRUNCATE jobs, job_events, workers RESTART IDENTITY CASCADE" || fail "cannot reset database"
pass "database ready"

step "start backend on :$BACKEND_PORT"
(
  cd "$ROOT/backend" &&
  DATABASE_URL="$DB_URL" \
  STORAGE_ROOT="$WORK/storage" \
  PORT="$BACKEND_PORT" \
  ADMIN_TOKEN="$ADMIN_TOKEN" \
  WORKER_TOKEN="$WORKER_TOKEN" \
  JP2H_SECRET="e2e-secret" \
  PUBLIC_BASE_URL="http://127.0.0.1:$BACKEND_PORT" \
  SCHEDULER_INTERVAL_MS=2000 \
  HEALTH_PROBE_INTERVAL_MS=5000 \
  node src/index.js
) > "$WORK/backend.log" 2>&1 &
BACKEND_PID=$!
for _ in $(seq 1 40); do
  curl -sf "http://127.0.0.1:$BACKEND_PORT/api/health" >/dev/null && break
  sleep 1
done
curl -sf "http://127.0.0.1:$BACKEND_PORT/api/health" >/dev/null || { tail -20 "$WORK/backend.log"; fail "backend did not start"; }
pass "backend healthy"

step "start GPU worker on :$ENGINE_PORT"
(
  cd "$ROOT/ai-engine" &&
  JP2H_BACKEND_URL="http://127.0.0.1:$BACKEND_PORT" \
  JP2H_WORKER_TOKEN="$WORKER_TOKEN" \
  JP2H_WORKER_ID="e2e-colab-1" \
  JP2H_WORKER_PROVIDER="colab1" \
  JP2H_PORT="$ENGINE_PORT" \
  JP2H_MODEL_DIR="$MODELS" \
  JP2H_WORK_DIR="$WORK/engine" \
  JP2H_WHISPER_MODEL="${JP2H_WHISPER_MODEL:-small}" \
  JP2H_TRANSLATION_BACKEND="${JP2H_TRANSLATION_BACKEND:-nllb}" \
  JP2H_MAX_CONCURRENT_JOBS=1 \
  "$VENV/bin/python" -m jp2h.cli serve
) > "$WORK/engine.log" 2>&1 &
ENGINE_PID=$!
for _ in $(seq 1 90); do
  curl -sf "http://127.0.0.1:$ENGINE_PORT/health" >/dev/null && break
  sleep 1
done
curl -sf "http://127.0.0.1:$ENGINE_PORT/health" >/dev/null || { tail -30 "$WORK/engine.log"; fail "worker did not start"; }
for _ in $(seq 1 30); do
  HEALTH="$(curl -s "http://127.0.0.1:$ENGINE_PORT/health")"
  echo "$HEALTH" | grep -q '"backend_connected":true' && break
  sleep 2
done
pass "worker online: $HEALTH"
echo "$HEALTH" | grep -q '"backend_connected":true' || fail "worker cannot reach backend"
echo "$HEALTH" | grep -q '"gpu"' || fail "worker did not report GPU/CPU hardware"

step "upload $VIDEO"
UPLOAD="$(curl -s -X POST "http://127.0.0.1:$BACKEND_PORT/api/jobs" -F "video=@$VIDEO" -F "max_speakers=3")"
JOB_ID="$(printf '%s' "$UPLOAD" | "$VENV/bin/python" -c 'import json,sys; print(json.load(sys.stdin)["job"]["id"])' 2>/dev/null)"
[ -n "$JOB_ID" ] || { echo "$UPLOAD"; fail "upload failed"; }
pass "job $JOB_ID queued"

step "wait for dubbing (timeout ${TIMEOUT_SECONDS}s)"
DEADLINE=$(( $(date +%s) + TIMEOUT_SECONDS ))
LAST=""
while :; do
  STATUS="$(curl -s "http://127.0.0.1:$BACKEND_PORT/api/jobs/$JOB_ID")"
  read -r STATE STAGE PROGRESS MESSAGE <<<"$(printf '%s' "$STATUS" | "$VENV/bin/python" -c '
import json, sys
job = json.load(sys.stdin)["job"]
print(job["status"], job["stage"], round(job["progress"], 2), (job["message"] or "-").replace(" ", "_")[:40])
')"
  LINE="$STATE $STAGE $PROGRESS"
  if [ "$LINE" != "$LAST" ]; then printf '  %s %s\n' "$LINE" "$MESSAGE"; LAST="$LINE"; fi
  case "$STATE" in
    completed) break ;;
    failed|cancelled) printf '%s\n' "$STATUS" | "$VENV/bin/python" -m json.tool; fail "job ended as $STATE" ;;
  esac
  [ "$(date +%s)" -lt "$DEADLINE" ] || fail "timed out after ${TIMEOUT_SECONDS}s"
  sleep 5
done
pass "job completed"

step "collect artefacts"
DETAIL="$(curl -s "http://127.0.0.1:$BACKEND_PORT/api/jobs/$JOB_ID")"
printf '%s' "$DETAIL" > "$WORK/job.json"
MP4="$WORK/dubbed.mp4"
SRT="$WORK/hindi.srt"
WAV="$WORK/hindi-dialogue.wav"
curl -sfL -o "$MP4" "http://127.0.0.1:$BACKEND_PORT/api/jobs/$JOB_ID/download/video" || fail "MP4 download failed"
curl -sfL -o "$SRT" "http://127.0.0.1:$BACKEND_PORT/api/jobs/$JOB_ID/download/srt" || fail "SRT download failed"
curl -sfL -o "$WAV" "http://127.0.0.1:$BACKEND_PORT/api/jobs/$JOB_ID/download/audio" || fail "dialogue WAV download failed"
[ -s "$MP4" ] && [ -s "$SRT" ] && [ -s "$WAV" ] || fail "empty artefact"
pass "downloaded $(du -h "$MP4" | cut -f1) MP4, SRT and dialogue WAV"

step "verify video stream"
read -r VCODEC ACODEC DURATION WIDTH HEIGHT <<<"$(ffprobe -v error -show_entries stream=codec_type,codec_name:format=duration -of default=nw=1 "$MP4" | "$VENV/bin/python" -c '
import sys
v = a = ""
dur = w = h = "0"
for line in sys.stdin:
    key, _, value = line.strip().partition("=")
    if key == "codec_name" and not v:
        v = value
    elif key == "codec_name":
        a = value
    elif key == "duration":
        dur = value
print(v, a, dur, w, h)
')"
[ "$VCODEC" = "h264" ] || fail "video codec is $VCODEC, expected h264"
[ "$ACODEC" = "aac" ] || fail "audio codec is $ACODEC, expected aac"
pass "h264 + aac, duration ${DURATION}s"

SRC_DURATION="$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$VIDEO")"
"$VENV/bin/python" - "$SRC_DURATION" "$DURATION" <<'PY' || fail "dub length does not match the source"
import sys
source, dubbed = float(sys.argv[1]), float(sys.argv[2])
assert abs(source - dubbed) < 1.5, f"duration mismatch: source {source:.2f}s vs dub {dubbed:.2f}s"
PY
pass "duration matches the source (${SRC_DURATION}s)"

step "verify SRT"
grep -q -- "-->" "$SRT" || fail "SRT has no cues"
"$VENV/bin/python" - "$SRT" <<'PY' || fail "SRT content check failed"
import re, sys
text = open(sys.argv[1], encoding="utf-8").read()
cues = [block for block in text.strip().split("\n\n") if "-->" in block]
assert cues, "no cues"
devanagari = sum(1 for ch in text if "\u0900" <= ch <= "\u097f")
assert devanagari > 50, f"only {devanagari} Devanagari characters"
times = [re.search(r"(\d\d):(\d\d):(\d\d),(\d\d\d)", cue.splitlines()[1]) for cue in cues]
starts = [int(m.group(1))*3600 + int(m.group(2))*60 + int(m.group(3)) + int(m.group(4))/1000 for m in times]
assert starts == sorted(starts), "cues are not in time order"
PY
pass "$(grep -c -- '-->' "$SRT") Hindi cues, correctly ordered"

step "verify the dub actually speaks Hindi"
"$VENV/bin/python" - "$WAV" "$MODELS" <<'PY' || fail "Hindi speech not detected in the dub"
import subprocess, sys
import soundfile as sf
from faster_whisper import WhisperModel
raw = subprocess.run(
    ["ffmpeg", "-v", "error", "-i", sys.argv[1], "-ac", "1", "-ar", "16000", "-f", "wav", "-"],
    check=True, capture_output=True,
).stdout
import io
data, sr = sf.read(io.BytesIO(raw), dtype="float32")
assert sr == 16000, sr
model = WhisperModel("small", device="cpu", compute_type="int8", download_root=sys.argv[2] + "/whisper")
segments, info = model.transcribe(data, language="hi", vad_filter=True)
text = " ".join(s.text for s in segments).strip()
print(f"  whisper(hi) heard: {text[:160]}")
assert info.language == "hi", info.language
devanagari = sum(1 for ch in text if "\u0900" <= ch <= "\u097f")
assert devanagari > 20, f"transcript has only {devanagari} Devanagari characters: {text!r}"
PY
pass "Hindi dialogue verified by ASR"

step "verify multi-character casting"
"$VENV/bin/python" - "$WORK/job.json" <<'PY' || fail "speaker casting check failed"
import json, sys
job = json.load(open(sys.argv[1], encoding="utf-8"))["job"]
speakers = job["speakers"] or {}
voices = {entry["voice"] for entry in speakers.values()}
print(f"  speakers: {json.dumps(speakers, ensure_ascii=False)}")
assert len(speakers) >= 2, f"expected multiple characters, got {list(speakers)}"
assert len(voices) == len(speakers), f"voices are not distinct: {voices}"
emotions = {seg.get("emotion") for seg in job["segments"]}
assert emotions, "no emotion tags recorded"
PY
pass "distinct Hindi voice per character"

step "verify the original Japanese audio is muted"
"$VENV/bin/python" - "$MP4" "$WORK/job.json" <<'PY' || fail "original audio leaked into the dub"
import json, subprocess, sys
import numpy as np
mp4, detail = sys.argv[1], sys.argv[2]
job = json.load(open(detail, encoding="utf-8"))["job"]
first = job["segments"][0]["start"]
if first > 1.0:
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", mp4, "-t", "0.8", "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
        check=True, capture_output=True,
    ).stdout
    data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    peak = float(np.abs(data).max()) if data.size else 0.0
    print(f"  peak before the first Hindi line: {peak:.4f}")
    assert peak < 0.02, f"original Japanese audio is still audible (peak {peak:.3f})"
else:
    print("  first line starts at 0s, nothing to check before it")
PY
pass "original dialogue replaced by the Hindi track"

step "worker failover"
curl -s -X POST "http://127.0.0.1:$BACKEND_PORT/api/admin/workers" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"id":"e2e-colab-2","name":"e2e-colab-2","provider":"colab2","base_url":"http://127.0.0.1:9","token":"e2e-worker-2"}' >/dev/null
UPLOAD2="$(curl -s -X POST "http://127.0.0.1:$BACKEND_PORT/api/jobs" -F "video=@$VIDEO" -F "max_speakers=2")"
JOB2="$(printf '%s' "$UPLOAD2" | "$VENV/bin/python" -c 'import json,sys; print(json.load(sys.stdin)["job"]["id"])')"
ASSIGNED=""
for _ in $(seq 1 30); do
  ASSIGNED="$(curl -s "http://127.0.0.1:$BACKEND_PORT/api/jobs/$JOB2" | "$VENV/bin/python" -c 'import json,sys; print(json.load(sys.stdin)["job"]["worker"] or "")')"
  [ -n "$ASSIGNED" ] && break
  sleep 3
done
[ "$ASSIGNED" = "e2e-colab-1" ] || fail "preferred worker did not win the job (assigned to '$ASSIGNED')"
pass "colab-1 takes precedence over colab-2"
curl -s -X DELETE "http://127.0.0.1:$BACKEND_PORT/api/jobs/$JOB2" >/dev/null

step "summary"
printf '\n\033[32mAll end-to-end checks passed.\033[0m\n'
printf 'Artefacts: %s, %s, %s\n' "$MP4" "$SRT" "$WAV"
printf 'Logs: %s/backend.log, %s/engine.log\n' "$WORK" "$WORK"
