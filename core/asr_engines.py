"""Qt-free file ASR backends for whisper.cpp, GigaAM v4 and Cohere Transcribe 2.

Each file-transcription engine implements :class:`ASREngine`:
given a 16 kHz mono ``float32`` audio slice and an explicit language, return
:class:`domain.transcription.Segment` objects with timestamps in seconds from
the start of the slice (plus word timings when ``word_timestamps=True``).

Higher-level processing (long-pause splitting, repetition-loop retry, subtitle
credit filtering, segment coalescing, diarization) lives in
``core.transcribe_pipeline``.

Offline-first: no engine in this module downloads weights from the network.
Models must already be present locally (downloaded via ``ModelRepository`` on
explicit user action).
"""

from __future__ import annotations

import importlib.util
import math
import os
import platform
import re
import sys
import wave
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Optional, Protocol, runtime_checkable

from core.logger import get_logger
from core.model_manifest import (
    COHERE_BUNDLE_KEYS,
    COHERE_DEFAULT_VARIANT,
    GIGAAM_V4_BUNDLE_KEYS,
    MANIFEST,
    VAD_MODEL_KEY,
    cohere_dir_name,
    gigaam_v4_dir_name,
    whisper_entry,
)
from domain.transcription import BACKEND_COHERE_MLX as BACKEND_COHERE_MLX
from domain.transcription import ScoredWord, Segment, Word, _segment_text_separator

logger = get_logger(__name__)

SAMPLE_RATE = 16_000

# User-facing engine settings (Config.asr_engine)
ASR_ENGINE_WHISPER = "whisper"
ASR_ENGINE_GIGAAM_V4 = "gigaam-v4"
ASR_ENGINE_COHERE = "cohere-t2"
# Automatic choice: GigaAM v4 for Russian speech when its model is on disk,
# Whisper for everything else (other languages, translation, missing model).
ASR_ENGINE_AUTO = "auto"
VALID_ASR_ENGINES = frozenset({ASR_ENGINE_AUTO, ASR_ENGINE_WHISPER, ASR_ENGINE_GIGAAM_V4, ASR_ENGINE_COHERE})

# Concrete runtime backend identifiers stored on TranscriptionResult.engine
BACKEND_WHISPER_CPP = "whisper.cpp"
BACKEND_GIGAAM_V4 = "gigaam-v4"

GIGAAM_V4_MODEL_ID = "gigaam-v4-e2e-rnnt"
GIGAAM_V4_LANGUAGES = frozenset({"ru", "en"})
COHERE_LANGUAGES = frozenset({"ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh"})
COHERE_MLX_CACHE_LIMIT = 512 * 1024 * 1024
_LANGUAGE_CONFIDENCE_MIN = 0.65

REPETITION_RETRY_TEMPERATURE = 0.4

# Word-grouping thresholds for whisper.cpp word_timestamps mode
_PHRASE_PAUSE_GAP = 0.6
_PHRASE_MAX_WORDS = 14

# Progress messages translated in ui/transcription_progress.py
GIGAAM_FALLBACK_LANG_MESSAGE = "GigaAM v4 supports only ru/en, falling back to Whisper"
GIGAAM_FALLBACK_TRANSLATE_MESSAGE = "GigaAM v4 does not support translation, falling back to Whisper"
GIGAAM_FALLBACK_UNAVAILABLE_MESSAGE = "GigaAM v4 unavailable, falling back to Whisper"
GIGAAM_AUTO_MODEL_MISSING_MESSAGE = (
    "GigaAM v4 model is not downloaded, transcribing Russian with Whisper"
)
GIGAAM_AUTO_SELECTED_MESSAGE = "Russian speech: transcribing with GigaAM v4"
COHERE_FALLBACK_LANG_MESSAGE = "Cohere Transcribe 2 does not support this language, falling back to Whisper"
COHERE_FALLBACK_TRANSLATE_MESSAGE = "Cohere Transcribe 2 does not support translation, falling back to Whisper"
COHERE_FALLBACK_PLATFORM_MESSAGE = "Cohere Transcribe 2 requires Apple Silicon macOS, falling back to Whisper"
COHERE_FALLBACK_RUNTIME_MESSAGE = "Cohere Transcribe 2 MLX runtime unavailable, falling back to Whisper"
COHERE_FALLBACK_MODEL_MESSAGE = "Cohere Transcribe 2 model unavailable, falling back to Whisper"
COHERE_FALLBACK_DETECTION_MESSAGE = "Could not detect a language for Cohere Transcribe 2, falling back to Whisper"
CUT_FALLBACK_WHISPER_CPP_MESSAGE = "Word timestamps unavailable for this engine, using whisper.cpp"


