"""Silero VAD and GigaAM v3 speech recognition over local ONNX models.

Both run on onnxruntime, already a dependency through sherpa-onnx:

* Silero VAD via ``sherpa_onnx.VoiceActivityDetector`` (installed);
* GigaAM v3 (``gigaam-v3-e2e-rnnt``: punctuation, real per-token
  timestamps and log-probabilities) via the optional ``onnx-asr`` package,
  imported lazily with a clear error.

Models are never downloaded here. They are found in, in order: an explicit
path (``Config.silero_vad_onnx_path`` / ``Config.gigaam_model_dir``), the
app's models directory, and the Hugging Face hub cache (``HF_HUB_CACHE``,
``HF_HOME/hub``, ``~/.cache/huggingface/hub``), where ``istupakov/*``
snapshots land when downloaded with ``huggingface-cli``.

Qt-free; heavy work, so call it from a worker thread or child process.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

from core.logger import get_logger
from domain.transcription import ScoredWord, Segment

logger = get_logger(__name__)

SAMPLE_RATE = 16_000
SILERO_REPO = "models--istupakov--silero-vad-onnx"
GIGAAM_REPO = "models--istupakov--gigaam-v3-onnx"
GIGAAM_MODEL = "gigaam-v3-e2e-rnnt"
_GIGAAM_FILES = ("v3_e2e_rnnt_encoder.onnx", "v3_e2e_rnnt_decoder.onnx", "v3_e2e_rnnt_joint.onnx")


class SpeechModelUnavailable(RuntimeError):
    """A local speech model or its optional runtime is missing."""


def _hub_dirs() -> List[Path]:
    dirs: List[Path] = []
    if os.environ.get("HF_HUB_CACHE"):
        dirs.append(Path(os.environ["HF_HUB_CACHE"]))
    if os.environ.get("HF_HOME"):
        dirs.append(Path(os.environ["HF_HOME"]) / "hub")
    dirs.append(Path.home() / ".cache" / "huggingface" / "hub")
    return dirs


def _models_dir() -> Optional[Path]:
    try:
        from core.paths import models_dir
        return Path(models_dir())
    except Exception as exc:  # noqa: BLE001 — discovery must never crash the caller
        logger.debug("No app models folder: %s", exc)
        return None


def _snapshots(repo: str) -> List[Path]:
    found: List[Path] = []
    for hub in _hub_dirs():
        snaps = hub / repo / "snapshots"
        if snaps.is_dir():
            found.extend(sorted(p for p in snaps.iterdir() if p.is_dir()))
    return found


def find_silero_vad(explicit: str = "") -> Optional[Path]:
    """Path to ``silero_vad.onnx`` or None."""
    candidates: List[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    models = _models_dir()
    if models is not None:
        candidates.append(models / "silero_vad.onnx")
    candidates.extend(s / "silero_vad.onnx" for s in _snapshots(SILERO_REPO))
    return next((c for c in candidates if c.is_file()), None)


def find_gigaam(explicit: str = "") -> Optional[Path]:
    """Directory holding the GigaAM v3 e2e-rnnt ONNX files, or None."""
    candidates: List[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    models = _models_dir()
    if models is not None:
        candidates.append(models / "gigaam-v3-onnx")
    candidates.extend(_snapshots(GIGAAM_REPO))
    for c in candidates:
        if all((c / name).is_file() for name in _GIGAAM_FILES):
            return c
    return None


# ---------------------------------------------------------------------------
# Silero VAD
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class VadParams:
    threshold: float = 0.5
    min_silence: float = 0.5
    min_speech: float = 0.25
    max_speech: float = 20.0


def silero_speech_intervals(
    samples: "Sequence[float]",
    model_path: Path,
    params: VadParams = VadParams(),
) -> List[Tuple[float, float]]:
    """Speech intervals (seconds) of 16 kHz mono float32 ``samples``."""
    try:
        import numpy as np
        import sherpa_onnx
    except ImportError as exc:  # pragma: no cover - sherpa-onnx is a dependency
        raise SpeechModelUnavailable("sherpa-onnx is not installed") from exc

    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad.model = str(model_path)
    cfg.silero_vad.threshold = params.threshold
    cfg.silero_vad.min_silence_duration = params.min_silence
    cfg.silero_vad.min_speech_duration = params.min_speech
    cfg.silero_vad.max_speech_duration = params.max_speech
    cfg.sample_rate = SAMPLE_RATE
    cfg.num_threads = 1
    vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=max(60.0, params.max_speech * 2))
    audio = np.asarray(samples, dtype=np.float32)
    window = cfg.silero_vad.window_size
    out: List[Tuple[float, float]] = []

    def drain() -> None:
        while not vad.empty():
            seg = vad.front
            start = seg.start / SAMPLE_RATE
            out.append((start, start + len(seg.samples) / SAMPLE_RATE))
            vad.pop()

    for i in range(0, len(audio), window):
        vad.accept_waveform(audio[i:i + window])
        drain()
    vad.flush()
    drain()
    return out


# ---------------------------------------------------------------------------
# GigaAM v3
# ---------------------------------------------------------------------------

class GigaamRecognizer:
    """GigaAM v3 e2e-rnnt on CPU. Load once, call :meth:`recognize` per window."""

    def __init__(self, model_dir: Path, n_threads: int = 4) -> None:
        try:
            import onnx_asr
            import onnxruntime as ort
        except ImportError as exc:
            raise SpeechModelUnavailable(
                "GigaAM needs the optional onnx-asr package: pip install 'onnx-asr>=0.12'"
            ) from exc
        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, n_threads)
        # CoreML fails on this encoder ("Unable to compute the prediction"),
        # so stay on CPU; it is already ~0.03 RTF on an M-series Mac.
        self._model = onnx_asr.load_model(
            GIGAAM_MODEL, str(model_dir), providers=["CPUExecutionProvider"], sess_options=options,
        ).with_timestamps()
        self.model_dir = model_dir

    def recognize(self, samples: "Sequence[float]", offset: float) -> Optional[Segment]:
        """Transcribe one window (<= ~28 s); timestamps shifted by ``offset``."""
        import numpy as np

        audio = np.asarray(samples, dtype=np.float32)
        if len(audio) < SAMPLE_RATE // 10:
            return None
        result = self._model.recognize(audio, sample_rate=SAMPLE_RATE)
        text = (result.text or "").strip()
        if not text:
            return None
        logprobs = getattr(result, "logprobs", None)
        words = tokens_to_words(
            list(result.tokens or []), list(result.timestamps or []),
            list(logprobs) if logprobs is not None else [],
            offset, offset + len(audio) / SAMPLE_RATE,
        )
        confidence = None
        probs = [w.confidence for w in words if w.confidence is not None]
        if probs:
            confidence = math.exp(sum(math.log(max(p, 1e-6)) for p in probs) / len(probs))
        start = words[0].start if words else offset
        end = words[-1].end if words else offset + len(audio) / SAMPLE_RATE
        return Segment(start=start, end=end, text=text, confidence=confidence, words=list(words))


_PUNCT = set(".,!?…:;»«\"()—–-")


def tokens_to_words(
    tokens: List[str],
    timestamps: List[float],
    logprobs: List[float],
    offset: float,
    window_end: float,
) -> List[ScoredWord]:
    """Join GigaAM BPE tokens into words with start/end and a confidence.

    A token starting with a space opens a new word; punctuation tokens
    attach to the current word. A word ends where the next one starts
    (capped at 1.5 s after its last token).
    """
    groups: List[Tuple[str, float, float, List[float]]] = []  # text, start, last_token_t, logprobs
    for i, tok in enumerate(tokens):
        t = offset + (timestamps[i] if i < len(timestamps) else 0.0)
        lp = logprobs[i] if i < len(logprobs) else None
        is_punct = tok.strip() != "" and all(ch in _PUNCT for ch in tok.strip())
        if groups and (not tok.startswith(" ") or is_punct):
            text, start, _, lps = groups[-1]
            if lp is not None and not is_punct:
                lps.append(lp)
            groups[-1] = (text + tok, start, t, lps)
        else:
            groups.append((tok.strip(), t, t, [lp] if lp is not None else []))
    words: List[ScoredWord] = []
    for i, (text, start, last, lps) in enumerate(groups):
        nxt = groups[i + 1][1] if i + 1 < len(groups) else window_end
        end = min(nxt, last + 1.5) if nxt > last else last + 0.08
        conf = math.exp(sum(lps) / len(lps)) if lps else None
        words.append(ScoredWord(start=start, end=max(end, start + 0.02), text=text.strip(), confidence=conf))
    return [w for w in words if w.text]


def transcribe_windows_gigaam(
    recognizer: GigaamRecognizer,
    samples: "Sequence[float]",
    windows: Sequence[Tuple[float, float]],
    on_progress: Optional[Callable[[int, int], None]] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> List[Segment]:
    """Run GigaAM over each window of a track; one Segment per window."""
    segments: List[Segment] = []
    for i, (start, end) in enumerate(windows):
        if is_cancelled is not None and is_cancelled():
            break
        chunk = samples[int(start * SAMPLE_RATE):int(end * SAMPLE_RATE)]
        seg = recognizer.recognize(chunk, offset=start)
        if seg is not None:
            segments.append(seg)
        if on_progress is not None:
            on_progress(i + 1, len(windows))
    return segments
