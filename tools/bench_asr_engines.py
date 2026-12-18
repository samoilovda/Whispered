#!/usr/bin/env python3
"""Compare ASR engines (whisper.cpp, MLX-Whisper, GigaAM v3/v4, Qwen3-ASR, Cohere Transcribe).

Method follows habr.com/ru/articles/1042574 so numbers are comparable:
for Russian, the reference and every hypothesis go through Whisper's
BasicTextNormalizer (lowercase, bracketed text removed, punctuation and
symbols to spaces), plus ё→е; hesitations (э, мм, хм) are dropped from
both sides. For English, Whisper's ``EnglishTextNormalizer`` is used when
installed (``whisper-normalizer`` or ``whisper``), falling back to
``BasicTextNormalizer``. WER and CER are computed via
``jiwer.process_words`` / ``jiwer.process_characters`` aggregated over all
items (total errors / total reference units).

Single-recording / private run CLI (backward-compatible):

    .venv-bench/bin/python tools/bench_asr_engines.py run \
        --fragment "label|/path/to/audio.wav|auto|180" \
        --configs whisper-large-v3-turbo,whisper-mlx-turbo,gigaam-v3-e2e-rnnt,gigaam-v4,qwen3-asr-1.7b,qwen3-asr-0.6b \
        --language ru --out output/bench/private_run
    .venv-bench/bin/python tools/bench_asr_engines.py score --out output/bench/private_run

Heavy ML runtimes (pywhispercpp, mlx_whisper, mlx_audio, torch, transformers,
onnx_asr, jiwer) are imported lazily inside engine/scoring functions so old
configs and unit tests run without them.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import resource
import sys
import tempfile
import time
import unicodedata
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SR = 16_000

COHERE_LANGUAGES = frozenset({
    "ar", "de", "el", "en", "es", "fr", "it",
    "ja", "ko", "nl", "pl", "pt", "vi", "zh",
})

CONFIGS: Dict[str, Dict[str, Any]] = {
    # Legacy configs (preserved unchanged in name & behavior)
    "whisper-large-v3": {
        "engine": "whisper",
        "model": "large-v3",
        "languages": None,  # multilingual (ru, en, ...)
        "long_form": "native_30s_window",
    },
    "whisper-large-v3-turbo": {
        "engine": "whisper",
        "model": "large-v3-turbo",
        "languages": None,
        "long_form": "native_30s_window",
    },
    "whisper-large-v3-turbo+prompt": {
        "engine": "whisper",
        "model": "large-v3-turbo",
        "prompt": True,
        "languages": None,
        "long_form": "native_30s_window",
    },
    "whisper-large-v3-turbo-q5_0+prompt": {
        "engine": "whisper",
        "model": "large-v3-turbo-q5_0",
        "prompt": True,
        "languages": None,
        "long_form": "native_30s_window",
    },
    "whisper-large-v3-turbo-gated": {
        "engine": "whisper-gated",
        "model": "large-v3-turbo",
        "languages": None,
        "long_form": "silero_vad_28s_gated",
    },
    "gigaam-v3-e2e-rnnt": {
        "engine": "gigaam",
        "languages": ("ru",),
        "long_form": "silero_vad_28s",
    },
    # Added 2026-12 benchmark configs
    "gigaam-v4": {
        "engine": "gigaam-v4",
        "repo": "ai-sage/GigaAM-v4",
        "revision": "rnnt",
        "head": "e2e",
        "languages": ("ru", "en"),
        "long_form": "native_transcribe_longform",
    },
    "qwen3-asr-1.7b": {
        "engine": "qwen3-asr",
        "repo": "mlx-community/Qwen3-ASR-1.7B-bf16",
        "languages": None,
        "long_form": "native_chunk_1200s",
    },
    "qwen3-asr-0.6b": {
        "engine": "qwen3-asr",
        "repo": "mlx-community/Qwen3-ASR-0.6B-bf16",
        "languages": None,
        "long_form": "native_chunk_1200s",
    },
    "cohere-transcribe": {
        "engine": "cohere-transcribe",
        "repo": "CohereLabs/cohere-transcribe-03-2026",
        "languages": tuple(sorted(COHERE_LANGUAGES)),
        "long_form": "silero_vad_28s",
    },
    "whisper-mlx-large-v3": {
        "engine": "whisper-mlx",
        "repo": "mlx-community/whisper-large-v3-mlx",
        "languages": None,
        "long_form": "native_30s_window",
    },
    "whisper-mlx-turbo": {
        "engine": "whisper-mlx",
        "repo": "mlx-community/whisper-large-v3-turbo",
        "languages": None,
        "long_form": "native_30s_window",
    },
}


class LanguageNotSupportedError(ValueError):
    """Raised when a model config does not support the requested language."""


def config_supports_language(name: str, language: str) -> bool:
    """Return True if config ``name`` natively supports ``language`` (e.g. 'ru', 'en')."""
    cfg = CONFIGS[name]
    langs = cfg.get("languages")
    if langs is None:
        return True
    return language.lower() in langs


def mlx_whisper_decode_kwargs(language: str, initial_prompt: Optional[str] = None) -> Dict[str, Any]:
    """Decoding kwargs for mlx_whisper matching transcriber.py whisper.cpp settings.

    Mapping vs transcriber.py (pywhispercpp):
    - condition_on_previous_text=False  <->  no_context=True
    - no_speech_threshold=0.6           <->  no_speech_thold=0.6
    - temperature=0.0                   <->  temperature=0.0 (note: whisper.cpp keeps
                                             temperature_inc=0.2 fallback unless disabled;
                                             mlx_whisper single-float 0.0 is strictly greedy)
    - language=language                 <->  language=language (explicit, no auto-detect)
    - word_timestamps=False             <->  token_timestamps=False
    - compression_ratio_threshold=2.4   <->  entropy_thold=2.4 (similar role, different metric:
                                             gzip ratio vs Shannon entropy)
    - logprob_threshold=-1.0            <->  logprob_thold=-1.0
    - No direct MLX analog for: n_threads (CPU threads), extract_probability,
      or Whispered's app-level long_pause cutter / repetition_guard.
    """
    kw: Dict[str, Any] = {
        "language": language,
        "condition_on_previous_text": False,
        "no_speech_threshold": 0.6,
        "temperature": 0.0,
        "compression_ratio_threshold": 2.4,
        "logprob_threshold": -1.0,
        "word_timestamps": False,
        "verbose": None,
    }
    if initial_prompt:
        kw["initial_prompt"] = initial_prompt
    return kw


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------

_BRACKETS = re.compile(r"[<\[][^>\]]*[>\]]|\([^)]+?\)")
_PUNCT_RE = re.compile(r"[.,!?;:…—–\-«»\"'()\[\]]")


def _remove_symbols(s: str) -> str:
    return "".join(
        " " if unicodedata.category(c)[0] in "MSP" else c
        for c in unicodedata.normalize("NFKC", s)
    )


# Hesitations: GigaAM writes them ("э-э", "м-м", "хмм"), Whisper drops
# them. Not content, so neither engine is charged for them.
_FILLER = re.compile(r"^(э+|м+|эм+|хм+|ммм+)$")

_EN_NORMALIZER_CACHE: Tuple[bool, Optional[Callable[[str], str]]] = (False, None)


def _get_english_normalizer() -> Optional[Callable[[str], str]]:
    """Lazily load Whisper's EnglishTextNormalizer if available."""
    global _EN_NORMALIZER_CACHE
    loaded, fn = _EN_NORMALIZER_CACHE
    if loaded:
        return fn
    norm: Optional[Callable[[str], str]] = None
    for mod_path in ("whisper_normalizer.english", "whisper.normalizers"):
        try:
            mod = __import__(mod_path, fromlist=["EnglishTextNormalizer"])
            cls = getattr(mod, "EnglishTextNormalizer", None)
            if cls is not None:
                norm = cls()
                break
        except ImportError:
            continue
    _EN_NORMALIZER_CACHE = (True, norm)
    return norm