@runtime_checkable
class ASREngine(Protocol):
    """Qt-free contract implemented by every file-transcription ASR backend."""

    name: str
    model_id: str
    vad_applied: bool

    def detect_language(
        self, audio_path: str, *, language_windows: bool = False
    ) -> tuple[str, float, bool]:
        """Detect the spoken language of *audio_path*.

        Returns ``(language_code, confidence, uncertain)``.
        """
        ...

    def transcribe_slice(
        self,
        samples: Any,
        *,
        language: str,
        translate: bool = False,
        initial_prompt: Optional[str] = None,
        word_timestamps: bool = False,
        retry_temperature: Optional[float] = None,
        on_segment_end: Optional[Callable[[float], None]] = None,
        audio_path: Optional[str] = None,
    ) -> list[Segment]:
        """Transcribe a 16 kHz mono float32 slice.

        Returned segments have ``start``/``end`` in seconds relative to the start
        of ``samples`` (and ``words`` populated when ``word_timestamps=True``).
        """
        ...


# ---------------------------------------------------------------------------
# Engine selection
# ---------------------------------------------------------------------------


def cohere_platform_supported() -> bool:
    """MLX file transcription requires an arm64 Python on macOS."""
    return sys.platform == "darwin" and platform.machine() == "arm64"


def cohere_preflight_notice(language: str, translate: bool) -> str | None:
    """Check for a known fallback without importing or initializing MLX."""
    if translate:
        return COHERE_FALLBACK_TRANSLATE_MESSAGE
    lang_norm = (language or "auto").strip().lower()
    if lang_norm != "auto" and lang_norm not in COHERE_LANGUAGES:
        return COHERE_FALLBACK_LANG_MESSAGE
    if not cohere_platform_supported():
        return COHERE_FALLBACK_PLATFORM_MESSAGE
    if any(name not in sys.modules and importlib.util.find_spec(name) is None for name in ("mlx", "mlx_audio")):
        return COHERE_FALLBACK_RUNTIME_MESSAGE
    return None


def _cohere_runtime() -> tuple[Any, Any]:
    """Import Cohere's runtime only in the inference process."""
    try:
        import mlx.core as mx
        from mlx_audio.stt import load
    except (ImportError, OSError, RuntimeError) as exc:
        raise RuntimeError("Cohere Transcribe 2 requires mlx-audio>=0.6.10 and mlx>=0.32.4") from exc
    return mx, load


def select_backend(
    asr_engine: str,
    *,
    language: str = "auto",
    translate: bool = False,
    word_timestamps: bool = False,
    models_dir: str | Path | None = None,
    cohere_variant: str = COHERE_DEFAULT_VARIANT,
    cohere_model_dir: str = "",
) -> tuple[str, list[str]]:
    """Choose the concrete backend and any user-facing fallback notices."""
    del word_timestamps  # All backends support word timestamps.
    notices: list[str] = []
    whisper_backend = BACKEND_WHISPER_CPP

    if asr_engine == ASR_ENGINE_AUTO:
        # Language "auto" starts on Whisper: the pipeline detects the language
        # and switches to GigaAM v4 only for confidently Russian speech
        # (see auto_prefers_gigaam).
        lang_norm = (language or "auto").strip().lower()
        if translate or lang_norm != "ru":
            return whisper_backend, notices
        if not has_local_model("", asr_engine=ASR_ENGINE_GIGAAM_V4, models_dir=models_dir):
            return whisper_backend, [GIGAAM_AUTO_MODEL_MISSING_MESSAGE]
        return BACKEND_GIGAAM_V4, notices

    if asr_engine == ASR_ENGINE_GIGAAM_V4:
        if translate:
            notices.append(GIGAAM_FALLBACK_TRANSLATE_MESSAGE)
            return whisper_backend, notices
        lang_norm = (language or "auto").strip().lower()
        if lang_norm != "auto" and lang_norm not in GIGAAM_V4_LANGUAGES:
            notices.append(GIGAAM_FALLBACK_LANG_MESSAGE)
            return whisper_backend, notices
        return BACKEND_GIGAAM_V4, notices

    if asr_engine == ASR_ENGINE_COHERE:
        notice = cohere_preflight_notice(language, translate)
        if notice:
            return whisper_backend, [notice]
        if _find_verified_cohere_mlx(cohere_model_dir, models_dir, variant=cohere_variant) is None:
            return whisper_backend, [COHERE_FALLBACK_MODEL_MESSAGE]
        try:
            _cohere_runtime()
        except RuntimeError as exc:
            logger.warning("%s: %s", exc, exc.__cause__)
            return whisper_backend, [COHERE_FALLBACK_RUNTIME_MESSAGE]
        return BACKEND_COHERE_MLX, notices

    return whisper_backend, notices


