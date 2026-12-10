"""Unit tests for application/steps.py (see
docs/UI_REDESIGN_PLAN_2026-09.ru.md, B0).

Runs under system python with the stubbed PyQt6 (tests/conftest.py) —
every engine call is mocked via monkeypatch, so no real LM Studio, no
real Qt painting, and no real whisper/pyannote involvement.
"""

from __future__ import annotations

import dataclasses
import json
import types
import sys

import pytest

from application.steps import (
    STEP_DEFINITIONS,
    STEP_REGISTRY,
    StepContext,
    build_cache_checks,
    build_job_spec,
    build_runners,
    load_step_result,
    manifest_path_for_step,
)
from application.job_engine import JobEngine
from domain.job import StepStatus
from domain.transcription import Segment, TranscriptionResult


@pytest.fixture(autouse=True)
def _local_client_interface(monkeypatch):
    """Keep this suite runnable without other files installing client stubs."""
    module = types.ModuleType("core.lm_client")

    class Client:
        def __init__(self, *args, **kwargs):
            self._model = ""

        def get_loaded_model(self, timeout=2):
            return "test-model"

    module.LMStudioClient = Client
    module.DEFAULT_LM_STUDIO_URL = "http://localhost:1234/v1"
    monkeypatch.setitem(sys.modules, "core.lm_client", module)


def _result() -> TranscriptionResult:
    return TranscriptionResult(
        segments=[
            Segment(start=0.0, end=2.0, text="Hello world", speaker=None),
            Segment(start=2.0, end=5.0, text="Second segment", speaker=None),
        ],
        language="en",
        duration=5.0,
    )


def _context(tmp_path, **params) -> StepContext:
    return StepContext(
        source_path=str(tmp_path / "source.mp3"),
        result=_result(),
        record_id=1,
        artifact_dir=tmp_path / "artifacts",
        params=params,
    )


# ------------------------------------------------------------------ registry shape

def test_registry_covers_the_first_step_set():
    assert set(STEP_REGISTRY) == {
        "transcribe", "diarize", "clean", "article",
        "insights", "youtube_package", "book", "cover",
    }


def test_dependency_graph_matches_the_plan():
    deps = {step.name: set(step.depends_on) for step in STEP_DEFINITIONS}
    assert deps["transcribe"] == set()
    assert deps["diarize"] == {"transcribe"}
    assert deps["clean"] == {"transcribe"}
    assert deps["article"] == {"clean"}
    assert deps["insights"] == {"transcribe"}
    assert deps["youtube_package"] == {"transcribe"}
    assert deps["book"] == {"clean"}
    # The cover takes its title from youtube_package when none was typed.
    assert deps["cover"] == {"transcribe", "youtube_package"}


@pytest.mark.parametrize(
    "step_names",
    [
        ("transcribe",),
        ("transcribe", "clean"),
        ("transcribe", "clean", "article"),
        ("transcribe", "clean", "youtube_package", "cover"),
        tuple(STEP_REGISTRY),
    ],
)
def test_build_job_spec_gives_a_valid_deterministic_order(step_names):
    spec = build_job_spec("test", step_names)
    order = spec.topological_order()
    assert set(order) == set(step_names)
    # Every dependency precedes its dependent.
    position = {name: i for i, name in enumerate(order)}
    for step in spec.steps:
        for dep in step.depends_on:
            assert position[dep] < position[step.name]
    # Deterministic: running it again gives the same order.
    assert build_job_spec("test", step_names).topological_order() == order


def test_build_job_spec_drops_dependencies_outside_the_requested_subset():
    """article depends on clean, but a caller running article alone
    (clean already satisfied some other way) must not choke on a
    dependency edge to a step that isn't in this JobSpec at all."""
    spec = build_job_spec("test", ("article",))
    assert spec.steps == (spec.steps[0],)
    assert spec.steps[0].depends_on == ()


# ------------------------------------------------------------------ make_artifact

_FILE_PRODUCING_STEPS = [
    name for name in STEP_REGISTRY if name not in ("transcribe", "diarize")
]


@pytest.mark.parametrize("step_name", _FILE_PRODUCING_STEPS)
def test_make_artifact_never_leaves_cache_key_fields_empty(tmp_path, step_name):
    context = _context(tmp_path, provider=None, model="test-model")
    artifact = STEP_REGISTRY[step_name].make_artifact(context)
    assert artifact is not None
    assert artifact.type
    assert artifact.path
    assert artifact.provider, f"{step_name}: provider must not be empty"
    assert artifact.model, f"{step_name}: model must not be empty"
    assert artifact.prompt_version, f"{step_name}: prompt_version must not be empty"


@pytest.mark.parametrize("step_name", ["transcribe", "diarize"])
def test_transcribe_and_diarize_have_no_artifact(tmp_path, step_name):
    context = _context(tmp_path)
    assert STEP_REGISTRY[step_name].make_artifact(context) is None


def test_make_artifact_is_deterministic_given_the_same_context(tmp_path):
    context = _context(tmp_path, provider=None, model="m")
    first = STEP_REGISTRY["article"].make_artifact(context)
    second = STEP_REGISTRY["article"].make_artifact(context)
    assert first.cache_key() == second.cache_key()
    assert first.path == second.path


