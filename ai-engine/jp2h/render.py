"""Final audio mix + FFmpeg muxing.

The original Japanese dialogue track is *not* carried into the output (0%
volume): the dubbed Hindi track fully replaces it. If the user uploads their own
background music it is looped to the full length, gain-staged and ducked under
the dialogue.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from .audio import (
    ffmpeg_bin,
    frame_energy,
    measure_loudness,
    probe,
    read_wav,
    resample,
    run,
    write_wav,
)
from .config import Settings
from .timeline import DubSegment

# Only H.264 is stream-copied: it is the one video codec every phone, browser and
# editor plays from an MP4. Everything else (vp9/av1/hevc/mpeg4…) is transcoded so
# the download never lands in a container/device combination that refuses to play.
COPY_SAFE_VIDEO = {"h264"}


def build_dialogue_track(segments: list[DubSegment], total_seconds: float, sample_rate: int) -> np.ndarray:
    length = max(1, int(round(total_seconds * sample_rate)))
    track = np.zeros((length, 2), dtype=np.float32)
    for seg in segments:
        if not seg.clip_path or not Path(seg.clip_path).exists():
            continue
        data, sr = read_wav(Path(seg.clip_path))
        if data.ndim == 1:
            data = data[:, None]
        if sr != sample_rate:
            data = resample(data, sr, sample_rate)
        if data.shape[1] == 1:
            data = np.repeat(data, 2, axis=1)
        elif data.shape[1] > 2:
            data = data[:, :2]
        offset = int(round(seg.placed_start * sample_rate))
        if offset >= length:
            continue
        end = min(length, offset + data.shape[0])
        track[offset:end] += data[: end - offset]
    peak = float(np.max(np.abs(track))) if track.size else 0.0
    if peak > 0.999:
        track *= 0.999 / peak
    return track


def load_bgm(path: Path, total_seconds: float, sample_rate: int, gain_db: float) -> np.ndarray | None:
    if not path or not Path(path).exists():
        return None
    target_len = max(1, int(round(total_seconds * sample_rate)))
    looped = np.zeros((target_len, 2), dtype=np.float32)
    data, sr = read_wav(Path(path))
    if data.size == 0:
        return None
    if data.ndim == 1:
        data = data[:, None]
    if sr != sample_rate:
        data = resample(data, sr, sample_rate)
    if data.shape[1] == 1:
        data = np.repeat(data, 2, axis=1)
    elif data.shape[1] > 2:
        data = data[:, :2]
    # seam-safe loop with a 30 ms crossfade to avoid clicks
    fade = max(1, int(0.03 * sample_rate))
    if data.shape[0] > fade * 2:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)[:, None]
        data = data.copy()
        data[:fade] *= ramp
        data[-fade:] *= ramp[::-1]
    cursor = 0
    while cursor < target_len:
        chunk = data[: target_len - cursor]
        looped[cursor : cursor + chunk.shape[0]] += chunk
        cursor += chunk.shape[0]
    gain = 10 ** (gain_db / 20.0)
    return looped * gain


def duck_envelope(dialogue: np.ndarray, sample_rate: int, duck_db: float) -> np.ndarray:
    """Smooth envelope that dips BGM while dialogue is present."""
    if dialogue.size == 0:
        return np.ones((0, 1), dtype=np.float32)
    energy = frame_energy(dialogue, sample_rate, frame_ms=20)
    if energy.size == 0:
        return np.ones((dialogue.shape[0], 1), dtype=np.float32)
    threshold = max(1e-4, float(np.percentile(energy, 70)) * 0.25)
    active = (energy > threshold).astype(np.float32)
    # attack fast, release slow
    smoothed = np.zeros_like(active)
    state = 0.0
    attack, release = 0.5, 0.06
    for i, value in enumerate(active):
        coeff = attack if value > state else release
        state += coeff * (value - state)
        smoothed[i] = state
    duck = 10 ** (duck_db / 20.0)
    gains = 1.0 + smoothed * (duck - 1.0)
    hop = max(1, int(sample_rate * 0.02))
    positions = np.arange(gains.size) * hop
    sample_positions = np.arange(dialogue.shape[0])
    resampled = np.interp(sample_positions, positions, gains).astype(np.float32)
    return resampled[:, None]


def render(
    video: Path,
    segments: list[DubSegment],
    out_video: Path,
    out_audio_wav: Path,
    settings: Settings,
    bgm: Path | None = None,
) -> dict:
    info = probe(video)
    total = info.duration or (max((s.placed_end for s in segments), default=0.0) + 0.5)
    sr = settings.tts_sample_rate
    dialogue = build_dialogue_track(segments, total, sr)
    write_wav(out_audio_wav, dialogue, sr)
    loudness = measure_loudness(out_audio_wav)
    gain_db = float(np.clip(settings.dialogue_lufs - loudness, -12.0, 18.0))
    dialogue = dialogue * (10 ** (gain_db / 20.0))

    bgm_track = load_bgm(bgm, total, sr, settings.bgm_gain_db) if bgm else None
    if bgm_track is not None:
        envelope = duck_envelope(dialogue, sr, settings.duck_db)
        mix = dialogue + bgm_track * envelope
    else:
        mix = dialogue
    peak = float(np.max(np.abs(mix))) if mix.size else 0.0
    if peak > 0.98:
        mix *= 0.98 / peak
    write_wav(out_audio_wav, mix, sr)

    out_video.parent.mkdir(parents=True, exist_ok=True)
    copy_video = (info.video_codec or "").lower() in COPY_SAFE_VIDEO
    video_args = ["-c:v", "copy"] if copy_video else [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
    ]
    cmd = [
        ffmpeg_bin(),
        "-y",
        "-v",
        "error",
        "-i",
        str(video),
        "-i",
        str(out_audio_wav),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        *video_args,
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ar",
        "48000",
        "-shortest",
        "-movflags",
        "+faststart",
        str(out_video),
    ]
    run(cmd)
    return {
        "duration": total,
        "dialogue_gain_db": round(gain_db, 2),
        "bgm_used": bool(bgm_track is not None),
        "audio_sample_rate": sr,
        "video_stream_copied": copy_video,
    }
