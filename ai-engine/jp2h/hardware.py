"""Hardware + model registry helpers.

Reports real GPU/VRAM information (via nvidia-smi or NVML) so the scheduler can
place jobs on a worker that can actually run them. Nothing here fabricates data:
when no GPU is present the report says ``gpu: None``.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import socket
import subprocess
import sys
from dataclasses import asdict, dataclass
from typing import Any

ENGINE_VERSION = "1.0.0"


@dataclass
class GpuInfo:
    name: str
    vram_total_mb: int
    vram_free_mb: int
    driver: str = ""
    cuda: str = ""
    utilization: int = 0


def _from_nvml() -> list[GpuInfo]:
    try:
        import pynvml  # noqa: PLC0415
    except Exception:
        return []
    gpus: list[GpuInfo] = []
    try:
        pynvml.nvmlInit()
        driver = pynvml.nvmlSystemGetDriverVersion()
        if isinstance(driver, bytes):
            driver = driver.decode()
        for idx in range(pynvml.nvmlDeviceGetCount()):
            handle = pynvml.nvmlDeviceGetHandleByIndex(idx)
            name = pynvml.nvmlDeviceGetName(handle)
            if isinstance(name, bytes):
                name = name.decode()
            mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
            util = pynvml.nvmlDeviceGetUtilizationRates(handle)
            gpus.append(
                GpuInfo(
                    name=str(name),
                    vram_total_mb=int(mem.total / 1024 / 1024),
                    vram_free_mb=int(mem.free / 1024 / 1024),
                    driver=str(driver),
                    utilization=int(util.gpu),
                )
            )
        pynvml.nvmlShutdown()
    except Exception:
        return []
    return gpus


def _from_smi() -> list[GpuInfo]:
    if not shutil.which("nvidia-smi"):
        return []
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,memory.free,driver_version,utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    gpus: list[GpuInfo] = []
    for line in proc.stdout.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            continue
        try:
            gpus.append(
                GpuInfo(
                    name=parts[0],
                    vram_total_mb=int(float(parts[1])),
                    vram_free_mb=int(float(parts[2])),
                    driver=parts[3],
                    utilization=int(float(parts[4])),
                )
            )
        except ValueError:
            continue
    return gpus


def detect_gpus() -> list[GpuInfo]:
    gpus = _from_nvml()
    return gpus if gpus else _from_smi()


def cuda_version() -> str:
    try:
        import torch  # noqa: PLC0415

        return torch.version.cuda or ""
    except Exception:
        return ""


def hardware_report() -> dict[str, Any]:
    gpus = detect_gpus()
    try:
        import psutil  # noqa: PLC0415

        ram_total = int(psutil.virtual_memory().total / 1024 / 1024)
        cpu_count = psutil.cpu_count(logical=True) or os.cpu_count() or 1
    except Exception:
        ram_total = 0
        cpu_count = os.cpu_count() or 1
    return {
        "engine_version": ENGINE_VERSION,
        "hostname": socket.gethostname(),
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "cpu_count": cpu_count,
        "ram_total_mb": ram_total,
        "gpu": asdict(gpus[0]) if gpus else None,
        "gpu_count": len(gpus),
        "cuda": cuda_version(),
        "providers": {"colab": _is_colab(), "kaggle": _is_kaggle()},
    }


def _is_colab() -> bool:
    try:
        import google.colab  # noqa: F401, PLC0415

        return True
    except Exception:
        return False


def _is_kaggle() -> bool:
    return os.environ.get("KAGGLE_KERNEL_RUN_TYPE") is not None or os.path.isdir("/kaggle/working")


def capabilities() -> dict[str, Any]:
    """Which optional model backends are importable right now."""
    caps: dict[str, Any] = {}

    def has(module: str) -> bool:
        try:
            __import__(module)
            return True
        except Exception:
            return False

    caps["torch"] = has("torch")
    caps["cuda"] = bool(detect_gpus())
    caps["faster_whisper"] = has("faster_whisper")
    caps["transformers"] = has("transformers")
    caps["piper"] = has("piper") or has("piper_tts")
    caps["xtts"] = has("TTS")
    caps["speechbrain"] = has("speechbrain")
    return caps


def gpu_summary() -> str:
    gpus = detect_gpus()
    if not gpus:
        return "cpu-only"
    gpu = gpus[0]
    return f"{gpu.name} ({gpu.vram_free_mb}/{gpu.vram_total_mb} MB free)"


if __name__ == "__main__":
    print(json.dumps({"hardware": hardware_report(), "capabilities": capabilities()}, indent=2))