def test_make_artifact_path_is_independent_of_generated_content(tmp_path):
    """The article step's expected path must be knowable *before* running
    — it can't depend on an LLM-generated title the way the interactive
    Export flow's filenames do (see application/steps.py's module
    docstring)."""
    context = _context(tmp_path, provider=None, model="m")
    artifact = STEP_REGISTRY["article"].make_artifact(context)
    assert artifact.path == str(context.artifact_dir / "articles.json")


# ------------------------------------------------------------------ runners (mocked engines)

def test_clean_retry_reuses_completed_chunks_and_records_actual_processing(tmp_path, monkeypatch):
    from infrastructure.persistence import artifact_store
    from text_processor import CleanedText, CoherentText, ProcessingResult

    generated = []
    complete = False

    class Processor:
        def __init__(self, *args, **kwargs):
            self.lm_client = types.SimpleNamespace()

        def process(self, raw, **kwargs):
            def generate(key):
                generated.append(key)
                return key if key == "first" or complete else None

            first = self.checkpoint("first", lambda: generate("first"))
            second = self.checkpoint("second", lambda: generate("second"))
            cleaned = CleanedText(raw, first or "", 0, 0, 0, int(second is None), 1)
            return ProcessingResult(raw, cleaned, CoherentText(first + (second or "")))

    monkeypatch.setattr("text_processor.TextProcessor", Processor)
    context = _context(tmp_path, model="test-model")
    run = STEP_REGISTRY["clean"].make_runner(context)
    run()
    path = context.artifact_dir / "clean.md"
    saved = artifact_store.load(path)
    assert saved.provider == "mixed"
    assert saved.extra["fallback_chunks"] == 1
    assert not build_cache_checks(context, ["clean"])["clean"]()

    complete = True
    run()
    assert generated == ["first", "second", "second"]
    assert build_cache_checks(context, ["clean"])["clean"]()
    assert not list((context.artifact_dir / ".clean-chunks").glob("*.md"))


def test_clean_runner_calls_text_processor_and_writes_output(tmp_path, monkeypatch):
    from text_processor import CleanedText, CoherentText, ProcessingResult

    calls = {}

    class _FakeLMClient:
        is_cancelled = None

    class _FakeTextProcessor:
        def __init__(self, *_args, **_kwargs):
            self.lm_client = _FakeLMClient()

        def process(self, raw_text, use_ai=True, on_progress=None):
            calls["raw_text"] = raw_text
            calls["use_ai"] = use_ai
            return ProcessingResult(
                original=raw_text,
                cleaned=CleanedText(raw_text, raw_text, 0, 0, 0),
                coherent=CoherentText("Cleaned and coherent text."),
            )

    monkeypatch.setattr("text_processor.TextProcessor", _FakeTextProcessor)

    context = _context(tmp_path, provider=None, model="m")
    runner = STEP_REGISTRY["clean"].make_runner(context)
    result = runner()

    assert calls["raw_text"] == context.result.full_text
    assert result.coherent.text == "Cleaned and coherent text."
    written = context.artifact_dir / "clean.md"
    assert written.read_text(encoding="utf-8") == "Cleaned and coherent text."
    assert written.with_suffix(".md.manifest.json").exists()


def test_article_runner_reads_clean_step_output(tmp_path, monkeypatch):
    from article_generator import Article, ArticleFormat, GenerationResult, TopicAnalysis
    from text_processor import CleanedText, CoherentText, ProcessingResult

    seen_text = {}

    class _FakeLMClient:
        is_cancelled = None

    class _FakeArticleGenerator:
        def __init__(self, *_args, **_kwargs):
            self.lm_client = _FakeLMClient()

        def generate_all_formats(self, text, formats=None, on_progress=None):
            seen_text["text"] = text
            articles = [
                Article(title=f"Title {fmt.value}", format=fmt, content=f"Body {fmt.value}")
                for fmt in (formats or list(ArticleFormat))
            ]
            return GenerationResult(
                source_text=text, topic_analysis=TopicAnalysis(), articles=articles,
            )

    monkeypatch.setattr("article_generator.ArticleGenerator", _FakeArticleGenerator)

    cleaned = ProcessingResult(
        original="raw", cleaned=CleanedText("raw", "raw", 0, 0, 0),
        coherent=CoherentText("Cleaned text for the article step."),
    )
    context = _context(
        tmp_path, provider=None, model="m",
        article_formats=[ArticleFormat.BLOG_POST, ArticleFormat.FAQ],
    )
    context = StepContext(
        source_path=context.source_path, result=context.result, record_id=context.record_id,
        artifact_dir=context.artifact_dir, params=context.params,
        get_result=lambda name: cleaned if name == "clean" else None,
    )
    runner = STEP_REGISTRY["article"].make_runner(context)
    result = runner()

    assert seen_text["text"] == "Cleaned text for the article step."
    assert {a.format for a in result.articles} == {ArticleFormat.BLOG_POST, ArticleFormat.FAQ}
    payload = json.loads((context.artifact_dir / "articles.json").read_text(encoding="utf-8"))
    assert set(payload) == {"blog", "faq"}
    assert payload["blog"]["content"] == "Body blog"


