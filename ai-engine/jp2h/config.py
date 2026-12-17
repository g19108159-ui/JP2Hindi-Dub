"""Runtime configuration for the dubbing engine.

Every value can be overridden with a ``JP2H_`` prefixed environment variable,
which is what the Colab/Kaggle notebooks and the Docker image use.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path


def _env(name: str, default: str) -> str:
    """Read ``JP2H_<name>``, falling back to the plain ``<name>``.

    Docker Compose, systemd and the notebooks all set one form or the other; the
    prefixed name wins so a shared shell cannot shadow an explicit override.
    """
    for key in (f"JP2H_{name}", name):
        value = os.environ.get(key)
        if value not in (None, ""):
            return value
    return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    return _env(name, "1" if default else "0").strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    """All tunables in one place."""

    work_dir: Path = field(default_factory=lambda: Path(_env("WORK_DIR", "/tmp/jp2h-jobs")))
    model_dir: Path = field(default_factory=lambda: Path(_env("MODEL_DIR", "")) or Path(_env("WORK_DIR", "/tmp/jp2h-jobs")) / "models")

    # hardware
    device: str = field(default_factory=lambda: _env("DEVICE", "auto"))  # auto | cuda | cpu
    whisper_compute_type: str = field(default_factory=lambda: _env("WHISPER_COMPUTE", "auto"))

    # ASR
    whisper_model: str = field(default_factory=lambda: _env("WHISPER_MODEL", "large-v3"))
    whisper_beam_size: int = field(default_factory=lambda: _env_int("WHISPER_BEAM", 5))
    # Whisper only punctuates when the prompt shows punctuation, and punctuation
    # measurably improves the Hindi translation of Japanese dialogue.
    whisper_initial_prompt: str = field(
        default_factory=lambda: _env("WHISPER_PROMPT", "以下は日本語の会話です。句読点も含めて書き起こします。")
    )
    vad_min_silence_ms: int = field(default_factory=lambda: _env_int("VAD_MIN_SILENCE_MS", 400))
    max_segment_chars: int = field(default_factory=lambda: _env_int("MAX_SEGMENT_CHARS", 120))

    # diarization
    max_speakers: int = field(default_factory=lambda: _env_int("MAX_SPEAKERS", 4))
    min_speaker_seconds: float = field(default_factory=lambda: _env_float("MIN_SPEAKER_SECONDS", 0.8))
    # minimum silhouette score for accepting more than one speaker
    diarization_threshold: float = field(default_factory=lambda: _env_float("DIARIZATION_THRESHOLD", 0.22))

    # translation
    translation_model: str = field(default_factory=lambda: _env("TRANSLATION_MODEL", "facebook/nllb-200-distilled-600M"))
    translation_batch: int = field(default_factory=lambda: _env_int("TRANSLATION_BATCH", 8))
    translation_beams: int = field(default_factory=lambda: _env_int("TRANSLATION_BEAMS", 4))
    translation_backend: str = field(default_factory=lambda: _env("TRANSLATION_BACKEND", "auto"))  # auto | nllb | llm
    llm_url: str = field(default_factory=lambda: _env("LLM_URL", ""))  # OpenAI-compatible server, e.g. http://127.0.0.1:11434
    llm_http_model: str = field(default_factory=lambda: _env("LLM_HTTP_MODEL", "qwen2.5:7b-instruct"))
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL", ""))  # local HF instruct model
    llm_chunk_lines: int = field(default_factory=lambda: _env_int("LLM_CHUNK_LINES", 12))
    llm_rewrite_url: str = field(default_factory=lambda: _env("LLM_REWRITE_URL", ""))  # e.g. http://127.0.0.1:11434
    llm_rewrite_model: str = field(default_factory=lambda: _env("LLM_REWRITE_MODEL", "qwen2.5:7b-instruct"))

    # TTS
    tts_backend: str = field(default_factory=lambda: _env("TTS_BACKEND", "auto"))  # auto | piper | xtts
    tts_sample_rate: int = field(default_factory=lambda: _env_int("TTS_SAMPLE_RATE", 22050))
    xtts_model: str = field(default_factory=lambda: _env("XTTS_MODEL", "tts_models/multilingual/multi-dataset/xtts_v2"))

    # timing / mixing
    max_speedup: float = field(default_factory=lambda: _env_float("MAX_SPEEDUP", 1.35))
    max_slowdown: float = field(default_factory=lambda: _env_float("MAX_SLOWDOWN", 0.92))
    bgm_gain_db: float = field(default_factory=lambda: _env_float("BGM_GAIN_DB", -19.0))
    duck_db: float = field(default_factory=lambda: _env_float("DUCK_DB", -7.0))
    dialogue_lufs: float = field(default_factory=lambda: _env_float("DIALOGUE_LUFS", -16.0))

    # service
    host: str = field(default_factory=lambda: _env("HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: _env_int("PORT", 8000))
    worker_token: str = field(default_factory=lambda: _env("WORKER_TOKEN", ""))
    backend_url: str = field(default_factory=lambda: _env("BACKEND_URL", ""))
    worker_id: str = field(default_factory=lambda: _env("WORKER_ID", ""))
    worker_name: str = field(default_factory=lambda: _env("WORKER_NAME", ""))
    worker_provider: str = field(default_factory=lambda: _env("WORKER_PROVIDER", "local"))
    worker_priority: int = field(default_factory=lambda: _env_int("WORKER_PRIORITY", 100))
    poll_interval: float = field(default_factory=lambda: _env_float("POLL_INTERVAL", 5.0))
    # URL the backend can reach this worker on (ngrok/cloudflared tunnel, Colab
    # port proxy). Empty means "pull only": the backend will not probe us.
    public_url: str = field(default_factory=lambda: _env("PUBLIC_URL", ""))
    heartbeat_interval: float = field(default_factory=lambda: _env_float("HEARTBEAT_INTERVAL", 15.0))
    max_concurrent_jobs: int = field(default_factory=lambda: _env_int("MAX_CONCURRENT_JOBS", 1))
    pull_mode: bool = field(default_factory=lambda: _env_bool("PULL_MODE", True))
    keep_workdir: bool = field(default_factory=lambda: _env_bool("KEEP_WORKDIR", True))

    def ensure_dirs(self) -> None:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.model_dir.mkdir(parents=True, exist_ok=True)

    @property
    def resolved_device(self) -> str:
        if self.device != "auto":
            return self.device
        try:
            import torch  # noqa: PLC0415

            return "cuda" if torch.cuda.is_available() else "cpu"
        except Exception:  # torch not installed (light client) -> cpu
            return "cpu"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_dirs()
    return settings
