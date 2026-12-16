"""Hindi voice casting.

Voices come from Piper (open source, MIT, free) and are cached under
``model_dir/piper``. Each detected speaker is mapped to a stable voice so that a
character keeps the same voice for the whole video.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

import httpx

from .config import Settings

PIPER_BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/main"


@dataclass
class VoiceProfile:
    id: str
    label: str
    gender: str
    lang: str = "hi_IN"
    name: str = "pratham"
    quality: str = "medium"
    speaker: str = ""
    pitch_semitones: float = 0.0
    rate: float = 1.0
    reference_wav: str = ""  # set only for consented voice cloning
    clone: bool = False

    def file_stem(self) -> str:
        return f"{self.lang}-{self.name}-{self.quality}"

    @property
    def onnx_url(self) -> str:
        lang, region = self.lang.split("_")
        return f"{PIPER_BASE}/{lang}/{self.lang}/{self.name}/{self.quality}/{self.file_stem()}.onnx"

    @property
    def config_url(self) -> str:
        return self.onnx_url + ".json"

    def to_dict(self) -> dict:
        return asdict(self)


CATALOG: list[VoiceProfile] = [
    VoiceProfile(id="hi-male-pratham", label="Pratham (male, warm)", gender="male", name="pratham"),
    VoiceProfile(id="hi-female-priyamvada", label="Priyamvada (female, warm)", gender="female", name="priyamvada"),
    VoiceProfile(id="hi-male-rohan", label="Rohan (male, young)", gender="male", name="rohan", pitch_semitones=0.7),
]

# Small deterministic pitch offsets keep two characters of the same gender distinct.
_GENDER_PITCH = {
    "male": [-1.4, 1.1, -0.6, 2.0],
    "female": [-1.2, 1.3, -0.4, 2.1],
    "unknown": [-1.0, 1.2, -0.5, 1.8],
}


@dataclass
class CastEntry:
    speaker: str
    voice: VoiceProfile
    gender: str = "unknown"
    median_f0: float = 0.0
    segments: int = 0
    speech_seconds: float = 0.0
    extra: dict = field(default_factory=dict)


def cast_voices(speaker_stats: dict[str, dict], settings: Settings, consent_reference: str = "") -> dict[str, CastEntry]:
    """Assign a Hindi voice to each detected speaker, gender-aware and stable."""
    entries: dict[str, CastEntry] = {}
    counters = {"male": 0, "female": 0, "unknown": 0}
    for speaker in sorted(speaker_stats):
        stats = speaker_stats[speaker]
        gender = stats.get("gender", "unknown")
        if gender not in _GENDER_PITCH:
            gender = "unknown"
        pool = [v for v in CATALOG if v.gender == gender] or CATALOG
        index = counters[gender]
        counters[gender] += 1
        base = pool[index % len(pool)]
        pitch_offsets = _GENDER_PITCH[gender]
        offset = pitch_offsets[(index // len(pool)) % len(pitch_offsets)]
        voice = VoiceProfile(**{**base.to_dict(), "pitch_semitones": round(base.pitch_semitones + offset, 2)})
        entries[speaker] = CastEntry(
            speaker=speaker,
            voice=voice,
            gender=gender,
            median_f0=float(stats.get("median_f0", 0.0)),
            segments=int(stats.get("segments", 0)),
            speech_seconds=float(stats.get("speech_seconds", 0.0)),
        )

    if consent_reference:
        for entry in entries.values():
            entry.voice.reference_wav = consent_reference
            entry.voice.clone = True
    return entries


def ensure_voice_files(voice: VoiceProfile, settings: Settings) -> tuple[Path, Path]:
    """Download (once) and return the piper onnx + config paths."""
    target_dir = settings.model_dir / "piper"
    target_dir.mkdir(parents=True, exist_ok=True)
    onnx = target_dir / f"{voice.file_stem()}.onnx"
    config = target_dir / f"{voice.file_stem()}.onnx.json"
    for path, url in ((onnx, voice.onnx_url), (config, voice.config_url)):
        if path.exists() and path.stat().st_size > 1024:
            continue
        tmp = path.with_suffix(path.suffix + ".part")
        with httpx.Client(timeout=180.0, follow_redirects=True) as client:
            with client.stream("GET", url) as response:
                response.raise_for_status()
                with tmp.open("wb") as handle:
                    for chunk in response.iter_bytes(chunk_size=1 << 16):
                        handle.write(chunk)
        tmp.replace(path)
    return onnx, config


def voice_fingerprint(voice: VoiceProfile) -> str:
    payload = json.dumps(voice.to_dict(), sort_keys=True).encode()
    return hashlib.sha1(payload).hexdigest()[:12]
