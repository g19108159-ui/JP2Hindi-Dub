"""Integration tests that load the real models (Whisper, NLLB, Piper, ECAPA).

Run with ``JP2H_SLOW_TESTS=1 JP2H_MODEL_DIR=/workspace/models pytest tests -q``.
Nothing here is mocked: audio goes through the same code the worker runs.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from conftest import slow
from jp2h import naturalize, translation, voicecast
from jp2h.asr import WhisperAsr as AsrEngine
from jp2h.audio import extract_audio, read_wav
from jp2h.diarize import diarize
from jp2h.emotion import estimate
from jp2h.pipeline import DubbingPipeline as Pipeline, JobOptions
from jp2h.tts import TtsEngine


@pytest.fixture(scope="module")
def japanese_wav(tmp_path_factory, japanese_clip):
    out = tmp_path_factory.mktemp("asr") / "ja.wav"
    return extract_audio(japanese_clip, out, 16000, 1)


@slow
def test_japanese_asr_produces_real_transcript(settings, japanese_wav):
    settings.whisper_model = "small"
    engine = AsrEngine(settings)
    segments = engine.transcribe(japanese_wav, 14.0)
    text = "".join(s.text for s in segments)
    assert len(segments) >= 1
    assert any(ch in text for ch in "あいうえおアイウエオ日本語")
    assert 0.0 <= segments[0].start < segments[-1].end <= 15.0


@slow
def test_nllb_translation_returns_devanagari_hindi(settings):
    previous = settings.translation_backend
    settings.translation_backend = "nllb"  # exercise the offline NLLB path explicitly
    try:
        service = translation.TranslationService(settings)
        lines, info = service.translate(["今日はいい天気ですね。", "ありがとうございます。"])
    finally:
        settings.translation_backend = previous
    assert len(lines) == 2
    assert all(naturalize.is_hindi(line) for line in lines), lines
    assert info.get("backend") in {"nllb", "nllb-200"}


@slow
def test_piper_tts_speaks_hindi_with_distinct_voices(settings, tmp_path):
    engine = TtsEngine(settings)
    voices = {voice.id: voice for voice in voicecast.CATALOG}
    male = next(v for v in voices.values() if v.gender == "male")
    female = next(v for v in voices.values() if v.gender == "female")
    prosody = estimate(np.zeros(16000, dtype=np.float32), 16000, "こんにちは", "नमस्ते")
    out_m = tmp_path / "m.wav"
    out_f = tmp_path / "f.wav"
    cache = tmp_path / "cache"
    engine.synthesize("नमस्ते, आप कैसे हैं?", male, prosody, out_m, cache)
    engine.synthesize("नमस्ते, आप कैसे हैं?", female, prosody, out_f, cache)
    assert out_m.exists() and out_f.exists()
    assert engine.duration(out_m) > 0.5 and engine.duration(out_f) > 0.5
    assert male.id != female.id


@slow
def test_two_speakers_get_two_voices(settings, interview_clip, tmp_path):
    wav = extract_audio(interview_clip, tmp_path / "iv.wav", 16000, 1)
    settings.whisper_model = "small"
    segments = AsrEngine(settings).transcribe(wav, 40.0)
    rows, stats = diarize(segments, wav, settings)
    assert len(stats) >= 2, f"expected a two-person interview, got {stats}"
    cast = voicecast.cast_voices(stats, settings)
    assert len(cast) == len(stats)
    assert len({entry.voice.id for entry in cast.values()}) == len(cast)
    labels = {row.speaker for row in rows}
    assert labels == set(stats)


@slow
def test_full_pipeline_dubs_the_japanese_clip(settings, japanese_clip, tmp_path):
    settings.work_dir = tmp_path / "work"
    settings.whisper_model = "small"
    settings.translation_backend = "nllb"
    pipeline = Pipeline(settings)
    stages: list[str] = []
    result = pipeline.run(
        "test-job",
        japanese_clip,
        JobOptions(max_speakers=2),
        on_stage=lambda stage, payload: stages.append(stage),
    )
    assert stages[:4] == ["ingest", "transcribe", "diarize", "translate"]
    outputs = result.outputs
    assert Path(outputs["video"]).exists() and Path(outputs["video"]).stat().st_size > 1000
    assert Path(outputs["srt"]).exists()
    srt = Path(outputs["srt"]).read_text("utf-8")
    assert "-->" in srt and any("\u0900" <= ch <= "\u097F" for ch in srt)
    assert result.segments, "no dubbed segments produced"
    assert result.speakers, "no speakers cast"
    assert result.metrics["render"]["duration"] > 5


@slow
def test_pipeline_resumes_from_checkpoint(settings, japanese_clip, tmp_path):
    settings.work_dir = tmp_path / "work2"
    settings.whisper_model = "small"
    settings.translation_backend = "nllb"
    pipeline = Pipeline(settings)
    pipeline.run("resume-job", japanese_clip, JobOptions(max_speakers=2))
    second: list[str] = []
    pipeline.run(
        "resume-job",
        japanese_clip,
        JobOptions(max_speakers=2),
        resume=True,
        on_stage=lambda stage, payload: second.append(stage),
    )
    assert second, "resume produced no stages"
    assert "transcribe" not in second, "resume re-ran the expensive ASR stage"
