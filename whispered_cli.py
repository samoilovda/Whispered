"""Headless Whispered command line. Run with python -m whispered_cli."""

from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import math
import re
import signal
import sys
import time
from io import TextIOWrapper
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any, Callable

from core.asr_engines import (
    ASR_ENGINE_AUTO,
    ASR_ENGINE_COHERE,
    ASR_ENGINE_GIGAAM_V4,
    ASR_ENGINE_WHISPER,
    COHERE_LANGUAGES,
    GIGAAM_V4_MODEL_ID,
    VALID_ASR_ENGINES,
    _find_verified_cohere_mlx,
    cohere_preflight_notice,
    has_local_model,
)
from core.model_manifest import COHERE_BUNDLE_KEYS, COHERE_DEFAULT_VARIANT
from core.transcribe_pipeline import MissingModels, TranscriptionFailed, _build_initial_prompt, run_transcription
from domain.cancellation import OperationCancelled, check_cancelled
from domain.transcription import Segment, TranscriptionResult
from utils import format_timestamp_srt, get_thread_count
from version import __version__

if TYPE_CHECKING:
    from config import Config

SCHEMA = "whispered.cli/1"
LLM_STEPS = ("clean", "summary", "article", "insights", "youtube_package", "book")
Progress = Callable[[int, str], None]
Cancelled = Callable[[], bool]


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def _model_name(value: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", value):
        raise argparse.ArgumentTypeError("expected a Whisper model name, such as tiny")
    return value


def _step_names(value: str) -> list[str]:
    names = [name.strip() for name in value.split(",")]
    unknown = [name for name in names if name not in LLM_STEPS]
    if unknown:
        raise argparse.ArgumentTypeError(f"unsupported step {unknown[0]!r}; choose from {', '.join(LLM_STEPS)}")
    return list(dict.fromkeys(names))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="whispered", description="Transcribe local audio and video without a GUI.",
        epilog="Exit codes: 0 success, 2 usage, 3 missing models, 4 processing failure, "
               "5 LM Studio or LLM step failure, 130 interrupted, 143 terminated.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    transcribe = commands.add_parser("transcribe", help="transcribe a local media file")
    transcribe.add_argument("file", type=Path, help="audio or video file")
    transcribe.add_argument("--model", type=_model_name, help="Whisper model name, including for detection and fallback")
    transcribe.add_argument("--language", choices=sorted(COHERE_LANGUAGES | {"ru", "auto"}),
                            help="recognition language (default: Config)")
    transcribe.add_argument("--engine", choices=(ASR_ENGINE_AUTO, ASR_ENGINE_WHISPER, ASR_ENGINE_GIGAAM_V4, ASR_ENGINE_COHERE),
                            help="recognition engine (default: Config); auto uses GigaAM v4 for Russian "
                                 "when it is downloaded (--download fetches it) and Whisper otherwise")
    transcribe.add_argument("--diarize", action="store_true", help="assign speakers offline")
    transcribe.add_argument("--speakers", type=_positive_int, help="exact speaker count, implies --diarize")
    transcribe.add_argument("--threads", type=_positive_int, help="CPU threads (default: Config performance mode)")
    transcribe.add_argument("--download", action="store_true", help="download missing selected models before decoding")
    transcribe.add_argument("--format", choices=("json", "text", "srt"), default="json", help="output format (default: json)")

    clean = commands.add_parser("clean", help="clean a text file or transcript JSON using LM Studio")
    clean.add_argument("file", type=Path, help="UTF-8 text, CLI JSON or Whispered JSON export")
    for command in (transcribe, clean):
        command.add_argument("--llm-steps", type=_step_names, metavar="LIST", default=[],
                             help=f"comma-separated LM Studio steps: {', '.join(LLM_STEPS)} (JSON output)")
        command.add_argument("--out", type=Path, help="write the result to this file instead of stdout")
        command.add_argument("--quiet", action="store_true", help="suppress progress")

    commands.add_parser("models", help="list installed and missing models and engine dependencies as JSON")
    commands.add_parser("doctor", help="check configured models, engine dependencies and LM Studio as JSON")
    return parser


def _configured_engine(cfg: Config) -> str:
    return cfg.asr_engine if cfg.asr_engine in VALID_ASR_ENGINES else ASR_ENGINE_WHISPER


def _module_available(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def _engine_dependency(engine: str) -> str:
    return {ASR_ENGINE_GIGAAM_V4: "onnxruntime", ASR_ENGINE_COHERE: "mlx_audio"}.get(engine, "pywhispercpp")


def _prepare_models(
    model: str, engine: str, directory: Path, diarize: bool, download: bool,
    progress: Progress, cancelled: Cancelled,
    *, cohere_variant: str = COHERE_DEFAULT_VARIANT, cohere_model_dir: str = "",
) -> None:
    from core.asr_engines import required_manifest_keys

    missing = []
    keys = []
    if engine == ASR_ENGINE_COHERE:
        installed = _find_verified_cohere_mlx(
            cohere_model_dir, directory, variant=cohere_variant, is_cancelled=cancelled,
        ) is not None
    else:
        installed = has_local_model(model, asr_engine=engine, models_dir=directory)
    if not installed:
        model_id = {ASR_ENGINE_COHERE: cohere_variant, ASR_ENGINE_GIGAAM_V4: GIGAAM_V4_MODEL_ID}.get(engine, model)
        missing.append(f"{engine} model {model_id}")
        keys = required_manifest_keys(model, asr_engine=engine, cohere_variant=cohere_variant)
        if download and not keys:
            raise MissingModels(("missing_models", f"No download is available for {engine} model {model_id!r}"))

    if diarize:
        from diarizer import missing_models

        speaker_keys = missing_models(directory)
        missing.extend(speaker_keys)
        keys.extend(speaker_keys)

    if missing and not download:
        raise MissingModels(("missing_models", f"Missing or invalid models in {directory}: {', '.join(missing)}"))
    if keys:
        from core.model_repository import IntegrityError, ModelRepository

        repository = ModelRepository(directory)
        for key in keys:
            check_cancelled(cancelled)
            progress(0, f"Downloading {key}")
            try:
                repository.ensure(
                    key, cancel=cancelled,
                    progress=lambda done, total: progress(int(100 * done / total), key) if total else None,
                )
            except (IntegrityError, OSError) as exc:
                raise MissingModels(("missing_models", f"Could not prepare {key}: {exc}")) from exc

    dependencies = [_engine_dependency(engine)]
    if diarize:
        dependencies.append("sherpa_onnx")
    for dependency in dependencies:
        if not _module_available(dependency):
            raise TranscriptionFailed(("error", f"Missing engine dependency: {dependency}"))


def _transcribe(
    args: argparse.Namespace, cfg: Config, progress: Progress, cancelled: Cancelled,
) -> TranscriptionResult:
    from core.paths import models_dir

    try:
        model = _model_name(args.model or cfg.default_model)
    except argparse.ArgumentTypeError as exc:
        raise MissingModels(("missing_models", f"Invalid configured Whisper model: {exc}")) from exc
    engine = args.engine or _configured_engine(cfg)
    language = args.language or cfg.default_language or "auto"
    directory = models_dir()
    diarize = args.diarize or args.speakers is not None
    preparation_engine = engine
    if engine == ASR_ENGINE_COHERE:
        if (
            cohere_preflight_notice(language, False) or cfg.cohere_variant not in COHERE_BUNDLE_KEYS
            or not (args.download or _find_verified_cohere_mlx(
                cfg.cohere_model_dir, directory, variant=cfg.cohere_variant, is_cancelled=cancelled,
            ))
        ):
            preparation_engine = ASR_ENGINE_WHISPER
        elif language.strip().lower() == "auto":
            _prepare_models(model, ASR_ENGINE_WHISPER, directory, False, args.download, progress, cancelled)
    if engine == ASR_ENGINE_AUTO:
        preparation_engine = _prepare_auto_engine(model, language, directory, args.download, progress, cancelled)
    _prepare_models(
        model, preparation_engine, directory, diarize, args.download, progress, cancelled,
        cohere_variant=cfg.cohere_variant, cohere_model_dir=cfg.cohere_model_dir,
    )
    options = dict(
        on_progress=progress, is_cancelled=cancelled, quiet=args.quiet,
        filepath=str(args.file.resolve()), model_name=model,
        language=language, translate=False,
        n_threads=args.threads or get_thread_count(cfg.performance_mode),
        enable_diarization=diarize, num_speakers=args.speakers or cfg.default_num_speakers,
        initial_prompt=_build_initial_prompt(cfg.custom_vocabulary),
        batch_vad=cfg.batch_vad_enabled, language_windows=cfg.file_language_windows,
        min_pause_seconds=cfg.long_pause_min_seconds, asr_engine=engine,
        local_models_dir=str(directory),
        cohere_variant=cfg.cohere_variant, cohere_transcript_mode=cfg.cohere_transcript_mode,
        cohere_model_dir=cfg.cohere_model_dir,
    )
    try:
        return run_transcription(**options)
    except MissingModels as exc:
        if not (engine == ASR_ENGINE_COHERE and args.download and len(exc.event) == 3
                and (reason := exc.event[2].get("cohere_error"))):
            raise
        progress(0, f"Cohere failed to load: {reason}. Preparing Whisper.")
        try:
            _prepare_models(model, ASR_ENGINE_WHISPER, directory, False, True, progress, cancelled)
            return run_transcription(**{**options, "asr_engine": ASR_ENGINE_WHISPER})
        except TranscriptionFailed as fallback:
            message = str(fallback)
            if not isinstance(fallback, MissingModels) and len(fallback.event) == 3:
                from core.i18n import tr

                message = tr(fallback.event[1], **fallback.event[2])
            raise type(fallback)((fallback.event[0], f"Cohere failed to load: {reason}. {message}")) from fallback


def _prepare_auto_engine(
    model: str, language: str, directory: Path, download: bool, progress: Progress, cancelled: Cancelled,
) -> str:
    """Models for auto mode: GigaAM v4 for Russian, Whisper for detection and the rest.

    Returns the engine whose models the caller still has to prepare.
    """
    lang = language.strip().lower()
    if lang not in ("auto", "ru"):
        return ASR_ENGINE_WHISPER
    if not has_local_model("", asr_engine=ASR_ENGINE_GIGAAM_V4, models_dir=directory):
        if download:
            _prepare_models("", ASR_ENGINE_GIGAAM_V4, directory, False, True, progress, cancelled)
        else:
            progress(0, "GigaAM v4 is not downloaded: Russian goes to Whisper (add --download to fetch it)")
            return ASR_ENGINE_WHISPER
    # An explicit "ru" needs only GigaAM; "auto" also needs Whisper to detect.
    return ASR_ENGINE_GIGAAM_V4 if lang == "ru" else ASR_ENGINE_WHISPER


def _inventory(cfg: Config) -> dict[str, Any]:
    from core.model_manifest import MANIFEST
    from core.paths import models_dir
    from diarizer import MODEL_KEYS, missing_models

    directory = models_dir()
    names = {entry.filename[5:-4] for key, entry in MANIFEST.items() if key.startswith("whisper-")}
    names.update(path.name[5:-4] for path in directory.glob("ggml-*.bin"))
    names.add(cfg.default_model)
    speaker_missing = missing_models(directory)
    return {
        "models_dir": str(directory),
        "configured": {"engine": _configured_engine(cfg), "model": cfg.default_model},
        "engines": {
            ASR_ENGINE_WHISPER: {
                "dependency_available": _module_available("pywhispercpp"),
                "models": {name: has_local_model(name, models_dir=directory) for name in sorted(names)},
            },
            ASR_ENGINE_GIGAAM_V4: {
                "dependency_available": _module_available("onnxruntime"),
                "models": {"gigaam-v4-e2e-rnnt": has_local_model(
                    "", asr_engine=ASR_ENGINE_GIGAAM_V4, models_dir=directory,
                )},
            },
            ASR_ENGINE_COHERE: {
                "dependency_available": cohere_preflight_notice("auto", False) is None,
                "models": {
                    variant: has_local_model(
                        "", asr_engine=ASR_ENGINE_COHERE, models_dir=directory, cohere_variant=variant,
                        cohere_model_dir=cfg.cohere_model_dir if variant == cfg.cohere_variant else "",
                    )
                    for variant in COHERE_BUNDLE_KEYS
                },
            },
            "diarization": {
                "dependency_available": _module_available("sherpa_onnx"),
                "models": {key: key not in speaker_missing for key in MODEL_KEYS},
            },
        },
    }


def _doctor(report: dict[str, Any], cfg: Config) -> int:
    from core.lm_client import LMStudioClient

    try:
        reachable, detail = LMStudioClient(cfg.lm_studio_url).probe()
    except (ValueError, TypeError, AttributeError) as exc:
        reachable, detail = False, str(exc)
    report["lm_studio"] = {"reachable": reachable, "model": detail or None} if reachable else {
        "reachable": False, "error": detail,
    }
    engines = report["engines"]
    engine = _configured_engine(cfg)
    if engine == ASR_ENGINE_AUTO:
        # Whisper is required (detection, other languages); GigaAM is optional.
        engine = ASR_ENGINE_WHISPER
    selected = engines[engine]
    speakers = engines["diarization"]
    model = {ASR_ENGINE_COHERE: cfg.cohere_variant, ASR_ENGINE_GIGAAM_V4: GIGAAM_V4_MODEL_ID}.get(
        engine, cfg.default_model,
    )
    if (not selected["models"].get(model)
            or (cfg.diarization_enabled and not all(speakers["models"].values()))):
        return 3
    if not selected["dependency_available"] or (cfg.diarization_enabled and not speakers["dependency_available"]):
        return 4
    return 0 if reachable else 5


def _result_json(path: Path, result: TranscriptionResult) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema": SCHEMA, "input": str(path.resolve()), "duration": result.duration,
        "language": result.language, "engine": result.engine or None, "model": result.model or None,
        "segments": [
            {"start": seg.start, "end": seg.end, "text": seg.text.strip(),
             **({"speaker": result.speaker_label(seg.speaker)} if seg.speaker else {})}
            for seg in result.segments
        ],
        "text": result.full_text, "steps": {}, "timings": dict(result.stage_seconds), "version": __version__,
    }
    if any(seg.speaker for seg in result.segments) or "diarization" in result.stage_seconds:
        payload["speakers"] = list(dict.fromkeys(
            result.speaker_label(seg.speaker) for seg in result.segments if seg.speaker
        ))
    return payload


def _read_transcript(path: Path, default_language: str) -> TranscriptionResult:
    raw = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() != ".json" and not raw.lstrip().startswith("{"):
        data: dict[str, Any] = {"text": raw}
    else:
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("schema") not in (None, SCHEMA):
            raise ValueError("expected a Whispered transcript JSON object")
    entries = data.get("segments", [])
    if not isinstance(entries, list):
        raise ValueError("expected a transcript segments array")
    segments = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("text"), str):
            raise ValueError("expected a text string in each segment")
        start, end = float(entry["start"]), float(entry["end"])
        if not math.isfinite(start) or not math.isfinite(end) or not 0 <= start <= end:
            raise ValueError("invalid segment timestamps")
        speaker = entry.get("speaker")
        segments.append(Segment(start, end, entry["text"], speaker if isinstance(speaker, str) else None))
    last_end = max((segment.end for segment in segments), default=0.0)
    duration = float(data.get("duration", last_end))
    if not math.isfinite(duration) or duration < 0:
        raise ValueError("invalid transcript duration")
    if not segments and isinstance(data.get("text"), str):
        segments = [Segment(0.0, duration, data["text"].strip())]
    result = TranscriptionResult(
        segments, data.get("language") or default_language or "auto", duration,
        engine=data.get("engine") or "", model=data.get("model") or "",
    )
    if not isinstance(result.language, str) or not result.full_text.strip():
        raise ValueError("expected a language code and non-empty transcript")
    return result