def test_article_runner_falls_back_to_full_text_without_a_clean_result(tmp_path, monkeypatch):
    from article_generator import Article, ArticleFormat, GenerationResult, TopicAnalysis

    seen_text = {}

    class _FakeLMClient:
        is_cancelled = None

    class _FakeArticleGenerator:
        def __init__(self, *_args, **_kwargs):
            self.lm_client = _FakeLMClient()

        def generate_all_formats(self, text, formats=None, on_progress=None):
            seen_text["text"] = text
            return GenerationResult(
                source_text=text, topic_analysis=TopicAnalysis(),
                articles=[Article(title="T", format=ArticleFormat.SUMMARY, content="C")],
            )

    monkeypatch.setattr("article_generator.ArticleGenerator", _FakeArticleGenerator)

    context = _context(tmp_path, provider=None, model="m")
    runner = STEP_REGISTRY["article"].make_runner(context)
    runner()

    assert seen_text["text"] == context.result.full_text


def test_insights_runner_calls_generate_insight_for_each_type(tmp_path, monkeypatch):
    calls = []

    def _fake_generate_insight(insight_type, segments, **kwargs):
        calls.append(insight_type)
        return [{"start": 0, "title": insight_type}]

    monkeypatch.setattr("core.insights.generate_insight", _fake_generate_insight)

    context = _context(tmp_path, provider=None, model="m", language="en")
    runner = STEP_REGISTRY["insights"].make_runner(context)
    result = runner()

    assert calls == ["chapters", "action_items", "key_moments"]
    assert set(result) == {"chapters", "action_items", "key_moments"}
    payload = json.loads(
        (context.artifact_dir / "insights.json").read_text(encoding="utf-8")
    )
    assert payload["chapters"][0]["title"] == "chapters"


def test_youtube_package_runner_calls_generate_insight_for_each_type(tmp_path, monkeypatch):
    calls = []

    def _fake_generate_insight(insight_type, segments, **kwargs):
        calls.append(insight_type)
        return [{"title": insight_type}]

    monkeypatch.setattr("core.insights.generate_insight", _fake_generate_insight)

    context = _context(tmp_path, provider=None, model="m")
    runner = STEP_REGISTRY["youtube_package"].make_runner(context)
    result = runner()

    assert calls == [
        "chapters", "yt_titles", "yt_description", "yt_tags", "yt_questions", "yt_hashtags",
    ]
    assert set(result) == set(calls)
    assert (context.artifact_dir / "youtube_package.json").exists()


def test_book_runner_calls_book_pipeline_and_writes_final_text(tmp_path, monkeypatch):
    from book_pipeline import BookResult, BookStageResult

    calls = {}

    class _FakeBookPipeline:
        def __init__(self, *_args, **_kwargs):
            pass

        def process(self, transcript_text, source_path, **kwargs):
            calls["transcript_text"] = transcript_text
            calls["kwargs"] = kwargs
            return BookResult(
                source_path=source_path,
                stages=[BookStageResult(stage="unwrap", output_text="Final book text.",
                                         output_path=str(tmp_path / "book_unwrap.md"))],
            )

    monkeypatch.setattr("book_pipeline.BookPipeline", _FakeBookPipeline)

    context = _context(tmp_path, provider=None, model="m")
    runner = STEP_REGISTRY["book"].make_runner(context)
    result = runner()

    assert calls["transcript_text"] == context.result.full_text
    assert "record_id" not in calls["kwargs"]  # see application/steps.py's comment
    assert result.final_text == "Final book text."
    written = context.artifact_dir / "book.md"
    assert written.read_text(encoding="utf-8") == "Final book text."


# The cover runner only reads a template's variant and decor-set names
# (to resolve "auto") before handing it to the stubbed renderer.
_FAKE_TEMPLATE = types.SimpleNamespace(
    variants={"sand": None, "mint": None}, decor_sets={"slide_01": None}
)


def test_cover_runner_calls_renderer_and_saves_image(tmp_path, monkeypatch):
    # The renderer comes in through params (the UI passes
    # covers.renderer.render, which needs real Qt); a fake one here.
    calls = {}

    class _FakeImage:
        def save(self, path, fmt):
            calls["saved_path"] = path
            calls["fmt"] = fmt
            from pathlib import Path
            Path(path).write_bytes(b"fake-png")
            return True

    def _fake_render(template, layout, variant, slots, size, decor_set=None):
        calls["layout"] = layout
        calls["variant"] = variant
        calls["decor_set"] = decor_set
        return _FakeImage(), ["a warning"]

    monkeypatch.setattr("covers.template.load_template", lambda name: _FAKE_TEMPLATE)

    context = _context(
        tmp_path, provider=None, model="m", cover_layout="duo", cover_renderer=_fake_render,
    )
    runner = STEP_REGISTRY["cover"].make_runner(context)
    result = runner()

    assert calls["layout"] == "duo"
    # No variant passed: "auto" resolves to one of the template's own.
    assert calls["variant"] in _FAKE_TEMPLATE.variants
    assert calls["decor_set"] in _FAKE_TEMPLATE.decor_sets
    assert result["warnings"] == ["a warning"]
    written = context.artifact_dir / "cover.png"
    assert written.exists()


def test_cover_step_prepares_speaker_photos_once(tmp_path, monkeypatch):
    from application import steps

    found = []
    monkeypatch.setattr(
        "application.youtube_publish.find_video_source", lambda source: tmp_path / "video.mp4"
    )
    monkeypatch.setattr(
        "covers.speaker_photos.find_candidates",
        lambda video, out_dir, **kw: found.append((video, out_dir, kw["duration"])),
    )
    cached = []
    monkeypatch.setattr("covers.speaker_photos.load_candidates", lambda out_dir, video: cached or None)
    context = _context(tmp_path)
    steps._prepare_speaker_photos(context)
    assert found == [(tmp_path / "video.mp4", context.artifact_dir / "cover_candidates",
                      context.result.duration)]
    cached.append("kept")
    steps._prepare_speaker_photos(context)
    assert len(found) == 1     # kept variants are reused


