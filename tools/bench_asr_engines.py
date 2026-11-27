#!/usr/bin/env python3
"""Compare Whisper large-v3, large-v3-turbo and GigaAM v3 on our recordings.

Method follows habr.com/ru/articles/1042574 so numbers are comparable:
the reference and every hypothesis go through Whisper's
BasicTextNormalizer (lowercase, bracketed text removed, punctuation and
symbols to spaces), plus ё→е; WER is ``jiwer.process_words`` aggregated
over all fragments (total errors / total reference words). Hesitations
(э, мм, хм) are dropped from both sides: Whisper omits them, GigaAM keeps
them. Whisper gets the
whole fragment (its own 30 s window); GigaAM gets Silero VAD windows of up
to 28 s, its only working long-form mode.

    .venv/bin/python tools/bench_asr_engines.py run \
        --fragment "roman_2711|<track.m4a>|auto|180" ... --out output/bench/asr_engines
    .venv/bin/python tools/bench_asr_engines.py score --out output/bench/asr_engines

``run`` cuts each fragment (``auto`` = the densest-speech window of the
track), transcribes it with every config and saves hypotheses under
``<out>/hyp/``. Without ``<out>/refs/<label>.txt`` it writes a draft
reference to proofread (``refs_draft/``) and a list of the places where
engines disagree. ``score`` computes WER/CER/S/D/I per config and fragment
and writes ``report.md`` + ``scores.json``. jiwer is optional at import
time: ``pip install jiwer`` (or put it on PYTHONPATH).

Never compare against another model's output and call it WER: without a
proofread reference ``score`` reports only speed.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import unicodedata
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SR = 16_000
CONFIGS: Dict[str, Dict[str, Any]] = {
    "whisper-large-v3": {"engine": "whisper", "model": "large-v3"},
    "whisper-large-v3-turbo": {"engine": "whisper", "model": "large-v3-turbo"},
    "whisper-large-v3-turbo+prompt": {"engine": "whisper", "model": "large-v3-turbo", "prompt": True},
    "whisper-large-v3-turbo-q5_0+prompt": {"engine": "whisper", "model": "large-v3-turbo-q5_0", "prompt": True},
    "whisper-large-v3-turbo-gated": {"engine": "whisper-gated", "model": "large-v3-turbo"},
    "gigaam-v3-e2e-rnnt": {"engine": "gigaam"},
}


# ---------------------------------------------------------------------------
# Normalization (Whisper's BasicTextNormalizer, re-implemented: no torch dep)
# ---------------------------------------------------------------------------

_BRACKETS = re.compile(r"[<\[][^>\]]*[>\]]|\([^)]+?\)")


def _remove_symbols(s: str) -> str:
    return "".join(
        " " if unicodedata.category(c)[0] in "MSP" else c
        for c in unicodedata.normalize("NFKC", s)
    )


# Hesitations: GigaAM writes them ("э-э", "м-м", "хмм"), Whisper drops
# them. Not content, so neither engine is charged for them.
_FILLER = re.compile(r"^(э+|м+|эм+|хм+|ммм+)$")


def normalize_text(s: str) -> str:
    s = s.lower()
    s = _BRACKETS.sub("", s)
    s = _remove_symbols(s)
    s = s.replace("ё", "е")
    return " ".join(w for w in s.split() if not _FILLER.match(w))


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------

def load_track(path: Path) -> Any:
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


# ---------------------------------------------------------------------------
# Engines
# ---------------------------------------------------------------------------

@dataclass
class Hyp:
    text: str
    seconds: float
    load_seconds: float


def run_config(name: str, wav: Path, samples: Any) -> Hyp:
    from core.asr_terms import whisper_prompt
    from recording_pipeline import PipelineOptions, run_whisper_child

    cfg = CONFIGS[name]
    if cfg["engine"] == "whisper":
        options = PipelineOptions(whisper_model=cfg["model"],
                                  initial_prompt=whisper_prompt() if cfg.get("prompt") else None)
        t0 = time.monotonic()
        result = run_whisper_child(str(wav), options)
        total = time.monotonic() - t0
        load = float(result.stage_seconds.get("model_load", 0.0))
        return Hyp(" ".join(s.text.strip() for s in result.segments), total - load, load)
    if cfg["engine"] == "whisper-gated":
        import tempfile

        from core.onnx_speech import find_silero_vad, silero_speech_intervals
        from domain.speech_windows import plan_windows
        from recording_pipeline import transcribe_windows_whisper

        model = find_silero_vad()
        assert model is not None
        windows = plan_windows(silero_speech_intervals(samples, model), len(samples) / SR)
        import numpy as np
        pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()
        options = PipelineOptions(whisper_model=cfg["model"])
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory() as tmp:
            segs = transcribe_windows_whisper(pcm, windows, options, tmp, "frag")
        return Hyp(" ".join(s.text.strip() for s in segs), time.monotonic() - t0, 0.0)
    if cfg["engine"] == "gigaam":
        from core.onnx_speech import (
            GigaamRecognizer,
            find_gigaam,
            find_silero_vad,
            silero_speech_intervals,
            transcribe_windows_gigaam,
        )
        from domain.speech_windows import plan_windows

        t0 = time.monotonic()
        model_dir = find_gigaam()
        vad = find_silero_vad()
        if model_dir is None or vad is None:
            raise SystemExit("GigaAM or Silero model not found")
        rec = GigaamRecognizer(model_dir)
        load = time.monotonic() - t0
        t1 = time.monotonic()
        windows = plan_windows(silero_speech_intervals(samples, vad), len(samples) / SR)
        segs = transcribe_windows_gigaam(rec, samples, windows)
        return Hyp(" ".join(s.text.strip() for s in segs), time.monotonic() - t1, load)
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
    for spec in args.fragment:
        label, path, start_s, length_s = spec.split("|")
        length = float(length_s)
        samples = load_track(Path(path).expanduser())
        start = densest_window(samples, length) if start_s == "auto" else float(start_s)
        frag = samples[int(start * SR):int((start + length) * SR)]
        wav = out / "audio" / f"{label}.wav"
        write_wav(wav, frag)
        manifest[label] = {"source": str(Path(path).expanduser()), "start": start, "duration": length}
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
        print(f"{label}: {Path(path).name} @ {start:.0f}s +{length:.0f}s", file=sys.stderr)
        for name in configs:
            hyp = run_config(name, wav, frag)
            (out / "hyp" / f"{label}.{name}.txt").write_text(hyp.text + "\n", encoding="utf-8")
            timing_path = out / "hyp" / f"{label}.{name}.json"
            timing_path.write_text(json.dumps({"seconds": hyp.seconds, "load_seconds": hyp.load_seconds,
                                               "audio_seconds": length}))
            print(f"  {name}: {hyp.seconds:.1f}s (+load {hyp.load_seconds:.1f}s), {len(hyp.text.split())} words",
                  file=sys.stderr)


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def _jiwer() -> Any:
    try:
        import jiwer
    except ImportError as exc:
        raise SystemExit("jiwer is needed: pip install jiwer (or add it to PYTHONPATH)") from exc
    return jiwer


def score_pair(ref: str, hyp: str) -> Dict[str, int]:
    jiwer = _jiwer()
    r, h = normalize_text(ref), normalize_text(hyp)
    w = jiwer.process_words(r, h)
    c = jiwer.process_characters(r, h)
    return {
        "ref_words": w.hits + w.substitutions + w.deletions,
        "sub": w.substitutions, "del": w.deletions, "ins": w.insertions,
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
        agg = {"ref_words": 0, "sub": 0, "del": 0, "ins": 0, "ref_chars": 0, "char_errors": 0,
               "seconds": 0.0, "audio": 0.0, "fragments": 0}
        for label in manifest:
            hyp_path = out / "hyp" / f"{label}.{cfg}.txt"
            if not hyp_path.is_file():
                continue
            timing = json.loads((out / "hyp" / f"{label}.{cfg}.json").read_text())
            agg["seconds"] += timing["seconds"]
            agg["audio"] += timing["audio_seconds"]
            ref_path = out / "refs" / f"{label}.txt"
            if not ref_path.is_file():
                continue
            s = score_pair(ref_path.read_text(encoding="utf-8"), hyp_path.read_text(encoding="utf-8"))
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
    (out / "scores.json").write_text(json.dumps({"aggregate": rows, "per_fragment": per_fragment},
                                                ensure_ascii=False, indent=2))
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
            f"(delete this line)\n{body}\n", encoding="utf-8")


def main(argv: Optional[List[str]] = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--fragment", action="append", required=True, help="label|path|start|auto + |seconds")
    r.add_argument("--configs", help="comma list; default all")
    r.add_argument("--out", default="output/bench/asr_engines")
    s = sub.add_parser("score")
    s.add_argument("--out", default="output/bench/asr_engines")
    d = sub.add_parser("draft")
    d.add_argument("--out", default="output/bench/asr_engines")
    args = p.parse_args(argv)
    {"run": cmd_run, "score": cmd_score, "draft": cmd_draft}[args.cmd](args)


if __name__ == "__main__":
    main()