def auto_prefers_gigaam(
    asr_engine: str, language: str, confidence: float, uncertain: bool, *, translate: bool = False,
) -> bool:
    """Whether an auto-detected *language* should switch auto mode to GigaAM v4.

    Only confidently detected Russian qualifies: an uncertain or low-confidence
    detection keeps Whisper, which handles any language.
    """
    return (
        asr_engine == ASR_ENGINE_AUTO
        and not translate
        and (language or "").strip().lower() == "ru"
        and not uncertain
        and math.isfinite(confidence)
        and confidence >= _LANGUAGE_CONFIDENCE_MIN
    )


# ---------------------------------------------------------------------------
# Local model discovery (strictly offline)
# ---------------------------------------------------------------------------


def required_manifest_keys(
    model_name: str,
    *,
    asr_engine: str = ASR_ENGINE_WHISPER,
    cohere_variant: str = COHERE_DEFAULT_VARIANT,
) -> list[str]:
    """Manifest keys required locally for the selected engine + model."""
    if asr_engine == ASR_ENGINE_GIGAAM_V4:
        return list(GIGAAM_V4_BUNDLE_KEYS)
    if asr_engine == ASR_ENGINE_COHERE:
        return list(COHERE_BUNDLE_KEYS.get(cohere_variant, ()))
    entry = whisper_entry(model_name)
    return [entry.key] if entry is not None else []


def has_local_model(
    model_name: str,
    *,
    asr_engine: str = ASR_ENGINE_WHISPER,
    models_dir: str | Path | None = None,
    cohere_variant: str = COHERE_DEFAULT_VARIANT,
    cohere_model_dir: str = "",
) -> bool:
    """Cheap existence check for the active engine's model files on disk."""
    from core.paths import models_dir as _models_dir_fn

    if asr_engine == ASR_ENGINE_COHERE:
        return find_cohere_mlx(cohere_model_dir, models_dir, variant=cohere_variant) is not None
    base = Path(models_dir) if models_dir is not None else _models_dir_fn()
    if asr_engine == ASR_ENGINE_GIGAAM_V4:
        from core.onnx_speech import find_gigaam_v4

        return find_gigaam_v4(models_dir=base) is not None
    ggml = base / f"ggml-{model_name}.bin"
    return ggml.is_file() and ggml.stat().st_size > 0


def find_cohere_mlx(
    explicit: str = "", models_dir: str | Path | None = None, *, variant: str = COHERE_DEFAULT_VARIANT,
) -> Path | None:
    """Find a complete local Cohere bundle by size without hashing its weights."""
    return _find_cohere_bundle(explicit, models_dir, variant)


def _find_verified_cohere_mlx(
    explicit: str, models_dir: str | Path | None, *, variant: str,
    is_cancelled: Callable[[], bool] | None = None,
) -> Path | None:
    """Verify candidate bundles in a worker, child process or CLI."""
    return _find_cohere_bundle(explicit, models_dir, variant, verify=True, is_cancelled=is_cancelled)


# Each process can reuse a digest while the file's identity and metadata match.
_cohere_hashes: dict[Path, tuple[tuple[int, ...], str]] = {}


def _file_signature(stat: os.stat_result) -> tuple[int, ...]:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _cohere_checksum_matches(
    path: Path, expected: str, is_cancelled: Callable[[], bool] | None,
) -> bool:
    from core.model_repository import _sha256_file

    signature = _file_signature(path.stat())
    cached = _cohere_hashes.get(path)
    if cached is not None and cached[0] == signature:
        return cached[1] == expected
    checksum = _sha256_file(path, is_cancelled=is_cancelled)
    if signature != _file_signature(path.stat()):
        return False
    _cohere_hashes[path] = signature, checksum
    return checksum == expected


