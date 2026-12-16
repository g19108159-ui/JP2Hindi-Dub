#!/usr/bin/env python3
"""Generate the Colab and Kaggle worker notebooks.

Run from the repo root:  python workers/build_notebooks.py
The notebooks are generated (not hand-edited) so all three providers stay in
sync; edit this file and regenerate instead of patching the .ipynb JSON.
"""

from __future__ import annotations

import json
import pathlib

HERE = pathlib.Path(__file__).resolve().parent


def md(text: str) -> dict:
    return {"cell_type": "markdown", "metadata": {}, "source": text.strip("\n").splitlines(keepends=True)}


def code(text: str) -> dict:
    return {
        "cell_type": "code",
        "execution_count": None,
        "metadata": {},
        "outputs": [],
        "source": text.strip("\n").splitlines(keepends=True),
    }


def notebook(cells: list[dict], title: str) -> dict:
    return {
        "cells": cells,
        "metadata": {
            "accelerator": "GPU",
            "colab": {"provenance": [], "toc_visible": True},
            "kernelspec": {"display_name": "Python 3", "name": "python3"},
            "language_info": {"name": "python"},
            "title": title,
        },
        "nbformat": 4,
        "nbformat_minor": 0,
    }


def install_cell(platform: str) -> dict:
    return code(
        f"""
#@title 2. Install engine dependencies (~4-6 min, free tier friendly)
import subprocess, sys, shutil

print(subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True).stdout.strip() or "!! NO GPU VISIBLE !!")
if shutil.which("ffmpeg") is None:
    subprocess.run("apt-get -qq update && apt-get -qq install -y ffmpeg", shell=True, check=True)
print(subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True).stdout.splitlines()[0])

PACKAGES = [
    "faster-whisper", "transformers>=4.44", "sentencepiece", "sacremoses",
    "piper-tts", "speechbrain", "soundfile", "numpy", "scikit-learn",
    "psutil", "httpx", "fastapi", "uvicorn[standard]", "python-multipart",
]
subprocess.run([sys.executable, "-m", "pip", "install", "-q", *PACKAGES], check=True)
print("dependencies installed for {platform}")
""".replace("{platform}", platform)
    )


def engine_cell(workdir: str, upload_hint: str) -> dict:
    return code(
        f"""
#@title 3. Load the JP2Hindi engine
ENGINE_GIT_URL = ""   #@param {{type:"string"}}
ENGINE_ZIP_URL = ""   #@param {{type:"string"}}

import os, subprocess, sys, zipfile, pathlib

WORKDIR = "{workdir}"
os.makedirs(WORKDIR, exist_ok=True)
os.chdir(WORKDIR)
src = pathlib.Path(WORKDIR) / "jp2h-src"

if ENGINE_GIT_URL:
    if not src.exists():
        subprocess.run(["git", "clone", "--depth", "1", ENGINE_GIT_URL, str(src)], check=True)
    engine_dir = src / "ai-engine"
elif ENGINE_ZIP_URL:
    zip_path = pathlib.Path(WORKDIR) / "engine.zip"
    subprocess.run(["wget", "-q", "-O", str(zip_path), ENGINE_ZIP_URL], check=True)
    with zipfile.ZipFile(zip_path) as bundle:
        bundle.extractall(src)
    candidates = list(src.glob("**/ai-engine"))
    engine_dir = candidates[0] if candidates else src
else:
    {upload_hint}
    zip_path = pathlib.Path(WORKDIR) / "engine.zip"
    with zipfile.ZipFile(zip_path) as bundle:
        bundle.extractall(src)
    candidates = list(src.glob("**/ai-engine"))
    engine_dir = candidates[0] if candidates else src

os.chdir(engine_dir)
subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-e", "."], check=True)
print("engine ready at", engine_dir)
""".replace("{upload_hint}", upload_hint)
    )