def english_normalizer_name() -> str:
    """Name of the active English text normalizer for benchmark reporting."""
    return "EnglishTextNormalizer" if _get_english_normalizer() is not None else "BasicTextNormalizer"


def _basic_normalize(s: str) -> str:
    s = s.lower()
    s = _BRACKETS.sub("", s)
    s = _remove_symbols(s)
    return " ".join(s.split())


def normalize_text(s: str, language: str = "ru") -> str:
    """Normalize text for WER/CER scoring.

    - ``language="ru"`` (default): BasicTextNormalizer + ё→е + Russian filler removal.
    - ``language="en"``: Whisper's EnglishTextNormalizer when available, else BasicTextNormalizer.
    """
    if language.lower().startswith("en"):
        en_norm = _get_english_normalizer()
        if en_norm is not None:
            return " ".join(str(en_norm(s)).split())
        return _basic_normalize(s)
    s = s.lower()
    s = _BRACKETS.sub("", s)
    s = _remove_symbols(s)
    s = s.replace("ё", "е")
    return " ".join(w for w in s.split() if not _FILLER.match(w))


# ---------------------------------------------------------------------------
# Quality / stability / manifest helpers
# ---------------------------------------------------------------------------

def detect_punctuation_and_case(texts: Sequence[str]) -> Dict[str, Any]:
    """Detect whether model outputs contain punctuation and mixed-case capitalization."""
    non_empty = [t.strip() for t in texts if t and t.strip()]
    if not non_empty:
        return {
            "has_punctuation": False,
            "has_casing": False,
            "punct_rate": 0.0,
            "mixed_case_rate": 0.0,
            "sample_count": 0,
        }
    punct_hits = sum(1 for t in non_empty if _PUNCT_RE.search(t))
    # Mixed case: contains both uppercase and lowercase letters (not ALL CAPS and not all lower).
    mixed_hits = sum(
        1 for t in non_empty
        if any(ch.isupper() for ch in t) and any(ch.islower() for ch in t)
    )
    n = len(non_empty)
    punct_rate = round(punct_hits / n, 3)
    mixed_rate = round(mixed_hits / n, 3)
    return {
        "has_punctuation": punct_rate >= 0.25,
        "has_casing": mixed_rate >= 0.25,
        "punct_rate": punct_rate,
        "mixed_case_rate": mixed_rate,
        "sample_count": n,
    }


