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
from typing import Any, Callable, List, Optional, Sequence, Tuple

from core.logger import get_logger
from domain.transcription import ScoredWord, Segment

logger = get_logger(__name__)

SAMPLE_RATE = 16_000
SILERO_REPO = "models--istupakov--silero-vad-onnx"
GIGAAM_REPO = "models--istupakov--gigaam-v3-onnx"
GIGAAM_MODEL = "gigaam-v3-e2e-rnnt"
_GIGAAM_FILES = ("v3_e2e_rnnt_encoder.onnx", "v3_e2e_rnnt_decoder.onnx", "v3_e2e_rnnt_joint.onnx")

GIGAAM_V4_REPO = "models--istupakov--gigaam-v4-onnx"
GIGAAM_V4_MODEL = "gigaam-v4-e2e-rnnt"
_GIGAAM_V4_FP32_FILES = (
    "config.json",
    "v4_rnnt_e2e_vocab.txt",
    "v4_rnnt_encoder.onnx",
    "v4_rnnt_e2e_decoder.onnx",
    "v4_rnnt_e2e_joint.onnx",
)
_GIGAAM_V4_INT8_FILES = (
    "config.json",
    "v4_rnnt_e2e_vocab.txt",
    "v4_rnnt_encoder.int8.onnx",
    "v4_rnnt_e2e_decoder.int8.onnx",
    "v4_rnnt_e2e_joint.int8.onnx",
)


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


