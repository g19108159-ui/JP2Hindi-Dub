"""HTTP surface of a GPU worker.

Endpoints (all require ``Authorization: Bearer <JP2H_WORKER_TOKEN>`` when a token
is configured):

    GET  /health                     hardware + capabilities + live jobs
    POST /v1/jobs                    push a job (multipart: file, bgm?, options)
    GET  /v1/jobs/{id}               job state
    POST /v1/jobs/{id}/cancel        cooperative cancel
    GET  /v1/jobs/{id}/artifact/{k}  download an artefact
"""

from __future__ import annotations

import json
import logging
import shutil
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from .config import get_settings
from .pipeline import JobOptions
from .worker import WorkerAgent

log = logging.getLogger("jp2h.server")
settings = get_settings()
agent = WorkerAgent(settings)

ARTIFACTS = ("video", "srt", "audio", "segments_json", "transcript_ja", "transcript_hi")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.ensure_dirs()
    agent.start()
    log.info("worker %s ready (%s)", agent.worker_id, agent.provider)
    yield
    agent.stop()


app = FastAPI(title="JP2Hindi GPU Worker", version="1.0.0", lifespan=lifespan)


def require_token(authorization: str | None = Header(default=None)) -> None:
    expected = settings.worker_token
    if not expected:
        return
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    if authorization.split(" ", 1)[1].strip() != expected:
        raise HTTPException(status_code=403, detail="invalid worker token")


@app.get("/health")
def health() -> JSONResponse:
    return JSONResponse(agent.health())


@app.get("/v1/hardware")
def hardware(_: None = Depends(require_token)) -> JSONResponse:
    report = agent.health()
    return JSONResponse({"hardware": report["hardware"], "capabilities": report["capabilities"]})


@app.post("/v1/jobs", dependencies=[Depends(require_token)])
async def create_job(
    file: UploadFile = File(...),
    options: str = Form("{}"),
    bgm: UploadFile | None = File(default=None),
) -> JSONResponse:
    if agent.capacity() <= 0:
        raise HTTPException(status_code=429, detail="worker at capacity")
    job_id = f"local-{abs(hash(file.filename)) % 10**8}-{int(__import__('time').time())}"
    job_dir = settings.work_dir / job_id / "input"
    job_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(file.filename or "input.mp4").suffix or ".mp4"
    input_path = job_dir / f"input{suffix}"
    with input_path.open("wb") as handle:
        shutil.copyfileobj(file.file, handle)
    bgm_path = None
    if bgm is not None:
        bgm_dir = settings.work_dir / job_id / "input" / "bgm"
        bgm_dir.mkdir(exist_ok=True)
        bgm_path = bgm_dir / f"bgm{Path(bgm.filename or 'bgm.mp3').suffix}"
        with bgm_path.open("wb") as handle:
            shutil.copyfileobj(bgm.file, handle)
    try:
        opts = JobOptions.from_dict(json.loads(options or "{}"))
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"invalid options json: {exc}") from exc
    state = agent.submit(job_id, input_path, opts, bgm_path)
    return JSONResponse({"job_id": state.job_id, "status": state.status}, status_code=202)


@app.get("/v1/jobs/{job_id}", dependencies=[Depends(require_token)])
def get_job(job_id: str) -> JSONResponse:
    state = agent.job_state(job_id)
    if not state:
        raise HTTPException(status_code=404, detail="unknown job")
    return JSONResponse(state.as_dict())


@app.post("/v1/jobs/{job_id}/cancel", dependencies=[Depends(require_token)])
def cancel_job(job_id: str) -> JSONResponse:
    if not agent.cancel(job_id):
        raise HTTPException(status_code=404, detail="unknown job")
    return JSONResponse({"cancelled": True})


@app.get("/v1/jobs/{job_id}/artifact/{artifact}", dependencies=[Depends(require_token)])
def artifact(job_id: str, artifact: str) -> FileResponse:
    state = agent.job_state(job_id)
    if not state or not state.result:
        raise HTTPException(status_code=404, detail="result not ready")
    if artifact not in ARTIFACTS:
        raise HTTPException(status_code=400, detail=f"artifact must be one of {ARTIFACTS}")
    path = Path(state.result["outputs"].get(artifact, ""))
    if not path.exists():
        raise HTTPException(status_code=404, detail="artifact missing on worker")
    return FileResponse(path, filename=path.name)


def main() -> None:
    import uvicorn  # noqa: PLC0415

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    uvicorn.run("jp2h.server:app", host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
