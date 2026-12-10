"""Step registry: what running a named step actually means.

``application/job_engine.py`` already knows how to run a ``JobSpec``'s
steps in dependency order, with per-resource concurrency limits and
cache-skip (see its docstring) — what it doesn't know is what "run the
youtube_package step" or "run the cover step" actually calls. That's this
module (see docs/UI_REDESIGN_PLAN_2026-09.ru.md, B0).

``domain.job.StepSpec.StepRunner`` takes no arguments, because
``JobEngine`` builds the whole ``runners`` dict once, up front, before any
step has resolved. ``make_runner(context)`` is called at that same time
and closes over a ``StepContext`` built for this one job run; the zero-arg
closure it returns is what actually executes later, once the step's
dependencies have succeeded.

Deliberately does not rewrite any of the engines it wraps —
``ArticleGenerator``, ``TextProcessor``, ``BookPipeline``,
``core.insights.generate_insight``, and the cover renderer are called
exactly as they already are. Migrating each UI panel onto these steps
(dropping its own trigger button/progress bar/worker) is Track B's B5
phase, one generator per commit — this module is what B5 points those
panels at.

Every step writes its output to a **deterministic** path under
``StepContext.artifact_dir`` (``clean.md``, ``articles.json``, ...),
independent of generated content (an LLM-produced article title, for
instance). The interactive per-panel "Export" actions elsewhere in the
app use their own versioned/title-derived filenames and are untouched —
those are a human choosing where their file goes; a job step needs a
name it can predict *before* running, so ``make_artifact()`` can describe
what a cache-valid rerun would look like.
"""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Optional

from domain.artifact_provenance import (
    source_fingerprint,
    transcript_revision as _transcript_revision,
)
from core.logger import get_logger
from core.glossary import recipe_glossary_lines
from core.prompts import prompt_version
from application.job_engine import JobRun
from domain.artifact import Artifact
from domain.cancellation import check_cancelled
from domain.job import JobSpec, StepSpec, StepStatus
from domain.recipe import CLOUD_CAPABLE_STEPS, effective_provider
from domain.transcription import TranscriptionResult

if TYPE_CHECKING:
    from application.style_examples import StyleExamples
    from article_generator import ArticleFormat

logger = get_logger(__name__)

StepRunner = Callable[[], object]


@dataclass(frozen=True)
class StepContext:
    """Everything a step's runner/artifact-factory needs, gathered once
    before a job starts. Qt-free — no PyQt import, no widget reference
    (see AGENTS.md's layer rules).

    ``params`` carries recipe- and run-level configuration a step's
    runner pulls specific keys from (documented per step below): ``lm_url``,
    ``provider`` (YouTube-only ``core.ai_provider.ProviderSettings`` or ``None``),
    ``model`` (LM Studio's loaded model name, when known —
    cloud providers carry their own on ``provider.model``), ``language``,
    and step-specific options (``use_ai``, ``article_formats``,
    ``do_unwrap``/``do_custom``/``custom_prompt_path``, cover
    ``layout``/``variant``/``slots``/``template``).

    ``get_result`` looks up an already-finished dependency's return value
    by step name (e.g. the ``article`` step reading ``clean``'s output) —
    it's a callable rather than a plain dict because it's bound to the
    live ``JobRun`` being executed (see ``ui/job_runner.py``,
    Track B's B1), which only has entries for steps that have resolved
    *so far* at the time this step's runner actually calls it.
    """

    source_path: str
    result: TranscriptionResult
    record_id: "str | int"
    artifact_dir: Path
    params: dict = field(default_factory=dict)
    get_result: Callable[[str], Any] = field(default=lambda name: None)
    on_progress: Optional[Callable[[int, str], None]] = None
    is_cancelled: Callable[[], bool] = field(default=lambda: False)

    def source_hash(self) -> str:
        return source_fingerprint(self.source_path)

    def revision(self) -> str:
        return _transcript_revision(
            self.result.segments, self.result.language, self.result.speaker_names,
        )

    def record_id_str(self) -> str:
        return str(self.record_id) if self.record_id is not None else "unsaved"


@dataclass(frozen=True)
class StepDefinition:
    """One entry in the step registry.

    ``load_artifact`` is ``make_artifact``'s inverse: given the same
    context, read back whatever ``make_artifact()``'s path already holds
    and reconstruct the value the runner would have returned. It exists
    because a cache-skip (``JobEngine`` resolving a step SKIPPED via
    ``build_cache_checks()``) never calls the runner at all, so
    ``StepOutcome.result`` is ``None`` — nothing populates the tab that
    shows this step's output, and nothing a later step's ``get_result()``
    reads back is there either. Returns ``None`` when there's nothing on
    disk (including transcribe/diarize, whose ``make_artifact`` also
    returns ``None`` — they're never cache-checked in the first place).
    """

    name: str
    label_key: str            # i18n key, not display text
    resource: str              # "default" | "local_llm" | "ffmpeg"
    depends_on: tuple
    viewer: str                 # which panel shows this step's result
    make_runner: Callable[[StepContext], StepRunner]
    make_artifact: Callable[[StepContext], Optional[Artifact]]
    load_artifact: Callable[[StepContext], Optional[Any]]


# ------------------------------------------------------------------ helpers

def _composite_prompt_version(*names: str) -> str:
    """Combine multiple prompt files' versions into one.

    A step that reads more than one ``prompts/*.md`` file (e.g. ``clean``
    uses both ``cleaning.md`` and ``coherence.md``) must invalidate its
    cache if *either* changes.
    """
    joined = "|".join(prompt_version(name) for name in names)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def _provider_label(context: StepContext, step: str = "youtube_package") -> str:
    provider = context.params.get("provider")
    return effective_provider(step, getattr(provider, "kind", None))


def _model_label(context: StepContext, step: str = "youtube_package") -> str:
    provider = context.params.get("provider")
    provider_model = (
        getattr(provider, "model", "")
        if provider is not None and step in CLOUD_CAPABLE_STEPS else ""
    )
    if provider_model:
        return str(provider_model)
    return str(
        context.params.get("_bound_models", {}).get(step)
        or (context.params.get("book_model", context.params.get("model", ""))
            if step == "book" else context.params.get("model", "")) or ""
    )


def _bind_model(context: StepContext, step: str) -> None:
    """Resolve auto-selected models on a worker, then pin that run to it."""
    if (step == "cover" or _provider_label(context, step) != "lmstudio"
            or (step == "clean" and not context.params.get("use_ai", True))):
        return
    models = context.params.setdefault("_bound_models", {})
    if step in models:
        return
    model = _model_label(context, step)
    if not model:
        from core.lm_client import LMStudioClient

        url = context.params.get("book_lm_url" if step == "book" else "lm_url")
        client = LMStudioClient(url) if url else LMStudioClient()
        model = client.get_loaded_model(timeout=2) or ""
    models[step] = model


def _input_text(context: StepContext) -> str:
    cleaned = context.get_result("clean")
    return cleaned.coherent.text if cleaned is not None else context.result.full_text