def _run_llm(
    path: Path, result: TranscriptionResult, names: list[str], cfg: Config,
    progress: Progress, cancelled: Cancelled,
) -> dict[str, Any]:
    from tempfile import TemporaryDirectory

    from application.job_engine import JobEngine, JobRun
    from application.steps import build_job_spec, build_runners, build_step_context, llm_params
    from core.lm_client import LMStudioClient
    from domain.job import StepStatus

    reachable, detail = LMStudioClient(cfg.lm_studio_url).probe()
    check_cancelled(cancelled)
    if not reachable or not detail:
        error = (detail or "LM Studio is unreachable") if not reachable else "LM Studio has no loaded model"
        return {name: {"ok": False, "error": error} for name in names}
    model = detail

    step_names = list(dict.fromkeys("article" if name == "summary" else name for name in names))
    spec = build_job_spec("whispered-cli", step_names)
    run = JobRun(spec)
    params = llm_params(
        cfg, result, profile=None, model=model, book_lm_url=cfg.lm_studio_url, book_model=model,
        yt_language=cfg.yt_language,
    )
    if "summary" in names and "article" not in names:
        params["article_formats"] = ["summary"]

    def step_result(name: str) -> Any:
        outcome = run.outcomes.get(name)
        return outcome.result if outcome is not None and outcome.status == StepStatus.SUCCEEDED else None

    with TemporaryDirectory(prefix="whispered-llm-") as directory:
        context = build_step_context(
            str(path.resolve()), result, None, out_dir=Path(directory), params=params,
            get_result=step_result, is_cancelled=cancelled,
        )
        runners = build_runners(context, step_names, progress_factory=lambda _: progress)
        JobEngine().run(spec, runners, run_state=run)
    check_cancelled(cancelled)

    outputs = {}
    for name in names:
        outcome = run.outcomes["article" if name == "summary" else name]
        value: Any = outcome.result
        if outcome.status != StepStatus.SUCCEEDED:
            outputs[name] = {"ok": False, "error": outcome.error or "A prerequisite step failed"}
        elif name == "clean":
            fallback = value.cleaned.fallback_chunks + value.coherent.fallback_chunks
            outputs[name] = {"ok": True, "text": value.coherent.text}
            if fallback:
                outputs[name].update(ok=False, error="LM Studio did not complete every cleaning chunk")
        elif name in ("article", "summary"):
            articles = {item.format.value: {"title": item.title, "content": item.content}
                        for item in value.articles}
            outputs[name] = (
                {"ok": True, "text": articles["summary"]["content"]} if name == "summary"
                else {"ok": True, "data": articles}
            )
        elif name == "book":
            outputs[name] = {"ok": True, "text": value.final_text}
        else:
            outputs[name] = {"ok": True, "data": value}
    return outputs