def start_cell(provider: str, worker_id: str, whisper: str, llm: str, workdir: str) -> dict:
    return code(
        f"""
#@title 4. Connect to your backend and start the GPU worker
BACKEND_URL = "https://your-jp2h-backend.example.com"  #@param {{type:"string"}}
WORKER_TOKEN = ""                                      #@param {{type:"string"}}
WORKER_ID = "{worker_id}"                              #@param {{type:"string"}}
WORKER_PROVIDER = "{provider}"                         #@param ["colab1", "colab2", "kaggle", "local"]
WHISPER_MODEL = "{whisper}"                            #@param ["large-v3", "medium", "small"]
TRANSLATION_BACKEND = "llm"                            #@param ["llm", "auto", "nllb"]
LLM_MODEL = "{llm}"                                    #@param {{type:"string"}}
MAX_CONCURRENT_JOBS = 1                                #@param {{type:"integer"}}
WORK_DIR = "{workdir}/jp2h-work"                       #@param {{type:"string"}}
MODEL_DIR = "{workdir}/jp2h-models"                    #@param {{type:"string"}}

import os, subprocess, sys, time, pathlib

assert BACKEND_URL.startswith("http"), "set BACKEND_URL to your deployed backend"
assert WORKER_TOKEN, "set WORKER_TOKEN (the token an admin registered for this worker)"

env = dict(os.environ)
env.update(
    BACKEND_URL=BACKEND_URL.rstrip("/"),
    WORKER_TOKEN=WORKER_TOKEN,
    WORKER_ID=WORKER_ID,
    WORKER_PROVIDER=WORKER_PROVIDER,
    PULL_MODE="1",
    PORT="8000",
    WHISPER_MODEL=WHISPER_MODEL,
    TRANSLATION_BACKEND=TRANSLATION_BACKEND,
    LLM_MODEL=LLM_MODEL,
    MAX_CONCURRENT_JOBS=str(MAX_CONCURRENT_JOBS),
    WORK_DIR=WORK_DIR,
    MODEL_DIR=MODEL_DIR,
    DEVICE="auto",
    KEEP_WORKDIR="0",
)
for key in ("BACKEND_URL", "WORKER_TOKEN", "WORKER_ID", "WORKER_PROVIDER", "WHISPER_MODEL",
            "TRANSLATION_BACKEND", "LLM_MODEL", "MAX_CONCURRENT_JOBS", "WORK_DIR", "MODEL_DIR"):
    os.environ[f"JP2H_{{key}}"] = env[key]

log_path = pathlib.Path("{workdir}") / "worker.log"
log = log_path.open("a", buffering=1)
proc = subprocess.Popen(
    [sys.executable, "-m", "jp2h.cli", "serve"],
    env=env,
    stdout=log,
    stderr=subprocess.STDOUT,
)
print("worker pid", proc.pid, "- streaming log")
time.sleep(20)
print(log_path.read_text()[-2500:])
print("\\nThis cell can stay running. Use the next cell to watch progress; "
      "keep the tab open so the free GPU session is not reclaimed.")
""".replace("{workdir}", workdir)
    )


def monitor_cell(workdir: str) -> dict:
    return code(
        f"""
#@title 5. Watch the worker (run any time)
import json, urllib.request, pathlib, os, subprocess

BACKEND_URL = os.environ.get("JP2H_BACKEND_URL", "").rstrip("/")
if BACKEND_URL:
    with urllib.request.urlopen(BACKEND_URL + "/api/health", timeout=15) as response:
        health = json.load(response)
    print("backend:", json.dumps(health, indent=2))
print(subprocess.run(["nvidia-smi", "--query-gpu=name,memory.used,memory.total,utilization.gpu",
                      "--format=csv"], capture_output=True, text=True).stdout)
log = pathlib.Path("{workdir}") / "worker.log"
if log.exists():
    print(log.read_text()[-3000:])
""".replace("{workdir}", workdir)
    )


LIMITS = """
### Free-tier rules this notebook respects

* No runtime is created or extended from code — you start the session yourself, in the browser.
* One worker process per session, one job at a time (`MAX_CONCURRENT_JOBS=1`).
* The worker only pulls work; when the session ends the backend notices the missing
  heartbeat and requeues the job for the next available GPU (Colab 1 → Colab 2 → Kaggle).
* Nothing is scraped or driven through the Colab/Kaggle UI. Only the public API of
  *your own* backend is called.
"""


