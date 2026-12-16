"""Dialogue timing synchronisation.

Each generated Hindi clip is fitted into its original Japanese slot:
* clip shorter than the slot -> starts at the original start time (keeps lip sync)
* clip longer than the slot  -> sped up (pitch-preserving atempo) up to
  ``max_speedup``; if still too long, it may spill into the following silence
  but never into the next speaker's line.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path

from .audio import read_wav
from .config import Settings
from .tts import TtsEngine

MIN_GAP = 0.06


@dataclass
class DubSegment:
    index: int
    speaker: str
    start: float
    end: float
    text_ja: str
    text_hi: str
    voice_id: str
    emotion: str
    clip_path: str
    clip_seconds: float
    placed_start: float = 0.0
    placed_end: float = 0.0
    speed_ratio: float = 1.0
    extra: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return asdict(self)


def plan(
    segments: list[DubSegment],
    engine: TtsEngine,
    settings: Settings,
    progress=None,
    media_duration: float | None = None,
) -> list[DubSegment]:
    placed: list[DubSegment] = []
    previous_end = 0.0
    total = len(segments)
    for idx, seg in enumerate(segments):
        clip = Path(seg.clip_path)
        slot = max(0.25, seg.end - seg.start)
        next_start = segments[idx + 1].start if idx + 1 < total else seg.end + 4.0
        if media_duration:
            next_start = min(next_start, media_duration)
        available = max(slot, min(next_start - seg.start - MIN_GAP, slot * 2.5))
        if media_duration:
            # never let a line run past the end of the video
            available = max(0.25, min(available, media_duration - seg.start))

        before = engine.duration(clip)
        if before > slot + 0.02:
            # only compress: a short line keeps its natural pace and ends early
            current = engine.fit_duration(clip, min(available, before), settings.max_speedup, settings.max_slowdown)
        else:
            current = before
        seg.clip_seconds = round(current, 3)
        seg.speed_ratio = round(before / current, 3) if current > 0.01 else 1.0

        start = seg.start
        if start < previous_end + MIN_GAP:
            start = previous_end + MIN_GAP
        seg.placed_start = round(start, 3)
        seg.placed_end = round(start + current, 3)
        previous_end = seg.placed_end
        placed.append(seg)
        if progress:
            progress((idx + 1) / max(1, total), f"synchronised {idx + 1}/{total} lines")
    return placed


def to_srt(segments: list[DubSegment]) -> str:
    lines: list[str] = []
    for number, seg in enumerate(segments, start=1):
        lines.append(str(number))
        lines.append(f"{_ts(seg.placed_start)} --> {_ts(seg.placed_end)}")
        lines.append(seg.text_hi.strip())
        lines.append("")
    return "\n".join(lines)


def _ts(seconds: float) -> str:
    seconds = max(0.0, seconds)
    millis = int(round(seconds * 1000))
    hours, millis = divmod(millis, 3_600_000)
    minutes, millis = divmod(millis, 60_000)
    secs, millis = divmod(millis, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"
