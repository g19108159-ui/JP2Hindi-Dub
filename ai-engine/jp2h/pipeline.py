"""The dubbing pipeline.

Stages are checkpointed to ``checkpoint.json`` after each step. If a GPU worker
dies mid-job (Colab/Kaggle session limits), the next worker resumes from the last
completed stage instead of starting over. Every stage writes real artefacts to
disk, and progress is reported as (0..1, human readable message).
"""

from __future__ import annotations

import json
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import numpy as np

from . import emotion, grouping, hardware, naturalize, timeline
from .asr import AsrSegment, WhisperAsr, as_dict as asr_to_dict, from_dict as asr_from_dict
from .audio import MediaInfo, extract_audio, probe, read_wav, rms_db
from .config import Settings
from .diarize import diarize
from .render import render
from .translation import TranslationService
from .tts import TtsEngine
from .voicecast import CastEntry, cast_voices

ProgressFn = Callable[[float, str, dict | None], None]

STAGES = [
    ("ingest", 0.04),
    ("transcribe", 0.30),
    ("diarize", 0.42),
    ("translate", 0.58),
    ("cast", 0.62),
    ("synthesize", 0.82),
    ("sync", 0.88),
    ("render", 0.97),
    ("package", 1.0),
]


@dataclass
class JobOptions:
    bgm_path: str = ""
    casual_pronouns: bool = True
    colloquial: bool = True
    llm_rewrite: bool = True
    max_speakers: int = 4
    clone_reference: str = ""
    clone_consent: bool = False
    whisper_model: str = ""

    @classmethod
    def from_dict(cls, data: dict | None) -> "JobOptions":
        data = data or {}
        return cls(
            bgm_path=str(data.get("bgm_path") or ""),
            casual_pronouns=bool(data.get("casual_pronouns", True)),
            colloquial=bool(data.get("colloquial", True)),
            llm_rewrite=bool(data.get("llm_rewrite", True)),
            max_speakers=int(data.get("max_speakers") or 4),
            clone_reference=str(data.get("clone_reference") or ""),
            clone_consent=bool(data.get("clone_consent", False)),
            whisper_model=str(data.get("whisper_model") or ""),
        )


def _speech_baseline(signal: np.ndarray, sr: int, segments: list) -> float:
    """Median speech level of the clip, used as the emotion reference."""
    levels = []
    for seg in segments:
        chunk = signal[max(0, int(seg.start * sr)) : int(seg.end * sr)]
        if chunk.size:
            levels.append(rms_db(chunk))
    return float(np.median(levels)) if levels else -26.0


class JobCancelled(RuntimeError):
    pass


@dataclass
class PipelineResult:
    job_id: str
    duration: float
    speakers: dict[str, Any]
    segments: list[dict]
    outputs: dict[str, str]
    metrics: dict = field(default_factory=dict)


