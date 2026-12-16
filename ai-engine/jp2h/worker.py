"""GPU worker agent.

Two modes:
* **pull** (default for Colab/Kaggle): the agent heartbeats to the backend and
  asks for work. The backend only hands a job to the best available worker
  (Colab 1 -> Colab 2 -> Kaggle), so priority and failover live in one place.
* **push**: the backend can POST /v1/jobs directly (used by the local/CPU
  worker and by tests).

The agent never invents GPU data: hardware comes from NVML/nvidia-smi.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from .config import Settings
from .hardware import capabilities, hardware_report
from .pipeline import DubbingPipeline, JobCancelled, JobOptions

log = logging.getLogger("jp2h.worker")


@dataclass
class JobState:
    job_id: str
    status: str = "running"
    stage: str = "queued"
    progress: float = 0.0
    message: str = ""
    error: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    result: dict | None = None
    cancel: threading.Event = field(default_factory=threading.Event)

    def as_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "stage": self.stage,
            "progress": round(self.progress, 4),
            "message": self.message,
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "result": self.result,
        }


class WorkerAgent:
    def __init__(self, settings: Settings, worker_id: str | None = None) -> None:
        self.settings = settings
        self.worker_id = worker_id or settings.worker_id or f"worker-{uuid.uuid4().hex[:8]}"
        self.name = settings.worker_name or self.worker_id
        self.provider = settings.worker_provider
        self.jobs: dict[str, JobState] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.pipeline = DubbingPipeline(settings)
        self._threads: dict[str, threading.Thread] = {}
        self._last_report: dict[str, float] = {}
        self._last_backend_ok: float = 0.0
        self._last_heartbeat: float = 0.0

    # ------------------------------------------------------------- lifecycle
    def active_jobs(self) -> int:
        with self._lock:
            return sum(1 for job in self.jobs.values() if job.status == "running")

    def capacity(self) -> int:
        return max(0, self.settings.max_concurrent_jobs - self.active_jobs())

    def start(self) -> None:
        if self.settings.pull_mode and self.settings.backend_url:
            self._heartbeat()
            thread = threading.Thread(target=self._pull_loop, name="pull-loop", daemon=True)
            thread.start()
            log.info("pull loop started against %s", self.settings.backend_url)

    def stop(self) -> None:
        self._stop.set()

    def health(self) -> dict[str, Any]:
        with self._lock:
            jobs = [job.as_dict() for job in self.jobs.values()]
        report = hardware_report()
        connected = self._backend_enabled() and (time.time() - self._last_backend_ok) < 90.0
        return {
            "ok": True,
            "worker_id": self.worker_id,
            "name": self.name,
            "provider": self.provider,
            "backend_connected": connected,
            "gpu": report.get("gpu"),
            "cuda": report.get("cuda"),
            "hardware": report,
            "capabilities": capabilities(),
            "active_jobs": self.active_jobs(),
            "capacity": self.capacity(),
            "jobs": jobs,
            "pull_mode": bool(self.settings.pull_mode and self.settings.backend_url),
            "work_dir": str(self.settings.work_dir),
        }

    # -------------------------------------------------------------- job entry
    def submit(
        self,
        job_id: str,
        input_path: Path,
        options: JobOptions,
        bgm_path: Path | None = None,
        clone_path: Path | None = None,
    ) -> JobState:
        with self._lock:
            if job_id in self.jobs and self.jobs[job_id].status == "running":
                return self.jobs[job_id]
            state = JobState(job_id=job_id)
            self.jobs[job_id] = state
        thread = threading.Thread(
            target=self._run_job,
            args=(state, input_path, options, bgm_path, clone_path),
            name=f"job-{job_id}",
            daemon=True,
        )
        self._threads[job_id] = thread
        thread.start()
        return state

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            state = self.jobs.get(job_id)
        if not state:
            return False
        state.cancel.set()
        return True

    def job_state(self, job_id: str) -> JobState | None:
        with self._lock:
            return self.jobs.get(job_id)

    # --------------------------------------------------------------- internals
    def _run_job(
        self,
        state: JobState,
        input_path: Path,
        options: JobOptions,
        bgm_path: Path | None,
        clone_path: Path | None = None,
    ) -> None:
        job_options = JobOptions(**{**options.__dict__})
        if bgm_path and bgm_path.exists():
            job_options.bgm_path = str(bgm_path)
        if clone_path and clone_path.exists():
            job_options.clone_reference = str(clone_path)

        def progress(fraction: float, message: str, payload: dict | None = None) -> None:
            state.progress = float(fraction)
            state.message = message
            if payload and payload.get("stage"):
                state.stage = str(payload["stage"])
            self._report(state, payload)

        try:
            result = self.pipeline.run(
                state.job_id,
                input_path,
                job_options,
                progress=progress,
                cancel=state.cancel,
                on_stage=lambda stage, payload: self._push_checkpoint(state.job_id, stage, payload),
            )
            state.status = "completed"
            state.progress = 1.0
            state.stage = "done"
            state.message = "dubbing complete"
            state.result = {
                "duration": result.duration,
                "speakers": result.speakers,
                "segments": result.segments,
                "outputs": result.outputs,
                "metrics": result.metrics,
            }
        except JobCancelled:
            state.status = "cancelled"
            state.message = "cancelled"
        except Exception as exc:  # noqa: BLE001 - report any pipeline failure to the scheduler
            state.status = "failed"
            state.error = f"{type(exc).__name__}: {exc}"
            log.exception("job %s failed", state.job_id)
        finally:
            state.finished_at = time.time()
            if state.status == "completed" and self._backend_enabled():
                try:
                    self.upload_result(state.job_id)
                except Exception as exc:  # noqa: BLE001 - the backend will requeue on lease expiry
                    log.error("result upload failed for %s: %s", state.job_id, exc)
                    state.status = "failed"
                    state.error = f"result upload failed: {exc}"
            if state.status == "failed" and self._backend_enabled():
                self._report_failure(state)
            self._report(state, None, force=True)
            if not self.settings.keep_workdir and state.status == "completed":
                shutil.rmtree(self.settings.work_dir / state.job_id, ignore_errors=True)

    def _report(self, state: JobState, payload: dict | None, force: bool = False) -> None:
        if not self._backend_enabled():
            return
        now = time.time()
        if not force and now - self._last_report.get(state.job_id, 0.0) < 1.5:
            return
        self._last_report[state.job_id] = now
        body = {
            "worker_id": self.worker_id,
            "status": state.status,
            "stage": state.stage,
            "progress": round(state.progress, 4),
            "message": state.message,
            "error": state.error,
        }
        if payload:
            body["detail"] = payload
        try:
            with httpx.Client(timeout=15.0) as client:
                response = client.post(
                    f"{self.settings.backend_url.rstrip('/')}/internal/jobs/{state.job_id}/progress",
                    json=body,
                    headers=self._headers(),
                )
                if response.status_code == 200 and response.json().get("cancel"):
                    state.cancel.set()
        except httpx.HTTPError:
            pass

    def _backend_enabled(self) -> bool:
        return bool(self.settings.backend_url and self.settings.worker_token)

    def _push_checkpoint(self, job_id: str, stage: str, payload: dict) -> None:
        if not self._backend_enabled():
            return
        with httpx.Client(timeout=20.0) as client:
            client.post(
                f"{self.settings.backend_url.rstrip('/')}/internal/jobs/{job_id}/checkpoint",
                json={"checkpoint": payload, "stage": stage},
                headers=self._headers(),
            )

    def _report_failure(self, state: JobState) -> None:
        try:
            with httpx.Client(timeout=30.0) as client:
                client.post(
                    f"{self.settings.backend_url.rstrip('/')}/internal/jobs/{state.job_id}/fail",
                    json={"error": state.error or "worker failure", "retryable": True, "resume_stage": state.stage},
                    headers=self._headers(),
                )
        except httpx.HTTPError as exc:
            log.warning("could not report failure: %s", exc)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.settings.worker_token}", "X-Worker-Id": self.worker_id}

    def _heartbeat(self) -> None:
        """Announce hardware, capacity and health to the backend."""
        if not self._backend_enabled():
            return
        payload = {
            "worker_id": self.worker_id,
            "name": self.name,
            "provider": self.provider,
            "hardware": hardware_report(),
            "capabilities": capabilities(),
            "active_jobs": self.active_jobs(),
            "capacity": self.capacity(),
            "base_url": self.settings.public_url,
        }
        try:
            with httpx.Client(timeout=15.0) as client:
                response = client.post(
                    f"{self.settings.backend_url.rstrip('/')}/internal/workers/heartbeat",
                    json=payload,
                    headers=self._headers(),
                )
            if response.status_code == 200:
                self._last_backend_ok = time.time()
                self._last_heartbeat = time.time()
            else:
                log.warning("heartbeat rejected: %s %s", response.status_code, response.text[:200])
        except httpx.HTTPError as exc:
            log.warning("heartbeat failed: %s", exc)

    def _pull_loop(self) -> None:
        while not self._stop.is_set():
            try:
                if time.time() - self._last_heartbeat >= self.settings.heartbeat_interval:
                    self._heartbeat()
                if self.capacity() > 0:
                    self._claim_once()
            except Exception:  # noqa: BLE001 - keep the loop alive
                log.warning("claim failed", exc_info=True)
            self._stop.wait(self.settings.poll_interval)

    def _claim_once(self) -> None:
        url = f"{self.settings.backend_url.rstrip('/')}/internal/queue/claim"
        with httpx.Client(timeout=60.0) as client:
            response = client.post(
                url,
                json={"worker_id": self.worker_id, "capacity": self.capacity(), "provider": self.provider},
                headers=self._headers(),
            )
            self._last_backend_ok = time.time()
            if response.status_code == 204:
                return
            response.raise_for_status()
            job = response.json().get("job")
            if not job:
                return
            job_id = job["id"]
            work = self.settings.work_dir / job_id / "input"
            work.mkdir(parents=True, exist_ok=True)
            input_path = work / (job.get("original_filename") or "input.mp4")
            self._download(client, job["input_url"], input_path)
            bgm_path = None
            if job.get("bgm_url"):
                bgm_path = work / "bgm" / "user-bgm" + Path(job["bgm_url"]).suffix
                bgm_path.parent.mkdir(parents=True, exist_ok=True)
                self._download(client, job["bgm_url"], bgm_path)
            clone_path = None
            if job.get("clone_url"):
                clone_path = work / "voice-reference.wav"
                self._download(client, job["clone_url"], clone_path)
            checkpoint = job.get("checkpoint") or {}
            if checkpoint.get("stages"):
                job_dir = self.settings.work_dir / job_id
                job_dir.mkdir(parents=True, exist_ok=True)
                (job_dir / "checkpoint.json").write_text(
                    json.dumps(checkpoint, ensure_ascii=False), "utf-8"
                )
                log.info("resuming job %s from stages %s", job_id, sorted(checkpoint["stages"]))
            options = JobOptions.from_dict(job.get("options") or {})
            log.info("claimed job %s (%s)", job_id, job.get("original_filename"))
            self.submit(job_id, input_path, options, bgm_path, clone_path)

    def _download(self, client: httpx.Client, url: str, target: Path) -> None:
        if url.startswith("/"):
            url = f"{self.settings.backend_url.rstrip('/')}{url}"
        with client.stream("GET", url, headers=self._headers()) as response:
            response.raise_for_status()
            with target.open("wb") as handle:
                for chunk in response.iter_bytes(chunk_size=1 << 20):
                    handle.write(chunk)

    # ------------------------------------------------------------- result push
    def upload_result(self, job_id: str) -> None:
        """Push finished artefacts to the backend (called by the API layer)."""
        state = self.job_state(job_id)
        if not state or not state.result:
            raise RuntimeError("job has no result to upload")
        if not self._backend_enabled():
            raise RuntimeError("backend_url/worker_token not configured")
        outputs = state.result["outputs"]
        files = []
        handles = []
        try:
            for key in ("video", "srt", "audio", "segments_json"):
                path = Path(outputs[key])
                if path.exists():
                    handle = path.open("rb")
                    handles.append(handle)
                    files.append((key, (path.name, handle, "application/octet-stream")))
            data = {
                "worker_id": self.worker_id,
                "metrics": json.dumps(state.result["metrics"], ensure_ascii=False),
                "speakers": json.dumps(state.result["speakers"], ensure_ascii=False),
                "segments": json.dumps(state.result["segments"], ensure_ascii=False),
            }
            with httpx.Client(timeout=600.0) as client:
                response = client.post(
                    f"{self.settings.backend_url.rstrip('/')}/internal/jobs/{job_id}/complete",
                    data=data,
                    files=files,
                    headers=self._headers(),
                )
                response.raise_for_status()
        finally:
            for handle in handles:
                handle.close()


def write_state_file(settings: Settings, agent: WorkerAgent) -> None:
    path = Path(os.environ.get("JP2H_STATE_FILE", settings.work_dir / "worker-state.json"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(agent.health(), indent=2), "utf-8")