def _longest_consecutive_run(lines: Sequence[str]) -> Tuple[int, str]:
    best = 0
    best_line = ""
    cur = 0
    prev = ""
    for line in lines:
        if not line:
            continue
        if line == prev:
            cur += 1
        else:
            prev = line
            cur = 1
        if cur > best:
            best = cur
            best_line = line
    return best, best_line


def silence_hallucination_metrics(
    segments: Sequence[Tuple[float, float, str]],
    silence_start: float,
    silence_end: float,
    *,
    full_text: str = "",
    language: str = "ru",
    margin_s: float = 0.5,
) -> Dict[str, Any]:
    """Measure hallucinations inside a synthetic silence pause and consecutive repeats.

    ``segments`` is a sequence of ``(start_s, end_s, text)``. A segment counts as
    inside the pause when its midpoint lies in ``[silence_start + margin_s, silence_end - margin_s]``.
    If ``segments`` is empty (engine does not emit timestamps), ``segments_in_silence``
    is ``None`` and consecutive repeats are measured over sentence-split ``full_text``.
    """
    inner_start = silence_start + margin_s
    inner_end = silence_end - margin_s
    # Some models (e.g. Qwen3-ASR) emit a single untimed chunk spanning the entire file.
    is_untimed_whole_file = (
        len(segments) == 1
        and segments[0][0] <= silence_start
        and segments[0][1] >= silence_end
    )
    if segments and not is_untimed_whole_file:
        in_pause_texts: List[str] = []
        norm_lines: List[str] = []
        for s, e, txt in segments:
            norm = normalize_text(txt, language=language)
            if not norm:
                continue
            norm_lines.append(norm)
            mid = (s + e) / 2.0
            if inner_start <= mid <= inner_end and not (s < silence_start and e > silence_end):
                in_pause_texts.append(norm)
        words_in_silence = sum(len(t.split()) for t in in_pause_texts)
        max_rep, rep_line = _longest_consecutive_run(norm_lines)
        return {
            "segments_in_silence": len(in_pause_texts),
            "words_in_silence": words_in_silence,
            "max_consecutive_repeat": max_rep,
            "repeated_line": rep_line if max_rep > 1 else "",
        }
    # Fallback when engine returns full text without per-segment timestamps
    text_src = full_text or (segments[0][2] if segments else "")
    sentences = [
        normalize_text(part, language=language)
        for part in re.split(r"(?<=[.!?…])\s+|\n+", text_src)
        if part.strip()
    ]
    max_rep, rep_line = _longest_consecutive_run([s for s in sentences if s])
    return {
        "segments_in_silence": None,
        "words_in_silence": None,
        "max_consecutive_repeat": max_rep,
        "repeated_line": rep_line if max_rep > 1 else "",
    }


def select_subset_indices(total: int, count: int, seed: int) -> List[int]:
    """Deterministically select ``min(total, count)`` unique indices in ``[0, total)``."""
    if total <= 0 or count <= 0:
        return []
    k = min(total, count)
    rng = random.Random(seed)
    return sorted(rng.sample(range(total), k))


