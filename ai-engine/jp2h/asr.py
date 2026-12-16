"""Japanese speech recognition (faster-whisper, CTranslate2 backend)."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

import numpy as np

from .audio import read_wav, resample
from .config import Settings

ProgressFn = Callable[[float, str], None]


@dataclass
class AsrSegment:
    index: int
    start: float
    end: float
    text: str
    avg_logprob: float = 0.0
    no_speech_prob: float = 0.0

    @property
    def duration(self) -> float:
        return max(0.05, self.end - self.start)


_SENTENCE_END = "。！？!?…"
_JA_PUNCT = re.compile(r"[\s\u3000]+")


def _clean_ja(text: str) -> str:
    text = text.strip()
    text = _JA_PUNCT.sub("", text)
    return text


class WhisperAsr:
    """Thin wrapper so the model is loaded once per worker process."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._model = None

    def _ensure(self):
        if self._model is not None:
            return self._model
        try:
            from faster_whisper import WhisperModel  # noqa: PLC0415
        except Exception as exc:  # pragma: no cover - dependency guard
            raise RuntimeError(
                "faster-whisper is not installed; run `pip install faster-whisper` "
                "or use the GPU worker image"
            ) from exc
        device = self.settings.resolved_device
        compute = self.settings.whisper_compute_type
        if compute == "auto":
            compute = "float16" if device == "cuda" else "int8"
        self._model = WhisperModel(
            self.settings.whisper_model,
            device=device,
            compute_type=compute,
            download_root=str(self.settings.model_dir / "whisper"),
        )
        return self._model

    def transcribe(
        self,
        wav: Path,
        duration: float,
        progress: ProgressFn | None = None,
        language: str = "ja",
    ) -> list[AsrSegment]:
        model = self._ensure()
        # Decode with soundfile and hand raw float32 samples to faster-whisper:
        # avoids a hard PyAV dependency (and its version pinning) on worker images.
        audio, sample_rate = read_wav(wav)
        if audio.ndim > 1:
            audio = audio.mean(axis=1)
        audio = np.ascontiguousarray(audio, dtype=np.float32)
        if sample_rate != 16000:
            audio = np.ascontiguousarray(resample(audio, sample_rate, 16000), dtype=np.float32)

        segments_iter, info = model.transcribe(
            audio,
            language=language,
            beam_size=self.settings.whisper_beam_size,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": self.settings.vad_min_silence_ms},
            condition_on_previous_text=False,
            word_timestamps=True,
            temperature=[0.0, 0.2, 0.4],
        )
        total = duration or getattr(info, "duration", 0) or 1.0
        segments: list[AsrSegment] = []
        for seg in segments_iter:
            text = _clean_ja(seg.text)
            if not text:
                continue
            segments.append(
                AsrSegment(
                    index=len(segments),
                    start=float(seg.start),
                    end=float(seg.end),
                    text=text,
                    avg_logprob=float(getattr(seg, "avg_logprob", 0.0) or 0.0),
                    no_speech_prob=float(getattr(seg, "no_speech_prob", 0.0) or 0.0),
                )
            )
            if progress:
                progress(min(1.0, float(seg.end) / total), f"transcribed {seg.end:.1f}s / {total:.1f}s")
        segments = _postprocess(segments, self.settings.max_segment_chars)
        return segments


def _postprocess(segments: list[AsrSegment], max_chars: int) -> list[AsrSegment]:
    """Merge over-short fragments and split overly long ones at punctuation."""
    merged: list[AsrSegment] = []
    for seg in segments:
        if merged:
            prev = merged[-1]
            gap = seg.start - prev.end
            joined_len = len(prev.text) + len(seg.text)
            if gap < 0.35 and joined_len <= max_chars and not _ends_sentence(prev.text):
                prev.end = seg.end
                prev.text = prev.text + seg.text
                continue
        merged.append(seg)

    split: list[AsrSegment] = []
    for seg in merged:
        if len(seg.text) <= max_chars * 1.6 or seg.duration < 2.0:
            split.append(seg)
            continue
        pieces = _split_text(seg.text, max_chars)
        if len(pieces) <= 1:
            split.append(seg)
            continue
        total_chars = sum(len(p) for p in pieces) or 1
        cursor = seg.start
        for idx, piece in enumerate(pieces):
            share = len(piece) / total_chars
            end = seg.end if idx == len(pieces) - 1 else cursor + seg.duration * share
            split.append(
                AsrSegment(
                    index=0,
                    start=round(cursor, 3),
                    end=round(end, 3),
                    text=piece,
                    avg_logprob=seg.avg_logprob,
                    no_speech_prob=seg.no_speech_prob,
                )
            )
            cursor = end
    for idx, seg in enumerate(split):
        seg.index = idx
    return split


def _ends_sentence(text: str) -> bool:
    return bool(text) and text[-1] in _SENTENCE_END


def _split_text(text: str, max_chars: int) -> list[str]:
    pieces: list[str] = []
    current = ""
    for ch in text:
        current += ch
        if ch in _SENTENCE_END and len(current) >= max_chars * 0.6:
            pieces.append(current)
            current = ""
    if current:
        if pieces and len(current) < max_chars * 0.4:
            pieces[-1] += current
        else:
            pieces.append(current)
    return [p for p in pieces if p.strip()]


def as_dict(segments: list[AsrSegment]) -> list[dict]:
    return [asdict(s) for s in segments]


def from_dict(items: list[dict]) -> list[AsrSegment]:
    return [AsrSegment(**item) for item in items]
