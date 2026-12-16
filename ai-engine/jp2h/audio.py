"""FFmpeg / WAV helpers shared by every pipeline stage."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np


class AudioError(RuntimeError):
    pass


def ffmpeg_bin() -> str:
    binary = shutil.which("ffmpeg")
    if not binary:
        raise AudioError("ffmpeg is not installed or not on PATH")
    return binary


def ffprobe_bin() -> str:
    binary = shutil.which("ffprobe")
    if not binary:
        raise AudioError("ffprobe is not installed or not on PATH")
    return binary


def run(cmd: list[str], timeout: int = 3600) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-8:]
        raise AudioError(f"{Path(cmd[0]).name} failed ({proc.returncode}): {' | '.join(tail)}")
    return proc


@dataclass
class MediaInfo:
    duration: float
    width: int
    height: int
    fps: float
    has_video: bool
    has_audio: bool
    video_codec: str = ""
    audio_codec: str = ""


def probe(path: Path) -> MediaInfo:
    proc = run(
        [
            ffprobe_bin(),
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ]
    )
    data = json.loads(proc.stdout)
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = float(data.get("format", {}).get("duration") or 0.0)
    if not duration and video:
        duration = float(video.get("duration") or 0.0)
    fps = 25.0
    if video and video.get("avg_frame_rate") and "/" in video["avg_frame_rate"]:
        num, den = video["avg_frame_rate"].split("/")
        if float(den or 0) > 0 and float(num) > 0:
            fps = float(num) / float(den)
    return MediaInfo(
        duration=duration,
        width=int((video or {}).get("width") or 0),
        height=int((video or {}).get("height") or 0),
        fps=fps,
        has_video=video is not None,
        has_audio=audio is not None,
        video_codec=str((video or {}).get("codec_name") or ""),
        audio_codec=str((audio or {}).get("codec_name") or ""),
    )


def extract_audio(video: Path, out_wav: Path, sample_rate: int = 16000, channels: int = 1) -> Path:
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    run(
        [
            ffmpeg_bin(),
            "-y",
            "-v",
            "error",
            "-i",
            str(video),
            "-vn",
            "-ac",
            str(channels),
            "-ar",
            str(sample_rate),
            "-c:a",
            "pcm_s16le",
            str(out_wav),
        ]
    )
    return out_wav


def read_wav(path: Path) -> tuple[np.ndarray, int]:
    import soundfile as sf  # noqa: PLC0415

    data, sr = sf.read(str(path), dtype="float32", always_2d=True)
    return data, sr


def write_wav(path: Path, data: np.ndarray, sample_rate: int) -> Path:
    import soundfile as sf  # noqa: PLC0415

    path.parent.mkdir(parents=True, exist_ok=True)
    if data.ndim == 1:
        data = data[:, None]
    sf.write(str(path), np.clip(data, -1.0, 1.0), sample_rate, subtype="PCM_16")
    return path


def resample(data: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    if src_sr == dst_sr or data.size == 0:
        return data
    out_len = int(round(data.shape[0] * dst_sr / src_sr))
    if out_len <= 0:
        return np.zeros((0, data.shape[1] if data.ndim > 1 else 1), dtype=np.float32)
    src_idx = np.arange(data.shape[0], dtype=np.float64)
    dst_idx = np.linspace(0, data.shape[0] - 1, out_len)
    if data.ndim == 1:
        return np.interp(dst_idx, src_idx, data).astype(np.float32)
    out = np.stack([np.interp(dst_idx, src_idx, data[:, c]) for c in range(data.shape[1])], axis=1)
    return out.astype(np.float32)


def trim_silence(path: Path, threshold_db: float = -42.0, keep_ms: int = 40) -> Path:
    """Trim leading/trailing silence in place; keeps a small natural lead-in."""
    tmp = path.with_suffix(".trim.wav")
    run(
        [
            ffmpeg_bin(),
            "-y",
            "-v",
            "error",
            "-i",
            str(path),
            "-af",
            f"silenceremove=start_periods=1:start_silence={keep_ms / 1000:.3f}:"
            f"start_threshold={threshold_db}dB:detection=peak,"
            f"areverse,silenceremove=start_periods=1:start_silence={keep_ms / 1000:.3f}:"
            f"start_threshold={threshold_db}dB:detection=peak,areverse",
            "-c:a",
            "pcm_s16le",
            str(tmp),
        ]
    )
    if tmp.exists() and tmp.stat().st_size > 44:
        tmp.replace(path)
    elif tmp.exists():
        tmp.unlink()
    return path


def time_stretch(path: Path, tempo: float) -> Path:
    """Change duration without changing pitch (ffmpeg atempo, 0.5..2.0 per filter)."""
    tempo = float(np.clip(tempo, 0.5, 2.0))
    if abs(tempo - 1.0) < 0.01:
        return path
    tmp = path.with_suffix(".tempo.wav")
    run(
        [
            ffmpeg_bin(),
            "-y",
            "-v",
            "error",
            "-i",
            str(path),
            "-filter:a",
            f"atempo={tempo:.4f}",
            "-c:a",
            "pcm_s16le",
            str(tmp),
        ]
    )
    tmp.replace(path)
    return path


def shift_pitch(path: Path, semitones: float, sample_rate: int) -> Path:
    """Pitch shift keeping duration roughly constant."""
    if abs(semitones) < 0.15:
        return path
    factor = 2.0 ** (semitones / 12.0)
    tmp = path.with_suffix(".pitch.wav")
    run(
        [
            ffmpeg_bin(),
            "-y",
            "-v",
            "error",
            "-i",
            str(path),
            "-filter:a",
            f"asetrate={int(sample_rate * factor)},aresample={sample_rate},atempo={1.0 / factor:.6f}",
            "-c:a",
            "pcm_s16le",
            str(tmp),
        ]
    )
    tmp.replace(path)
    return path


def measure_loudness(path: Path) -> float:
    proc = subprocess.run(
        [ffmpeg_bin(), "-v", "info", "-i", str(path), "-af", "ebur128=peak=true", "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    integrated = None
    for line in proc.stderr.splitlines():
        if "I:" in line and "LUFS" in line:
            try:
                integrated = float(line.split("I:")[1].split("LUFS")[0].strip())
            except (IndexError, ValueError):
                continue
    return integrated if integrated is not None else -23.0


def rms_db(data: np.ndarray) -> float:
    if data.size == 0:
        return -90.0
    rms = float(np.sqrt(np.mean(np.square(data, dtype=np.float64))))
    return 20.0 * np.log10(max(rms, 1e-9))


def f0_track(data: np.ndarray, sample_rate: int, hop: int = 512, frame: int = 1024) -> np.ndarray:
    """Cheap autocorrelation pitch tracker used for gender / emotion heuristics."""
    mono = data if data.ndim == 1 else data.mean(axis=1)
    if mono.size < frame * 2:
        return np.zeros(0, dtype=np.float32)
    min_lag = max(1, int(sample_rate / 400))   # 400 Hz ceiling
    max_lag = int(sample_rate / 60)            # 60 Hz floor
    values: list[float] = []
    for start in range(0, mono.size - frame, hop):
        chunk = mono[start : start + frame].astype(np.float64)
        chunk -= chunk.mean()
        energy = float(np.dot(chunk, chunk))
        if energy < 1e-7:
            continue
        corr = np.correlate(chunk, chunk, mode="full")[frame - 1 :]
        if max_lag + 1 >= corr.size:
            continue
        window = corr[min_lag : max_lag + 1]
        lag = int(np.argmax(window)) + min_lag
        if corr[lag] < 0.3 * corr[0]:
            continue
        values.append(sample_rate / lag)
    return np.array(values, dtype=np.float32)


def frame_energy(data: np.ndarray, sample_rate: int, frame_ms: int = 40) -> np.ndarray:
    mono = data if data.ndim == 1 else data.mean(axis=1)
    hop = max(1, int(sample_rate * frame_ms / 1000))
    frames = mono.size // hop
    if frames == 0:
        return np.zeros(0, dtype=np.float32)
    trimmed = mono[: frames * hop].reshape(frames, hop).astype(np.float64)
    return np.sqrt(np.mean(np.square(trimmed), axis=1)).astype(np.float32)