def build_public_manifest(seed: int, datasets: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Build a reproducible manifest dictionary for public benchmark runs."""
    return {
        "version": 1,
        "seed": int(seed),
        "datasets": datasets,
    }


def save_manifest(path: Path, manifest: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_manifest(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------

def load_track(path: Path) -> Any:
    _ensure_homebrew_ffmpeg_on_path()
    import numpy as np
    from core.audio_convert import convert_to_wav

    wav = convert_to_wav(str(path))
    try:
        with wave.open(wav, "rb") as wf:
            pcm = wf.readframes(wf.getnframes())
    finally:
        Path(wav).unlink(missing_ok=True)
    return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0


def densest_window(samples: Any, length: float) -> float:
    """Start of the ``length``-second window with the most Silero speech."""
    from core.onnx_speech import find_silero_vad, silero_speech_intervals

    model = find_silero_vad()
    if model is None:
        raise SystemExit("Silero VAD model not found (see core/onnx_speech.py)")
    speech = silero_speech_intervals(samples, model)
    duration = len(samples) / SR
    best, best_start = -1.0, 0.0
    step = 5.0
    t = 0.0
    while t + length <= duration:
        covered = sum(max(0.0, min(e, t + length) - max(s, t)) for s, e in speech)
        if covered > best:
            best, best_start = covered, t
        t += step
    return best_start


def write_wav(path: Path, samples: Any) -> None:
    import numpy as np

    pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(pcm)


def _peak_rss_bytes() -> int:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss if sys.platform == "darwin" else rss * 1024


# ---------------------------------------------------------------------------
# Engines
# ---------------------------------------------------------------------------

@dataclass
class Hyp:
    text: str
    seconds: float
    load_seconds: float
    segments: List[Tuple[float, float, str]] = field(default_factory=list)
    backend: str = ""
    peak_rss_bytes: Optional[int] = None
    peak_gpu_bytes: Optional[int] = None


@dataclass
class LoadedEngine:
    name: str
    engine: str
    backend: str
    load_seconds: float
    handle: Any
    meta: Dict[str, Any] = field(default_factory=dict)


def _ensure_homebrew_ffmpeg_on_path() -> None:
    hb = "/opt/homebrew/bin"
    cur = os.environ.get("PATH", "")
    if hb not in cur.split(os.pathsep) and os.path.isdir(hb):
        os.environ["PATH"] = f"{hb}{os.pathsep}{cur}" if cur else hb


def _silero_windows(samples: Any) -> List[Tuple[float, float]]:
    from core.onnx_speech import find_silero_vad, silero_speech_intervals
    from domain.speech_windows import plan_windows

    vad = find_silero_vad()
    if vad is None:
        raise RuntimeError("Silero VAD model not found (see core/onnx_speech.py)")
    return plan_windows(silero_speech_intervals(samples, vad), len(samples) / SR)


def _load_gigaam_v4(repo: str, revision: str) -> Tuple[Any, str]:
    """Load official ai-sage/GigaAM-v4 cleanly on MPS (fallback CPU) with transformers>=5."""
    import torch
    from huggingface_hub import hf_hub_download
    from safetensors.torch import load_file
    from transformers import AutoConfig
    from transformers.dynamic_module_utils import get_class_from_dynamic_module

    hf_cfg = AutoConfig.from_pretrained(repo, revision=revision, trust_remote_code=True)
    commit = getattr(hf_cfg, "_commit_hash", revision)
    hf_cfg._tokenizer_paths = {
        Path(node["model_path"]).name: hf_hub_download(repo, Path(node["model_path"]).name, revision=commit)
        for node in hf_cfg.cfg.get("decodings", {}).values()
        if node.get("model_path")
    }
    model_cls = get_class_from_dynamic_module(hf_cfg.auto_map["AutoModel"], repo, revision=commit)
    weights_path = hf_hub_download(repo, "model.safetensors", revision=commit)
    vad_weights = hf_hub_download(repo, "vad.safetensors", revision=commit)
    vad_cfg = hf_hub_download(repo, "vad_config.json", revision=commit)

    device = "mps" if torch.backends.mps.is_available() else "cpu"
    model = model_cls(hf_cfg)
    model.load_state_dict(load_file(weights_path), strict=True)
    object.__setattr__(model, "_longform_vad_asset_paths", (vad_weights, vad_cfg))
    model.model.float()
    model.model.cfg.encoder_autocast_dtype = "float32"
    try:
        model.to(device).eval()
        backend = f"PyTorch {device.upper()}"
    except Exception:
        device = "cpu"
        model.to("cpu").eval()
        backend = "PyTorch CPU"
    return (model, device), backend


def load_engine(name: str, *, in_process_whisper: bool = False) -> LoadedEngine:
    """Load an ASR engine once for repeated transcription across a dataset."""
    _ensure_homebrew_ffmpeg_on_path()
    cfg = CONFIGS[name]
    engine = cfg["engine"]

    if engine == "whisper":
        if not in_process_whisper:
            return LoadedEngine(name=name, engine=engine, backend="whisper.cpp Metal (spawn)", load_seconds=0.0, handle=None)
        from pywhispercpp.model import Model
        from utils import get_models_dir

        t0 = time.monotonic()
        model = Model(cfg["model"], models_dir=get_models_dir(), context_params={"use_gpu": True})
        load = time.monotonic() - t0
        return LoadedEngine(name=name, engine=engine, backend="whisper.cpp Metal", load_seconds=load, handle=model)

    if engine == "whisper-gated":
        return LoadedEngine(name=name, engine=engine, backend="whisper.cpp Metal (VAD gated)", load_seconds=0.0, handle=None)

    if engine == "gigaam":
        from core.onnx_speech import GigaamRecognizer, find_gigaam, find_silero_vad

        t0 = time.monotonic()
        model_dir = find_gigaam()
        vad = find_silero_vad()
        if model_dir is None or vad is None:
            raise SystemExit("GigaAM or Silero model not found")
        rec = GigaamRecognizer(model_dir)
        load = time.monotonic() - t0
        return LoadedEngine(name=name, engine=engine, backend="onnxruntime CPU", load_seconds=load, handle=(rec, vad))

    if engine == "gigaam-v4":
        t0 = time.monotonic()
        handle, backend = _load_gigaam_v4(cfg["repo"], cfg["revision"])
        load = time.monotonic() - t0
        return LoadedEngine(name=name, engine=engine, backend=backend, load_seconds=load, handle=handle)

    if engine == "whisper-mlx":
        import importlib

        import mlx.core as mx
        from huggingface_hub import snapshot_download

        local_dir = snapshot_download(cfg["repo"])
        mt = importlib.import_module("mlx_whisper.transcribe")
        t0 = time.monotonic()
        model = mt.ModelHolder.get_model(local_dir, mx.float16)
        mx.eval(model.parameters())
        load = time.monotonic() - t0
        return LoadedEngine(name=name, engine=engine, backend="MLX (Apple Silicon GPU)", load_seconds=load, handle=local_dir)

    if engine == "qwen3-asr":
        from mlx_audio.stt.utils import load_model as load_mlx_audio

        t0 = time.monotonic()
        model = load_mlx_audio(cfg["repo"])
        load = time.monotonic() - t0
        return LoadedEngine(name=name, engine=engine, backend="MLX (mlx-audio)", load_seconds=load, handle=model)

    if engine == "cohere-transcribe":
        import torch
        from transformers import CohereAsrForConditionalGeneration, CohereAsrProcessor

        t0 = time.monotonic()
        processor = CohereAsrProcessor.from_pretrained(cfg["repo"])
        device = "mps" if torch.backends.mps.is_available() else "cpu"
        dtype = torch.float16 if device == "mps" else torch.float32
        model = CohereAsrForConditionalGeneration.from_pretrained(cfg["repo"], torch_dtype=dtype)
        try:
            model.to(device).eval()
            backend = f"PyTorch {device.upper()}"
        except Exception:
            device = "cpu"
            model.to("cpu", dtype=torch.float32).eval()
            backend = "PyTorch CPU"
        load = time.monotonic() - t0
        return LoadedEngine(
            name=name, engine=engine, backend=backend, load_seconds=load,
            handle=(processor, model, device),
        )

    raise ValueError(f"Unknown engine config: {name}")


def _gpu_peak_bytes(engine: str) -> Optional[int]:
    if engine in ("whisper-mlx", "qwen3-asr"):
        try:
            import mlx.core as mx
            return int(mx.get_peak_memory())
        except Exception:
            return None
    if engine in ("gigaam-v4", "cohere-transcribe"):
        try:
            import torch
            if torch.backends.mps.is_available():
                return int(torch.mps.driver_allocated_memory())
        except Exception:
            return None
    return None


def _run_whisper_in_process(
    model: Any,
    wav: Path,
    cfg: Dict[str, Any],
    language: str,
) -> Tuple[str, List[Tuple[float, float, str]], float]:
    from core.asr_terms import whisper_prompt

    params: Dict[str, Any] = {
        "n_threads": 4,
        "language": language,
        "no_context": True,
        "no_speech_thold": 0.6,
        "extract_probability": True,
    }
    if cfg.get("prompt"):
        prompt = whisper_prompt()
        if prompt:
            params["initial_prompt"] = prompt
    t0 = time.monotonic()
    raw = model.transcribe(str(wav), **params)
    elapsed = time.monotonic() - t0
    segs = [(s.t0 / 100.0, s.t1 / 100.0, s.text.strip()) for s in raw if s.text.strip()]
    return " ".join(t for _, _, t in segs), segs, elapsed


def _run_gigaam_v4(
    loaded: LoadedEngine,
    wav: Path,
    samples: Any,
    language: str,
) -> Hyp:
    import torch

    model, device = loaded.handle
    duration = len(samples) / SR
    head = CONFIGS[loaded.name].get("head", "e2e")
    t0 = time.monotonic()
    with torch.inference_mode():
        if duration > 25.0:
            res = model.transcribe_longform(str(wav), language=language)
            lf = res[head]
            segs = [
                (float(seg.start), float(seg.end), str(seg.text).strip())
                for seg in lf
                if str(seg.text).strip()
            ]
            text = str(lf.text).strip()
        else:
            res = model.transcribe(str(wav), language=language)
            text = str(res[head].text).strip()
            segs = [(0.0, duration, text)] if text else []
    if device == "mps":
        torch.mps.synchronize()
    elapsed = time.monotonic() - t0
    return Hyp(
        text=text,
        seconds=elapsed,
        load_seconds=loaded.load_seconds,
        segments=segs,
        backend=loaded.backend,
        peak_rss_bytes=_peak_rss_bytes(),
        peak_gpu_bytes=_gpu_peak_bytes("gigaam-v4"),
    )


def _run_whisper_mlx(
    loaded: LoadedEngine,
    wav: Path,
    language: str,
) -> Hyp:
    import mlx.core as mx
    import mlx_whisper

    kw = mlx_whisper_decode_kwargs(language)
    t0 = time.monotonic()
    res = mlx_whisper.transcribe(str(wav), path_or_hf_repo=loaded.handle, **kw)
    mx.synchronize()
    elapsed = time.monotonic() - t0
    segs = [
        (float(s["start"]), float(s["end"]), str(s["text"]).strip())
        for s in (res.get("segments") or [])
        if str(s.get("text", "")).strip()
    ]
    text = str(res.get("text", "")).strip()
    return Hyp(
        text=text,
        seconds=elapsed,
        load_seconds=loaded.load_seconds,
        segments=segs,
        backend=loaded.backend,
        peak_rss_bytes=_peak_rss_bytes(),
        peak_gpu_bytes=_gpu_peak_bytes("whisper-mlx"),
    )


def _run_qwen3_asr(
    loaded: LoadedEngine,
    wav: Path,
    samples: Any,
    language: str,
) -> Hyp:
    import mlx.core as mx

    model = loaded.handle
    lang_map = {"ru": "Russian", "en": "English"}
    lang_arg = lang_map.get(language.lower(), language)
    t0 = time.monotonic()
    out = model.generate(str(wav), language=lang_arg, temperature=0.0, verbose=False)
    mx.synchronize()
    elapsed = time.monotonic() - t0
    text = str(getattr(out, "text", "") or "").strip()
    segs: List[Tuple[float, float, str]] = []
    for seg in (getattr(out, "segments", None) or []):
        seg_txt = str(seg.get("text", "") if isinstance(seg, dict) else getattr(seg, "text", "")).strip()
        if not seg_txt:
            continue
        start = float(seg.get("start", 0.0) if isinstance(seg, dict) else getattr(seg, "start", 0.0))
        end = float(seg.get("end", len(samples) / SR) if isinstance(seg, dict) else getattr(seg, "end", len(samples) / SR))
        segs.append((start, end, seg_txt))
    return Hyp(
        text=text,
        seconds=elapsed,
        load_seconds=loaded.load_seconds,
        segments=segs,
        backend=loaded.backend,
        peak_rss_bytes=_peak_rss_bytes(),
        peak_gpu_bytes=_gpu_peak_bytes("qwen3-asr"),
    )


def _run_cohere_transcribe(
    loaded: LoadedEngine,
    wav: Path,
    samples: Any,
    language: str,
) -> Hyp:
    import numpy as np
    import torch

    processor, model, device = loaded.handle
    duration = len(samples) / SR
    windows = _silero_windows(samples) if duration > 28.0 else [(0.0, duration)]
    t0 = time.monotonic()
    segs: List[Tuple[float, float, str]] = []
    with torch.inference_mode():
        for start, end in windows:
            chunk = np.asarray(samples[int(start * SR):int(end * SR)], dtype=np.float32)
            if len(chunk) < SR // 10:
                continue
            inputs = processor(chunk, sampling_rate=SR, return_tensors="pt", language=language)
            inputs = {k: v.to(device) for k, v in inputs.items()}
            gen_ids = model.generate(**inputs, max_new_tokens=512)
            decoded = processor.batch_decode(gen_ids, skip_special_tokens=True)
            txt = (decoded[0] if decoded else "").strip()
            if txt:
                segs.append((start, end, txt))
    if device == "mps":
        torch.mps.synchronize()
    elapsed = time.monotonic() - t0
    return Hyp(
        text=" ".join(t for _, _, t in segs),
        seconds=elapsed,
        load_seconds=loaded.load_seconds,
        segments=segs,
        backend=loaded.backend,
        peak_rss_bytes=_peak_rss_bytes(),
        peak_gpu_bytes=_gpu_peak_bytes("cohere-transcribe"),
    )


def run_config(
    name: str,
    wav: Path,
    samples: Any,
    *,
    language: str = "ru",
    loaded: Optional[LoadedEngine] = None,
    raw_whisper: bool = False,
) -> Hyp:
    """Transcribe ``wav`` / ``samples`` with config ``name`` and explicit ``language``."""
    _ensure_homebrew_ffmpeg_on_path()
    if not config_supports_language(name, language):
        raise LanguageNotSupportedError(
            f"Config {name!r} does not support language {language!r}"
        )

    cfg = CONFIGS[name]
    engine = cfg["engine"]

    if engine == "whisper":
        if loaded is not None and loaded.handle is not None:
            text, segs, elapsed = _run_whisper_in_process(loaded.handle, wav, cfg, language)
            return Hyp(
                text=text,
                seconds=elapsed,
                load_seconds=loaded.load_seconds,
                segments=segs,
                backend=loaded.backend,
                peak_rss_bytes=_peak_rss_bytes(),
            )
        if raw_whisper:
            eng = load_engine(name, in_process_whisper=True)
            text, segs, elapsed = _run_whisper_in_process(eng.handle, wav, cfg, language)
            return Hyp(
                text=text,
                seconds=elapsed,
                load_seconds=eng.load_seconds,
                segments=segs,
                backend=eng.backend,
                peak_rss_bytes=_peak_rss_bytes(),
            )
        from core.asr_terms import whisper_prompt
        from recording_pipeline import PipelineOptions, run_whisper_child

        options = PipelineOptions(
            whisper_model=cfg["model"],
            language=language,
            initial_prompt=whisper_prompt() if cfg.get("prompt") else None,
        )
        t0 = time.monotonic()
        result = run_whisper_child(str(wav), options)
        total = time.monotonic() - t0
        load = float(result.stage_seconds.get("model_load", 0.0))
        segs = [(s.start, s.end, s.text.strip()) for s in result.segments if s.text.strip()]
        return Hyp(
            text=" ".join(t for _, _, t in segs),
            seconds=max(0.0, total - load),
            load_seconds=load,
            segments=segs,
            backend="whisper.cpp Metal (spawn)",
            peak_rss_bytes=result.peak_rss_bytes,
        )

    if engine == "whisper-gated":
        import numpy as np
        from core.onnx_speech import find_silero_vad, silero_speech_intervals
        from domain.speech_windows import plan_windows
        from recording_pipeline import PipelineOptions, transcribe_windows_whisper

        model = find_silero_vad()
        assert model is not None
        windows = plan_windows(silero_speech_intervals(samples, model), len(samples) / SR)
        pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()
        options = PipelineOptions(whisper_model=cfg["model"], language=language)
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory() as tmp:
            raw_segs = transcribe_windows_whisper(pcm, windows, options, tmp, "frag")
        segs = [(s.start, s.end, s.text.strip()) for s in raw_segs if s.text.strip()]
        return Hyp(
            text=" ".join(t for _, _, t in segs),
            seconds=time.monotonic() - t0,
            load_seconds=0.0,
            segments=segs,
            backend="whisper.cpp Metal (VAD gated)",
        )

    if engine == "gigaam":
        from core.onnx_speech import (
            silero_speech_intervals,
            transcribe_windows_gigaam,
        )
        from domain.speech_windows import plan_windows

        eng = loaded if loaded is not None else load_engine(name)
        rec, vad = eng.handle
        t1 = time.monotonic()
        windows = plan_windows(silero_speech_intervals(samples, vad), len(samples) / SR)
        raw_segs = transcribe_windows_gigaam(rec, samples, windows)
        elapsed = time.monotonic() - t1
        segs = [(s.start, s.end, s.text.strip()) for s in raw_segs if s.text.strip()]
        return Hyp(
            text=" ".join(t for _, _, t in segs),
            seconds=elapsed,
            load_seconds=eng.load_seconds,
            segments=segs,
            backend=eng.backend,
            peak_rss_bytes=_peak_rss_bytes(),
        )

    if engine == "gigaam-v4":
        eng = loaded if loaded is not None else load_engine(name)
        return _run_gigaam_v4(eng, wav, samples, language)

    if engine == "whisper-mlx":
        eng = loaded if loaded is not None else load_engine(name)
        return _run_whisper_mlx(eng, wav, language)

    if engine == "qwen3-asr":
        eng = loaded if loaded is not None else load_engine(name)
        return _run_qwen3_asr(eng, wav, samples, language)

    if engine == "cohere-transcribe":
        eng = loaded if loaded is not None else load_engine(name)
        return _run_cohere_transcribe(eng, wav, samples, language)

    raise ValueError(name)


def cmd_run(args: argparse.Namespace) -> None:
    out = Path(args.out)
    (out / "audio").mkdir(parents=True, exist_ok=True)
    (out / "hyp").mkdir(parents=True, exist_ok=True)
    (out / "refs").mkdir(parents=True, exist_ok=True)
    (out / "refs_draft").mkdir(parents=True, exist_ok=True)
    manifest_path = out / "fragments.json"
    manifest: Dict[str, Any] = json.loads(manifest_path.read_text()) if manifest_path.is_file() else {}
    configs = args.configs.split(",") if args.configs else list(CONFIGS)
    language = getattr(args, "language", "ru") or "ru"
    raw_whisper = bool(getattr(args, "raw_whisper", False))

    # Prepare fragments first so each engine can be loaded once across all fragments.
    prepared: List[Tuple[str, Path, Any, float]] = []
    for spec in args.fragment:
        label, path, start_s, length_s = spec.split("|")
        length = float(length_s)
        samples = load_track(Path(path).expanduser())
        start = densest_window(samples, length) if start_s == "auto" else float(start_s)
        frag = samples[int(start * SR):int((start + length) * SR)]
        wav = out / "audio" / f"{label}.wav"
        write_wav(wav, frag)
        manifest[label] = {
            "source": str(Path(path).expanduser()),
            "start": start,
            "duration": length,
            "language": language,
        }
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
        print(f"{label}: {Path(path).name} @ {start:.0f}s +{length:.0f}s (lang={language})", file=sys.stderr)
        prepared.append((label, wav, frag, length))

    for name in configs:
        if not config_supports_language(name, language):
            print(f"  {name}: SKIPPED (language={language!r} not supported)", file=sys.stderr)
            continue
        use_in_proc = raw_whisper and CONFIGS[name]["engine"] == "whisper"
        loaded = load_engine(name, in_process_whisper=use_in_proc) if CONFIGS[name]["engine"] not in ("whisper-gated",) else None
        for label, wav, frag, length in prepared:
            hyp = run_config(name, wav, frag, language=language, loaded=loaded, raw_whisper=raw_whisper)
            (out / "hyp" / f"{label}.{name}.txt").write_text(hyp.text + "\n", encoding="utf-8")
            timing_path = out / "hyp" / f"{label}.{name}.json"
            timing_path.write_text(json.dumps({
                "seconds": hyp.seconds,
                "load_seconds": hyp.load_seconds,
                "audio_seconds": length,
                "language": language,
                "backend": hyp.backend,
                "peak_rss_bytes": hyp.peak_rss_bytes,
                "peak_gpu_bytes": hyp.peak_gpu_bytes,
            }))
            print(
                f"  {label} / {name}: {hyp.seconds:.1f}s (+load {hyp.load_seconds:.1f}s), "
                f"{len(hyp.text.split())} words [{hyp.backend}]",
                file=sys.stderr,
            )


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def _jiwer() -> Any:
    try:
        import jiwer
    except ImportError as exc:
        raise SystemExit("jiwer is needed: pip install jiwer (or add it to PYTHONPATH)") from exc
    return jiwer


def score_pair(ref: str, hyp: str, language: str = "ru") -> Dict[str, int]:
    jiwer = _jiwer()
    r, h = normalize_text(ref, language=language), normalize_text(hyp, language=language)
    if not r:
        h_words = h.split()
        return {
            "ref_words": 0,
            "sub": 0,
            "del": 0,
            "ins": len(h_words),
            "ref_chars": 0,
            "char_errors": len(h),
        }
    w = jiwer.process_words(r, h)
    c = jiwer.process_characters(r, h)
    return {
        "ref_words": w.hits + w.substitutions + w.deletions,
        "sub": w.substitutions,
        "del": w.deletions,
        "ins": w.insertions,
        "ref_chars": c.hits + c.substitutions + c.deletions,
        "char_errors": c.substitutions + c.deletions + c.insertions,
    }


def cmd_score(args: argparse.Namespace) -> None:
    out = Path(args.out)
    manifest = json.loads((out / "fragments.json").read_text())
    configs = [c for c in CONFIGS if any((out / "hyp").glob(f"*.{c}.txt"))]
    rows: Dict[str, Dict[str, Any]] = {}
    per_fragment: Dict[str, Dict[str, Any]] = {}
    for cfg in configs:
        agg = {
            "ref_words": 0, "sub": 0, "del": 0, "ins": 0,
            "ref_chars": 0, "char_errors": 0,
            "seconds": 0.0, "audio": 0.0, "fragments": 0,
        }
        for label, meta in manifest.items():
            hyp_path = out / "hyp" / f"{label}.{cfg}.txt"
            if not hyp_path.is_file():
                continue
            timing = json.loads((out / "hyp" / f"{label}.{cfg}.json").read_text())
            agg["seconds"] += timing["seconds"]
            agg["audio"] += timing["audio_seconds"]
            ref_path = out / "refs" / f"{label}.txt"
            if not ref_path.is_file():
                continue
            lang = meta.get("language", "ru") if isinstance(meta, dict) else "ru"
            s = score_pair(
                ref_path.read_text(encoding="utf-8"),
                hyp_path.read_text(encoding="utf-8"),
                language=lang,
            )
            for k in ("ref_words", "sub", "del", "ins", "ref_chars", "char_errors"):
                agg[k] += s[k]
            agg["fragments"] += 1
            errors = s["sub"] + s["del"] + s["ins"]
            per_fragment.setdefault(label, {})[cfg] = round(errors / max(s["ref_words"], 1), 4)
        errors = agg["sub"] + agg["del"] + agg["ins"]
        rows[cfg] = {
            **agg,
            "wer": round(errors / agg["ref_words"], 4) if agg["ref_words"] else None,
            "cer": round(agg["char_errors"] / agg["ref_chars"], 4) if agg["ref_chars"] else None,
            "rtf": round(agg["seconds"] / agg["audio"], 4) if agg["audio"] else None,
        }
    (out / "scores.json").write_text(
        json.dumps({"aggregate": rows, "per_fragment": per_fragment}, ensure_ascii=False, indent=2)
    )
    lines = ["| config | WER | CER | S | D | I | ref words | RTF |", "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for cfg, r in rows.items():
        wer = f"{r['wer']:.3f}" if r["wer"] is not None else "—"
        cer = f"{r['cer']:.3f}" if r["cer"] is not None else "—"
        lines.append(f"| {cfg} | {wer} | {cer} | {r['sub']} | {r['del']} | {r['ins']} | {r['ref_words']} | {r['rtf']} |")
    if per_fragment:
        lines += ["", "| fragment | " + " | ".join(configs) + " |", "|---|" + "---:|" * len(configs)]
        for label, vals in per_fragment.items():
            lines.append(f"| {label} | " + " | ".join(str(vals.get(c, "—")) for c in configs) + " |")
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


def cmd_draft(args: argparse.Namespace) -> None:
    """Draft references to proofread, alternating the source engine per
    fragment so proofreading bias does not favour one engine everywhere."""
    out = Path(args.out)
    manifest = json.loads((out / "fragments.json").read_text())
    sources = ["whisper-large-v3-turbo+prompt", "gigaam-v3-e2e-rnnt"]
    for i, label in enumerate(manifest):
        src = sources[i % 2]
        hyp = out / "hyp" / f"{label}.{src}.txt"
        if not hyp.is_file():
            continue
        text = hyp.read_text(encoding="utf-8").strip()
        sentences = re.split(r"(?<=[.!?…])\s+", text)
        body = "\n".join(sentences)
        (out / "refs_draft" / f"{label}.txt").write_text(
            f"# draft from {src}; proofread against audio/{label}.wav, save to refs/{label}.txt "
            f"(delete this line)\n{body}\n",
            encoding="utf-8",
        )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--fragment", action="append", required=True, help="label|path|start|auto + |seconds")
    r.add_argument("--configs", help="comma list; default all")
    r.add_argument("--language", default="ru", help="explicit language code (ru / en); default ru")
    r.add_argument("--raw-whisper", action="store_true", help="run whisper.cpp directly in-process without app pause/loop guards")
    r.add_argument("--out", default="output/bench/asr_engines")
    s = sub.add_parser("score")
    s.add_argument("--out", default="output/bench/asr_engines")
    d = sub.add_parser("draft")
    d.add_argument("--out", default="output/bench/asr_engines")
    return p


def main(argv: Optional[List[str]] = None) -> None:
    args = build_parser().parse_args(argv)
    {"run": cmd_run, "score": cmd_score, "draft": cmd_draft}[args.cmd](args)


if __name__ == "__main__":
    main()