def test_cover_step_never_fails_on_speaker_photos(tmp_path, monkeypatch):
    from application import steps

    monkeypatch.setattr(
        "application.youtube_publish.find_video_source", lambda source: tmp_path / "video.mp4"
    )
    monkeypatch.setattr("covers.speaker_photos.load_candidates", lambda out_dir, video: None)

    def boom(*args, **kwargs):
        raise RuntimeError("FFmpeg is not installed")

    monkeypatch.setattr("covers.speaker_photos.find_candidates", boom)
    steps._prepare_speaker_photos(_context(tmp_path))   # no exception


# ------------------------------------------------------------------ load_artifact round-trips
#
# What a cache-skip needs load_step_result() to recover — run the real
# runner (writing the artifact to disk, same as any other test above),
# then read it back and check the reconstructed value is usable the same
# way RecipeRunController.on_step_finished uses a real (non-cached) one.

def test_transcribe_and_diarize_have_nothing_to_load(tmp_path):
    # Never cache-checked (make_artifact returns None) — confirms the
    # registry uniformity claim in StepDefinition's own docstring rather
    # than asserting behavior anything actually depends on.
    context = _context(tmp_path)
    assert load_step_result(context, "transcribe") is None
    assert load_step_result(context, "diarize") is None


def test_load_step_result_of_an_unknown_step_name(tmp_path):
    assert load_step_result(_context(tmp_path), "not_a_real_step") is None


def test_clean_load_recovers_a_processing_result(tmp_path, monkeypatch):
    from text_processor import CleanedText, CoherentText, ProcessingResult

    class _FakeLMClient:
        is_cancelled = None

    class _FakeTextProcessor:
        def __init__(self, *_args, **_kwargs):
            self.lm_client = _FakeLMClient()

        def process(self, raw_text, use_ai=True, on_progress=None):
            return ProcessingResult(
                original=raw_text, cleaned=CleanedText(raw_text, raw_text, 3, 2, 1),
                coherent=CoherentText("Para one.\n\nPara two."),
            )

    monkeypatch.setattr("text_processor.TextProcessor", _FakeTextProcessor)
    context = _context(tmp_path, provider=None, model="m")
    STEP_REGISTRY["clean"].make_runner(context)()

    reloaded = load_step_result(context, "clean")
    assert reloaded.coherent.text == "Para one.\n\nPara two."
    # The pre-clean length is genuinely recoverable from context.result;
    # the filler/sentence counts never made it to disk, so 0 is honest
    # rather than a guess — same posture the "book" branch of
    # RecipeRunController.on_step_finished already uses for its own
    # unavailable counts.
    assert len(reloaded.original) == len(context.result.full_text)
    assert reloaded.cleaned.removed_fillers == 0
    assert len(reloaded.coherent.paragraphs) == 2


def test_clean_load_is_none_without_a_prior_run(tmp_path):
    assert load_step_result(_context(tmp_path), "clean") is None


def test_article_load_recovers_real_article_objects(tmp_path, monkeypatch):
    from article_generator import Article, ArticleFormat, GenerationResult, TopicAnalysis

    class _FakeLMClient:
        is_cancelled = None

    class _FakeArticleGenerator:
        def __init__(self, *_args, **_kwargs):
            self.lm_client = _FakeLMClient()

        def generate_all_formats(self, text, formats=None, on_progress=None):
            return GenerationResult(
                source_text=text, topic_analysis=TopicAnalysis(),
                articles=[
                    Article(title="Blog title", format=ArticleFormat.BLOG_POST, content="Blog body."),
                    Article(title="FAQ title", format=ArticleFormat.FAQ, content="FAQ body."),
                ],
            )

    monkeypatch.setattr("article_generator.ArticleGenerator", _FakeArticleGenerator)
    context = _context(
        tmp_path, provider=None, model="m",
        article_formats=[ArticleFormat.BLOG_POST, ArticleFormat.FAQ],
    )
    STEP_REGISTRY["article"].make_runner(context)()

    reloaded = load_step_result(context, "article")
    assert isinstance(reloaded, GenerationResult)
    by_format = {a.format: a for a in reloaded.articles}
    assert by_format[ArticleFormat.BLOG_POST].title == "Blog title"
    assert by_format[ArticleFormat.BLOG_POST].content == "Blog body."
    # word_count recomputes itself from content (Article.__post_init__) —
    # a real Article, not a lookalike with the field left at 0.
    assert by_format[ArticleFormat.FAQ].word_count == len("FAQ body.".split())


def test_insights_load_is_the_exact_saved_payload(tmp_path, monkeypatch):
    def _fake_generate_insight(insight_type, segments, **kwargs):
        return [{"start": 0, "title": insight_type}]

    monkeypatch.setattr("core.insights.generate_insight", _fake_generate_insight)
    context = _context(tmp_path, provider=None, model="m", language="en")
    original = STEP_REGISTRY["insights"].make_runner(context)()

    reloaded = load_step_result(context, "insights")
    assert reloaded == original