def _find_cohere_bundle(
    explicit: str, models_dir: str | Path | None, variant: str, *,
    verify: bool = False, is_cancelled: Callable[[], bool] | None = None,
) -> Path | None:
    from core.paths import models_dir as default_models_dir

    keys = COHERE_BUNDLE_KEYS.get(variant)
    if not keys:
        return None
    dirname = cohere_dir_name(variant)
    base = Path(models_dir) if models_dir is not None else default_models_dir()
    candidates = [Path(explicit).expanduser()] if explicit else []
    candidates.append(base / dirname)
    entries = [MANIFEST[key] for key in keys]
    for candidate in candidates:
        try:
            candidate = candidate.resolve()
            files = [(candidate / Path(entry.filename).relative_to(dirname), entry) for entry in entries]
            if not all(path.is_file() and path.stat().st_size == entry.size_bytes for path, entry in files):
                continue
            if verify and not all(_cohere_checksum_matches(path, entry.sha256, is_cancelled) for path, entry in files):
                logger.warning("Cohere model checksum validation failed at %s", candidate)
                continue
            return candidate
        except OSError as exc:
            logger.debug("Could not inspect Cohere model at %s: %s", candidate, exc)
    return None


# ---------------------------------------------------------------------------
# Shared segment & timestamp helpers
# ---------------------------------------------------------------------------


def clamp_timestamp(value: float, duration: float) -> float:
    """Clamp a timestamp inside ``[0, duration]`` when ``duration > 0``."""
    value = max(0.0, float(value))
    return min(value, duration) if duration > 0.0 else value


def shift_segments(
    segments: list[Segment],
    *,
    offset_sec: float = 0.0,
    duration: float = 0.0,
) -> list[Segment]:
    """Shift segment and word timestamps by ``offset_sec`` and clamp to ``duration``."""
    shifted: list[Segment] = []
    for seg in segments:
        start = clamp_timestamp(offset_sec + seg.start, duration)
        end = max(start, clamp_timestamp(offset_sec + seg.end, duration))
        words: list[Word] = []
        for w in seg.words:
            w_start = clamp_timestamp(offset_sec + w.start, duration)
            w_end = max(w_start, clamp_timestamp(offset_sec + w.end, duration))
            if isinstance(w, ScoredWord):
                words.append(ScoredWord(start=w_start, end=w_end, text=w.text, confidence=w.confidence))
            else:
                words.append(Word(start=w_start, end=w_end, text=w.text))
        shifted.append(replace(seg, start=start, end=end, words=words))
    return shifted


def group_words_into_segments(words: list[Word]) -> list[Segment]:
    """Group word-level items into phrase Segments (whisper.cpp word_timestamps mode)."""
    if not words:
        return []

    segments: list[Segment] = []
    phrase: list[Word] = []

    def _flush(buf: list[Word]) -> None:
        if not buf:
            return
        raw = "".join(w.text for w in buf)
        text = re.sub(r" {2,}", " ", raw).strip()
        segments.append(
            Segment(
                start=buf[0].start,
                end=buf[-1].end,
                text=text,
                speaker=None,
                words=list(buf),
            )
        )

    for word in words:
        if phrase:
            prev = phrase[-1]
            pause = word.start - prev.end
            ends_sentence = prev.text.rstrip().endswith((".", "?", "!", "…"))
            if ends_sentence or pause > _PHRASE_PAUSE_GAP or len(phrase) >= _PHRASE_MAX_WORDS:
                _flush(phrase)
                phrase = []
        phrase.append(word)

    _flush(phrase)
    return segments


def _confidence(value: Any) -> Optional[float]:
    try:
        conf = float(value)
    except (TypeError, ValueError):
        return None
    return conf if 0.0 <= conf <= 1.0 else None


def _logprob_to_confidence(avg_logprob: Any) -> Optional[float]:
    try:
        lp = float(avg_logprob)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(lp):
        return None
    val = math.exp(lp)
    return max(0.0, min(1.0, val))


