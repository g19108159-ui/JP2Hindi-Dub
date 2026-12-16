"""Hindi speech synthesis.

Backends
--------
* ``piper``  - default. MIT-licensed, runs on CPU or GPU, 3 Hindi voices.
* ``xtts``   - optional zero-shot voice cloning (Coqui XTTS-v2). Only enabled
  when the package is installed *and* the user confirmed they own the rights to
  the reference voice; the pipeline refuses to clone without that consent flag.

Every clip is cached by (text, voice, prosody) so retries and job resumes never
re-synthesise the same line.
"""

from __future__ import annotations

import hashlib
import json
import wave
from pathlib import Path

import numpy as np

from .audio import read_wav, resample, shift_pitch, time_stretch, trim_silence, write_wav
from .config import Settings
from .emotion import Prosody
from .voicecast import VoiceProfile, ensure_voice_files


class TtsError(RuntimeError):
    pass


def _synthesis_config_class():
    for module in ("piper.config", "piper_tts.config"):
        try:
            mod = __import__(module, fromlist=["SynthesisConfig"])
            return getattr(mod, "SynthesisConfig")
        except Exception:
            continue
    return None


def _piper_voice_class():
    for module in ("piper", "piper_tts"):
        try:
            mod = __import__(module, fromlist=["PiperVoice"])
            return getattr(mod, "PiperVoice")
        except Exception:
            continue
    return None


class PiperBackend:
    name = "piper"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._cache: dict[str, object] = {}
        self._config_cls = _synthesis_config_class()

    def _voice(self, profile: VoiceProfile):
        stem = profile.file_stem()
        if stem in self._cache:
            return self._cache[stem]
        cls = _piper_voice_class()
        if cls is None:
            raise TtsError("piper-tts is not installed (pip install piper-tts)")
        onnx, config = ensure_voice_files(profile, self.settings)
        use_cuda = self.settings.resolved_device == "cuda"
        try:
            voice = cls.load(str(onnx), config_path=str(config), use_cuda=use_cuda)
        except TypeError:
            voice = cls.load(str(onnx), str(config))
        self._cache[stem] = voice
        return voice

    def synthesize(self, text: str, profile: VoiceProfile, prosody: Prosody, out_path: Path) -> Path:
        voice = self._voice(profile)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        kwargs = {
            "length_scale": prosody.length_scale * (1.0 / max(0.5, profile.rate)),
            "noise_scale": prosody.noise_scale,
            "noise_w_scale": prosody.noise_w_scale,
            "volume": prosody.volume,
        }
        with wave.open(str(out_path), "wb") as handle:
            if self._config_cls is not None:
                config = self._config_cls(**kwargs)
                try:
                    voice.synthesize_wav(text, handle, syn_config=config)
                except TypeError:
                    voice.synthesize_wav(text, handle)
            else:
                voice.synthesize_wav(text, handle)
        if not out_path.exists() or out_path.stat().st_size <= 44:
            raise TtsError(f"piper produced an empty clip for: {text[:40]!r}")
        return out_path


class XttsBackend:
    """Optional consented voice cloning (zero-shot, needs a reference clip)."""

    name = "xtts"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._model = None

    @property
    def available(self) -> bool:
        try:
            import TTS  # noqa: F401, PLC0415
        except Exception:
            return False
        return True

    def _ensure(self):
        if self._model is not None:
            return self._model
        from TTS.api import TTS  # noqa: PLC0415

        device = "cuda" if self.settings.resolved_device == "cuda" else "cpu"
        self._model = TTS(self.settings.xtts_model).to(device)
        return self._model

    def synthesize(self, text: str, profile: VoiceProfile, prosody: Prosody, out_path: Path) -> Path:
        if not profile.clone or not profile.reference_wav:
            raise TtsError("voice cloning requires a consented reference clip")
        model = self._ensure()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        model.tts_to_file(
            text=text,
            speaker_wav=profile.reference_wav,
            language="hi",
            file_path=str(out_path),
            speed=1.0 / max(0.5, prosody.length_scale),
        )
        return out_path


class TtsEngine:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.piper = PiperBackend(settings)
        self.xtts = XttsBackend(settings)
        self.backend_name = self._pick_backend()

    def _pick_backend(self) -> str:
        choice = self.settings.tts_backend
        if choice == "xtts":
            return "xtts" if self.xtts.available else "piper"
        if choice == "piper":
            return "piper"
        return "piper"

    def synthesize(
        self,
        text: str,
        profile: VoiceProfile,
        prosody: Prosody,
        out_path: Path,
        cache_dir: Path,
    ) -> Path:
        key = hashlib.sha1(
            json.dumps(
                {
                    "text": text,
                    "voice": profile.to_dict(),
                    "prosody": prosody.as_dict(),
                    "backend": self.backend_name,
                },
                sort_keys=True,
                ensure_ascii=False,
            ).encode()
        ).hexdigest()
        cached = cache_dir / f"{key}.wav"
        if cached.exists() and cached.stat().st_size > 44:
            data, sr = read_wav(cached)
            write_wav(out_path, data, sr)
            return out_path

        backend = self.xtts if (profile.clone and self.xtts.available) else self.piper
        backend.synthesize(text, profile, prosody, out_path)
        trim_silence(out_path)
        total_pitch = profile.pitch_semitones + prosody.pitch_semitones
        if abs(total_pitch) > 0.15:
            data, sr = read_wav(out_path)
            write_wav(out_path, data, sr)
            shift_pitch(out_path, total_pitch, sr)
        data, sr = read_wav(out_path)
        target_sr = self.settings.tts_sample_rate
        if sr != target_sr:
            data = resample(data, sr, target_sr)
            write_wav(out_path, data, target_sr)
        cache_dir.mkdir(parents=True, exist_ok=True)
        data, sr = read_wav(out_path)
        write_wav(cached, data, sr)
        return out_path

    def duration(self, path: Path) -> float:
        data, sr = read_wav(path)
        return data.shape[0] / float(sr) if sr else 0.0

    def fit_duration(self, path: Path, target: float, max_speedup: float, max_slowdown: float) -> float:
        """Time-stretch a clip toward ``target`` seconds and return the new length."""
        data, sr = read_wav(path)
        current = data.shape[0] / float(sr) if sr else 0.0
        if current <= 0.01 or target <= 0.01:
            return current
        ratio = current / target
        tempo = float(np.clip(ratio, max_slowdown, max_speedup))
        if abs(tempo - 1.0) > 0.02:
            time_stretch(path, tempo)
            data, sr = read_wav(path)
            current = data.shape[0] / float(sr) if sr else current
        return current