def _render_srt(result: TranscriptionResult) -> str:
    cues = []
    for index, segment in enumerate(result.segments, 1):
        start, end = map(format_timestamp_srt, (segment.start, segment.end))
        speaker = result.speaker_label(segment.speaker)
        prefix = f"{speaker}: " if speaker else ""
        cues.append(f"{index}\n{start} --> {end}\n{prefix}{segment.text.strip()}\n\n")
    return "".join(cues)


def _emit(text: str, out: Path | None = None) -> None:
    if out is None:
        sys.stdout.write(text)
        sys.stdout.flush()
        return

    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=out.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(text)
        temporary.replace(out)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _emit_json(payload: dict[str, Any], out: Path | None = None) -> None:
    _emit(json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2) + "\n", out)


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "transcribe" and args.llm_steps and args.format != "json":
        parser.error("--llm-steps requires --format json")
    if args.command in {"transcribe", "clean"} and args.out is not None:
        if args.out.resolve() == args.file.resolve() or (
            args.out.exists() and args.file.exists() and args.out.samefile(args.file)
        ):
            parser.error("--out must differ from the input file")

    received_signal = 0

    def handle_signal(signum: int, _frame: Any) -> None:
        nonlocal received_signal
        received_signal = signum

    def cancelled() -> bool:
        return bool(received_signal)

    def progress(percent: int, message: str) -> None:
        if not args.quiet:
            print(f"{percent:3}% {message}", file=sys.stderr)

    handlers = {sig: signal.signal(sig, handle_signal) for sig in (signal.SIGINT, signal.SIGTERM)}
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    try:
        from config import get_config
        from core.i18n import load_locale

        load_locale("en")
        cfg = get_config()
        if args.command in ("models", "doctor"):
            inventory = _inventory(cfg)
            status = _doctor(inventory, cfg) if args.command == "doctor" else 0
            check_cancelled(cancelled)
            _emit_json(inventory)
            return status

        started = time.monotonic()
        if args.command == "transcribe":
            if not args.file.is_file():
                raise FileNotFoundError(f"Input file not found: {args.file}")
            result = _transcribe(args, cfg, progress, cancelled)
            names = args.llm_steps
        else:
            try:
                result = _read_transcript(args.file, cfg.default_language)
            except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
                print(f"whispered: {exc}", file=sys.stderr)
                return 2
            names = list(dict.fromkeys(["clean", *args.llm_steps]))
        check_cancelled(cancelled)
        fmt = getattr(args, "format", "json")
        if fmt != "json":
            output = _render_srt(result) if fmt == "srt" else result.full_text + "\n"
            _emit(output, args.out)
            return 0

        payload = _result_json(args.file, result)
        if names:
            llm_started = time.monotonic()
            try:
                payload["steps"] = _run_llm(args.file, result, names, cfg, progress, cancelled)
            except OperationCancelled:
                raise
            except Exception as exc:
                payload["steps"] = {name: {"ok": False, "error": str(exc)} for name in names}
            payload["timings"]["llm"] = time.monotonic() - llm_started
        failures = [f"{name}: {step['error']}" for name, step in payload["steps"].items() if not step["ok"]]
        if failures:
            payload["llm_error"] = "; ".join(failures)
            print(f"whispered: {payload['llm_error']}", file=sys.stderr)
        payload["timings"]["total"] = time.monotonic() - started
        check_cancelled(cancelled)
        _emit_json(payload, args.out)
        return 5 if failures else 0
    except MissingModels as exc:
        if not cancelled():
            print(f"whispered: {exc}", file=sys.stderr)
            return 3
    except OperationCancelled:
        pass
    except Exception as exc:
        if not cancelled():
            if isinstance(exc, TranscriptionFailed) and len(exc.event) == 3:
                from core.i18n import tr

                message = tr(exc.event[1], **exc.event[2])
            else:
                message = str(exc)
            print(f"whispered: {message}", file=sys.stderr)
            return 4
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
    print("whispered: Cancelled", file=sys.stderr)
    return 128 + (received_signal or signal.SIGINT)


if __name__ == "__main__":
    if isinstance(sys.stdout, TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