def test_youtube_package_load_is_the_exact_saved_payload(tmp_path, monkeypatch):
    def _fake_generate_insight(insight_type, segments, **kwargs):
        return [{"title": insight_type}]

    monkeypatch.setattr("core.insights.generate_insight", _fake_generate_insight)
    context = _context(tmp_path, provider=None, model="m")
    original = STEP_REGISTRY["youtube_package"].make_runner(context)()

    reloaded = load_step_result(context, "youtube_package")
    assert reloaded == original


def test_book_load_recovers_a_book_result(tmp_path, monkeypatch):
    from book_pipeline import BookResult, BookStageResult

    class _FakeBookPipeline:
        def __init__(self, *_args, **_kwargs):
            pass

        def process(self, transcript_text, source_path, **kwargs):
            return BookResult(
                source_path=source_path,
                stages=[BookStageResult(stage="unwrap", output_text="Final book text.",
                                         output_path=str(tmp_path / "book_unwrap.md"))],
            )

    monkeypatch.setattr("book_pipeline.BookPipeline", _FakeBookPipeline)
    context = _context(tmp_path, provider=None, model="m")
    STEP_REGISTRY["book"].make_runner(context)()

    reloaded = load_step_result(context, "book")
    assert isinstance(reloaded, BookResult)
    assert reloaded.final_text == "Final book text."


def test_cover_load_recovers_the_saved_path(tmp_path, monkeypatch):
    class _FakeImage:
        def save(self, path, fmt):
            from pathlib import Path
            Path(path).write_bytes(b"fake-png")
            return True

    def _fake_render(template, layout, variant, slots, size, decor_set=None):
        return _FakeImage(), ["a warning"]

    monkeypatch.setattr("covers.template.load_template", lambda name: _FAKE_TEMPLATE)

    context = _context(
        tmp_path, provider=None, model="m", cover_layout="duo", cover_renderer=_fake_render,
    )
    STEP_REGISTRY["cover"].make_runner(context)()

    reloaded = load_step_result(context, "cover")
    assert reloaded["path"] == str(context.artifact_dir / "cover.png")
    # Render-time warnings aren't recorded to disk — honest-empty on a
    # cache hit rather than a stale/fabricated list.
    assert reloaded["warnings"] == []


def test_cover_load_is_none_without_a_prior_run(tmp_path):
    assert load_step_result(_context(tmp_path), "cover") is None


# ------------------------------------------------------------------ end-to-end via JobEngine

def test_build_runners_and_cache_checks_work_with_job_engine(tmp_path, monkeypatch):
    """The registry's outputs plug directly into JobEngine — this is what
    ui/job_runner.py (Track B, B1) will do off a QThread."""
    from text_processor import CleanedText, CoherentText, ProcessingResult

    class _FakeLMClient:
        is_cancelled = None

    class _FakeTextProcessor:
        def __init__(self, *_args, **_kwargs):
            self.lm_client = _FakeLMClient()

        def process(self, raw_text, use_ai=True, on_progress=None):
            return ProcessingResult(
                original=raw_text, cleaned=CleanedText(raw_text, raw_text, 0, 0, 0),
                coherent=CoherentText("Cleaned."),
            )

    monkeypatch.setattr("text_processor.TextProcessor", _FakeTextProcessor)

    context = _context(tmp_path, provider=None, model="m")
    step_names = ("transcribe", "clean")
    spec = build_job_spec("test", step_names)
    runners = build_runners(context, step_names)
    cache_checks = build_cache_checks(context, step_names)

    engine = JobEngine()
    run = engine.run(spec, runners, cache_checks=cache_checks)
    assert run.outcomes["transcribe"].status == StepStatus.SUCCEEDED
    assert run.outcomes["clean"].status == StepStatus.SUCCEEDED

    # Second run against the same artifact_dir must skip clean — the
    # manifest written by the first run now matches make_artifact().
    run2 = engine.run(spec, build_runners(context, step_names),
                       cache_checks=build_cache_checks(context, step_names))
    assert run2.outcomes["clean"].status == StepStatus.SKIPPED
    # A SKIPPED outcome carries no result (JobEngine never called the
    # runner) — load_step_result() is what a caller reaches for instead.
    assert run2.outcomes["clean"].result is None
    reloaded = load_step_result(context, "clean")
    assert reloaded.coherent.text == "Cleaned."

    # B1's "forced regeneration": deleting the manifest is what a
    # "Generate again" action does to make a cache-valid step actually
    # rerun (see ui/run_view.py's RunView.regenerate_step /
    # ui/recipe_run_controller.py's RecipeRunController.regenerate).
    manifest = manifest_path_for_step(context, "clean")
    assert manifest is not None
    assert manifest.exists()
    manifest.unlink()

    run3 = engine.run(spec, build_runners(context, step_names),
                       cache_checks=build_cache_checks(context, step_names))
    assert run3.outcomes["clean"].status == StepStatus.SUCCEEDED


# ---------------------------------------------------------------- manifest_path_for_step

def test_manifest_path_for_step_matches_what_the_step_actually_writes(tmp_path, monkeypatch):
    from text_processor import CleanedText, CoherentText, ProcessingResult

    class _FakeLMClient:
        is_cancelled = None

    class _FakeTextProcessor:
        def __init__(self, *_args, **_kwargs):
            self.lm_client = _FakeLMClient()

        def process(self, raw_text, use_ai=True, on_progress=None):
            return ProcessingResult(
                original=raw_text, cleaned=CleanedText(raw_text, raw_text, 0, 0, 0),
                coherent=CoherentText("Cleaned."),
            )

    monkeypatch.setattr("text_processor.TextProcessor", _FakeTextProcessor)

    context = _context(tmp_path)
    STEP_REGISTRY["clean"].make_runner(context)()

    manifest = manifest_path_for_step(context, "clean")
    assert manifest == context.artifact_dir / "clean.md.manifest.json"
    assert manifest.exists()


