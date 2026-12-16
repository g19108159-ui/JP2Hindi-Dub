"""Unit tests for the deterministic parts of the dubbing pipeline."""

from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from jp2h import emotion, naturalize, timeline
from jp2h.audio import probe, read_wav, write_wav
from jp2h.render import COPY_SAFE_VIDEO, build_dialogue_track, render


class FfmpegStubEngine:
    """Test double for :class:`jp2h.tts.TtsEngine`'s timing surface.

    Only ``duration``/``fit_duration`` are needed to test placement maths; both
    call real ffmpeg so the atempo/speed behaviour under test is the real one.
    """

    def duration(self, path: Path) -> float:
        return probe(Path(path)).duration

    def fit_duration(self, path: Path, target: float, max_speedup: float, max_slowdown: float) -> float:
        path = Path(path)
        current = self.duration(path)
        if target <= 0 or abs(current - target) < 0.02:
            return current
        ratio = current / target
        ratio = min(max(ratio, 1.0 / max_slowdown), max_speedup)
        out = path.with_name(path.stem + "-fit.wav")
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(path), "-filter:a", f"atempo={ratio:.4f}", str(out)],
            check=True,
        )
        out.replace(path)
        return self.duration(path)


def make_clip(path: Path, seconds: float, freq: float = 220.0, sr: int = 22050) -> Path:
    t = np.arange(int(seconds * sr)) / sr
    wave = 0.3 * np.sin(2 * np.pi * freq * t)
    write_wav(path, wave.astype(np.float32), sr)
    return path


def seg(index: int, start: float, end: float, clip: Path, text_hi: str = "नमस्ते") -> timeline.DubSegment:
    return timeline.DubSegment(
        index=index,
        speaker="S01",
        start=start,
        end=end,
        text_ja="こんにちは",
        text_hi=text_hi,
        voice_id="hi-male-pratham",
        emotion="neutral",
        clip_path=str(clip),
        clip_seconds=probe(clip).duration,
    )


def test_srt_format_matches_placed_timeline(tmp_path):
    clips = [make_clip(tmp_path / f"c{i}.wav", 1.0) for i in range(2)]
    placed = timeline.plan(
        [seg(0, 0.5, 1.5, clips[0], "पहली लाइन"), seg(1, 2.0, 3.0, clips[1], "दूसरी लाइन")],
        FfmpegStubEngine(),
        type("S", (), {"max_speedup": 1.6, "max_slowdown": 1.25})(),
        media_duration=5.0,
    )
    srt = timeline.to_srt(placed)
    blocks = [b for b in srt.strip().split("\n\n") if b]
    assert len(blocks) == 2
    first = blocks[0].splitlines()
    assert first[0] == "1"
    assert first[1].startswith("00:00:00,")
    assert first[2] == "पहली लाइन"
    start, end = first[1].split(" --> ")
    assert start == "00:00:00,500"
    assert end.startswith("00:00:01,")


def test_plan_never_overlaps_and_clamps_to_media_duration(tmp_path):
    long_clip = make_clip(tmp_path / "long.wav", 3.0)
    short_clip = make_clip(tmp_path / "short.wav", 0.5)
    settings = type("S", (), {"max_speedup": 1.3, "max_slowdown": 1.1})()
    placed = timeline.plan(
        [seg(0, 1.0, 2.0, long_clip), seg(1, 2.2, 3.0, short_clip)],
        FfmpegStubEngine(),
        settings,
        media_duration=4.0,
    )
    assert placed[0].placed_start == pytest.approx(1.0, abs=0.01)
    for prev, nxt in zip(placed, placed[1:]):
        assert nxt.placed_start >= prev.placed_end - 1e-6
    for item in placed:
        assert item.placed_end <= 4.0 + 1e-6


def test_plan_short_clip_keeps_original_start(tmp_path):
    clip = make_clip(tmp_path / "s.wav", 0.6)
    settings = type("S", (), {"max_speedup": 1.5, "max_slowdown": 1.2})()
    placed = timeline.plan([seg(0, 2.0, 4.0, clip)], FfmpegStubEngine(), settings, media_duration=10.0)
    assert placed[0].placed_start == pytest.approx(2.0, abs=0.01)
    assert placed[0].speed_ratio == pytest.approx(1.0, abs=0.05)


def test_dialogue_track_places_audio_at_the_right_offset(tmp_path):
    clip = make_clip(tmp_path / "c.wav", 0.5, freq=300)
    placed = timeline.plan(
        [seg(0, 1.0, 2.0, clip)],
        FfmpegStubEngine(),
        type("S", (), {"max_speedup": 1.5, "max_slowdown": 1.2})(),
        media_duration=3.0,
    )
    track = build_dialogue_track(placed, 3.0, 22050)
    before = np.abs(track[: int(0.9 * 22050)]).max()
    inside = np.abs(track[int(1.1 * 22050) : int(1.4 * 22050)]).max()
    assert before < 1e-4
    assert inside > 0.05