class DubbingPipeline:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.asr = WhisperAsr(settings)
        self.translator = TranslationService(settings)
        self.tts = TtsEngine(settings)

    # ---------------------------------------------------------------- helpers
    def _workdir(self, job_id: str) -> Path:
        return self.settings.work_dir / job_id

    def _load_checkpoint(self, path: Path) -> dict:
        if path.exists():
            try:
                return json.loads(path.read_text("utf-8"))
            except json.JSONDecodeError:
                return {}
        return {}

    def _save_checkpoint(self, path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(path)

    # ------------------------------------------------------------------- run
    def run(
        self,
        job_id: str,
        input_path: Path,
        options: JobOptions,
        progress: ProgressFn | None = None,
        cancel: threading.Event | None = None,
        resume: bool = True,
        on_stage: Callable[[str, dict], None] | None = None,
    ) -> PipelineResult:
        started = time.time()
        work = self._workdir(job_id)
        work.mkdir(parents=True, exist_ok=True)
        checkpoint_path = work / "checkpoint.json"
        checkpoint = self._load_checkpoint(checkpoint_path) if resume else {}
        done: dict[str, Any] = checkpoint.get("stages", {})
        artifacts = work / "artifacts"
        artifacts.mkdir(exist_ok=True)
        tts_cache = work / "tts-cache"
        tts_cache.mkdir(exist_ok=True)

        if options.whisper_model:
            self.settings.whisper_model = options.whisper_model

        events: list[dict] = []

        def report(stage: str, fraction: float, message: str, extra: dict | None = None) -> None:
            base = {name: weight for name, weight in STAGES}
            weights = [w for _, w in STAGES]
            stage_index = [name for name, _ in STAGES].index(stage)
            floor = 0.0 if stage_index == 0 else weights[stage_index - 1]
            ceiling = weights[stage_index]
            overall = floor + (ceiling - floor) * max(0.0, min(1.0, fraction))
            payload = {"stage": stage, "stage_fraction": round(fraction, 4), "progress": round(overall, 4)}
            if extra:
                payload.update(extra)
            events.append({"t": round(time.time() - started, 3), "stage": stage, "message": message, **payload})
            if progress:
                progress(overall, message, payload)

        def check_cancel() -> None:
            if cancel is not None and cancel.is_set():
                raise JobCancelled(f"job {job_id} cancelled")

        def save_stage(name: str) -> None:
            """Persist the checkpoint locally and (optionally) push it to the backend."""
            self._save_checkpoint(checkpoint_path, {"stages": done})
            if on_stage is not None:
                try:
                    on_stage(name, {"stages": done})
                except Exception:  # a failed checkpoint push must never kill a job
                    pass

        # -- ingest ---------------------------------------------------------
        if "ingest" in done:
            info = MediaInfo(**done["ingest"])
        else:
            report("ingest", 0.1, "inspecting media")
            info = probe(input_path)
            if not info.has_video:
                raise RuntimeError("uploaded file has no video stream")
            if not info.has_audio:
                raise RuntimeError("uploaded video has no audio track to dub")
            if info.duration < 1.0:
                raise RuntimeError("video is too short to dub (min 1 second)")
            done["ingest"] = info.__dict__
            save_stage("ingest")
        source_wav = extract_audio(input_path, artifacts / "source-16k.wav", 16000, 1)
        report("ingest", 1.0, f"media ready ({info.duration:.1f}s, {info.width}x{info.height})", {"duration": info.duration})

        # -- transcribe -----------------------------------------------------
        if "transcribe" in done:
            asr_segments = asr_from_dict(done["transcribe"])
            report("transcribe", 1.0, f"reused transcript ({len(asr_segments)} lines)")
        else:
            report("transcribe", 0.0, "recognising Japanese speech")
            asr_segments = self.asr.transcribe(
                source_wav,
                info.duration,
                progress=lambda f, m: (check_cancel(), report("transcribe", f, m)),
            )
            if not asr_segments:
                raise RuntimeError("no Japanese speech detected in the video")
            done["transcribe"] = asr_to_dict(asr_segments)
            save_stage("transcribe")
            report("transcribe", 1.0, f"{len(asr_segments)} Japanese lines detected")
        check_cancel()

        # -- diarize --------------------------------------------------------
        if "diarize" in done:
            speaker_rows = done["diarize"]["segments"]
            speaker_stats = done["diarize"]["stats"]
            report("diarize", 1.0, f"reused diarization ({len(speaker_stats)} speakers)")
        else:
            report("diarize", 0.0, "detecting speakers")
            settings_speakers = max(1, min(options.max_speakers, 8))
            original_max = self.settings.max_speakers
            self.settings.max_speakers = settings_speakers
            try:
                speaker_rows, speaker_stats = diarize(
                    asr_segments,
                    source_wav,
                    self.settings,
                    progress=lambda f, m: (check_cancel(), report("diarize", f, m)),
                )
            finally:
                self.settings.max_speakers = original_max
            speaker_rows = [
                row if isinstance(row, dict) else
                {"index": row.index, "start": row.start, "end": row.end,
                 "speaker": row.speaker, "confidence": row.confidence}
                for row in speaker_rows
            ]
            done["diarize"] = {"segments": speaker_rows, "stats": speaker_stats}
            save_stage("diarize")
            report("diarize", 1.0, f"{len(speaker_stats)} speaker(s) detected")
        check_cancel()

        # -- translate ------------------------------------------------------
        speaker_by_index = {row["index"]: row["speaker"] for row in speaker_rows}
        ja_texts = [s.text for s in asr_segments]
        groups = grouping.group_indices(
            ja_texts,
            starts=[s.start for s in asr_segments],
            ends=[s.end for s in asr_segments],
            speakers=[speaker_by_index.get(s.index, "S01") for s in asr_segments],
        )
        if "translate" in done and len(done["translate"]["lines"]) == len(groups):
            hindi = list(done["translate"]["lines"])
            translate_info = done["translate"].get("info", {})
            report("translate", 1.0, f"reused translation ({len(hindi)} lines)")
        else:
            report("translate", 0.0, "translating Japanese -> Hindi")
            units = ["".join(ja_texts[i] for i in group) for group in groups]
            hindi, translate_info = self.translator.translate(
                units,
                progress=lambda f, m: (check_cancel(), report("translate", f, m)),
            )
            opts = naturalize.TranslateOptions(
                colloquial=options.colloquial,
                casual_pronouns=options.casual_pronouns,
                llm_url=self.settings.llm_rewrite_url if options.llm_rewrite else "",
                llm_model=self.settings.llm_rewrite_model,
            )
            hindi = [naturalize.polish(line, opts) for line in hindi]
            if opts.llm_url:
                context = " | ".join(units[:6])
                hindi = naturalize.llm_rewrite(hindi, opts, context=context)
            done["translate"] = {"lines": hindi, "info": translate_info}
            save_stage("translate")
            report("translate", 1.0, f"{len(hindi)} Hindi lines ready")
        check_cancel()

        # -- cast -----------------------------------------------------------
        if "cast" in done:
            cast = {
                speaker: CastEntry(**{**row, "voice": _voice_from_dict(row["voice"])})
                for speaker, row in done["cast"].items()
            }
            report("cast", 1.0, "reused voice casting")
        else:
            reference = options.clone_reference if options.clone_consent else ""
            cast = cast_voices(speaker_stats, self.settings, consent_reference=reference)
            done["cast"] = {
                speaker: {
                    "speaker": entry.speaker,
                    "voice": entry.voice.to_dict(),
                    "gender": entry.gender,
                    "median_f0": entry.median_f0,
                    "segments": entry.segments,
                    "speech_seconds": entry.speech_seconds,
                    "extra": entry.extra,
                }
                for speaker, entry in cast.items()
            }
            save_stage("cast")
            report("cast", 1.0, f"{len(cast)} Hindi voice(s) assigned")
        check_cancel()

        # -- synthesize -----------------------------------------------------
        synth_dir = artifacts / "segments"
        synth_dir.mkdir(exist_ok=True)
        dub_segments: list[timeline.DubSegment] = []
        cached_clips = done.get("synthesize", {}).get("segments", [])
        cache_by_index = {item["index"]: item for item in cached_clips}
        source_audio, source_sr = read_wav(source_wav)
        if source_audio.ndim > 1:
            source_audio = source_audio.mean(axis=1)

        baseline_db = _speech_baseline(source_audio, source_sr, asr_segments)
        # One Hindi sentence per unit: TTS prosody and the timeline both work on
        # whole utterances instead of Whisper's pause-split fragments.
        units = []
        for unit_index, group in enumerate(groups):
            members = [asr_segments[i] for i in group if i < len(asr_segments)]
            if not members or unit_index >= len(hindi):
                continue
            units.append(
                {
                    "index": unit_index,
                    "start": members[0].start,
                    "end": members[-1].end,
                    "text_ja": "".join(m.text for m in members),
                    "text_hi": hindi[unit_index],
                    "speaker": speaker_by_index.get(members[0].index, "S01"),
                }
            )
        for idx, unit in enumerate(units):
            check_cancel()
            text_hi = unit["text_hi"]
            speaker = unit["speaker"]
            entry = cast.get(speaker) or next(iter(cast.values()))
            clip_path = synth_dir / f"{unit['index']:04d}.wav"
            start_sample = max(0, int(unit["start"] * source_sr))
            end_sample = min(source_audio.size, int(unit["end"] * source_sr))
            slice_audio = source_audio[start_sample:end_sample]
            prosody = emotion.estimate(slice_audio, source_sr, unit["text_ja"], text_hi, baseline_db=baseline_db)
            previous = cache_by_index.get(unit["index"])
            if previous and Path(previous["clip_path"]).exists() and previous.get("text_hi") == text_hi:
                if Path(previous["clip_path"]).resolve() != clip_path.resolve():
                    shutil.copyfile(previous["clip_path"], clip_path)
                clip_seconds = previous["clip_seconds"]
            else:
                self.tts.synthesize(text_hi, entry.voice, prosody, clip_path, tts_cache)
                clip_seconds = round(self.tts.duration(clip_path), 3)
            dub_segments.append(
                timeline.DubSegment(
                    index=unit["index"],
                    speaker=speaker,
                    start=round(unit["start"], 3),
                    end=round(unit["end"], 3),
                    text_ja=unit["text_ja"],
                    text_hi=text_hi,
                    voice_id=entry.voice.id,
                    emotion=prosody.emotion,
                    clip_path=str(clip_path),
                    clip_seconds=clip_seconds,
                    extra={"prosody": prosody.as_dict()},
                )
            )
            report(
                "synthesize",
                (idx + 1) / max(1, len(units)),
                f"synthesised Hindi line {idx + 1}/{len(units)} ({prosody.emotion})",
            )
        done["synthesize"] = {"segments": [s.as_dict() for s in dub_segments]}
        save_stage("synthesize")

        # -- sync -----------------------------------------------------------
        report("sync", 0.0, "synchronising dialogue to picture")
        dub_segments = timeline.plan(
            dub_segments,
            self.tts,
            self.settings,
            progress=lambda f, m: (check_cancel(), report("sync", f, m)),
            media_duration=info.duration,
        )
        done["sync"] = {"segments": [s.as_dict() for s in dub_segments]}
        save_stage("sync")
        report("sync", 1.0, "dialogue timing locked")

        # -- render ---------------------------------------------------------
        check_cancel()
        report("render", 0.1, "mixing audio and rendering MP4")
        out_dir = work / "output"
        out_dir.mkdir(exist_ok=True)
        bgm = Path(options.bgm_path) if options.bgm_path else None
        render_meta = render(
            input_path,
            dub_segments,
            out_dir / "dubbed.mp4",
            out_dir / "hindi-dialogue.wav",
            self.settings,
            bgm=bgm if bgm and bgm.exists() else None,
        )
        report("render", 1.0, "MP4 rendered")

        # -- package --------------------------------------------------------
        srt_text = timeline.to_srt(dub_segments)
        (out_dir / "hindi.srt").write_text(srt_text, "utf-8")
        (out_dir / "segments.json").write_text(
            json.dumps([s.as_dict() for s in dub_segments], ensure_ascii=False, indent=2), "utf-8"
        )
        (out_dir / "transcript-ja.txt").write_text(
            "\n".join(f"[{s.start:7.2f}-{s.end:7.2f}] {s.speaker}: {s.text_ja}" for s in dub_segments), "utf-8"
        )
        (out_dir / "transcript-hi.txt").write_text(
            "\n".join(f"[{s.placed_start:7.2f}-{s.placed_end:7.2f}] {s.speaker}: {s.text_hi}" for s in dub_segments), "utf-8"
        )
        speakers_summary = {
            speaker: {
                "voice": entry.voice.id,
                "voice_label": entry.voice.label,
                "gender": entry.gender,
                "median_f0": entry.median_f0,
                "segments": entry.segments,
                "cloned": bool(entry.voice.clone),
            }
            for speaker, entry in cast.items()
        }
        metrics = {
            "elapsed_seconds": round(time.time() - started, 2),
            "segments": len(dub_segments),
            "speakers": len(speakers_summary),
            "diarization_backend": _embedder_kind(self.settings),
            "tts_backend": self.tts.backend_name,
            "whisper_model": self.settings.whisper_model,
            "translation_model": self.settings.translation_model,
            "translation": translate_info,
            "llm_rewrite": bool(self.settings.llm_rewrite_url and options.llm_rewrite),
            "render": render_meta,
            "average_speed_ratio": round(
                float(np.mean([s.speed_ratio for s in dub_segments])) if dub_segments else 1.0, 3
            ),
            "hardware": hardware.hardware_report(),
            "stages_resumed": sorted(checkpoint.get("stages", {}).keys()),
            "events": events[-40:],
        }
        result = PipelineResult(
            job_id=job_id,
            duration=info.duration,
            speakers=speakers_summary,
            segments=[s.as_dict() for s in dub_segments],
            outputs={
                "video": str(out_dir / "dubbed.mp4"),
                "srt": str(out_dir / "hindi.srt"),
                "audio": str(out_dir / "hindi-dialogue.wav"),
                "segments_json": str(out_dir / "segments.json"),
                "transcript_ja": str(out_dir / "transcript-ja.txt"),
                "transcript_hi": str(out_dir / "transcript-hi.txt"),
            },
            metrics=metrics,
        )
        (out_dir / "result.json").write_text(
            json.dumps(
                {
                    "job_id": result.job_id,
                    "duration": result.duration,
                    "speakers": result.speakers,
                    "outputs": result.outputs,
                    "metrics": result.metrics,
                },
                ensure_ascii=False,
                indent=2,
            ),
            "utf-8",
        )
        done["package"] = {"outputs": result.outputs}
        save_stage("package")
        report("package", 1.0, "package complete")
        return result


def _voice_from_dict(data: dict):
    from .voicecast import VoiceProfile  # noqa: PLC0415

    allowed = {k: v for k, v in data.items() if k in VoiceProfile.__dataclass_fields__}
    return VoiceProfile(**allowed)


def _embedder_kind(settings: Settings) -> str:
    from .diarize import SpeakerEmbedder  # noqa: PLC0415

    try:
        return SpeakerEmbedder(settings).kind
    except Exception:
        return "unknown"