def test_manifest_path_for_step_of_transcribe_and_diarize_is_none(tmp_path):
    context = _context(tmp_path)
    assert manifest_path_for_step(context, "transcribe") is None
    assert manifest_path_for_step(context, "diarize") is None


def test_manifest_path_for_step_of_an_unknown_step_name_is_none(tmp_path):
    assert manifest_path_for_step(_context(tmp_path), "not_a_real_step") is None


# ------------------------------------------------------------------ B7 search indexing

def test_extract_article_text_joins_title_and_content():
    from application.steps import _extract_article_text

    payload = {
        "blog_post": {"title": "Pricing Guide", "content": "about pricing strategy"},
        "faq": {"title": "", "content": "more pricing details"},
    }
    text = _extract_article_text(payload)

    assert "Pricing Guide" in text
    assert "about pricing strategy" in text
    assert "more pricing details" in text


def test_extract_article_text_skips_non_dict_entries():
    from application.steps import _extract_article_text

    assert _extract_article_text({"blog_post": "not a dict"}) == ""


def test_flatten_insight_strings_walks_nested_lists_and_dicts():
    from application.steps import _flatten_insight_strings

    payload = {
        "chapters": [{"title": "Intro", "start": 0}, {"title": "Pricing"}],
        "action_items": ["Follow up with the client"],
    }
    text = _flatten_insight_strings(payload)

    assert "Intro" in text
    assert "Pricing" in text
    assert "Follow up with the client" in text
    # Numeric values are silently skipped, not stringified into noise.
    assert "0" not in text.split("\n")


def test_flatten_insight_strings_skips_blank_strings():
    from application.steps import _flatten_insight_strings

    assert _flatten_insight_strings({"chapters": [{"title": "   "}]}) == ""


def test_article_runner_indexes_article_text(tmp_path, monkeypatch):
    from article_generator import Article, ArticleFormat, GenerationResult, TopicAnalysis
    from core.history import HistoryStore

    class _FakeLMClient:
        is_cancelled = None

    class _FakeArticleGenerator:
        def __init__(self, *_args, **_kwargs):
            self.lm_client = _FakeLMClient()

        def generate_all_formats(self, text, formats=None, on_progress=None):
            return GenerationResult(
                source_text=text, topic_analysis=TopicAnalysis(),
                articles=[Article(
                    title="Pricing Guide", format=ArticleFormat.BLOG_POST,
                    content="a deep dive on pricing strategy",
                )],
            )

    monkeypatch.setattr("article_generator.ArticleGenerator", _FakeArticleGenerator)

    store = HistoryStore(db_path=tmp_path / "history.sqlite3")
    monkeypatch.setattr("core.history.get_history_store", lambda: store)
    store.add(_result(), source_path=str(tmp_path / "source.mp3"))  # record id 1, matching _context()'s default

    context = _context(tmp_path, provider=None, model="m")
    STEP_REGISTRY["article"].make_runner(context)()

    hits = store.search_artifacts("pricing")
    assert len(hits) == 1
    assert hits[0].record_id == 1
    assert hits[0].type == "article"


def test_insights_runner_indexes_insights_text(tmp_path, monkeypatch):
    from core.history import HistoryStore

    def _fake_generate_insight(insight_type, segments, **kwargs):
        return [{"title": f"{insight_type} about onboarding"}]

    monkeypatch.setattr("core.insights.generate_insight", _fake_generate_insight)

    store = HistoryStore(db_path=tmp_path / "history.sqlite3")
    monkeypatch.setattr("core.history.get_history_store", lambda: store)
    store.add(_result(), source_path=str(tmp_path / "source.mp3"))

    context = _context(tmp_path, provider=None, model="m")
    STEP_REGISTRY["insights"].make_runner(context)()

    hits = store.search_artifacts("onboarding")
    assert len(hits) == 1
    assert hits[0].type == "insights"


def test_youtube_package_runner_indexes_under_the_youtube_type(tmp_path, monkeypatch):
    """artifact_texts.type must be "youtube" (matching
    MainWindow._STEP_TO_ARTIFACT_TYPE's own value for this step), not the
    step name "youtube_package" — otherwise the tab-routing reverse lookup
    in _open_record_view() would never match."""
    from core.history import HistoryStore

    def _fake_generate_insight(insight_type, segments, **kwargs):
        return [{"title": f"{insight_type} for the launch video"}]

    monkeypatch.setattr("core.insights.generate_insight", _fake_generate_insight)

    store = HistoryStore(db_path=tmp_path / "history.sqlite3")
    monkeypatch.setattr("core.history.get_history_store", lambda: store)
    store.add(_result(), source_path=str(tmp_path / "source.mp3"))

    context = _context(tmp_path, provider=None, model="m")
    STEP_REGISTRY["youtube_package"].make_runner(context)()

    hits = store.search_artifacts("launch")
    assert len(hits) == 1
    assert hits[0].type == "youtube"


