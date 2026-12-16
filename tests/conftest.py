"""Shared fixtures for the AI-engine test suite.

Tests use the real models cached under ``JP2H_MODEL_DIR`` and the real ffmpeg
binary. Slow tests are marked ``slow`` and skipped unless ``JP2H_SLOW_TESTS=1``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ai-engine"))

FIXTURES = Path(__file__).resolve().parent / "fixtures"
MODEL_DIR = Path(os.environ.get("JP2H_MODEL_DIR", "/workspace/models"))


@pytest.fixture(scope="session")
def settings():
    from jp2h.config import get_settings

    cfg = get_settings()
    cfg.model_dir = MODEL_DIR
    cfg.work_dir = Path(os.environ.get("JP2H_TEST_WORK", "/tmp/jp2h-tests"))
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    return cfg


@pytest.fixture(scope="session")
def japanese_clip() -> Path:
    path = FIXTURES / "taro-speech.webm"
    assert path.exists(), f"missing fixture {path}"
    return path


@pytest.fixture(scope="session")
def interview_clip() -> Path:
    path = FIXTURES / "himeji-interview.ogv"
    assert path.exists(), f"missing fixture {path}"
    return path


@pytest.fixture(scope="session")
def tone_video(tmp_path_factory) -> Path:
    """A 3 second theora video with a 440 Hz tone (unsupported by MP4 on purpose)."""
    out = tmp_path_factory.mktemp("media") / "tone.ogv"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=3",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
            "-c:v", "libtheora", "-c:a", "libvorbis", "-shortest", str(out),
        ],
        check=True,
    )
    return out


def slow(func):
    return pytest.mark.skipif(
        os.environ.get("JP2H_SLOW_TESTS", "0") != "1",
        reason="set JP2H_SLOW_TESTS=1 to run model-backed tests",
    )(func)