def _generation_key(context: StepContext, step: str, version: str) -> str:
    """Hash only result-affecting settings; never persist credentials."""
    provider = context.params.get("provider") if step == "youtube_package" else None
    params = context.params
    inputs: dict[str, Any] = {
        "version": version,
        "endpoint": (getattr(provider, "base_url", "") if provider else
                     params.get("book_lm_url" if step == "book" else "lm_url")
                     or "http://localhost:1234/v1").rstrip("/"),
    }
    if step == "clean":
        inputs["use_ai"] = bool(params.get("use_ai", True))
    elif step in ("article", "book"):
        inputs["upstream"] = hashlib.sha256(_input_text(context).encode("utf-8")).hexdigest()
        if step == "article":
            inputs["formats"] = [fmt.value for fmt in _article_formats(context)]
        else:
            inputs.update({
                "unwrap": bool(params.get("do_unwrap", True)),
                "custom": bool(params.get("do_custom", False)),
                "temperature": params.get("book_temperature", 0.3),
            })
            if inputs["custom"]:
                custom = str(params.get("custom_prompt_path") or "")
                try:
                    inputs["custom_prompt"] = Path(custom).read_text(encoding="utf-8")
                except OSError:
                    inputs["custom_prompt"] = {"missing": custom}
    elif step in ("insights", "youtube_package"):
        inputs["context_chars"] = params.get("insights_context_chars", 48000)
    if step in ("clean", "insights", "youtube_package") and _provider_label(context, step) == "lmstudio":
        terms = recipe_glossary_lines(params.get("recipe_terms"))
        if terms:
            inputs["recipe_terms"] = terms
    return "v2:" + hashlib.sha256(
        json.dumps(inputs, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _read_json(path: Path) -> Optional[Any]:
    """The read side of ``_commit_json`` — used by ``load_artifact``
    implementations. ``None`` (not an exception) for a missing or
    corrupt file: a stale cache-check race (the file existed when
    ``is_cache_valid()`` ran, gone or mid-write by the time this reads
    it) must read as "nothing to load", the same as no cache hit at
    all, not crash a step that JobEngine already resolved SKIPPED."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _commit_text(context: StepContext, artifact: Artifact, text: str) -> None:
    """Commit only complete, non-cancelled output and its provenance."""
    from infrastructure.persistence import artifact_store

    artifact_store.write_text(artifact, text, is_cancelled=context.is_cancelled)


def _commit_json(context: StepContext, artifact: Artifact, data: Any) -> None:
    _commit_text(context, artifact, json.dumps(data, ensure_ascii=False, indent=2))


# ------------------------------------------------------------- search text (B7)
#
# Flat, searchable text extracted from a generated material so it shows up
# in "search across materials" (docs/IMPROVEMENT_PLAN_2026-08.ru.md, B7),
# alongside transcripts_fts. Only the four LLM-generated content types are
# indexed — "cover" is an image and "clean"/"transcribe"/"diarize" aren't
# materials distinct from the transcript itself.

# Values match STEP_ARTIFACT_TYPES below (article,
# insights, book map onto their own step name; the youtube_package step
# maps to the shorter "youtube") — artifact_texts.type has to agree with
# HistoryRecord.artifacts so reindex_artifacts() and the tab-routing
# reverse lookup both key off the same strings.
_ARTIFACT_TEXT_TYPES = ("article", "insights", "youtube", "book")


def _extract_article_text(payload: dict) -> str:
    """Article bodies (plan item 2: "article: тела статей") — title plus
    content of every generated format, concatenated."""
    parts = []
    for data in payload.values():
        if not isinstance(data, dict):
            continue
        title = str(data.get("title", "")).strip()
        content = str(data.get("content", "")).strip()
        if title:
            parts.append(title)
        if content:
            parts.append(content)
    return "\n\n".join(parts)


def _flatten_insight_strings(payload: dict) -> str:
    """Every string value inside an insights/youtube_package payload
    (plan item 2: "insights: заголовки глав и пункты"), flattened into one
    searchable blob. Item shape varies by insight type and prompt version,
    so this walks whatever JSON came back rather than assuming specific
    keys — robust to a prompt's fields changing without this needing an
    update too."""
    parts: list[str] = []

    def _walk(value: Any) -> None:
        if isinstance(value, str):
            if value.strip():
                parts.append(value)
        elif isinstance(value, dict):
            for v in value.values():
                _walk(v)
        elif isinstance(value, list):
            for v in value:
                _walk(v)

    _walk(payload)
    return "\n".join(parts)


def _index_artifact_text(context: StepContext, artifact_type: str, path: Path, text: str) -> None:
    """Best-effort: extract+store searchable text for one generated
    material (B7). Never turn a successful step into a reported failure
    over an indexing problem (best effort for the search index) — and
    never index a run whose result hasn't been saved to history yet
    (record_id is the "unsaved" placeholder, not a real row to attach
    artifact_texts to)."""
    record_id = context.record_id
    if not isinstance(record_id, int):
        return
    try:
        from core.history import get_history_store

        get_history_store().set_artifact_text(record_id, artifact_type, str(path), text)
    except Exception as exc:  # noqa: BLE001 - deliberately broad, see docstring
        from core.logger import get_logger

        get_logger(__name__).warning(
            "Failed to index %s text for record %s: %s", artifact_type, record_id, exc,
        )


# ---------------------------------------------------------------- transcribe

def _transcribe_runner(context: StepContext) -> StepRunner:
    def run() -> TranscriptionResult:
        # Transcription runs before a job starts — by the time a
        # transcribe step would actually resolve, its result is already
        # sitting on context.result, and the caller (application/
        # job_runner.py, B1) has normally already marked it SKIPPED via a
        # cache hit against the history record itself (see
        # docs/UI_REDESIGN_PLAN_2026-09.ru.md, B7 — Live capture skips
        # this step the same way). This is a defensive pass-through for
        # the case nothing pre-seeded it, not a re-transcription.
        return context.result

    return run


def _transcribe_artifact(context: StepContext) -> Optional[Artifact]:
    # The transcript's home is the history DB record, not a generated
    # file this registry tracks — nothing to cache-check here.
    return None


def _transcribe_load(context: StepContext) -> Optional[Any]:
    # Never cache-checked (make_artifact returns None above), so this is
    # never actually called by a SKIPPED outcome — present for registry
    # uniformity, not because a real caller needs it.
    return None


# ---------------------------------------------------------------- diarize

def has_speakers(result: TranscriptionResult) -> bool:
    """True when any segment of *result* already carries a speaker."""
    return any(seg.speaker for seg in result.segments)


SPEAKERS_JSON = "transcript.speakers.json"
SPEAKERS_MD = "transcript.speakers.md"


def _write_speaker_transcript(context: StepContext, result: TranscriptionResult) -> None:
    """Best-effort: save the speaker-labelled transcript next to the record's
    other generated files (``transcript.speakers.json``/``.md``), so an
    external consumer — e.g. a knowledge base fed from the artifact folder —
    can pick it up without the app. A failed write never fails the step."""
    if not has_speakers(result):
        return
    try:
        from exporters import export_json, export_md

        context.artifact_dir.mkdir(parents=True, exist_ok=True)
        export_json(result, str(context.artifact_dir / SPEAKERS_JSON))
        export_md(result, str(context.artifact_dir / SPEAKERS_MD))
    except Exception as exc:  # noqa: BLE001 - see docstring
        from core.logger import get_logger

        get_logger(__name__).warning("Failed to save the speaker transcript: %s", exc)


def _diarize_runner(context: StepContext) -> StepRunner:
    """Label an existing transcript's segments with speakers and save the
    labelled transcript to the record's artifact folder.

    A transcript that already has speakers (the transcription pass ran the
    diarizer itself, see ``transcriber.py``) is returned unchanged. Otherwise
    the source media is diarized and a *copy* of the result comes back with
    ``assign_speakers`` applied — ``speaker_names`` (the user's renames)
    carried over. Needs the source media: a missing file fails the step.
    """
    def run() -> TranscriptionResult:
        if has_speakers(context.result):
            _write_speaker_transcript(context, context.result)
            return context.result
        source = context.source_path
        if not source or not Path(source).is_file():
            raise FileNotFoundError(
                f"Speaker detection needs the source audio, which is missing: {source or '(none)'}"
            )
        from config import get_config
        from core.asr_engines import ASR_ENGINE_COHERE, BACKEND_COHERE_MLX
        from core.paths import models_dir
        from core.transcribe_pipeline import COHERE_SPEAKER_MODELS_SKIPPED
        from diarizer import DiarizationCancelled, Diarizer, _LocalDiarizer
        from domain.diarization import assign_speakers

        local_only = (context.result.engine == BACKEND_COHERE_MLX
                      or context.params.get("file_asr_engine") == ASR_ENGINE_COHERE)
        diarizer = _LocalDiarizer(models_dir()) if local_only else Diarizer()
        if not diarizer.is_available():
            raise RuntimeError("Speaker detection is not available: sherpa-onnx is not installed")
        try:
            diarization = diarizer.diarize(
                source,
                num_speakers=get_config().default_num_speakers,
                on_progress=context.on_progress,
                is_cancelled=context.is_cancelled,
            )
        except DiarizationCancelled:
            raise RuntimeError("Speaker detection was cancelled") from None
        except FileNotFoundError:
            if not local_only:
                raise
            if context.on_progress:
                context.on_progress(100, COHERE_SPEAKER_MODELS_SKIPPED)
            return context.result
        result = copy.deepcopy(context.result)
        assign_speakers(result.segments, diarization)
        _write_speaker_transcript(context, result)
        return result

    return run


def _diarize_artifact(context: StepContext) -> Optional[Artifact]:
    return None


def _diarize_load(context: StepContext) -> Optional[Any]:
    return None


# ---------------------------------------------------------------- clean

def _clean_runner(context: StepContext) -> StepRunner:
    def run():
        from text_processor import TextProcessor
        from infrastructure.persistence import artifact_store

        check_cancelled(context.is_cancelled)
        artifact = _clean_artifact(context)
        lm_url = context.params.get("lm_url")
        language = context.result.language
        processor = (
            TextProcessor(lm_url, language=language) if lm_url else TextProcessor(language=language)
        )
        processor.lm_client.is_cancelled = context.is_cancelled
        processor.lm_client._model = _model_label(context, "clean")
        processor.recipe_terms = recipe_glossary_lines(context.params.get("recipe_terms"))
        use_ai = bool(context.params.get("use_ai", True))
        checkpoints: set[Path] = set()
        if use_ai and artifact.model:
            # An explicit regeneration of a complete artifact starts afresh.
            if not artifact_store.is_cache_valid(artifact.path, artifact):
                processor.checkpoint = _clean_checkpoint(context, artifact, checkpoints)
        result = processor.process(
            context.result.full_text, use_ai=use_ai, on_progress=context.on_progress,
        )
        fallback_chunks = result.cleaned.fallback_chunks + result.coherent.fallback_chunks
        ai_chunks = result.cleaned.ai_chunks + result.coherent.ai_chunks
        if fallback_chunks:
            artifact = replace(
                artifact,
                provider="mixed" if ai_chunks else "rules",
                model=artifact.model if ai_chunks else "",
                extra={"fallback_chunks": fallback_chunks, "cacheable": not use_ai},
            )
        _commit_text(context, artifact, result.coherent.text)
        if not fallback_chunks and checkpoints:
            for path in checkpoints:
                try:
                    artifact_store.manifest_path_for(path).unlink(missing_ok=True)
                    path.unlink(missing_ok=True)
                except OSError:
                    logger.debug("Could not remove a completed cleaning checkpoint")
        return result

    return run


def _clean_checkpoint(
    context: StepContext, artifact: Artifact, checkpoints: set[Path],
) -> Callable[[str, Callable[[], Optional[str]]], Optional[str]]:
    from infrastructure.persistence import artifact_store

    scope = json.dumps(artifact.cache_key(), ensure_ascii=False)

    def checkpoint(prompt: str, generate: Callable[[], Optional[str]]) -> Optional[str]:
        check_cancelled(context.is_cancelled)
        key = hashlib.sha256(f"{scope}\0{prompt}".encode("utf-8")).hexdigest()
        path = context.artifact_dir / ".clean-chunks" / f"{key}.md"
        chunk = replace(artifact, path=str(path), type="cleaned_chunk", prompt_version=key)
        if artifact_store.is_cache_valid(path, chunk):
            saved = _read_text(path)
            if saved is not None:
                checkpoints.add(path)
                return saved
        text = generate()
        if text is not None:
            _commit_text(context, chunk, text)
            checkpoints.add(path)
        return text

    return checkpoint


# Bumped when text_processor changes what the same prompts produce, so a
# clean.md made by the older pipeline is redone (v2: chunks no longer
# overlap, paragraphs are organized per chunk instead of timing out;
# v3: the AI clean answers instead of thinking until max_tokens, and
# paragraphs it already wrote are kept rather than rewritten; v4: 4000-
# character chunks and a Russian prompt for Russian speech).
_CLEAN_PIPELINE_VERSION = 5


def _clean_artifact(context: StepContext) -> Artifact:
    use_ai = bool(context.params.get("use_ai", True))
    return Artifact(
        record_id=context.record_id_str(),
        source_hash=context.source_hash(),
        source_path=context.source_path,
        transcript_revision=context.revision(),
        type="cleaned_text",
        path=str(context.artifact_dir / "clean.md"),
        provider=_provider_label(context, "clean") if use_ai else "rules",
        model=_model_label(context, "clean") if use_ai else "",
        prompt_version=_generation_key(context, "clean", f"{_composite_prompt_version('cleaning', 'cleaning_ru', 'coherence', 'glossary')}+{_CLEAN_PIPELINE_VERSION}"),
    )


def _clean_load(context: StepContext) -> Optional[Any]:
    """Rebuild a real ``text_processor.ProcessingResult`` from
    ``clean.md``.

    ``clean.md`` only ever held ``result.coherent.text`` — the removed-
    filler/sentences-fixed counts were never written anywhere, so a cache
    hit reports them as 0 rather than guessing (the same honest-zero
    already used below for a cached ``book`` result, and by the "book"
    branch of ``MainWindow._on_recipe_step_finished`` for the same
    reason). ``ProcessingResult.original`` *is* recoverable, though — the
    pre-clean transcript text is still sitting on ``context.result``.
    """
    text = _read_text(context.artifact_dir / "clean.md")
    if text is None:
        return None
    from text_processor import CleanedText, CoherentText, ProcessingResult

    original = context.result.full_text
    return ProcessingResult(
        original=original,
        cleaned=CleanedText(
            original=original,
            cleaned=text,
            removed_fillers=0,
            sentences_fixed=0,
            paragraphs_created=0,
        ),
        coherent=CoherentText(text=text, paragraphs=text.split("\n\n")),
        processing_time=0.0,
    )


# ---------------------------------------------------------------- article

def _article_formats(context: StepContext) -> "list[ArticleFormat]":
    from article_generator import ArticleFormat

    allowed = {fmt.value: fmt for fmt in ArticleFormat}
    configured = context.params.get("article_formats") or ()
    if not isinstance(configured, (list, tuple)):
        return list(ArticleFormat)
    values = [getattr(fmt, "value", fmt) for fmt in configured]
    return list(dict.fromkeys(allowed[v] for v in values if isinstance(v, str) and v in allowed)) or list(ArticleFormat)


def _article_runner(context: StepContext) -> StepRunner:
    def run():
        from article_generator import ArticleGenerator
        from core.lm_client import LMStudioClient

        check_cancelled(context.is_cancelled)
        text = _input_text(context)
        artifact = _article_artifact(context)

        lm_url = context.params.get("lm_url")
        client = LMStudioClient(lm_url) if lm_url else LMStudioClient()
        client._model = _model_label(context, "article")
        generator = ArticleGenerator(client)
        generator.lm_client.is_cancelled = context.is_cancelled
        formats = _article_formats(context)
        result = generator.generate_all_formats(
            text, formats=formats, on_progress=context.on_progress
        )
        payload = {
            article.format.value: {"title": article.title, "content": article.content}
            for article in result.articles
        }
        articles_path = context.artifact_dir / "articles.json"
        _commit_json(context, artifact, payload)
        _index_artifact_text(context, "article", articles_path, _extract_article_text(payload))
        return result

    return run


_ARTICLE_PROMPT_NAMES = (
    "topic_extraction", "blog_post", "faq", "listicle", "summary", "social",
)


def _article_artifact(context: StepContext) -> Artifact:
    return Artifact(
        record_id=context.record_id_str(),
        source_hash=context.source_hash(),
        source_path=context.source_path,
        transcript_revision=context.revision(),
        type="article",
        path=str(context.artifact_dir / "articles.json"),
        provider=_provider_label(context, "article"),
        model=_model_label(context, "article"),
        prompt_version=_generation_key(context, "article", _composite_prompt_version(*_ARTICLE_PROMPT_NAMES)),
    )


def _article_load(context: StepContext) -> Optional[Any]:
    """Rebuild a real ``article_generator.GenerationResult`` from
    ``articles.json``.

    The payload the runner writes — ``{format.value: {title, content}}``
    — carries everything ``Article`` needs except ``topics`` and
    ``quality_score``; ``word_count`` recomputes itself from ``content``
    in ``Article.__post_init__``. ``ArticleFormatTab.set_article()`` only
    shows the quality score when it's above 0, so leaving it at the
    dataclass default of 0.0 just hides that line rather than showing a
    stale or fabricated number.
    """
    payload = _read_json(context.artifact_dir / "articles.json")
    if not isinstance(payload, dict):
        return None
    from article_generator import Article, ArticleFormat, GenerationResult, TopicAnalysis

    articles = []
    for key, data in payload.items():
        if not isinstance(data, dict):
            continue
        try:
            fmt = ArticleFormat(key)
        except ValueError:
            continue
        articles.append(
            Article(title=str(data.get("title", "")), format=fmt, content=str(data.get("content", "")))
        )
    if not articles:
        return None
    return GenerationResult(
        source_text=context.result.full_text,
        topic_analysis=TopicAnalysis(),
        articles=articles,
    )


# ---------------------------------------------------------------- insights

_INSIGHTS_TYPES = ("chapters", "action_items", "key_moments")


def _insights_runner(context: StepContext) -> StepRunner:
    def run():
        from core.insights import generate_insight

        check_cancelled(context.is_cancelled)
        artifact = _insights_artifact(context)
        lm_url = context.params.get("lm_url", "") or ""
        cache = context.params.get("insights_cache")
        language = context.params.get("language")

        notes = _user_notes(context)
        payload: dict[str, Any] = {}
        for index, insight_type in enumerate(_INSIGHTS_TYPES):
            check_cancelled(context.is_cancelled)
            _report_part(context, index, len(_INSIGHTS_TYPES), insight_type)
            items = generate_insight(
                insight_type, context.result.segments,
                lm_url=lm_url, language=language, cache=cache,
                model=_model_label(context, "insights"),
                max_transcript_chars=context.params.get("insights_context_chars"),
                is_cancelled=context.is_cancelled, notes=notes,
                recipe_terms=recipe_glossary_lines(context.params.get("recipe_terms")),
            )
            if not isinstance(items, list):
                from core.i18n import tr

                raise RuntimeError(tr("llm_invalid_structured_response"))
            payload[insight_type] = items
        insights_path = context.artifact_dir / "insights.json"
        _commit_json(context, artifact, payload)
        _index_artifact_text(context, "insights", insights_path, _flatten_insight_strings(payload))
        return payload

    return run


def _report_part(context: StepContext, index: int, total: int, insight_type: str) -> None:
    """Say which of a step's LLM calls is running ("Titles (2/6)…"): each
    one can take minutes, and a step that reports nothing in between
    looks stuck."""
    if context.on_progress is None:
        return
    from core.i18n import tr

    context.on_progress(
        index * 100 // total,
        tr("progress_insight_part", name=tr(f"progress_insight_{insight_type}"),
           n=index + 1, total=total),
    )


def _user_notes(context: StepContext) -> str:
    """The user's notes for this record (L1), or ""."""
    from application.user_notes import load_notes

    return load_notes(context.artifact_dir)


def _insights_prompt_version(context: StepContext) -> str:
    """Prompt version of the Insights step: its prompts plus, when the
    user has notes, a fingerprint of them — edited notes make the next
    run regenerate instead of reusing the cached result."""
    version = _composite_prompt_version(*_INSIGHTS_TYPES, "glossary", "user_notes")
    notes = _user_notes(context)
    if not notes.strip():
        return version
    from application.user_notes import notes_fingerprint

    return f"{version}+notes:{notes_fingerprint(notes)}"


def _insights_artifact(context: StepContext) -> Artifact:
    return Artifact(
        record_id=context.record_id_str(),
        source_hash=context.source_hash(),
        source_path=context.source_path,
        transcript_revision=context.revision(),
        type="insights",
        path=str(context.artifact_dir / "insights.json"),
        provider=_provider_label(context, "insights"),
        model=_model_label(context, "insights"),
        prompt_version=_generation_key(context, "insights", _insights_prompt_version(context)),
    )


def _insights_load(context: StepContext) -> Optional[Any]:
    # Lossless: insights.json already holds exactly the dict the runner
    # returns and InsightsPanel.set_result() consumes — no reconstruction
    # needed, unlike clean/article/book's richer return types.
    payload = _read_json(context.artifact_dir / "insights.json")
    return payload if isinstance(payload, dict) else None


# ---------------------------------------------------------------- youtube_package

_YOUTUBE_TYPES = (
    "chapters", "yt_titles", "yt_description", "yt_tags", "yt_questions", "yt_hashtags",
)
# Second-pass prompts core.insights runs for some of those types.
_YOUTUBE_REVIEWS = ("yt_titles_review", "yt_description_review")


def _youtube_package_runner(context: StepContext) -> StepRunner:
    def run():
        from core.insights import generate_insight

        check_cancelled(context.is_cancelled)
        artifact = _youtube_package_artifact(context)
        lm_url = context.params.get("lm_url", "") or ""
        provider = context.params.get("provider")
        cache = context.params.get("insights_cache")
        language = _youtube_language(context)
        examples = _style_examples(context).for_insights()

        payload: dict[str, Any] = {}
        for index, insight_type in enumerate(_YOUTUBE_TYPES):
            check_cancelled(context.is_cancelled)
            _report_part(context, index, len(_YOUTUBE_TYPES), insight_type)
            items = generate_insight(
                insight_type, context.result.segments,
                lm_url=lm_url, language=language, provider=provider, cache=cache,
                model=_model_label(context, "youtube_package"),
                max_transcript_chars=context.params.get("insights_context_chars"),
                is_cancelled=context.is_cancelled, style_examples=examples,
                recipe_terms=recipe_glossary_lines(context.params.get("recipe_terms")),
            )
            if not isinstance(items, list):
                from core.i18n import tr

                raise RuntimeError(tr("llm_invalid_structured_response"))
            payload[insight_type] = items
        youtube_path = context.artifact_dir / "youtube_package.json"
        _commit_json(context, artifact, payload)
        _index_artifact_text(context, "youtube", youtube_path, _flatten_insight_strings(payload))
        return payload

    return run


def _youtube_language(context: StepContext) -> Any:
    """Config.yt_language overrides the recording's language for this step
    only; empty means "follow the recording"."""
    return context.params.get("yt_language") or context.params.get("language")


def _style_examples(context: StepContext) -> "StyleExamples":
    """The host's own titles/descriptions from other records, or none when
    ``params["yt_style_examples"]`` (Config.yt_style_examples) is off."""
    from application.style_examples import StyleExamples, collect_style_examples

    if not context.params.get("yt_style_examples"):
        return StyleExamples()
    return collect_style_examples(
        context.artifact_dir.parent, exclude_record_id=context.record_id_str(),
    )


def _youtube_package_prompt_version(context: StepContext) -> str:
    """The prompts' version plus the output language: the package is
    written in that language, so a different one is a different result —
    without this a language change in Settings was answered from cache.
    The host's style examples count too: new ones make the next run
    regenerate."""
    joined = f"{_composite_prompt_version(*_YOUTUBE_TYPES, *_YOUTUBE_REVIEWS, 'glossary')}|lang={_youtube_language(context) or ''}"
    examples = _style_examples(context)
    if examples:
        joined += f"|style={_composite_prompt_version('style_examples')}:{examples.fingerprint()}"
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def _youtube_package_artifact(context: StepContext) -> Artifact:
    return Artifact(
        record_id=context.record_id_str(),
        source_hash=context.source_hash(),
        source_path=context.source_path,
        transcript_revision=context.revision(),
        type="youtube_package",
        path=str(context.artifact_dir / "youtube_package.json"),
        provider=_provider_label(context),
        model=_model_label(context),
        prompt_version=_generation_key(context, "youtube_package", _youtube_package_prompt_version(context)),
    )


def _youtube_package_load(context: StepContext) -> Optional[Any]:
    # Same shape as insights: lossless round-trip, no reconstruction.
    payload = _read_json(context.artifact_dir / "youtube_package.json")
    return payload if isinstance(payload, dict) else None


# ---------------------------------------------------------------- book

def _book_runner(context: StepContext) -> StepRunner:
    def run():
        from book_pipeline import BookPipeline

        check_cancelled(context.is_cancelled)
        pipeline = BookPipeline()
        # Bind the actual client to the same snapshot used by the cache key.
        if hasattr(pipeline, "_client"):
            pipeline._client._model = _model_label(context, "book")
            if context.params.get("book_lm_url"):
                pipeline._client.base_url = context.params["book_lm_url"].rstrip("/")
            pipeline._temperature = context.params.get("book_temperature", pipeline._temperature)
        do_unwrap = bool(context.params.get("do_unwrap", True))
        do_custom = bool(context.params.get("do_custom", False))
        custom_prompt_path = str(context.params.get("custom_prompt_path", "") or "")
        if do_custom and not custom_prompt_path:
            raise ValueError("A custom prompt file is required for the custom book stage")
        artifact = _book_artifact(context)
        book_dir = context.artifact_dir / "book"
        result = pipeline.process(
            _input_text(context),
            context.source_path,
            output_dir=book_dir,
            do_unwrap=do_unwrap,
            do_custom=do_custom,
            custom_prompt_path=custom_prompt_path,
            on_progress=context.on_progress,
            is_cancelled=context.is_cancelled,
            # record_id intentionally omitted: BookPipeline would write its
            # own provenance manifests for each versioned stage file with
            # provider/model/prompt_version left empty (see B0's trap #2 in
            # docs/UI_REDESIGN_PLAN_2026-09.ru.md, §2.4) — this step writes
            # one complete manifest itself, below, for the deterministic
            # wrapper file it controls instead.
        )
        check_cancelled(context.is_cancelled)
        required_stages = ({"unwrap"} if do_unwrap else set()) | ({"custom"} if do_custom else set())
        completed_stages = {stage.stage for stage in result.stages if stage.success}
        if (not result.success or not required_stages or not required_stages.issubset(completed_stages)
                or not result.final_text.strip()):
            errors = "; ".join(stage.error for stage in result.stages if not stage.success)
            raise RuntimeError(errors or "The book pipeline produced no complete result")
        path = context.artifact_dir / "book.md"
        _commit_text(context, artifact, result.final_text)
        _index_artifact_text(context, "book", path, result.final_text)
        return result

    return run


def _book_artifact(context: StepContext) -> Artifact:
    return Artifact(
        record_id=context.record_id_str(),
        source_hash=context.source_hash(),
        source_path=context.source_path,
        transcript_revision=context.revision(),
        type="book",
        path=str(context.artifact_dir / "book.md"),
        provider=_provider_label(context, "book"),
        model=_model_label(context, "book"),
        prompt_version=_generation_key(context, "book", prompt_version("расшивка")),
    )


def _book_load(context: StepContext) -> Optional[Any]:
    """Rebuild a real ``book_pipeline.BookResult`` from ``book.md``.

    ``BookResult.final_text`` is a computed property reading the last
    successful stage, not a settable field — wrapping the saved text in
    one synthetic ``BookStageResult`` gives back a genuine ``BookResult``
    whose ``.final_text`` resolves to it, rather than a lookalike object
    the ``isinstance(outcome.result, BookResult)`` check in
    ``MainWindow._on_recipe_step_finished`` would reject.
    """
    text = _read_text(context.artifact_dir / "book.md")
    if text is None:
        return None
    from book_pipeline import BookResult, BookStageResult

    return BookResult(
        source_path=context.source_path,
        stages=[
            BookStageResult(
                stage="cache", output_text=text,
                output_path=str(context.artifact_dir / "book.md"),
            )
        ],
    )


# ---------------------------------------------------------------- cover

# Bumped when the renderer/templates change what the same inputs draw, so
# covers cached by an older version are redrawn (v2: brand-deck palettes,
# leaf sets and box-filling title layout).
_COVER_RENDER_VERSION = 2


def _cover_title(context: StepContext, slots: dict) -> str:
    """The title the cover shows: the one typed in the Cover workspace, else
    the first title the ``youtube_package`` step generated (a recipe started
    on a fresh recording has nothing typed yet)."""
    typed = str(slots.get("title") or "").strip()
    if typed:
        return typed
    from application.youtube_publish import normalize_titles

    package = context.get_result("youtube_package")
    if isinstance(package, dict):
        titles = normalize_titles(package.get("yt_titles"))
        if titles:
            return titles[0]
    return ""


def _cover_inputs(context: StepContext) -> str:
    """Fingerprint of everything a cover is drawn from — template, layout,
    palette, leaves, slot texts, photo files (path, size, mtime) with their
    crop (focal point, zoom — part of the slot value) and size.
    It goes into the artifact's cache key, so a changed title or palette is
    redrawn instead of being answered with the previous ``cover.png``."""
    slots = dict(context.params.get("cover_slots") or {})
    files: dict[str, list[int] | None] = {}
    for name, value in slots.items():
        path = value.get("file") if isinstance(value, dict) else value
        if isinstance(path, str) and path:
            try:
                stat = Path(path).stat()
                files[name] = [stat.st_size, stat.st_mtime_ns]
            except OSError:
                files[name] = None
    inputs = {
        "version": _COVER_RENDER_VERSION,
        "params": {
            key: context.params.get(key)
            for key in (
                "cover_template", "cover_layout", "cover_variant",
                "cover_decor_set", "cover_size",
            )
        },
        "slots": slots,
        "files": files,
    }
    if not str(slots.get("title") or "").strip():
        # The title will come from youtube_package — key on what produced it.
        inputs["title_from"] = _youtube_package_prompt_version(context)
        inputs["generated_title"] = _cover_title(context, slots)
    payload = json.dumps(inputs, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _cover_runner(context: StepContext) -> StepRunner:
    def run():
        # Drawing is Qt (QImage/QPainter), so the UI hands the renderer in
        # (CoverView.render_params(): covers.renderer.render); this layer
        # stays Qt-free (tests/test_layer_imports.py).
        check_cancelled(context.is_cancelled)
        artifact = _cover_artifact(context)
        render = context.params.get("cover_renderer")
        if render is None:
            raise RuntimeError("The cover step needs a renderer in its params ('cover_renderer').")
        from covers.style import pick_style
        from covers.template import load_template

        template_name = str(context.params.get("cover_template", "prosvet_16x9"))
        layout = str(context.params.get("cover_layout", "solo"))
        slots = dict(context.params.get("cover_slots") or {})
        slots["title"] = _cover_title(context, slots)
        size = context.params.get("cover_size", (1280, 720))

        template = load_template(template_name)
        # The Cover workspace passes an already-resolved variant/decor set;
        # without one (or with "auto") pick from the title the same way.
        variant, decor_set = pick_style(
            list(template.variants), list(template.decor_sets),
            variant=str(context.params.get("cover_variant", "auto")),
            decor_set=str(context.params.get("cover_decor_set") or "auto"),
            title=str(slots.get("title") or "").strip()
            or Path(context.source_path or "").stem,
        )
        image, warnings = render(template, layout, variant, slots, size, decor_set)
        _prepare_speaker_photos(context)
        path = context.artifact_dir / "cover.png"
        from infrastructure.persistence import artifact_store

        def write_image(temporary: Path) -> None:
            if not image.save(str(temporary), "PNG"):
                raise RuntimeError(f"Failed to save cover image to {path}")

        artifact_store.commit(artifact, write_image, is_cancelled=context.is_cancelled)
        return {
            "path": str(path), "warnings": warnings,
            "variant": variant, "decor_set": decor_set, "title": slots["title"],
        }

    return run


def _prepare_speaker_photos(context: StepContext) -> None:
    """Have the Cover workspace's speaker photo variants ready
    (covers.speaker_photos) when the recording has a video: a few seconds
    here, so "Photo variants" opens instantly. Kept variants are reused;
    a failure only means the workspace searches when asked."""
    from application.youtube_publish import find_video_source
    from covers.speaker_photos import CANDIDATE_DIR, find_candidates, load_candidates

    video = find_video_source(context.source_path)
    duration = float(getattr(context.result, "duration", 0) or 0)
    if video is None or duration <= 0 or context.is_cancelled():
        return
    out_dir = context.artifact_dir / CANDIDATE_DIR
    if load_candidates(out_dir, video) is not None:
        return
    try:
        find_candidates(video, out_dir, duration=duration, cancel=context.is_cancelled)
    except Exception as exc:  # optional extra: never fail the cover step
        from core.logger import get_logger

        get_logger(__name__).warning("Could not prepare speaker photos for %s: %s", video, exc)


def _cover_artifact(context: StepContext) -> Artifact:
    return Artifact(
        record_id=context.record_id_str(),
        source_hash=context.source_hash(),
        source_path=context.source_path,
        transcript_revision=context.revision(),
        type="cover",
        path=str(context.artifact_dir / "cover.png"),
        provider=_provider_label(context),
        model=_model_label(context),
        prompt_version=f"{prompt_version('thumb_title')}+{_cover_inputs(context)}",
    )


def _cover_load(context: StepContext) -> Optional[Any]:
    # A path, not an object: the PNG bytes are the artifact, unlike every
    # other step here. Render-time warnings aren't recorded anywhere on
    # disk, so a cache hit reports none rather than a stale/fabricated
    # list — same honest-empty posture as the other loaders above.
    path = context.artifact_dir / "cover.png"
    if not path.is_file():
        return None
    return {"path": str(path), "warnings": []}


# ------------------------------------------------------------------ registry

STEP_DEFINITIONS: tuple = (
    StepDefinition(
        name="transcribe",
        label_key="step_transcribe",
        resource="default",
        depends_on=(),
        viewer="transcript",
        make_runner=_transcribe_runner,
        make_artifact=_transcribe_artifact,
        load_artifact=_transcribe_load,
    ),
    StepDefinition(
        name="diarize",
        label_key="step_diarize",
        resource="default",
        depends_on=("transcribe",),
        viewer="transcript",
        make_runner=_diarize_runner,
        make_artifact=_diarize_artifact,
        load_artifact=_diarize_load,
    ),
    StepDefinition(
        name="clean",
        label_key="step_clean",
        resource="local_llm",
        depends_on=("transcribe",),
        viewer="cleaned_text",
        make_runner=_clean_runner,
        make_artifact=_clean_artifact,
        load_artifact=_clean_load,
    ),
    StepDefinition(
        name="article",
        label_key="step_article",
        resource="local_llm",
        depends_on=("clean",),
        viewer="article",
        make_runner=_article_runner,
        make_artifact=_article_artifact,
        load_artifact=_article_load,
    ),
    StepDefinition(
        name="insights",
        label_key="step_insights",
        resource="local_llm",
        depends_on=("transcribe",),
        viewer="insights",
        make_runner=_insights_runner,
        make_artifact=_insights_artifact,
        load_artifact=_insights_load,
    ),
    StepDefinition(
        name="youtube_package",
        label_key="step_youtube_package",
        resource="local_llm",
        depends_on=("transcribe",),
        viewer="youtube",
        make_runner=_youtube_package_runner,
        make_artifact=_youtube_package_artifact,
        load_artifact=_youtube_package_load,
    ),
    StepDefinition(
        name="book",
        label_key="step_book",
        resource="local_llm",
        depends_on=("clean",),
        viewer="book",
        make_runner=_book_runner,
        make_artifact=_book_artifact,
        load_artifact=_book_load,
    ),
    StepDefinition(
        name="cover",
        label_key="step_cover",
        resource="default",
        # youtube_package supplies the title when none was typed; recipes
        # without it drop the edge (see build_job_spec).
        depends_on=("transcribe", "youtube_package"),
        viewer="cover",
        make_runner=_cover_runner,
        make_artifact=_cover_artifact,
        load_artifact=_cover_load,
    ),
)

STEP_REGISTRY: dict = {step.name: step for step in STEP_DEFINITIONS}


def build_job_spec(name: str, step_names: "tuple[str, ...] | list") -> JobSpec:
    """Build a JobSpec for the given step names, pulling each step's
    resource/depends_on from the registry.

    Raises ``KeyError`` for an unknown step name — callers that need to
    tolerate unknown steps (e.g. a user-edited recipe read back from disk,
    see B2) must filter *step_names* against ``STEP_REGISTRY`` themselves
    first.
    """
    steps = tuple(
        StepSpec(
            name=step_name,
            resource=STEP_REGISTRY[step_name].resource,
            depends_on=tuple(
                dep for dep in STEP_REGISTRY[step_name].depends_on if dep in step_names
            ),
        )
        for step_name in step_names
    )
    return JobSpec(name=name, steps=steps)


def build_runners(
    context: StepContext,
    step_names: "tuple[str, ...] | list",
    *,
    progress_factory: "Optional[Callable[[str], Callable[[int, str], None]]]" = None,
) -> dict:
    """Build the ``name -> StepRunner`` mapping ``JobEngine.run()`` needs.

    *progress_factory*, when given, is called once per step name to get
    that step's own ``on_progress`` callback — a fresh :class:`StepContext`
    with it wired in is used for that step's runner instead of *context*
    unchanged. ``ui/job_runner.py`` (Track B, B1) passes its
    ``make_progress_callback`` here so each step's progress reports
    arrive tagged with the right step name, without every step's runner
    otherwise needing to know its own name.
    """
    import dataclasses

    runners = {}
    for name in step_names:
        step_context = context
        if progress_factory is not None:
            step_context = dataclasses.replace(context, on_progress=progress_factory(name))
        runner = STEP_REGISTRY[name].make_runner(step_context)

        def execute(
            name: str = name, runner: StepRunner = runner, step_context: StepContext = step_context,
        ) -> object:
            check_cancelled(step_context.is_cancelled)
            if name not in ("transcribe", "diarize"):
                _bind_model(step_context, name)
            return runner()

        runners[name] = execute
    return runners


def build_cache_checks(context: StepContext, step_names: "tuple[str, ...] | list") -> dict:
    """Cache-check callables for JobEngine.run(), one per step that has a
    real Artifact to check (transcribe/diarize return None — see above —
    and are simply never given an entry, matching JobEngine's contract
    that a missing cache_checks entry means "always run")."""
    from infrastructure.persistence import artifact_store

    checks = {}
    for name in step_names:
        if name in ("transcribe", "diarize"):
            continue

        def check(name: str = name) -> bool:
            check_cancelled(context.is_cancelled)
            _bind_model(context, name)
            # The server may be unavailable or unable to name its model.
            # Unidentified auto models must never reuse another model's work.
            expected = STEP_REGISTRY[name].make_artifact(context)
            if expected is not None and name != "cover" and expected.provider != "rules" and not expected.model:
                return False
            return expected is not None and artifact_store.is_cache_valid(expected.path, expected)

        checks[name] = check
    return checks


def prepare_resumed_run(run: JobRun, context: StepContext) -> None:
    """Keep only completed steps whose saved output still fits this run."""
    from infrastructure.persistence import artifact_store

    names = {step.name for step in run.spec.steps}
    for name in set(run.outcomes) - names:
        run.outcomes.pop(name)
    for name in run.spec.topological_order():
        outcome = run.outcomes.get(name)
        if outcome is None or outcome.status not in (StepStatus.SUCCEEDED, StepStatus.SKIPPED):
            run.reset_step(name)
            continue
        if name == "transcribe":
            outcome.result = context.result
            continue
        if name == "diarize":
            if has_speakers(context.result):
                outcome.result = context.result
            else:
                run.reset_step(name)
            continue
        expected = STEP_REGISTRY[name].make_artifact(context)
        saved = artifact_store.load(expected.path) if expected is not None else None
        if saved and not _model_label(context, name):
            context.params.setdefault("_bound_models", {})[name] = saved.model
        expected = STEP_REGISTRY[name].make_artifact(context)
        if (expected is None or not artifact_store.is_cache_valid(expected.path, expected)
                or load_step_result(context, name) is None):
            context.params.get("_bound_models", {}).pop(name, None)
            run.reset_step(name)


# Step name -> the history artifact type it produces (``HistoryRecord.artifacts``
# and ``artifact_texts.type``). Steps absent here ("clean", "cover", ...) are
# not tracked as a history badge.
STEP_ARTIFACT_TYPES: dict = {
    "article": "article",
    "insights": "insights",
    "youtube_package": "youtube",
    "book": "book",
}


def artifact_types_for_steps(step_names: "Iterable[str]") -> set:
    """History artifact types produced by the given (succeeded) steps."""
    return {STEP_ARTIFACT_TYPES[name] for name in step_names if name in STEP_ARTIFACT_TYPES}


def build_step_context(
    source_path: str,
    result: TranscriptionResult,
    record_id: "str | int | None",
    *,
    artifact_source: Optional[str] = None,
    out_dir: Optional[Path] = None,
    params: Optional[dict] = None,
    get_result: Optional[Callable[[str], Any]] = None,
    is_cancelled: Optional[Callable[[], bool]] = None,
) -> StepContext:
    """The one place a :class:`StepContext` is assembled for a record.

    ``record_id=None`` means an unsaved result (``"unsaved"``).
    ``artifact_source`` names the output folder (defaults to *source_path*);
    ``out_dir`` overrides the folder outright.
    """
    from core.paths import artifact_dir

    rid = record_id if record_id is not None else "unsaved"
    kwargs: dict = {}
    if get_result is not None:
        kwargs["get_result"] = get_result
    if is_cancelled is not None:
        kwargs["is_cancelled"] = is_cancelled
    return StepContext(
        source_path=source_path,
        result=result,
        record_id=rid,
        artifact_dir=out_dir if out_dir is not None else artifact_dir(rid, artifact_source or source_path),
        params=params or {},
        **kwargs,
    )


def llm_params(
    cfg: Any,
    result: Optional[TranscriptionResult] = None,
    *,
    provider: Any = None,
    insights_cache: Any = None,
    profile: Any = "active",
    **extra: Any,
) -> dict:
    """Shared ``StepContext.params`` for LLM-backed steps: LM Studio URL,
    optionally the output language (from *result*), the YouTube language and
    cloud provider (``None`` for LM Studio), and the shared insights cache."""
    params: dict = {
        "lm_url": cfg.lm_studio_url,
        "book_lm_url": cfg.book_lm_url,
        "book_model": cfg.book_model_name,
        "book_temperature": cfg.book_temperature,
        "insights_context_chars": cfg.insights_context_chars,
    }
    # The local AI profile (N05): "active" = the one chosen in settings; a
    # queued file passes the profile it was queued with (or None for the
    # plain settings).
    from application.ai_profiles import active_profile, params_for

    params.update(params_for(active_profile(cfg) if profile == "active" else profile))
    if result is not None:
        from utils import language_name_for_code

        params["language"] = language_name_for_code(result.language)
    if provider is not None:
        params["yt_language"] = cfg.yt_language
        params["yt_style_examples"] = cfg.yt_style_examples
        params["provider"] = None if provider.kind == "lmstudio" else provider
    if insights_cache is not None:
        params["insights_cache"] = insights_cache
    params.update(extra)
    return params


def load_step_result(context: StepContext, name: str) -> Optional[Any]:
    """``STEP_REGISTRY[name].load_artifact(context)``, or ``None`` for an
    unknown step name.

    A SKIPPED outcome (cache-skip: see ``build_cache_checks()`` above)
    never calls the runner, so ``StepOutcome.result`` is ``None`` — this
    is what a caller reaches for instead, both to feed a dependent step's
    ``get_result()`` and to populate the tab this step's own result would
    normally have filled.
    """
    step = STEP_REGISTRY.get(name)
    if step is None:
        return None
    return step.load_artifact(context)


def step_artifact_is_stale(context: StepContext, name: str) -> bool:
    """Whether step *name*'s saved result was made from a different
    transcript revision than *context*'s — the transcript was edited
    since (R1's "made from an older transcript" mark). False when there
    is no saved result or its manifest records no revision."""
    step = STEP_REGISTRY.get(name)
    if step is None:
        return False
    artifact = step.make_artifact(context)
    if artifact is None:
        return False
    from infrastructure.persistence import artifact_store

    saved = artifact_store.load(artifact.path)
    if saved is None or not saved.transcript_revision:
        return False
    return saved.transcript_revision != context.revision()


def manifest_path_for_step(context: StepContext, name: str) -> Optional[Path]:
    """The provenance manifest ``build_cache_checks()`` would read for
    *name*, or ``None`` for an unknown step or one with no real Artifact
    (transcribe/diarize). Deleting this file is what forces a cache-skip
    to actually rerun — see docs/IMPROVEMENT_PLAN_2026-08.ru.md, B1's
    "forced regeneration": ``transcript_revision``/``source_hash``/
    ``prompt_version`` already invalidate the cache on their own when the
    transcript, source file, or prompt changes; wanting a different
    result from the *same* inputs is the one case only a manual action
    can express.
    """
    step = STEP_REGISTRY.get(name)
    if step is None:
        return None
    artifact = step.make_artifact(context)
    if artifact is None:
        return None
    from infrastructure.persistence import artifact_store
    return artifact_store.manifest_path_for(artifact.path)


# ------------------------------------------------------------------ reindex (B7)

_ARTIFACT_TEXT_READERS: "dict[str, Callable[[Path], Optional[str]]]" = {
    "article": lambda d: (
        _extract_article_text(payload)
        if isinstance(payload := _read_json(d / "articles.json"), dict) else None
    ),
    "insights": lambda d: (
        _flatten_insight_strings(payload)
        if isinstance(payload := _read_json(d / "insights.json"), dict) else None
    ),
    "youtube": lambda d: (
        _flatten_insight_strings(payload)
        if isinstance(payload := _read_json(d / "youtube_package.json"), dict) else None
    ),
    "book": lambda d: _read_text(d / "book.md"),
}

_ARTIFACT_TEXT_PATHS: "dict[str, Callable[[Path], Path]]" = {
    "article": lambda d: d / "articles.json",
    "insights": lambda d: d / "insights.json",
    "youtube": lambda d: d / "youtube_package.json",
    "book": lambda d: d / "book.md",
}


def reindex_record(record_id: int, source_path: str, artifact_types: "Iterable[str]") -> int:
    """(Re)index one record's generated materials into ``artifact_texts``;
    returns how many were indexed. A type with no file on disk is skipped."""
    from core.history import get_history_store
    from core.paths import artifact_dir as _artifact_dir_for

    store = get_history_store()
    types = [t for t in artifact_types if t in _ARTIFACT_TEXT_TYPES]
    if not types:
        return 0
    indexed = 0
    adir = _artifact_dir_for(record_id, source_path)
    for artifact_type in types:
        text = _ARTIFACT_TEXT_READERS[artifact_type](adir)
        if not text:
            continue
        path = _ARTIFACT_TEXT_PATHS[artifact_type](adir)
        try:
            store.set_artifact_text(record_id, artifact_type, str(path), text)
            indexed += 1
        except Exception as exc:  # noqa: BLE001 - best-effort, see reindex_artifacts
            from core.logger import get_logger

            get_logger(__name__).warning(
                "Reindex: failed to store %s text for record %s: %s",
                artifact_type, record_id, exc,
            )
    return indexed


def reindex_artifacts(is_cancelled: Optional[Callable[[], bool]] = None) -> int:
    """Rebuild ``artifact_texts`` from whatever's already on disk (B7 plan
    item 6) — a manual action from Settings, not run automatically.
    Useful after upgrading from a build that predates B7 (nothing was
    indexed yet) or after a corrupt index. Returns how many materials
    were (re)indexed; a record whose listed artifact type has no file on
    disk any more is silently skipped.
    """
    from core.history import get_history_store

    store = get_history_store()
    total = 0
    for record in store.list(limit=1_000_000):
        if is_cancelled is not None and is_cancelled():
            break
        total += reindex_record(record.id, record.source_path, record.artifacts or [])
    return total


def step_outcome_result(
    run: Any, name: str, context: Optional[StepContext], expected: "type | tuple[type, ...]",
) -> "tuple[Optional[Any], str]":
    """What a single-step job's finished slot shows: ``(result, "")`` when
    step *name* of *run* succeeded or was cache-skipped (its artifact is
    then loaded through *context*) and the result is an *expected*
    instance, else ``(None, error)``."""
    from domain.job import StepStatus

    outcome = run.outcomes.get(name)
    if outcome is None:
        return None, ""
    if outcome.status not in (StepStatus.SUCCEEDED, StepStatus.SKIPPED):
        return None, outcome.error or ""
    result = outcome.result
    if result is None and outcome.status is StepStatus.SKIPPED and context is not None:
        result = load_step_result(context, name)
    if isinstance(result, expected):
        return result, ""
    return None, outcome.error or ""


@dataclass(frozen=True)
class RunSummary:
    """A finished recipe run as the window reports it."""

    succeeded: frozenset
    had_error: bool
    artifact_types: frozenset


def summarize_run(run: Any) -> RunSummary:
    """Which steps produced something, whether any failed, and the history
    artifact types they amount to."""
    from domain.job import StepStatus

    succeeded = frozenset(
        name for name, outcome in run.outcomes.items()
        if outcome.status in (StepStatus.SUCCEEDED, StepStatus.SKIPPED)
    )
    had_error = any(o.status is StepStatus.FAILED for o in run.outcomes.values())
    return RunSummary(succeeded, had_error, frozenset(artifact_types_for_steps(succeeded)))
