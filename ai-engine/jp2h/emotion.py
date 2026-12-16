"""Emotion detection -> TTS prosody.

Emotion is estimated from the *original Japanese* segment (energy + pitch
movement) and from punctuation, then mapped to Piper prosody knobs
(speaking rate, expressiveness, pitch offset, volume). This keeps delivery
aligned with the source performance instead of a flat monotone read.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .audio import f0_track, rms_db


@dataclass
class Prosody:
    emotion: str
    length_scale: float = 1.0
    noise_scale: float = 0.667
    noise_w_scale: float = 0.8
    pitch_semitones: float = 0.0
    volume: float = 1.0

    def as_dict(self) -> dict:
        return {
            "emotion": self.emotion,
            "length_scale": self.length_scale,
            "noise_scale": self.noise_scale,
            "noise_w_scale": self.noise_w_scale,
            "pitch_semitones": self.pitch_semitones,
            "volume": self.volume,
        }


def estimate(
    signal: np.ndarray,
    sr: int,
    text_ja: str,
    text_hi: str,
    baseline_db: float | None = None,
) -> Prosody:
    """Estimate delivery from energy and pitch movement.

    ``baseline_db`` is the median speech level of the whole clip. Judging a line
    against its own recording beats absolute thresholds: broadcast audio is
    mastered hot, which used to label every line "angry".
    """
    mono = signal if signal.ndim == 1 else signal.mean(axis=1)
    level = rms_db(mono)
    relative = level - baseline_db if baseline_db is not None else level + 26.0
    f0 = f0_track(mono, sr)
    f0_std = float(np.std(f0)) if f0.size > 1 else 0.0
    f0_median = float(np.median(f0)) if f0.size else 0.0

    loud = relative > 6.0
    quiet = relative < -7.0
    dynamic = f0_std > 55.0
    flat = f0_std < 16.0
    exclaim = "！" in text_ja or "!" in text_ja or "!" in text_hi
    question = "？" in text_ja or "?" in text_ja or "?" in text_hi
    trailing = text_ja.endswith("…") or text_ja.endswith("...") or "…" in text_hi

    if loud and dynamic and exclaim:
        return Prosody("excited", length_scale=0.94, noise_scale=0.78, noise_w_scale=0.85, pitch_semitones=1.3, volume=1.06)
    if question:
        return Prosody("question", length_scale=1.0, noise_scale=0.7, noise_w_scale=0.8, pitch_semitones=0.6, volume=1.0)
    if loud and dynamic:
        return Prosody("intense", length_scale=0.93, noise_scale=0.78, noise_w_scale=0.8, pitch_semitones=0.6, volume=1.04)
    if quiet and flat and trailing:
        return Prosody("sad", length_scale=1.14, noise_scale=0.58, noise_w_scale=0.7, pitch_semitones=-1.4, volume=0.9)
    if quiet:
        return Prosody("soft", length_scale=1.06, noise_scale=0.6, noise_w_scale=0.75, pitch_semitones=-0.5, volume=0.85)
    if exclaim:
        return Prosody("happy", length_scale=0.97, noise_scale=0.74, noise_w_scale=0.82, pitch_semitones=1.0, volume=1.03)
    if f0_median and f0_median < 90.0:
        return Prosody("low", length_scale=1.05, noise_scale=0.62, noise_w_scale=0.78, pitch_semitones=-0.8, volume=0.98)
    return Prosody("neutral")