def build_colab(name: str, provider: str, worker_id: str) -> dict:
    return notebook(
        [
            md(
                f"""
# JP2Hindi Dub — {name}

This notebook turns a free Colab GPU into a JP2Hindi dubbing worker.

1. **Runtime → Change runtime type → GPU** (T4 is enough).
2. Run cells 1 → 5 in order.
3. Leave the tab open while the worker is connected.

The worker authenticates to your backend with `WORKER_TOKEN`, reports real GPU/VRAM
from NVML, and pulls jobs only when the scheduler picks it
(Colab GPU 1 → Colab GPU 2 → Kaggle GPU).
{LIMITS}
"""
            ),
            code(
                """
#@title 1. Confirm this runtime has a GPU
!nvidia-smi || echo "No GPU: Runtime -> Change runtime type -> GPU"
"""
            ),
            install_cell("Colab"),
            engine_cell(
                "/content",
                'from google.colab import files\n    print("Upload jp2h-engine.zip (make it with workers/package_engine.sh)")\n    files.upload()',
            ),
            start_cell(provider, worker_id, "large-v3", "Qwen/Qwen2.5-3B-Instruct", "/content"),
            monitor_cell("/content"),
        ],
        f"JP2Hindi {name}",
    )


def kaggle_start_cell() -> dict:
    cell = start_cell("kaggle", "kaggle-1", "large-v3", "Qwen/Qwen2.5-3B-Instruct", "/kaggle/working")
    cell["source"] = [
        line.replace(
            'WORKER_TOKEN = ""                                      #@param {type:"string"}',
            'WORKER_TOKEN = os.environ.get("KAGGLE_WORKER_TOKEN", "")  #@param {type:"string"}',
        )
        for line in cell["source"]
    ]
    return cell


def build_kaggle() -> dict:
    return notebook(
        [
            md(
                """
# JP2Hindi Dub — Kaggle GPU worker

1. **Settings → Accelerator → GPU T4 x2** (one is enough) and **Internet → On**.
2. Add your backend token as a Kaggle secret named `JP2H_WORKER_TOKEN`
   (Add-ons → Secrets) or paste it in cell 4.
3. Run cells 1 → 5 in order and leave the session running.

Kaggle sessions stop after ~12 hours or 20-30 GPU hours per week; when the session
dies the backend requeues the job automatically.
"""
                + LIMITS
            ),
            code(
                """
#@title 1. Confirm this runtime has a GPU
!nvidia-smi || echo "No GPU: Settings -> Accelerator -> GPU"
"""
            ),
            install_cell("Kaggle"),
            engine_cell(
                "/kaggle/working",
                'from pathlib import Path\n    print("Upload jp2h-engine.zip via Add data -> Upload dataset, or set ENGINE_GIT_URL")\n    zip_path = Path("/kaggle/working/engine.zip")\n    assert zip_path.exists(), "no engine source found"',
            ),
            code(
                """
#@title 2b. (Kaggle) read the worker token from Kaggle secrets
import os
try:
    from kaggle_secrets import UserSecretsClient
    os.environ["KAGGLE_WORKER_TOKEN"] = UserSecretsClient().get_secret("JP2H_WORKER_TOKEN")
    print("token loaded from Kaggle secrets")
except Exception as exc:
    print("no Kaggle secret loaded:", exc)
"""
            ),
            kaggle_start_cell(),
            monitor_cell("/kaggle/working"),
        ],
        "JP2Hindi Kaggle GPU worker",
    )


def main() -> None:
    targets = {
        "colab_worker_1.ipynb": build_colab("Colab GPU Worker 1", "colab1", "colab-1"),
        "colab_worker_2.ipynb": build_colab("Colab GPU Worker 2", "colab2", "colab-2"),
        "kaggle_worker.ipynb": build_kaggle(),
    }
    for filename, payload in targets.items():
        (HERE / filename).write_text(json.dumps(payload, indent=1, ensure_ascii=False) + "\n", "utf-8")
        print("wrote", filename)


if __name__ == "__main__":
    main()