def _vote_language_windows(
    path: str, detect_pcm: Callable[[Any], tuple[str, float]]
) -> Optional[tuple[str, float, bool]]:
    """Vote across bounded, non-quiet 5 s windows of normalized 16 kHz PCM."""
    import numpy as np

    votes: dict[str, list[float]] = {}
    try:
        with wave.open(path, "rb") as wav:
            if (wav.getframerate(), wav.getsampwidth(), wav.getnchannels()) != (16000, 2, 1):
                return None
            window = 5 * wav.getframerate()
            total = wav.getnframes()
            if total < 2 * window:
                return None
            remaining = total - window
            offsets = (0, remaining // 2, remaining) if total >= 3 * window else (0, remaining)
            for offset in offsets:
                wav.setpos(offset)
                pcm = np.frombuffer(wav.readframes(window), dtype="<i2").astype(np.float32) / 32768.0
                if len(pcm) < 16000 or float(pcm.std()) < 0.003:
                    continue
                try:
                    language, probability = detect_pcm(pcm)
                except (RuntimeError, ValueError, TypeError, IndexError):
                    continue
                conf = float(probability)
                if language and math.isfinite(conf):
                    votes.setdefault(language, []).append(conf)
    except (OSError, EOFError, wave.Error):
        return None
    if not votes:
        return None
    best = max(votes, key=lambda lang: (len(votes[lang]), sum(votes[lang])))
    confidence = sum(votes[best]) / len(votes[best])
    return best, confidence, len(votes) > 1 or confidence < _LANGUAGE_CONFIDENCE_MIN


# ---------------------------------------------------------------------------
# Backend 1: whisper.cpp (pywhispercpp)
# ---------------------------------------------------------------------------


def vad_params_whisper_cpp(models_dir: str) -> dict[str, Any]:
    """Return pywhispercpp VAD kwargs when the Silero GGML file and binding exist."""
    entry = MANIFEST[VAD_MODEL_KEY]
    path = os.path.join(models_dir, entry.filename)
    try:
        from pywhispercpp.constants import PARAMS_SCHEMA

        if {"vad", "vad_model_path"} <= PARAMS_SCHEMA.keys() and os.path.getsize(path) == entry.size_bytes:
            return {"vad": True, "vad_model_path": path}
    except (ImportError, OSError):
        pass
    logger.warning("File VAD unavailable: the Silero model or a compatible whisper binding is missing")
    return {}


def retry_decode_params_whisper_cpp(
    base_params: dict[str, Any], temperature: float = REPETITION_RETRY_TEMPERATURE
) -> dict[str, Any]:
    """Build retry decode kwargs with temperature > 0 verified against PARAMS_SCHEMA."""
    retry_params = dict(base_params)
    try:
        from pywhispercpp.constants import PARAMS_SCHEMA

        schema_keys = set(PARAMS_SCHEMA.keys())
    except ImportError:
        schema_keys = set()
    if not schema_keys or "temperature" in schema_keys:
        retry_params["temperature"] = temperature
    if "temperature_inc" in schema_keys:
        retry_params.setdefault("temperature_inc", 0.2)
    return retry_params


def raw_whisper_cpp_to_segments(
    segments_raw: list[Any],
    *,
    word_timestamps: bool,
    offset_sec: float = 0.0,
    duration: float = 0.0,
) -> list[Segment]:
    """Convert raw pywhispercpp segments into domain ``Segment`` objects."""
    if word_timestamps:
        words: list[Word] = []
        for s in segments_raw:
            start = clamp_timestamp(offset_sec + s.t0 / 100.0, duration)
            end = max(start, clamp_timestamp(offset_sec + s.t1 / 100.0, duration))
            words.append(Word(start=start, end=end, text=s.text))
        return group_words_into_segments(words)

    segments: list[Segment] = []
    for seg in segments_raw:
        start = clamp_timestamp(offset_sec + seg.t0 / 100.0, duration)
        end = max(start, clamp_timestamp(offset_sec + seg.t1 / 100.0, duration))
        segments.append(
            Segment(
                start=start,
                end=end,
                text=seg.text,
                speaker=None,
                confidence=_confidence(getattr(seg, "probability", None)),
            )
        )
    return segments


class WhisperCppEngine:
    """pywhispercpp backend (Windows, Linux, Intel Mac, and Apple Silicon fallback)."""

    name = BACKEND_WHISPER_CPP

    def __init__(
        self,
        model_name: str,
        models_dir: str,
        *,
        n_threads: int = 4,
        use_gpu: bool = True,
        batch_vad: bool = False,
        _model_path: str | None = None,
    ) -> None:
        from pywhispercpp.model import Model

        self.model_id = model_name
        self._models_dir = models_dir
        self._n_threads = n_threads
        self._batch_vad = batch_vad
        self._vad_kwargs: dict[str, Any] = {}
        self.vad_applied = False
        self._model = Model(
            _model_path or model_name,
            models_dir=models_dir,
            context_params={"use_gpu": use_gpu},
        )

    def detect_language(
        self, audio_path: str, *, language_windows: bool = False
    ) -> tuple[str, float, bool]:
        if language_windows:
            def _detect_window(pcm: Any) -> tuple[str, float]:
                (w_lang, w_prob), _ = self._model.auto_detect_language(pcm)
                return str(w_lang), float(w_prob)

            detected = _vote_language_windows(audio_path, _detect_window)
            if detected is not None:
                return detected
        (lang, prob), _ = self._model.auto_detect_language(audio_path)
        return str(lang), float(prob), False

    def transcribe_slice(
        self,
        samples: Any,
        *,
        language: str,
        translate: bool = False,
        initial_prompt: Optional[str] = None,
        word_timestamps: bool = False,
        retry_temperature: Optional[float] = None,
        on_segment_end: Optional[Callable[[float], None]] = None,
        audio_path: Optional[str] = None,
    ) -> list[Segment]:
        params: dict[str, Any] = {
            "n_threads": self._n_threads,
            "language": language,
            "no_context": True,
            "no_speech_thold": 0.6,
        }
        if self._batch_vad and not word_timestamps:
            if not self._vad_kwargs:
                self._vad_kwargs = vad_params_whisper_cpp(self._models_dir)
            params.update(self._vad_kwargs)
            self.vad_applied = bool(params.get("vad"))
        if translate:
            params["translate"] = True
        if initial_prompt:
            params["initial_prompt"] = initial_prompt
        if word_timestamps:
            params["token_timestamps"] = True
            params["split_on_word"] = True
            params["max_len"] = 1
        if retry_temperature is not None:
            params = retry_decode_params_whisper_cpp(params, temperature=retry_temperature)

        media = audio_path if (audio_path is not None and retry_temperature is None) else samples
        call_kwargs: dict[str, Any] = {"extract_probability": True, **params}
        if on_segment_end is not None and retry_temperature is None:
            def _cb(seg: Any) -> None:
                on_segment_end(seg.t1 / 100.0)
            call_kwargs["new_segment_callback"] = _cb

        raw = self._model.transcribe(media, **call_kwargs)
        return raw_whisper_cpp_to_segments(raw, word_timestamps=word_timestamps)


# ---------------------------------------------------------------------------
# Backend 2: GigaAM v4 E2E RNN-T ONNX (ru + en, cross-platform, no PyTorch)
# ---------------------------------------------------------------------------

_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")
_LATIN_RE = re.compile(r"[A-Za-z]")


def _infer_ru_or_en_from_text(text: str) -> tuple[str, float]:
    cyr = len(_CYRILLIC_RE.findall(text))
    lat = len(_LATIN_RE.findall(text))
    total = cyr + lat
    if total == 0:
        return "ru", 0.5
    if cyr >= lat:
        return "ru", cyr / total
    return "en", lat / total


class GigaamV4Engine:
    """GigaAM v4 E2E RNN-T on onnxruntime CPU with Silero VAD windowing."""

    name = BACKEND_GIGAAM_V4
    model_id = GIGAAM_V4_MODEL_ID

    def __init__(
        self,
        models_dir: str,
        *,
        n_threads: int = 4,
        gigaam_model_dir: str = "",
        silero_vad_path: str = "",
        fallback_whisper_model: str = "large-v3-turbo",
            use_gpu: bool = True,
    ) -> None:
        from core.onnx_speech import GigaamV4Recognizer, find_gigaam_v4, find_silero_vad

        model_dir = find_gigaam_v4(gigaam_model_dir, models_dir=Path(models_dir))
        if model_dir is None:
            raise FileNotFoundError(
                f"GigaAM v4 ONNX model not found in {Path(models_dir) / gigaam_v4_dir_name()}"
            )
        self._recognizer = GigaamV4Recognizer(model_dir, n_threads=n_threads)
        self._vad_path = find_silero_vad(silero_vad_path, models_dir=Path(models_dir))
        self._models_dir = models_dir
        self._n_threads = n_threads
        self._fallback_whisper_model = fallback_whisper_model
        self._use_gpu = use_gpu
        self.vad_applied = self._vad_path is not None

    def _plan_windows(self, samples: Any) -> list[tuple[float, float]]:
        from domain.speech_windows import WindowPlan, normalize_intervals, plan_windows

        duration = len(samples) / SAMPLE_RATE
        if duration <= 25.0:
            return [(0.0, duration)]

        if self._vad_path is not None:
            try:
                from core.onnx_speech import VadParams, silero_speech_intervals

                raw = silero_speech_intervals(samples, self._vad_path, VadParams(max_speech=20.0))
                speech = normalize_intervals(raw)
                windows = plan_windows(speech, duration, WindowPlan(pad=0.3, merge_gap=1.5, max_window=28.0))
                return windows
            except Exception as exc:  # noqa: BLE001 - fallback to fixed windows
                logger.warning("Silero VAD failed for GigaAM v4, using fixed windows: %s", exc)

        # Fallback without Silero VAD: non-overlapping 25 s windows.
        windows = []
        pos = 0.0
        while pos < duration:
            end = min(duration, pos + 25.0)
            if end - pos >= 0.2:
                windows.append((pos, end))
            pos = end
        return windows

    def detect_language(
        self, audio_path: str, *, language_windows: bool = False
    ) -> tuple[str, float, bool]:
        """Detect language to verify whether the recording is ru/en.

        If a local Whisper model is available (GGML),
        uses it to detect any language accurately so non-ru/en audio can fall
        back to Whisper. Otherwise probes the first audible slice with GigaAM
        v4 and distinguishes ru vs en by script.
        """
        # Try local Whisper detector if weights are already on disk (offline).
        try:
            ggml = Path(self._models_dir) / f"ggml-{self._fallback_whisper_model}.bin"
            if ggml.is_file() and ggml.stat().st_size > 0:
                probe_cpp = WhisperCppEngine(
                    self._fallback_whisper_model,
                    self._models_dir,
                    n_threads=self._n_threads,
                    use_gpu=self._use_gpu,
                    _model_path=str(ggml.resolve()),
                )
                return probe_cpp.detect_language(audio_path, language_windows=language_windows)
        except Exception as exc:  # noqa: BLE001 - fall back to script probe
            logger.debug("Whisper language probe unavailable for GigaAM v4: %s", exc)

        import numpy as np

        try:
            with wave.open(audio_path, "rb") as wf:
                frames = wf.readframes(20 * wf.getframerate())
            pcm = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
        except (OSError, EOFError, wave.Error):
            return "ru", 0.5, True

        seg = self._recognizer.recognize(pcm, offset=0.0)
        if seg is None or not seg.text.strip():
            return "ru", 0.5, True
        lang, conf = _infer_ru_or_en_from_text(seg.text)
        # Latin script may be any Latin-alphabet language, not only English.
        return lang, conf, conf < _LANGUAGE_CONFIDENCE_MIN or lang != "ru"

    def transcribe_slice(
        self,
        samples: Any,
        *,
        language: str,
        translate: bool = False,
        initial_prompt: Optional[str] = None,
        word_timestamps: bool = False,
        retry_temperature: Optional[float] = None,
        on_segment_end: Optional[Callable[[float], None]] = None,
        audio_path: Optional[str] = None,
    ) -> list[Segment]:
        import numpy as np

        del language, translate, initial_prompt, retry_temperature, audio_path
        audio = np.asarray(samples, dtype=np.float32)
        if audio.size < SAMPLE_RATE // 10:
            return []

        windows = self._plan_windows(audio)
        segments: list[Segment] = []
        for start, end in windows:
            s_idx = int(round(start * SAMPLE_RATE))
            e_idx = int(round(end * SAMPLE_RATE))
            chunk = audio[s_idx:e_idx]
            seg = self._recognizer.recognize(chunk, offset=start)
            if seg is not None:
                if not word_timestamps:
                    seg = replace(seg, words=[])
                segments.append(seg)
            if on_segment_end is not None:
                on_segment_end(end)
        return segments


# ---------------------------------------------------------------------------
# Factory functions (mockable in tests)
# ---------------------------------------------------------------------------


class CohereMlxEngine:
    """Cohere Transcribe 2 with local weights and built-in quiet-point chunking."""

    name = BACKEND_COHERE_MLX
    # Quiet-point chunking places boundaries without marking or removing non-speech.
    vad_applied = False

    def __init__(
        self,
        models_dir: str,
        *,
        variant: str = COHERE_DEFAULT_VARIANT,
        transcript_mode: str = "clean",
        cohere_model_dir: str = "",
        fallback_whisper_model: str = "large-v3-turbo",
        n_threads: int = 4,
        use_gpu: bool = True,
    ) -> None:
        if not cohere_platform_supported():
            raise RuntimeError("Cohere Transcribe 2 requires Apple Silicon macOS")
        if transcript_mode not in ("clean", "verbatim"):
            raise ValueError(f"Unknown Cohere transcript mode: {transcript_mode!r}")
        model_dir = _find_verified_cohere_mlx(cohere_model_dir, models_dir, variant=variant)
        if model_dir is None:
            raise FileNotFoundError(f"Local Cohere Transcribe 2 bundle unavailable: {variant}")
        self.model_id = variant
        self._transcript_mode = transcript_mode
        self._models_dir = models_dir
        self._fallback_whisper_model = fallback_whisper_model
        self._n_threads = n_threads
        self._use_gpu = use_gpu
        mx, load = _cohere_runtime()
        mx.set_default_device(mx.gpu if use_gpu else mx.cpu)
        mx.set_cache_limit(COHERE_MLX_CACHE_LIMIT)
        # A Path bypasses mlx-audio's repo lookup. Select the local architecture
        # explicitly, including for bundles kept at a custom path.
        self._model = load(model_dir, model_type="cohere_asr_v2")

    def detect_language(
        self, audio_path: str, *, language_windows: bool = False
    ) -> tuple[str, float, bool]:
        """Use Whisper's local language detector, including window voting."""
        ggml = Path(self._models_dir) / f"ggml-{self._fallback_whisper_model}.bin"
        if not ggml.is_file() or ggml.stat().st_size == 0:
            raise FileNotFoundError(f"Whisper language detection needs {ggml}")
        probe = WhisperCppEngine(
            self._fallback_whisper_model, self._models_dir, n_threads=self._n_threads,
            use_gpu=self._use_gpu, _model_path=str(ggml.resolve()),
        )
        return probe.detect_language(audio_path, language_windows=language_windows)

    def transcribe_slice(
        self,
        samples: Any,
        *,
        language: str,
        translate: bool = False,
        initial_prompt: Optional[str] = None,
        word_timestamps: bool = False,
        retry_temperature: Optional[float] = None,
        on_segment_end: Optional[Callable[[float], None]] = None,
        audio_path: Optional[str] = None,
    ) -> list[Segment]:
        """Decode with explicit language and phrase timings from the aligned words.

        The batch guard skips re-decode for Cohere because generation is greedy.
        """
        del word_timestamps, retry_temperature, audio_path  # Keep timings even in normal file mode.
        language = language.strip().lower()
        if translate or language not in COHERE_LANGUAGES:
            raise ValueError(f"Cohere Transcribe 2 cannot run this task for language {language!r}")
        if initial_prompt:
            logger.debug("Cohere Transcribe 2 ignores the initial prompt")
        if len(samples) == 0:
            return []
        duration = len(samples) / SAMPLE_RATE
        result = self._model.generate(
            samples, language=language, transcript_mode=self._transcript_mode, word_timestamps=True,
        )
        segments: list[Segment] = []
        separator = _segment_text_separator(language, self.name)
        for chunk in result.segments:
            words = [
                Word(start=word["start"], end=word["end"], text=separator + word["word"].strip())
                for word in chunk.get("words", ()) if word["word"].strip()
            ]
            if words:
                segments.extend(group_words_into_segments(words))
            elif chunk["text"].strip():
                segments.append(Segment(start=chunk["start"], end=chunk["end"], text=chunk["text"].strip()))
            if on_segment_end is not None:
                on_segment_end(clamp_timestamp(chunk["end"], duration))
        return shift_segments(segments, duration=duration)


def create_whisper_cpp_engine(
    *,
    model_name: str,
    models_dir: str,
    n_threads: int = 4,
    use_gpu: bool = True,
    batch_vad: bool = False,
    _model_path: str | None = None,
) -> ASREngine:
    return WhisperCppEngine(
        model_name=model_name,
        models_dir=models_dir,
        n_threads=n_threads,
        use_gpu=use_gpu,
        batch_vad=batch_vad,
        _model_path=_model_path,
    )


def create_gigaam_v4_engine(
    *,
    models_dir: str,
    n_threads: int = 4,
    gigaam_model_dir: str = "",
    silero_vad_path: str = "",
    fallback_whisper_model: str = "large-v3-turbo",
    use_gpu: bool = True,
) -> ASREngine:
    return GigaamV4Engine(
        models_dir=models_dir,
        n_threads=n_threads,
        gigaam_model_dir=gigaam_model_dir,
        silero_vad_path=silero_vad_path,
        fallback_whisper_model=fallback_whisper_model,
        use_gpu=use_gpu,
    )
