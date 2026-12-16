"""Speaker diarization.

Strategy
--------
1. Build a speaker embedding per ASR segment.
   * Preferred: SpeechBrain ECAPA-TDNN (VoxCeleb) - 192-d, robust for short clips.
   * Fallback: MFCC + pitch statistics computed with numpy (no downloads).
2. Cosine-normalise and cluster with agglomerative clustering, choosing the
   number of speakers by a distance threshold (bounded by ``max_speakers``).

This runs fully offline once the ECAPA checkpoint is cached, and it never needs
a Hugging Face token (unlike pyannote pipelines).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .asr import AsrSegment
from .audio import f0_track, read_wav
from .config import Settings


@dataclass
class SpeakerSegment:
    index: int
    start: float
    end: float
    speaker: str
    confidence: float = 1.0


def _mfcc_features(signal: np.ndarray, sr: int, n_mfcc: int = 20) -> np.ndarray:
    """Log-mel -> DCT features (mean/std pooled) without heavy dependencies."""
    mono = signal if signal.ndim == 1 else signal.mean(axis=1)
    if mono.size < sr // 10:
        return np.zeros(n_mfcc * 2, dtype=np.float32)
    frame = 400 if sr >= 16000 else 256
    hop = frame // 2
    n_frames = max(1, 1 + (mono.size - frame) // hop)
    window = np.hanning(frame).astype(np.float32)
    indices = np.arange(frame)[None, :] + hop * np.arange(n_frames)[:, None]
    frames = mono[indices] * window
    spectrum = np.abs(np.fft.rfft(frames, n=512)) ** 2
    n_mels = 40
    mel_points = np.linspace(0, 2595 * np.log10(1 + (sr / 2) / 700), n_mels + 2)
    hz_points = 700 * (10 ** (mel_points / 2595) - 1)
    bins = np.floor((512 + 1) * hz_points / sr).astype(int)
    bins = np.clip(bins, 0, spectrum.shape[1] - 1)
    fbank = np.zeros((n_frames, n_mels), dtype=np.float32)
    for m in range(1, n_mels + 1):
        left, centre, right = bins[m - 1], bins[m], bins[m + 1]
        for k in range(left, centre):
            fbank[:, m - 1] += spectrum[:, k] * (k - left) / max(1, centre - left)
        for k in range(centre, right):
            fbank[:, m - 1] += spectrum[:, k] * (right - k) / max(1, right - centre)
    log_mel = np.log(fbank + 1e-8)
    dct_matrix = np.cos(np.pi / n_mels * (np.arange(n_mels) + 0.5)[None, :] * np.arange(n_mfcc)[:, None])
    cepstra = log_mel @ dct_matrix.T
    cepstra = cepstra[:, 1:]  # drop energy term
    delta = np.diff(cepstra, axis=0) if cepstra.shape[0] > 1 else np.zeros_like(cepstra)
    feats = np.concatenate([cepstra.mean(axis=0), cepstra.std(axis=0), delta.mean(axis=0)])
    return feats.astype(np.float32)


class SpeakerEmbedder:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._backend = None
        self._kind = "mfcc"

    def _ensure(self) -> None:
        if self._backend is not None:
            return
        try:
            from speechbrain.inference.speaker import EncoderClassifier  # noqa: PLC0415

            self._backend = EncoderClassifier.from_hparams(
                source="speechbrain/spkrec-ecapa-voxceleb",
                savedir=str(self.settings.model_dir / "ecapa"),
                run_opts={"device": self.settings.resolved_device},
            )
            self._kind = "ecapa"
        except Exception:
            self._backend = False
            self._kind = "mfcc"

    @property
    def kind(self) -> str:
        self._ensure()
        return self._kind

    def embed(self, signal: np.ndarray, sr: int) -> np.ndarray:
        self._ensure()
        if self._kind == "ecapa" and self._backend:
            try:
                import torch  # noqa: PLC0415

                mono = signal if signal.ndim == 1 else signal.mean(axis=1)
                if mono.size < sr // 4:  # pad very short clips
                    mono = np.pad(mono, (0, sr // 4 - mono.size))
                wav = torch.from_numpy(mono.astype(np.float32)).unsqueeze(0)
                with torch.no_grad():
                    emb = self._backend.encode_batch(wav).squeeze().cpu().numpy()
                return emb.astype(np.float32).reshape(-1)
            except Exception:
                self._kind = "mfcc"
        return _mfcc_features(signal, sr)


def _normalise(matrix: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return matrix / norms


def diarize(
    segments: list[AsrSegment],
    wav_path: Path,
    settings: Settings,
    progress=None,
) -> tuple[list[SpeakerSegment], dict[str, dict]]:
    """Assign a speaker label to every segment; returns segments + speaker stats."""
    if not segments:
        return [], {}

    embedder = SpeakerEmbedder(settings)
    signal, sr = read_wav(wav_path)
    if signal.ndim > 1:
        signal = signal.mean(axis=1)

    embeddings: list[np.ndarray] = []
    pitches: list[float] = []
    for seg in segments:
        start = max(0, int(seg.start * sr))
        end = min(signal.size, int(seg.end * sr))
        chunk = signal[start:end]
        embeddings.append(embedder.embed(chunk, sr))
        f0 = f0_track(chunk, sr)
        pitches.append(float(np.median(f0)) if f0.size else 0.0)
        if progress:
            progress((len(embeddings)) / max(1, len(segments)), f"speaker embedding {len(embeddings)}/{len(segments)}")

    matrix = _normalise(np.vstack(embeddings))
    labels = np.asarray(_cluster(matrix, settings))
    labels = _merge_faint_speakers(labels, matrix, segments, settings)
    speakers = [f"S{label + 1:02d}" for label in labels]

    result: list[SpeakerSegment] = []
    for seg, speaker in zip(segments, speakers):
        result.append(SpeakerSegment(index=seg.index, start=seg.start, end=seg.end, speaker=speaker))

    stats: dict[str, dict] = {}
    for idx, speaker in enumerate(speakers):
        entry = stats.setdefault(speaker, {"segments": 0, "speech_seconds": 0.0, "pitches": []})
        entry["segments"] += 1
        entry["speech_seconds"] += segments[idx].duration
        if pitches[idx]:
            entry["pitches"].append(pitches[idx])
    for speaker, entry in stats.items():
        values = entry.pop("pitches")
        median_f0 = float(np.median(values)) if values else 0.0
        while 0.0 < median_f0 < 80.0:  # octave-halving artefact of the pitch tracker
            median_f0 *= 2.0
        entry["median_f0"] = round(median_f0, 1)
        entry["gender"] = "female" if median_f0 >= 165.0 else "male"
        if not values:
            entry["gender"] = "unknown"
        entry["speech_seconds"] = round(entry["speech_seconds"], 2)
    return result, stats


def _merge_faint_speakers(
    labels: np.ndarray,
    matrix: np.ndarray,
    segments: list,
    settings: Settings,
) -> np.ndarray:
    """Fold clusters that barely speak into their closest neighbour.

    A 0.4 s "speaker" is noise or a cough; giving it its own Hindi voice would
    make the dub sound like a different cast member appeared.
    """
    if len(np.unique(labels)) < 2:
        return labels
    while True:
        unique = list(np.unique(labels))
        speech = {
            int(label): sum(segments[i].duration for i in np.where(labels == label)[0])
            for label in unique
        }
        faint = [label for label, secs in speech.items() if secs < settings.min_speaker_seconds]
        if not faint or len(unique) < 2:
            return labels
        weakest = min(faint, key=lambda label: speech[label])
        others = [label for label in unique if label != weakest]
        centroid = matrix[labels == weakest].mean(axis=0)
        target = max(others, key=lambda label: float(np.dot(centroid, matrix[labels == label].mean(axis=0))))
        labels = np.where(labels == weakest, target, labels)
        order: dict[int, int] = {}
        for label in labels:
            if int(label) not in order:
                order[int(label)] = len(order)
        labels = np.array([order[int(label)] for label in labels])


def _cluster(matrix: np.ndarray, settings: Settings) -> list[int]:
    """Group utterances by speaker.

    The number of speakers is estimated with agglomerative clustering scored by
    silhouette; a split is only accepted when the clusters are genuinely
    separated (``settings.diarization_threshold``). Without that guard a single
    narrator gets split into random "characters" and receives several voices.
    """
    n = matrix.shape[0]
    if n == 0:
        return []
    if n == 1:
        return [0]
    if n == 2:
        return [0, 0] if float(np.dot(matrix[0], matrix[1])) > 0.35 else [0, 1]

    from sklearn.cluster import AgglomerativeClustering  # noqa: PLC0415
    from sklearn.metrics import silhouette_score  # noqa: PLC0415

    best_labels = np.zeros(n, dtype=int)
    best_score = 0.0
    limit = max(1, min(settings.max_speakers, n - 1))
    for k in range(2, limit + 1):
        labels = AgglomerativeClustering(
            n_clusters=k, metric="cosine", linkage="average"
        ).fit_predict(matrix)
        if np.bincount(labels).min() < max(1, int(0.12 * n)):
            continue
        score = float(silhouette_score(matrix, labels, metric="cosine"))
        if score > best_score:
            best_labels, best_score = labels, score

    if best_score < settings.diarization_threshold:
        return [0] * n

    order: dict[int, int] = {}
    for label in best_labels:
        if int(label) not in order:
            order[int(label)] = len(order)
    return [order[int(label)] for label in best_labels]