def test_colloquial_hindi_rewrite():
    options = naturalize.TranslateOptions(colloquial=True, casual_pronouns=True)
    out = naturalize.polish("यदि आप चाहें तथा वस्तुतः यह अत्यंत महत्वपूर्ण है।", options)
    assert "अगर" in out and "और" in out and "असल में" in out and "बहुत" in out
    assert "यदि" not in out and "तथा" not in out


def test_latin_borrowings_are_spelled_for_tts():
    out = naturalize.normalize("हम तुम्हें BGM पर भी देखेंगे और TV बंद करो")
    assert "बीजीएम" in out and "टीवी" in out
    assert "BGM" not in out and "TV" not in out
    # words that merely contain an acronym must stay untouched
    assert "BACKGROUND" in naturalize.normalize("BACKGROUND संगीत चलाओ")


def test_is_hindi_guard():
    assert naturalize.is_hindi("यह बहुत अच्छा है")
    assert not naturalize.is_hindi("これはとても良いです")
    assert not naturalize.is_hindi("")


def test_emotion_detection_reads_energy_and_pitch():
    sr = 22050
    t = np.arange(int(1.0 * sr)) / sr
    calm = 0.05 * np.sin(2 * np.pi * 120 * t)
    loud = 0.6 * np.sin(2 * np.pi * 320 * t)
    calm_prosody = emotion.estimate(calm.astype(np.float32), sr, "はい", "हाँ")
    loud_prosody = emotion.estimate(loud.astype(np.float32), sr, "すごい！", "वाह!")
    assert loud_prosody.emotion in {"excited", "happy", "intense"}
    assert loud_prosody.pitch_semitones > calm_prosody.pitch_semitones
    assert loud_prosody.volume > calm_prosody.volume
    assert calm_prosody.emotion in {"neutral", "sad", "soft", "low"}


def test_render_transcodes_non_mp4_codec(tone_video, tmp_path):
    info = probe(tone_video)
    assert info.video_codec not in COPY_SAFE_VIDEO
    clip = make_clip(tmp_path / "c.wav", 1.0)
    placed = timeline.plan(
        [seg(0, 0.5, 1.5, clip)],
        FfmpegStubEngine(),
        type("S", (), {"max_speedup": 1.5, "max_slowdown": 1.2})(),
        media_duration=info.duration,
    )
    settings = type(
        "S",
        (),
        {
            "tts_sample_rate": 22050,
            "dialogue_lufs": -16.0,
            "bgm_gain_db": -12.0,
            "duck_db": -9.0,
        },
    )()
    out = tmp_path / "dubbed.mp4"
    wav = tmp_path / "dub.wav"
    result = render(tone_video, placed, out, wav, settings)
    assert out.exists() and out.stat().st_size > 10_000
    assert result["video_stream_copied"] is False
    rendered = probe(out)
    assert rendered.video_codec == "h264"
    assert rendered.audio_codec == "aac"
    assert rendered.duration == pytest.approx(info.duration, abs=0.3)


def test_render_copies_h264_video(tone_video, tmp_path):
    h264 = tmp_path / "src.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(tone_video), "-c:v", "libx264", "-pix_fmt", "yuv420p",
         "-c:a", "aac", str(h264)],
        check=True,
    )
    clip = make_clip(tmp_path / "c.wav", 0.5)
    placed = timeline.plan(
        [seg(0, 0.2, 0.9, clip)],
        FfmpegStubEngine(),
        type("S", (), {"max_speedup": 1.5, "max_slowdown": 1.2})(),
        media_duration=probe(h264).duration,
    )
    settings = type(
        "S",
        (),
        {"tts_sample_rate": 22050, "dialogue_lufs": -16.0, "bgm_gain_db": -12.0, "duck_db": -9.0},
    )()
    out = tmp_path / "copy.mp4"
    result = render(h264, placed, out, tmp_path / "d.wav", settings)
    assert result["video_stream_copied"] is True
    assert probe(out).video_codec == "h264"


def test_dialogue_track_replaces_original_audio(tone_video, tmp_path):
    """The dub track must be silent wherever no Hindi line is placed."""
    info = probe(tone_video)
    clip = make_clip(tmp_path / "c.wav", 0.5)
    placed = timeline.plan(
        [seg(0, 1.0, 1.5, clip)],
        FfmpegStubEngine(),
        type("S", (), {"max_speedup": 1.5, "max_slowdown": 1.2})(),
        media_duration=info.duration,
    )
    settings = type(
        "S",
        (),
        {"tts_sample_rate": 22050, "dialogue_lufs": -16.0, "bgm_gain_db": -12.0, "duck_db": -9.0},
    )()
    out = tmp_path / "muted.mp4"
    render(tone_video, placed, out, tmp_path / "m.wav", settings)
    audio = tmp_path / "probe.wav"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(out), "-vn", "-ac", "1", "-ar", "16000", str(audio)], check=True)
    data, sr = read_wav(audio)
    head = np.abs(data[: int(0.8 * sr)]).max()
    assert head < 0.02, "original Japanese tone leaked into the dub"


def test_probe_reports_streams(tone_video):
    info = probe(tone_video)
    assert info.has_video and info.has_audio
    assert info.width == 320 and info.height == 240
    assert info.duration == pytest.approx(3.0, abs=0.2)