def find_silero_vad(explicit: str = "", models_dir: Optional[Path] = None) -> Optional[Path]:
    """Path to ``silero_vad.onnx`` or None."""
    candidates: List[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    models = Path(models_dir) if models_dir is not None else _models_dir()
    if models is not None:
        candidates.append(models / "silero_vad.onnx")
        candidates.append(models / "gigaam-v4-onnx" / "silero_vad.onnx")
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


def _has_gigaam_v4_files(directory: Path) -> bool:
    return (
        all((directory / name).is_file() for name in _GIGAAM_V4_FP32_FILES)
        or all((directory / name).is_file() for name in _GIGAAM_V4_INT8_FILES)
    )


def find_gigaam_v4(explicit: str = "", models_dir: Optional[Path] = None) -> Optional[Path]:
    """Directory holding the GigaAM v4 e2e-rnnt ONNX files, or None."""
    candidates: List[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    models = Path(models_dir) if models_dir is not None else _models_dir()
    if models is not None:
        candidates.append(models / "gigaam-v4-onnx")
    candidates.extend(_snapshots(GIGAAM_V4_REPO))
    for c in candidates:
        if _has_gigaam_v4_files(c):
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
    recognizer: "GigaamRecognizer | GigaamV4Recognizer",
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


# ---------------------------------------------------------------------------
# GigaAM v4 E2E RNN-T (pure NumPy + onnxruntime, no PyTorch / onnx-asr)
# ---------------------------------------------------------------------------

def _torch_like_linspace(start: float, stop: float, num: int):
    """Match float32 CPU torch.linspace grid without depending on PyTorch."""
    import numpy as np

    start_f = float(np.float32(start))
    stop_f = float(np.float32(stop))
    if num <= 1:
        return np.linspace(start_f, stop_f, num, dtype=np.float32)
    step = float(np.float32((stop_f - start_f) / (num - 1)))
    indices = np.arange(num, dtype=np.float64)
    left = start_f + step * indices
    right = stop_f - step * (num - indices - 1)
    return np.where(indices < num // 2, left, right).astype(np.float32)


def _gigaam_v4_mel_fbanks(
    n_freqs: int = 161,
    f_min: float = 0.0,
    f_max: float = 8000.0,
    n_mels: int = 64,
    sample_rate: int = SAMPLE_RATE,
):
    """HTK mel filterbank matching ai-sage/GigaAM-v4 and istupakov/gigaam-v4-onnx."""
    import numpy as np

    all_freqs = _torch_like_linspace(0.0, sample_rate // 2, n_freqs)
    m_min = 2595.0 * np.log10(1.0 + f_min / 700.0)
    m_max = 2595.0 * np.log10(1.0 + f_max / 700.0)
    m_pts = _torch_like_linspace(float(m_min), float(m_max), n_mels + 2)
    hz_pts = 700.0 * (np.power(10.0, m_pts / 2595.0) - 1.0)
    up_slopes = (all_freqs[:, None] - hz_pts[:-2]) / (hz_pts[1:-1] - hz_pts[:-2])
    down_slopes = (hz_pts[2:] - all_freqs[:, None]) / (hz_pts[2:] - hz_pts[1:-1])
    return np.maximum(0.0, np.minimum(up_slopes, down_slopes)).astype(np.float32)


def _log_softmax_1d(logits):
    import numpy as np

    shifted = logits - np.max(logits)
    return shifted - np.log(np.sum(np.exp(shifted)))


class GigaamV4Recognizer:
    """GigaAM v4 E2E RNN-T on onnxruntime CPU (ru + en, punctuation & casing).

    Uses ``istupakov/gigaam-v4-onnx`` weights directly through ``onnxruntime``
    and ``numpy`` — no PyTorch or ``onnx-asr`` required.
    """

    PRED_HIDDEN = 320
    _N_FFT = SAMPLE_RATE // 50       # 320 samples (20 ms)
    _HOP_LENGTH = SAMPLE_RATE // 100  # 160 samples (10 ms)
    _WINDOW_STEP = 0.01

    def __init__(self, model_dir: Path, n_threads: int = 4) -> None:
        import json

        try:
            import numpy as np
            import onnxruntime as ort
        except ImportError as exc:
            raise SpeechModelUnavailable(
                "GigaAM v4 requires onnxruntime and numpy"
            ) from exc

        model_dir = Path(model_dir)
        cfg_path = model_dir / "config.json"
        vocab_path = model_dir / "v4_rnnt_e2e_vocab.txt"
        if all((model_dir / f).is_file() for f in _GIGAAM_V4_FP32_FILES):
            enc_path = model_dir / "v4_rnnt_encoder.onnx"
            dec_path = model_dir / "v4_rnnt_e2e_decoder.onnx"
            joint_path = model_dir / "v4_rnnt_e2e_joint.onnx"
        elif all((model_dir / f).is_file() for f in _GIGAAM_V4_INT8_FILES):
            enc_path = model_dir / "v4_rnnt_encoder.int8.onnx"
            dec_path = model_dir / "v4_rnnt_e2e_decoder.int8.onnx"
            joint_path = model_dir / "v4_rnnt_e2e_joint.int8.onnx"
        else:
            raise SpeechModelUnavailable(
                f"GigaAM v4 ONNX model files missing in {model_dir}"
            )

        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self._subsampling_factor = int(cfg.get("subsampling_factor", 4))
        self._max_tokens_per_step = int(cfg.get("max_tokens_per_step", 10))
        self._n_mels = int(cfg.get("features_size", 64))

        vocab: dict[int, str] = {}
        blank_idx = -1
        for raw_line in vocab_path.read_text(encoding="utf-8").splitlines():
            if not raw_line:
                continue
            token, idx_str = raw_line.rsplit(" ", 1)
            idx = int(idx_str)
            mapped = token.replace("\u2581", " ")
            vocab[idx] = mapped
            if mapped == "<blk>":
                blank_idx = idx
        if blank_idx < 0:
            blank_idx = max(vocab) if vocab else 0
        self._vocab = vocab
        self._blank_idx = blank_idx

        self._window = np.hanning(self._N_FFT + 1)[:-1].astype(np.float32)
        self._fbanks = _gigaam_v4_mel_fbanks(
            n_freqs=self._N_FFT // 2 + 1,
            n_mels=self._n_mels,
        )

        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, int(n_threads))
        providers = ["CPUExecutionProvider"]
        self._encoder = ort.InferenceSession(str(enc_path), sess_options=options, providers=providers)
        self._decoder = ort.InferenceSession(str(dec_path), sess_options=options, providers=providers)
        self._joiner = ort.InferenceSession(str(joint_path), sess_options=options, providers=providers)

        x_type = self._decoder.get_inputs()[0].type
        self._x_dtype = np.int32 if "int32" in x_type else np.int64
        self.model_dir = model_dir

    def _extract_features(self, audio):
        import numpy as np

        if len(audio) < self._N_FFT:
            audio = np.pad(audio, (0, self._N_FFT - len(audio)))
        waveforms = audio[None, :].astype(np.float32, copy=False)
        strided = np.lib.stride_tricks.sliding_window_view(
            waveforms, self._N_FFT, axis=1
        )[:, :: self._HOP_LENGTH]
        spectrum = (np.abs(np.fft.rfft(strided * self._window, self._N_FFT)).astype(np.float32)) ** 2
        mel = np.matmul(spectrum, self._fbanks)
        log_mel = np.log(np.clip(mel, 1e-9, 1e9)).transpose(0, 2, 1).astype(np.float32, copy=False)
        feat_len = np.array([(len(audio) - self._N_FFT) // self._HOP_LENGTH + 1], dtype=np.int64)
        return log_mel, feat_len

    def recognize(self, samples: Any, offset: float = 0.0) -> Optional[Segment]:
        """Transcribe one window (<= ~28 s); timestamps shifted by ``offset``."""
        import numpy as np

        audio = np.asarray(samples, dtype=np.float32)
        if len(audio) < SAMPLE_RATE // 10:
            return None

        features, feat_len = self._extract_features(audio)
        enc_raw, enc_len_raw = self._encoder.run(
            ["encoded", "encoded_len"],
            {"audio_signal": features, "length": feat_len},
        )
        encodings = enc_raw.transpose(0, 2, 1)[0]
        encodings_len = min(int(enc_len_raw[0]), encodings.shape[0])

        h = np.zeros((1, 1, self.PRED_HIDDEN), dtype=np.float32)
        c = np.zeros((1, 1, self.PRED_HIDDEN), dtype=np.float32)
        dec_cache: Optional[Tuple[object, object, object]] = None

        token_ids: List[int] = []
        frame_indices: List[int] = []
        logprobs: List[float] = []

        t = 0
        emitted = 0
        while t < encodings_len:
            if dec_cache is None:
                prev_tok = token_ids[-1] if token_ids else self._blank_idx
                dec_out, next_h, next_c = self._decoder.run(
                    ["dec", "h", "c"],
                    {
                        "x": np.array([[prev_tok]], dtype=self._x_dtype),
                        "h.1": h,
                        "c.1": c,
                    },
                )
                dec_cache = (dec_out, next_h, next_c)
            else:
                dec_out, next_h, next_c = dec_cache

            (joint_out,) = self._joiner.run(
                ["joint"],
                {
                    "enc": encodings[t][None, :, None],
                    "dec": dec_out.transpose(0, 2, 1),
                },
            )
            logits = np.squeeze(joint_out)
            tok = int(np.argmax(logits))
            if tok != self._blank_idx:
                h, c = next_h, next_c
                dec_cache = None
                token_ids.append(tok)
                frame_indices.append(t)
                logprobs.append(float(_log_softmax_1d(logits)[tok]))
                emitted += 1
                if emitted >= self._max_tokens_per_step:
                    t += 1
                    emitted = 0
            else:
                t += 1
                emitted = 0

        tokens = [self._vocab.get(i, "") for i in token_ids]
        text = "".join(tokens).strip()
        if not text:
            return None

        step_sec = self._WINDOW_STEP * self._subsampling_factor
        timestamps = [idx * step_sec for idx in frame_indices]
        window_end = offset + len(audio) / SAMPLE_RATE
        words = tokens_to_words(tokens, timestamps, logprobs, offset, window_end)
        confidence = None
        probs = [w.confidence for w in words if w.confidence is not None]
        if probs:
            confidence = math.exp(sum(math.log(max(p, 1e-6)) for p in probs) / len(probs))
        start = words[0].start if words else offset
        end = words[-1].end if words else window_end
        return Segment(start=start, end=end, text=text, confidence=confidence, words=list(words))