def test_book_runner_indexes_final_text(tmp_path, monkeypatch):
    from book_pipeline import BookResult, BookStageResult
    from core.history import HistoryStore

    class _FakeBookPipeline:
        def __init__(self, *_args, **_kwargs):
            pass

        def process(self, transcript_text, source_path, **kwargs):
            return BookResult(
                source_path=source_path,
                stages=[BookStageResult(
                    stage="unwrap", output_text="A chapter about pricing strategy.",
                    output_path="",
                )],
            )

    monkeypatch.setattr("book_pipeline.BookPipeline", _FakeBookPipeline)

    store = HistoryStore(db_path=tmp_path / "history.sqlite3")
    monkeypatch.setattr("core.history.get_history_store", lambda: store)
    store.add(_result(), source_path=str(tmp_path / "source.mp3"))

    context = _context(tmp_path, provider=None, model="m")
    STEP_REGISTRY["book"].make_runner(context)()

    hits = store.search_artifacts("pricing")
    assert len(hits) == 1
    assert hits[0].type == "book"


def test_index_artifact_text_is_skipped_when_record_is_unsaved(tmp_path, monkeypatch):
    """A run whose result hasn't been saved to history yet (record_id is
    the "unsaved" placeholder string) must not try to attach artifact
    text to a non-existent row."""
    from application.steps import _index_artifact_text

    calls = []
    monkeypatch.setattr(
        "core.history.get_history_store",
        lambda: (_ for _ in ()).throw(AssertionError("should not be called")),
    )

    context = StepContext(
        source_path=str(tmp_path / "source.mp3"), result=_result(),
        record_id="unsaved", artifact_dir=tmp_path / "artifacts",
    )
    _index_artifact_text(context, "article", tmp_path / "a.json", "some text")
    assert calls == []


def test_index_artifact_text_indexing_failure_does_not_raise(tmp_path, monkeypatch):
    """Best-effort, per B7's plan ("Ошибка индексации не должна валить
    успешный шаг") — mirrors _save_artifact's own posture."""
    from application.steps import _index_artifact_text

    def _boom():
        raise RuntimeError("db is locked")

    monkeypatch.setattr("core.history.get_history_store", _boom)

    context = _context(tmp_path)
    _index_artifact_text(context, "article", tmp_path / "a.json", "some text")  # must not raise


def _fake_artifact_dir(tmp_path):
    """reindex_artifacts() calls the real core.paths.artifact_dir(), which
    resolves under the app's real output_dir() — never tmp_path — unless
    redirected. tests_qt/conftest.py wipes output_dir() per test, but
    plain unit tests here don't get real Qt's fixtures, so tests below
    monkeypatch this in directly rather than touching real user data."""
    def _dir(record_id, source):
        return tmp_path / f"artifacts-{record_id}"
    return _dir


def test_reindex_artifacts_rebuilds_from_disk(tmp_path, monkeypatch):
    from core.history import HistoryStore

    store = HistoryStore(db_path=tmp_path / "history.sqlite3")
    monkeypatch.setattr("core.history.get_history_store", lambda: store)
    monkeypatch.setattr("core.paths.artifact_dir", _fake_artifact_dir(tmp_path))

    rid = store.add(_result(), source_path=str(tmp_path / "audio.mp3"), source_name="audio.mp3")
    store.set_artifacts(rid, ["transcript", "article"])

    adir = tmp_path / f"artifacts-{rid}"
    adir.mkdir(parents=True, exist_ok=True)
    (adir / "articles.json").write_text(
        json.dumps({"blog_post": {"title": "T", "content": "about pricing strategy"}}),
        encoding="utf-8",
    )

    from application.steps import reindex_artifacts
    count = reindex_artifacts()

    assert count == 1
    hits = store.search_artifacts("pricing")
    assert len(hits) == 1
    assert hits[0].record_id == rid


def test_reindex_artifacts_skips_records_with_no_indexable_type(tmp_path, monkeypatch):
    from core.history import HistoryStore

    store = HistoryStore(db_path=tmp_path / "history.sqlite3")
    monkeypatch.setattr("core.history.get_history_store", lambda: store)
    monkeypatch.setattr("core.paths.artifact_dir", _fake_artifact_dir(tmp_path))

    rid = store.add(_result(), source_path=str(tmp_path / "audio.mp3"))
    store.set_artifacts(rid, ["transcript"])

    from application.steps import reindex_artifacts
    assert reindex_artifacts() == 0


def test_reindex_artifacts_skips_a_missing_file_without_raising(tmp_path, monkeypatch):
    from core.history import HistoryStore

    store = HistoryStore(db_path=tmp_path / "history.sqlite3")
    monkeypatch.setattr("core.history.get_history_store", lambda: store)
    monkeypatch.setattr("core.paths.artifact_dir", _fake_artifact_dir(tmp_path))

    rid = store.add(_result(), source_path=str(tmp_path / "audio.mp3"))
    store.set_artifacts(rid, ["transcript", "article"])  # articles.json never written

    from application.steps import reindex_artifacts
    assert reindex_artifacts() == 0


# ------------------------------------------------------------------ cover inputs

def _stub_cover_render(monkeypatch):
    """A fake renderer for the cover step's params (see the runner test
    above) that records the slots it was asked to draw."""
    seen = {}

    class _FakeImage:
        def save(self, path, fmt):
            from pathlib import Path
            Path(path).write_bytes(b"fake-png")
            return True

    def _fake_render(template, layout, variant, slots, size, decor_set=None):
        seen["slots"] = dict(slots)
        return _FakeImage(), []

    monkeypatch.setattr("covers.template.load_template", lambda name: _FAKE_TEMPLATE)
    seen["render"] = _fake_render
    return seen


