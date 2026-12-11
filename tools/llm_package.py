#!/usr/bin/env python3
"""Make the LLM package from a Zoom recording folder or a media file.

    .venv/bin/python tools/llm_package.py "~/Documents/Zoom/2026-11-27 13.14.07 Den's Personal Meeting Room"

Writes ``<recording>/llm_package/`` (or ``--out``): transcript.md,
transcript.json, meta.json, frames/, speakers.json. Format:
docs/LLM_PACKAGE.md. Rename speakers with ``--speaker ТонкиеМа=Роман`` or by
editing ``speakers.json`` in the package and running again.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_ENGINE = "whisper"
DEFAULT_MODEL = "large-v3-turbo"


def _git_commit() -> str:
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=5, check=False)
        return out.stdout.strip()
    except OSError:
        return ""


def _engine_from_config(asr_engine: str, language: str) -> str:
    """Map Config.asr_engine onto this tool's engines.

    "auto" means GigaAM v4 for Russian when its model is on disk; engines
    this tool does not run (Cohere) fall back to Whisper.
    """
    if asr_engine == "auto":
        if (language or "").strip().lower() == "ru":
            from core.asr_engines import ASR_ENGINE_GIGAAM_V4, has_local_model

            if has_local_model("", asr_engine=ASR_ENGINE_GIGAAM_V4):
                return "gigaam-v4"
        return DEFAULT_ENGINE
    return asr_engine if asr_engine in ("whisper", "gigaam", "gigaam-v4") else DEFAULT_ENGINE


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("source", help="Zoom recording folder (or any file in it), or a single media file")
    p.add_argument("--out", help="output folder (default: <recording>/llm_package)")
    p.add_argument("--engine", choices=("whisper", "gigaam", "gigaam-v4"), default=None)
    p.add_argument("--model", default=DEFAULT_MODEL, help="whisper model name (engine=whisper)")
    p.add_argument("--language", default="ru")
    p.add_argument("--speaker", action="append", default=[], metavar="OLD=NEW",
                   help="rename a speaker: Zoom name or track id = new name (repeatable)")
    p.add_argument("--title", help="title for transcript.md (default: folder name)")
    p.add_argument("--no-frames", action="store_true", help="skip screen frames")
    p.add_argument("--no-prompt", action="store_true",
                   help="whisper: no initial prompt (default: project terms from prompts/asr_terms.md)")
    p.add_argument("--diarize", action="store_true", help="single file: label speakers by diarization")
    p.add_argument("--num-speakers", type=int, default=None)
    p.add_argument("--threads", type=int, default=4)
    p.add_argument("--cpu", action="store_true", help="whisper: no GPU")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    from application.llm_package import read_speaker_names, write_package, write_speaker_names
    from core.asr_terms import whisper_prompt
    from core.scene_frames import extract_frames
    from domain.llm_package import Frame, PackageInput, SpeakerInfo, parse_speaker_overrides
    from domain.multitrack import detect_multitrack
    from recording_pipeline import PipelineOptions, run_pipeline

    source = Path(args.source).expanduser()
    if not source.exists():
        print(f"not found: {source}", file=sys.stderr)
        return 2
    recording = detect_multitrack(source)
    root = recording.root if recording else (source if source.is_dir() else source.parent)
    out = Path(args.out).expanduser() if args.out else (
        root / "llm_package" if recording or source.is_dir() else source.with_name(source.stem + ".llm_package"))
    names = read_speaker_names(out)
    try:
        names.update(parse_speaker_overrides(args.speaker))
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2

    from config import get_config

    cfg = get_config()  # read only: never saved from here
    engine = args.engine or _engine_from_config(cfg.asr_engine, args.language)
    prompt = None if args.no_prompt or engine != "whisper" else whisper_prompt()
    options = PipelineOptions(
        engine=engine, whisper_model=args.model, language=args.language,
        n_threads=args.threads, use_gpu=not args.cpu,
        initial_prompt=prompt,
        diarize_single_file=args.diarize, num_speakers=args.num_speakers,
        speaker_names=names, silero_vad_path=cfg.silero_vad_onnx_path,
        gigaam_model_dir=cfg.gigaam_model_dir,
    )

    video = recording.video if recording else (source if source.suffix.lower() in {".mp4", ".mov", ".mkv", ".webm", ".m4v"} else None)
    frames: List[Frame] = []
    frame_error: List[str] = []
    frame_seconds: List[float] = []

    def frames_job() -> None:
        started = time.monotonic()
        try:
            frames.extend(extract_frames(video, out / "frames"))  # type: ignore[arg-type]
        except Exception as exc:  # noqa: BLE001 — frames are optional context
            frame_error.append(str(exc))
        frame_seconds.append(time.monotonic() - started)

    thread = None
    if video is not None and not args.no_frames:
        old = out / "frames"
        if old.is_dir():
            for f in old.glob("*.jpg"):
                f.unlink()
        thread = threading.Thread(target=frames_job, daemon=True)
        thread.start()

    last = [-1]

    def on_progress(pct: int, msg: str) -> None:
        if pct != last[0]:
            last[0] = pct
            print(f"[{pct:3d}%] {msg}", file=sys.stderr)

    run = run_pipeline(source, options, on_progress=on_progress)
    if thread is not None:
        thread.join()
    if frame_error:
        print(f"frames skipped: {frame_error[0]}", file=sys.stderr)

    speakers = [
        SpeakerInfo(id=t.source, name=t.name, zoom_name=t.zoom_name if run.kind == "zoom_multitrack" else "",
                    source_file=t.file.name)
        for t in run.tracks
    ]
    if run.kind == "single_file" and args.diarize:
        speakers = [SpeakerInfo(id=k, name=names.get(k, v)) for k, v in sorted(run.result.speaker_names.items())]
    title = args.title or (root.name if run.kind == "zoom_multitrack" else source.stem)
    engine_line = (f"whisper.cpp {run.model}" if run.engine == "whisper" else "GigaAM v3 e2e-rnnt") + \
        f", VAD {run.vad_backend}, фильтр галлюцинаций"
    source_line = (f"Zoom, раздельные дорожки участников ({len(run.tracks)})"
                   if run.kind == "zoom_multitrack" else f"файл {source.name}")
    pkg = PackageInput(title=title, result=run.result, speakers=speakers, frames=frames,
                       source_summary=source_line, engine_summary=engine_line)
    meta: Dict[str, Any] = {
        "source": {
            "kind": run.kind,
            "root": str(run.root),
            "mixed_audio": run.mixed_audio.name if run.mixed_audio else None,
            "video": run.video.name if run.video else None,
            "tracks": [
                {"speaker": t.source, "name": t.name, "zoom_name": t.zoom_name, "file": t.file.name,
                 "duration": round(t.duration, 3), "speech_seconds": round(t.speech_seconds, 1),
                 "windows": t.windows, "segments": t.segments, "asr_seconds": round(t.asr_seconds, 1)}
                for t in run.tracks
            ],
        },
        "duration": round(run.result.duration, 3),
        "language": run.result.language,
        "engine": {"name": run.engine, "model": run.model, "params": run.params},
        "filters": {**run.filters.as_dict(), "bleed_suppressed_seconds": round(run.bleed_suppressed_seconds, 1),
                    "term_fixes": run.term_fixes},
        "frames": {"count": len(frames), "seconds": round(frame_seconds[0], 1) if frame_seconds else None,
                   "error": frame_error[0] if frame_error else None},
        "timings": {"pipeline_seconds": round(run.wall_seconds, 1)},
        "generator": {"app": "Whispered", "tool": "tools/llm_package.py", "commit": _git_commit()},
    }
    files = write_package(out, pkg, meta)
    write_speaker_names(out, {**names, **{
        (t.zoom_name if run.kind == "zoom_multitrack" else t.source): t.name for t in run.tracks}})
    print(f"package: {files.root}  ({len(run.result.segments)} segments, {len(frames)} frames, "
          f"{run.wall_seconds:.0f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