def test_cover_takes_the_generated_title_when_none_was_typed(tmp_path, monkeypatch):
    seen = _stub_cover_render(monkeypatch)
    context = dataclasses.replace(
        _context(tmp_path, cover_slots={"title": "", "names": "Ведущий"},
                 cover_renderer=seen["render"]),
        get_result=lambda name: (
            {"yt_titles": ["1. «Почему психологу трудно»", "2. Другое"]}
            if name == "youtube_package" else None
        ),
    )
    result = STEP_REGISTRY["cover"].make_runner(context)()
    assert seen["slots"]["title"] == "Почему психологу трудно"
    assert result["title"] == "Почему психологу трудно"


def test_a_typed_cover_title_wins_over_the_generated_one(tmp_path, monkeypatch):
    seen = _stub_cover_render(monkeypatch)
    context = dataclasses.replace(
        _context(tmp_path, cover_slots={"title": "Своё название"},
                 cover_renderer=seen["render"]),
        get_result=lambda name: {"yt_titles": ["Сгенерированное"]},
    )
    STEP_REGISTRY["cover"].make_runner(context)()
    assert seen["slots"]["title"] == "Своё название"


def test_cover_cache_key_follows_what_the_cover_is_drawn_from(tmp_path):
    def key(**params):
        return STEP_REGISTRY["cover"].make_artifact(_context(tmp_path, **params)).cache_key()

    base = {"cover_layout": "duo", "cover_variant": "sand",
            "cover_slots": {"title": "A", "names": "B"}}
    assert key(**base) == key(**base)
    assert key(**base) != key(**{**base, "cover_slots": {"title": "A2", "names": "B"}})
    assert key(**base) != key(**{**base, "cover_variant": "mint"})
    assert key(**base) != key(**{**base, "cover_layout": "solo"})


def test_cover_cache_key_tracks_a_replaced_photo_file(tmp_path):
    photo = tmp_path / "speaker.jpg"
    photo.write_bytes(b"one")
    params = {"cover_slots": {"title": "A", "photo_b": str(photo)}}
    before = STEP_REGISTRY["cover"].make_artifact(_context(tmp_path, **params)).cache_key()
    photo.write_bytes(b"a different picture")
    after = STEP_REGISTRY["cover"].make_artifact(_context(tmp_path, **params)).cache_key()
    assert before != after


def test_cover_cache_key_follows_a_photo_zoom(tmp_path):
    def key(photo):
        return STEP_REGISTRY["cover"].make_artifact(
            _context(tmp_path, cover_slots={"title": "A", "photo_b": photo})
        ).cache_key()

    framed = {"file": "/guest.png", "focus_x": 0.5, "focus_y": 0.15}
    assert key(framed) == key(dict(framed))
    assert key(framed) != key({**framed, "zoom": 1.8})
    assert key({**framed, "zoom": 1.8}) != key({**framed, "zoom": 2.2})


def test_cover_without_youtube_package_still_schedules(tmp_path):
    spec = build_job_spec("custom", ("transcribe", "cover"))
    cover = next(step for step in spec.steps if step.name == "cover")
    assert set(cover.depends_on) == {"transcribe"}


def test_cover_runner_without_a_renderer_fails_clearly(tmp_path):
    with pytest.raises(RuntimeError, match="cover_renderer"):
        STEP_REGISTRY["cover"].make_runner(_context(tmp_path))()


def test_llm_steps_say_which_part_is_running(tmp_path, monkeypatch):
    """Each insight is its own LLM call, minutes long: the step reports
    "<part> (n of N)" before each one instead of staying silent."""
    import dataclasses

    from core.i18n import set_locale

    set_locale("en")
    monkeypatch.setattr("core.insights.generate_insight",
                        lambda insight_type, segments, **kwargs: [])
    reports: list[tuple[int, str]] = []
    context = dataclasses.replace(
        _context(tmp_path, provider=None, model="m", language="en"),
        on_progress=lambda percent, message: reports.append((percent, message)))
    STEP_REGISTRY["youtube_package"].make_runner(context)()
    assert reports[0] == (0, "Chapters (1 of 6)…")
    assert reports[1] == (16, "Titles (2 of 6)…")
    assert len(reports) == 6


def test_recipe_diarize_keeps_cohere_transcript_offline_when_models_are_missing(tmp_path, monkeypatch):
    from unittest.mock import Mock

    import diarizer

    context = _context(tmp_path)
    context.result.engine = "cohere-t2-mlx"
    (tmp_path / "source.mp3").touch()
    normal = Mock(side_effect=AssertionError("download-capable diarizer entered"))
    monkeypatch.setattr(diarizer, "Diarizer", normal)
    monkeypatch.setattr("core.paths.models_dir", lambda: tmp_path)
    monkeypatch.setattr(diarizer._LocalDiarizer, "is_available", lambda self: True)
    monkeypatch.setattr(diarizer._LocalDiarizer, "diarize", lambda self, *_a, **_kw: self.ensure_models())
    progress = Mock()
    context = dataclasses.replace(context, on_progress=progress)

    assert STEP_REGISTRY["diarize"].make_runner(context)() is context.result
    normal.assert_not_called()
    assert any("skipping" in call.args[1].lower() for call in progress.call_args_list)
