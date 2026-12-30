"""
Whispered - Main Window
Main application window with compact header-bar layout and AI processing
"""

from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from PyQt6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout,
    QLabel, QFileDialog, QMessageBox, QDialog,
    QApplication, QTabWidget,
    QTextEdit, QLineEdit, QPlainTextEdit, QStackedWidget, QToolButton, QMenu, QInputDialog,
    QProgressBar, QProgressDialog, QPushButton,
)
from PyQt6.QtCore import QByteArray, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QKeySequence, QShortcut, QDragEnterEvent, QDropEvent

from ui.toast import show_toast
from ui.icons import IconColors, get_icon
from ui.option_labels import cohere_variant_options, recipe_label
from ui.library_view import LibraryView
from ui.record_view import RecordView
from ui.workspace_shell import WorkspaceShell
from ui.start_view import StartView
from ui.status_bar import StatusBar
from ui.transcribe_options import TranscribeOptions
from ui.command_palette import CommandPalette
from ui.file_selector import FileSelector
from ui.transcript_view import TranscriptView
from ui.article_view import ArticleView, CleanedTextView
from ui.batch_panel import BatchPanel
from ui.course_capture_panel import CourseCapturePanel
from ui.book_panel import BookPanel
from ui.clips_view import ClipsView
from ui.subtitle_view import SubtitleView
from ui.cut_view import CutView
from ui.player_widget import PlayerWidget
from ui.recorder_widget import RecorderWidget
from ui.chat_panel import ChatPanel
from ui.insights_panel import InsightsPanel
from ui.youtube_panel import YouTubePanel
from ui.cover_view import CoverView
from ui.live_view import LiveView
from ui.progress_timeline import ProgressTimeline
from ui.animated_button import AnimatedButton
from ui.shutdownable import Shutdownable
from ui.run_view import RunView
from ui.recipe_editor import RecipeEditorDialog
from transcriber import Transcriber, TranscriptionResult
from utils import (
    detect_gpu,
    format_duration,
    get_thread_count,
    is_supported_format,
)
from application.document_session import DocumentSession
from application.job_engine import JobRun
from application.launch_params import batch_models, resolve_transcription
from application.records import finalize_live_record, save_new_record
from ui.speaker_detection_controller import SpeakerDetectionController
from ui.youtube_publish_controller import YouTubePublishController
from ui.live_session_controller import LiveSessionController
from ui.recipe_run_controller import RecipeRunController
from ui.recording_offer_dialog import RecordingOfferDialog
from ui.recording_recovery_controller import RecordingRecoveryController
from application.steps import (
    STEP_DEFINITIONS,
    STEP_REGISTRY,
    StepContext,
    build_cache_checks,
    build_job_spec,
    build_runners,
    build_step_context,
    llm_params,
    load_step_result,
    step_outcome_result,
)
from domain.job import StepStatus
from domain.recipe import BUILTIN_RECIPES_BY_KEY, Recipe, TRANSCRIPT_ONLY, recipe_choices
from config import get_config, save_config
from core.insights_cache import InsightsCache
from core.base_worker import BaseWorker
from ui.job_runner import JobRunner
from core.logger import get_logger
from core.i18n import tr, on_language_changed
from core.worker_registry import WorkerRegistry
from transcriber import LANGUAGE_FALLBACK_MESSAGE, LANGUAGE_UNCERTAIN_MESSAGE, _build_initial_prompt
from timeline_export import rate_for_source, write_edl
from video_edit import mark_pauses
from video_cut import assemble_draft
from core.live.runtime import LiveRuntime
from core.transcribe_pipeline import COHERE_SPEAKER_MODELS_SKIPPED
from ui.transcription_progress import (
    TRANSCRIPTION_WARNING_MESSAGES,
    format_eta,
    localized_progress,
    timeline_stage_for_progress,
)
from ui.document_lifecycle_controller import DocumentLifecycleController
from ui.export_flow_controller import ExportFlowController
from ui.operation_controller import OperationController
from ui.qt_util import must

logger = get_logger(__name__)

# How soon an offer put off with "Later" comes back (audit 2026-11-04 W07).
_RECORDING_OFFER_RETRY_MS = 60 * 60 * 1000

# ============================================================================
# MAIN WINDOW
# ============================================================================


class GPUDetectionWorker(BaseWorker):
    """Detect hardware without delaying construction of the main window."""

    detected = pyqtSignal(str, str)

    def _on_error(self, msg: str) -> None:
        # No error signal exists — hardware detection failing just means
        # the device badge keeps whatever it already showed. BaseWorker's
        # run() has already logged the exception; previously an exception
        # here crashed the thread with no log entry at all.
        pass

    def _execute(self) -> None:
        gpu_type, gpu_name = detect_gpu(cancel_event=self._cancelled)
        if not self.is_cancelled():
            self.detected.emit(gpu_type, gpu_name)


class DraftAssemblyWorker(BaseWorker):
    """Run the potentially long FFmpeg draft assembly away from the UI thread."""

    progress = pyqtSignal(str)
    assembled = pyqtSignal(str)
    error = pyqtSignal(str)

    def __init__(self, source_path: str, segments, output_path: str, parent=None) -> None:
        super().__init__(parent)
        self._source_path = source_path
        self._segments = list(segments)
        self._output_path = output_path

    def _on_error(self, msg: str) -> None:
        self.error.emit(msg)

    def _execute(self) -> None:
        assemble_draft(
            self._source_path,
            self._segments,
            self._output_path,
            on_progress=self.progress.emit,
            should_cancel=self.is_cancelled,
        )
        self.assembled.emit(self._output_path)


class _WorkerShutdown:
    """Adapts an ``Optional[QThread]`` attribute to the Shutdownable
    protocol (ui/shutdownable.py).

    ``_gpu_worker`` and ``_draft_worker`` (along
    with the five single-step ``_*_job`` attributes) are not persistent
    objects like the panels — they are created per-operation, set back to
    ``None`` when idle, and sometimes replaced while running.
    A registration built once at construction time therefore looks the
    attribute up by name at shutdown time rather than holding the worker
    itself, so it always sees whatever is current when the window closes.
    """

    def __init__(
        self,
        owner: MainWindow,
        attr: str,
        wait_ms: int = 5000,
    ) -> None:
        self._owner = owner
        self._attr = attr
        self._wait_ms = wait_ms

    def shutdown(self) -> None:
        worker = getattr(self._owner, self._attr)
        if worker is None or not worker.isRunning():
            return
        worker.cancel()
        if not worker.wait(self._wait_ms):
            # The bounded wait is a UX budget, not a correctness guarantee.
            # A worker that outlives it must not be abandoned — dropping
            # the last reference to (or later destroying) a still-running
            # QThread is what Qt aborts the process for. WorkerRegistry
            # keeps it alive and deletes it once it actually finishes.
            logger.warning(
                "%s did not stop within %d ms; deferring cleanup to WorkerRegistry",
                self._attr, self._wait_ms,
            )
            self._owner._registry.register(worker, name=self._attr)
            self._owner._registry.retire(worker)


def _result_from_payload(payload: dict) -> TranscriptionResult:
    """Rebuild a TranscriptionResult from a history/transcript_revision
    JSON payload dict — the same segment/word reconstruction
    ``_load_from_history`` uses, factored out so B8's version restore
    doesn't duplicate it."""
    from transcriber import Segment, Word

    segments = [
        Segment(
            start=s["start"],
            end=s["end"],
            text=s["text"],
            speaker=s.get("speaker"),
            words=[Word(**word) for word in s.get("words", [])],
            confidence=s.get("confidence"),
        )
        for s in payload.get("segments", [])
    ]
    return TranscriptionResult(
        segments=segments,
        language=payload.get("language", ""),
        duration=payload.get("duration", 0.0),
        speaker_names=payload.get("speaker_names") or {},
        engine=payload.get("engine", ""),
        model=payload.get("model", ""),
    )


def _record_subtitle(record: dict) -> str:
    """"7 Oct 2026, 11:36 · 40:44 · RU · large-v3-turbo-q8_0" for the
    record header — whatever of those the record has."""
    from datetime import datetime as _dt

    from core.date_format import parse_iso, relative_stamp

    parts = []
    when = parse_iso(record.get("created_at") or "")
    if when is not None:
        parts.append(relative_stamp(when, _dt.now()))
    if record.get("duration"):
        parts.append(format_duration(float(record["duration"])))
    if record.get("language"):
        parts.append(str(record["language"]).upper())
    if record.get("model"):
        parts.append(str(record["model"]))
    return "  ·  ".join(parts)


@dataclass(frozen=True)
class _TranscriptionSource:
    """What a single-file transcription was started with."""

    path: str
    kind: str       # "file" | "recorder"
    model: str


class MainWindow(QMainWindow):
    """Main application window with header-bar settings layout."""

    # Widgets built by _setup_ui(), declared so their types are known where
    # they are used before (or outside) the method that assigns them.
    status_bar: StatusBar
    status_label: QLabel
    progress_bar: QProgressBar
    cancel_btn: QPushButton
    progress_timeline: ProgressTimeline
    start_view: StartView
    run_view: RunView
    cover_view: CoverView
    workspace_shell: WorkspaceShell
    _draft_queue_button: AnimatedButton
    _start_index: int
    _record_index: int
    _timeline_stage_keys: tuple[str, ...]

    def __init__(self):
        super().__init__()
        # Every object with background work to stop on window close
        # registers itself here instead of closeEvent reaching into each
        # one individually (see ui/shutdownable.py).
        self._shutdownables: list[Shutdownable] = []
        self._registry = WorkerRegistry(parent=self)
        self.lifecycle = DocumentLifecycleController(self)
        # Shared by insights_panel/youtube_panel/cover_view so a type more
        # than one of them generates (e.g. "chapters") isn't recomputed —
        # see core/insights_cache.py.
        self._insights_cache = InsightsCache()
        self.transcriber = Transcriber()
        self._shutdownables.append(self.transcriber)
        self._cleaned_text: str | None = None
        # The open record's source path as stored in history — what its
        # output folder is named after (core.paths.artifact_dir), even when
        # that media file has since moved and _source_filepath is None.
        self._record_source_path: str | None = None
        # Proofreading's "Listen": (start, end, loop) while a passage plays.
        self._listen: "tuple[float, float, bool] | None" = None
        self._listen_queue: "list[tuple[float, float]]" = []   # clip pieces still to play
        # The open record's media identity (UX-09): stored fingerprint,
        # duration, and when its source was replaced, if ever.
        self._record_media: dict = {}
        self._bookmarks: list = []
        self._tray = None
        self._clean_job: JobRunner | None = None
        self._article_job: JobRunner | None = None
        self._insights_job: JobRunner | None = None
        # Single-step jobs (clean, article, insights, YouTube, book) running
        # now — the status bar's progress stays up while any of them is.
        self._step_jobs: set[JobRunner] = set()
        self._youtube_job: JobRunner | None = None
        self._book_job: JobRunner | None = None
        # StepContext of whichever job is currently running, kept around
        # so its _on_*_job_finished handler can reload a SKIPPED (cache
        # hit — B1) outcome's result from disk via load_step_result(),
        # the same way RecipeRunController does for the recipe path.
        self._clean_job_context: StepContext | None = None
        self._article_job_context: StepContext | None = None
        self._insights_job_context: StepContext | None = None
        self._youtube_job_context: StepContext | None = None
        self._book_job_context: StepContext | None = None
        # The recipe run (launch, resume, retry, cancel — B6/B8).
        self.recipe_run = RecipeRunController(self)
        self._gpu_worker: GPUDetectionWorker | None = None
        # The publish wizard and the YouTube upload, which outlives it.
        self.youtube_publish = YouTubePublishController(self)
        # "Detect Speakers" on an existing transcript, and where a recipe
        # run's diarize result lands.
        self.speaker_detection = SpeakerDetectionController(self)
        self._draft_worker: DraftAssemblyWorker | None = None
        self._shutdownables.append(_WorkerShutdown(self, "_clean_job"))
        self._shutdownables.append(_WorkerShutdown(self, "_article_job"))
        self._shutdownables.append(_WorkerShutdown(self, "_insights_job"))
        self._shutdownables.append(_WorkerShutdown(self, "_youtube_job"))
        self._shutdownables.append(_WorkerShutdown(self, "_book_job"))
        self._shutdownables.append(self.recipe_run)
        self._shutdownables.append(self.youtube_publish)
        self._shutdownables.append(self.speaker_detection)
        self._shutdownables.append(_WorkerShutdown(self, "_gpu_worker", wait_ms=1500))
        # Cancellation stops ffmpeg via SIGTERM (falling back to SIGKILL
        # after 5s) — bound generously above that worst case so close()
        # doesn't give up on the wait before the subprocess actually dies.
        self._shutdownables.append(_WorkerShutdown(self, "_draft_worker", wait_ms=12000))
        self._source_filepath: str | None = None
        self._source_kind = "file"
        self._use_gpu = True
        self._gpu_type, self._gpu_name = self.transcriber.gpu_type, self.transcriber.gpu_name
        # ETA tracking
        self._transcription_start: float = 0.0
        self._language_fell_back = False
        self._speaker_models_skipped = False
        self._last_record_id: int | None = None
        self._versions_dialog = None  # B8: TranscriptVersionsDialog, lazily created
        self.live_session = LiveSessionController(self)
        # Debounced transcript-version save (B8,
        # docs/IMPROVEMENT_PLAN_2026-08.ru.md item 2): a version is
        # written 5s after the last edit, not on every keystroke —
        # restarted on each _on_transcript_changed() call.
        self._revision_save_timer = QTimer(self)
        self._revision_save_timer.setSingleShot(True)
        self._revision_save_timer.setInterval(5000)
        self._revision_save_timer.timeout.connect(self._save_transcript_revision)
        # The record the pending version belongs to, captured when the
        # timer starts: a version must never be written for whichever record
        # happens to be open when it fires (UX-05).
        self._revision_record_id: int | None = None
        # Editor draft autosave (UX-05): the buffer of an uncommitted edit,
        # kept apart from the accepted transcript. Captures its record too.
        self._draft_timer = QTimer(self)
        self._draft_timer.setSingleShot(True)
        self._draft_timer.setInterval(1500)
        self._draft_timer.timeout.connect(self._save_edit_draft)
        self._draft_record_id: int | None = None
        # Whether the last transcript edit reached the library.
        self._last_persist_ok = True
        self._setup_ui()
        on_language_changed(self._retranslate)
        self._document_session = DocumentSession()
        self._register_document_session_consumers()
        self.command_palette = CommandPalette(self)
        self.command_palette.bind_run_view(self.run_view)
        self.command_palette.bind_actions(self._palette_menu_actions)
        self.command_palette.record_requested.connect(self._open_record_view)
        self.command_palette.recipe_requested.connect(self._select_recipe_from_palette)
        self.command_palette.retry_step_requested.connect(self._retry_recipe_step_from_palette)
        self.command_palette.bind_bookmarks(self.open_record_bookmarks)
        self.command_palette.bookmark_requested.connect(self._open_bookmark)
        self._connect_signals()
        self.setAcceptDrops(True)
        # Apply saved mic device
        cfg = get_config()
        self.recorder_widget.set_device(cfg.mic_device_index)
        self._apply_tray_config()
        self._maybe_show_first_run()
        # Show what a previous session left in the queue (nothing starts).
        restored = self.queue_controller.restore()
        if restored:
            self.status_bar.show_queue(True)
            show_toast(self, tr("queue_restored", count=restored), kind="info")
        # Recordings a crash, a disk error or an early close left behind.
        self.recording_recovery = RecordingRecoveryController(self)
        self._shutdownables.append(self.recording_recovery)
        QTimer.singleShot(0, self.recording_recovery.offer)
        # A job_runs row can only stay 'running' while the process that
        # wrote it is alive (see run_store.save_run's docstring) — one
        # still 'running' at startup means that process died mid-run
        # without ever closing it out. Flip those to 'interrupted' before
        # the Library reads job_runs below, so a dead run's card offers
        # "Продолжить" (B2, docs/IMPROVEMENT_PLAN_2026-08.ru.md) instead
        # of forever reading as still in progress.
        try:
            from application import run_store
            run_store.mark_stale_running_as_interrupted()
        except Exception as exc:
            logger.warning("Failed to mark stale job_runs as interrupted: %s", exc)
        # The Library is the startup page but nothing else triggers its
        # first load — every other refresh() call is a reaction to
        # navigating back to it or saving a new record, neither of which
        # has happened yet on a cold start.
        self.library_view.refresh()
        if os.environ.get("WHISPERED_UI_GALLERY") != "1":
            self._start_gpu_detection()

    @property
    def _current_result(self) -> TranscriptionResult | None:
        """The transcription result every panel is currently showing.

        Read-only and delegates to DocumentSession, which is the single
        place that sets it (see DocumentSession.apply_result()) — a stray
        ``self._current_result = ...`` anywhere in this file would raise
        AttributeError immediately rather than silently going out of sync
        with what the panels actually display.
        """
        return self._document_session.current_result

    def closeEvent(self, event):
        """Handle window close - cleanup resources.

        Every panel/worker with background work registers itself in
        ``self._shutdownables`` as it's constructed (see __init__ and
        _setup_ui); this used to be a hand-maintained ladder of
        ``hasattr`` guards here, including direct access to another
        panel's private state (``book_panel._batch_worker``). See
        ui/shutdownable.py.
        """
        if not self._prepare_leave() or not self.recording_recovery.finish_before_close():
            event.ignore()
            return
        self._save_window_state()
        if self._tray is not None:
            self._tray.hide()
        for shutdownable in self._shutdownables:
            shutdownable.shutdown()
        event.accept()

    def _open_shortcuts(self) -> None:
        from ui.shortcuts_dialog import ShortcutsDialog

        ShortcutsDialog(self.menuBar(), self).exec()

    def _apply_tray_config(self) -> None:
        """Show or hide the menu-bar / tray icon per Config.tray_icon_enabled."""
        from ui.tray import TrayController

        wanted = bool(get_config().tray_icon_enabled)
        if os.environ.get("WHISPERED_UI_GALLERY") == "1" or not TrayController.available():
            wanted = False
        if wanted and self._tray is None:
            self._tray = TrayController(
                self,
                status_text=self._tray_status_text,
                recording=self.recorder_widget.is_recording,
            )
        if self._tray is not None:
            (self._tray.show if wanted else self._tray.hide)()

    def _tray_status_text(self) -> str:
        """The status bar's line while something is running, else ""."""
        busy = (
            self.recipe_run.is_running()
            or self.recorder_widget.is_recording()
            or self.cancel_btn.isVisible()
        )
        return self.status_label.text() if busy else ""

    def _save_window_state(self) -> None:
        """Remember the window's geometry and the Library's width."""
        if os.environ.get("WHISPERED_UI_GALLERY") == "1":
            return
        cfg = get_config()
        cfg.window_geometry = self.saveGeometry().toBase64().data().decode("ascii")
        if hasattr(self, "workspace_shell"):
            cfg.library_width = self.workspace_shell.library_width()
        save_config()

    def _restore_window_geometry(self) -> None:
        saved = get_config().window_geometry or ""
        if not saved or os.environ.get("WHISPERED_UI_GALLERY") == "1":
            return
        try:
            self.restoreGeometry(QByteArray.fromBase64(saved.encode("ascii")))
        except Exception as exc:
            logger.debug("Ignoring unreadable window geometry: %s", exc)


    def _setup_ui(self):
        """Build the persistent Library | Document workspace."""
        self._build_window_chrome()
        self._build_library_section()
        self._build_queue_section()
        self._build_recorder_section()
        self._build_live_section()
        self._build_record_section()

    def _retranslate(self) -> None:
        """Re-pull every persistent caption after a live UI-language switch.

        Registered with ``core.i18n.on_language_changed`` in ``__init__``.
        Each child panel that owns translatable text subscribes itself the
        same way; this method only covers the chrome MainWindow builds
        directly — the menu bar, the document tabs, and a handful of
        status-area widgets. Transient strings (status-bar operation text,
        toasts) are not touched here: they are re-emitted in the active
        language the next time their operation runs.
        """
        for obj, key, setter in getattr(self, "_i18n_menu_items", []):
            getattr(obj, setter)(tr(key))
        for widget, key in getattr(self, "_i18n_doc_tabs", []):
            idx = self.main_tabs.indexOf(widget)
            if idx != -1:
                self.main_tabs.setTabText(idx, tr(key))
        if hasattr(self, "_add_tab_menu"):
            self._refresh_tab_markers()
            self._refresh_tab_visibility()
        if hasattr(self, "_folder_hint_label"):
            self._refresh_folder_hint()
        if hasattr(self, "_draft_queue_button"):
            self._draft_queue_button.setText(tr("draft_open_queue"))
        if hasattr(self, "progress_timeline"):
            self.progress_timeline.stages = [
                tr(k) for k in self._timeline_stage_keys
            ]
        if hasattr(self, "run_view"):
            self.run_view.set_step_labels(
                {d.name: tr(d.label_key) for d in STEP_DEFINITIONS}
            )
        if hasattr(self, "_drop_overlay"):
            self._drop_overlay.setText(tr("drop_overlay"))
        if hasattr(self, "command_palette"):
            self.command_palette.bind_actions(self._palette_menu_actions)

    def _build_window_chrome(self) -> None:
        """Create the window and the vertical host for shell + status."""
        self.setWindowTitle("Whispered")
        if sys.platform == "darwin":
            unify = getattr(self, "setUnifiedTitleAndToolbarOnMac", None)
            if callable(unify):
                unify(True)
        self.setMinimumSize(900, 550)
        self.resize(1100, 700)
        self._restore_window_geometry()

        self._palette_menu_actions = self._init_menu_bar()

        central = QWidget()
        self.setCentralWidget(central)
        self._workspace_layout = QVBoxLayout(central)
        self._workspace_layout.setContentsMargins(0, 0, 0, 0)
        self._workspace_layout.setSpacing(0)

    def _init_menu_bar(self) -> "list":
        """Build the global menu bar (native on macOS) from one
        declarative table instead of ~24 repeated construct-and-addAction
        blocks (B12, docs/IMPROVEMENT_PLAN_2026-08.ru.md).

        Returns the QActions marked ``in_palette=True`` — MainWindow
        hands this straight to ``CommandPalette.bind_actions()`` so the
        command palette's generic-action rows are exactly these QActions,
        not a second hardcoded list that could silently drift from what
        the menu bar actually offers.
        """
        from PyQt6.QtGui import QAction, QKeySequence

        _SEPARATOR = ""  # an empty label key marks a menu separator
        # macOS moves an action into the application ("Whispered") menu
        # only when it carries the matching QAction.MenuRole. Qt can guess
        # the role from the *English* caption ("Settings" → PreferencesRole),
        # but once the UI language is Russian the caption no longer matches
        # any heuristic, the role stays NoRole, and the item is dropped
        # from the native menu bar entirely — Preferences became
        # unreachable after switching to Russian. Pin the role explicitly
        # so it survives translation.
        _MENU_ROLES = {
            "menu_settings": QAction.MenuRole.PreferencesRole,
        }
        # (menu_key, label_key, shortcut(s) "A|B", slot, in_palette). label_key is
        # also what the palette row shows via action.text() — see
        # ui/command_palette.py's module docstring for why that matters.
        table = (
            ("menu_file", "menu_new_record", "", self._show_new_draft, True),
            ("menu_file", "menu_open", "Ctrl+O", self._menu_open_file, False),
            ("menu_file", "menu_export", "Ctrl+E", self._export_result, True),
            ("menu_file", "menu_export_project", "", lambda: self.project.export_open_record(), True),
            ("menu_file", "menu_import_project", "", lambda: self.project.import_project(), True),
            ("menu_file", "yt_publish_btn", "", self.youtube_publish.open_dialog, True),
            ("menu_file", "menu_yt_queue", "", lambda: self.youtube_publish.open_queue(), True),
            ("menu_file", "menu_run_youtube_package", "", self._menu_run_youtube_package, True),
            ("menu_file", _SEPARATOR, "", None, False),
            ("menu_file", "menu_settings", "Ctrl+,", self._open_settings, True),
            ("menu_file", "menu_close_window", "Ctrl+W", self.close, False),

            ("menu_edit", "menu_undo", "", self._trigger_undo, False),
            ("menu_edit", "menu_find", "", self._trigger_find, False),
            ("menu_edit", _SEPARATOR, "", None, False),
            ("menu_edit", "menu_copy_transcript", "Ctrl+Shift+C", self._copy_to_clipboard, False),

            ("menu_view", "menu_toggle_theme", "", self._toggle_theme, False),
            ("menu_view", "menu_toggle_library", "", self._toggle_library_sidebar, False),
            ("menu_view", "menu_show_queue", "", lambda: self.status_bar.show_queue(True), True),

            ("menu_go", "menu_go_library", "Ctrl+1", self._menu_focus_library, True),
            ("menu_go", "menu_go_article", "Ctrl+2", self._menu_show_articles, False),
            ("menu_go", "menu_go_live", "", lambda: self._on_section_changed("live"), True),
            ("menu_go", "menu_go_recipe_editor", "Ctrl+3", self._open_recipe_editor, False),
            # Cover workspace (docs/IMPROVEMENT_PLAN_2026-08.ru.md, A5):
            # before this, the only entrance was one button in the
            # Library panel — not the menu bar, the command palette, or
            # reachable from the record a cover is actually made for.
            ("menu_go", "menu_go_cover", "Ctrl+4", lambda: self._on_section_changed("cover"), False),

            ("menu_transcribe", "menu_start_transcription", "Ctrl+T", self._start_transcription, False),
            ("menu_transcribe", "menu_toggle_recording", "Ctrl+R", self._menu_toggle_recording, False),
            ("menu_transcribe", "menu_detect_speakers", "", self.speaker_detection.start, True),

            ("menu_playback", "menu_play_pause", "Space|K", self._space_play_pause, False),
            ("menu_playback", "menu_seek_back", "J", lambda: self._playback_key(lambda: self.player.seek_relative(-10)), True),
            ("menu_playback", "menu_seek_forward", "L", lambda: self._playback_key(lambda: self.player.seek_relative(10)), True),
            ("menu_playback", "menu_add_bookmark", "B", lambda: self._playback_key(self._add_bookmark), True),
            ("menu_playback", _SEPARATOR, "", None, False),
            ("menu_playback", "menu_speed_down", "[", lambda: self._playback_key(lambda: self.player.speed_step(-1)), True),
            ("menu_playback", "menu_speed_up", "]", lambda: self._playback_key(lambda: self.player.speed_step(1)), True),

            ("menu_video", "video_export_edl", "", self._trigger_export_edl, False),
            ("menu_video", "video_mark_pauses", "", self._trigger_mark_pauses, False),
            ("menu_video", "video_assemble_draft", "", self._trigger_assemble_mp4, False),

            ("menu_library", "menu_refresh_library", "", lambda: self.library_view.refresh(), False),
            ("menu_library", _SEPARATOR, "", None, False),
            ("menu_library", "menu_clear_history", "", lambda: self.library_view.clear_all(), False),

            ("menu_help", "menu_shortcuts", "Ctrl+/", self._open_shortcuts, True),
            ("menu_help", "menu_help_docs", "", self._open_help_docs, False),
        )

        menubar = must(self.menuBar())
        menubar.setNativeMenuBar(True)
        menus: dict[str, QMenu] = {}
        palette_actions = []
        # (object, key, setter) triples re-applied by _retranslate() on a
        # live UI-language switch (menu titles + action captions).
        self._i18n_menu_items: list[tuple] = []
        for menu_key, label_key, shortcut, slot, in_palette in table:
            menu = menus.get(menu_key)
            if menu is None:
                menu = must(menubar.addMenu(tr(menu_key)))
                menus[menu_key] = menu
                self._i18n_menu_items.append((menu, menu_key, "setTitle"))
            if label_key == _SEPARATOR:
                menu.addSeparator()
                continue
            action = QAction(tr(label_key), self)
            if label_key in _MENU_ROLES:
                action.setMenuRole(_MENU_ROLES[label_key])
            if shortcut:
                # "A|B": one action, several keys (Space and K both play).
                action.setShortcuts([QKeySequence(key) for key in shortcut.split("|")])
            if slot is not None:
                action.triggered.connect(slot)
            menu.addAction(action)
            self._i18n_menu_items.append((action, label_key, "setText"))
            if in_palette:
                palette_actions.append(action)
        return palette_actions

    # ── menu targets ─────────────────────────────────────────────────
    # Each of these navigates to the screen the action actually happens
    # on before performing it. Firing them blind is what the menu bar
    # used to do, and from the wrong screen it looked like nothing
    # happened at all: the file dialog fed a file selector on a page the
    # user could not see, Go > Article switched a tab inside a hidden
    # QTabWidget, and Go > Library focused a QLineEdit that is not on
    # screen while the Library is collapsed.

    def _menu_open_file(self) -> None:
        self._show_new_draft()
        self.file_selector.browse_btn.click()

    def _menu_focus_library(self) -> None:
        if get_config().library_collapsed:
            self.workspace_shell.set_library_collapsed(False)
        # A window too narrow for the Library keeps it hidden by force;
        # the command still has to show it, or focus lands nowhere.
        self.workspace_shell.show_library()
        self.library_view.focus_search()

    def _menu_show_articles(self) -> None:
        self._stack.setCurrentIndex(self._record_index)
        self._show_tab(self.article_view)

    def _menu_run_youtube_package(self) -> None:
        """File > Create YouTube package (also in Ctrl+K): the one way to
        run the "youtube_package" step on its own for the open record —
        e.g. one transcribed with another recipe. Shows the YouTube tab
        first so the progress and the result land where the user looks."""
        if not self._current_result:
            show_toast(self, tr("yt_run_needs_record"), kind="info")
            return
        self._stack.setCurrentIndex(self._record_index)
        self._show_tab(self.youtube_panel)
        self._start_youtube_job()

    def _menu_toggle_recording(self) -> None:
        self._stack.setCurrentIndex(self._start_index)
        self.start_view.set_source("recorder")
        self.recorder_widget.toggle_recording()

    def _trigger_undo(self) -> None:
        """Trigger undo on the currently focused widget if supported."""
        from PyQt6.QtWidgets import QApplication
        undo = getattr(QApplication.focusWidget(), "undo", None)
        if callable(undo):
            undo()

    def _trigger_find(self) -> None:
        """Open transcript search when a record is the active workspace."""
        if (
            hasattr(self, "transcript_view")
            and hasattr(self, "_stack")
            and self._stack.currentIndex() == self._record_index
        ):
            self.transcript_view.open_find()

    def _trigger_export_edl(self) -> None:
        if hasattr(self, "cut_view"):
            self.cut_view.video_panel._export_btn.click()

    def _trigger_mark_pauses(self) -> None:
        if hasattr(self, "cut_view"):
            self.cut_view.video_panel._mark_btn.click()

    def _trigger_assemble_mp4(self) -> None:
        if hasattr(self, "cut_view"):
            self.cut_view.video_panel._assemble_btn.click()

    def _toggle_theme(self) -> None:
        """Flip dark/light theme immediately, mirroring what Settings' Apply does."""
        from ui.theme import apply_theme
        cfg = get_config()
        new_theme = "light" if cfg.theme == "dark" else "dark"
        cfg.theme = new_theme
        save_config()
        app = QApplication.instance()
        if app:
            apply_theme(app, new_theme)

    def _toggle_library_sidebar(self) -> None:
        collapsed = not get_config().library_collapsed
        self.workspace_shell.set_library_collapsed(collapsed)

    def _open_help_docs(self) -> None:
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl("https://github.com/samoilovda/Whispered"))

    def _build_library_section(self) -> None:
        """Create the shared source widgets and persistent Library."""
        self.transcribe_options = TranscribeOptions()
        self.model_combo = self.transcribe_options.model_combo
        self.language_combo = self.transcribe_options.language_combo
        self.translate_checkbox = self.transcribe_options.translate_checkbox
        self.perf_combo = self.transcribe_options.perf_combo
        self.diarization_checkbox = self.transcribe_options.diarization_checkbox

        # Recorder widget lives on its own sidebar section now; still
        # created here so the settings handler and the Ctrl+R shortcut
        # keep a single stable reference.
        self.recorder_widget = RecorderWidget()
        self.recorder_widget.file_ready.connect(self._on_recording_ready)
        self.recorder_widget.error.connect(self._on_recording_error)
        self._shutdownables.append(self.recorder_widget)

        self.file_selector = FileSelector()
        self._shutdownables.append(self.file_selector)
        self.file_selector.set_compact(self.height() < 650)

        # Batch Processing Panel lives on its own sidebar section (Queue);
        # still created here so signal wiring stays with the rest of setup.
        self.batch_panel = BatchPanel()
        self.batch_panel.start_requested.connect(self._start_batch_processing)
        self._shutdownables.append(self.batch_panel)
        # The persistent, recipe-aware queue (UX-14): stores what is queued,
        # runs each file's recipe steps after its transcription, retries
        # and resumes.
        from ui.queue_controller import QueueController

        from ui.project_controller import ProjectController

        self.project = ProjectController(self)
        self._shutdownables.append(self.project)
        self.queue_controller = QueueController(self)
        self.queue_controller.wire()
        self.queue_controller.library_changed.connect(lambda: self.library_view.refresh())
        self._shutdownables.append(self.queue_controller)

        # Watch folder (B5b): new supported files dropped into a
        # configured local directory join the same queue a multi-file
        # drop does (B5a) — see _apply_watch_folder_config().
        from core.watch_folder import WatchFolderService
        self._watch_folder_service = WatchFolderService(self)
        self._watch_folder_service.file_found.connect(self._on_watch_folder_file_found)
        self._apply_watch_folder_config()

        # "New recording" offer: once a new recording in the source folder
        # (Zoom's) finishes converting, ask which recipe to run it through
        # — see _apply_recording_offer_config().
        from core.recording_watch import RecordingWatchService
        self._recording_watch = RecordingWatchService(self)
        self._recording_watch.recording_ready.connect(self._on_new_recording_ready)
        self._recording_offers: "list[str]" = []
        self._recording_offer_dialog: RecordingOfferDialog | None = None
        self._apply_recording_offer_config()
        # Offers left unanswered or put off last time come back now.
        QTimer.singleShot(1500, self._reoffer_waiting_recordings)

        # Course Capture Panel — same "persistent status surface" placement
        # as Batch (see _build_queue_section): a queue of lessons captured
        # one at a time via the Live system-audio pipeline instead of files.
        self.course_capture_panel = CourseCapturePanel()
        self.course_capture_panel.lesson_saved.connect(self._on_course_lesson_saved)
        self.course_capture_panel.asr_busy = self._asr_busy_label
        self._shutdownables.append(self.course_capture_panel)

        # Book Pipeline Panel — created here (not mode-gated) so its
        # connection-check timers start with the rest of setup; it's shown
        # as its own tab on the Record view (see content_tabs below).
        self.book_panel = BookPanel()
        self.book_panel.run_single_requested.connect(self._start_book_job)
        self.book_panel.cancel_requested.connect(lambda: self._cancel_operation("book"))
        self.book_panel.book_action_done.connect(
            lambda message: show_toast(self, message, kind="success")
        )
        self._shutdownables.append(self.book_panel)

        self.library_view = LibraryView()
        self.library_view.open_record.connect(self._open_record_view)
        self.library_view.open_record_at.connect(self._open_bookmark)
        self.library_view.resume_run.connect(self.recipe_run.resume)
        self.library_view.open_cover.connect(lambda: self._on_section_changed("cover"))
        self.library_view.record_renamed.connect(self._on_record_renamed)
        self.library_view.records_deleted.connect(self.lifecycle.on_records_deleted)
        self.library_view.delete_blocked = self.lifecycle.delete_blocked

    def _build_queue_section(self) -> None:
        """Queue is mounted in the persistent status surface later."""

    def _build_recorder_section(self) -> None:
        """Recorder is mounted as a StartView source later."""

    def _build_live_section(self) -> None:
        """Create Live once; StartView owns its visible placement."""
        self.live_view = LiveView()
        self.live_runtime = LiveRuntime(self)
        self._shutdownables.append(self.live_view)
        self._shutdownables.append(self.live_runtime)
        self._shutdownables.append(self.live_session)
        self.live_session.wire()
        self.live_runtime.source_state_changed.connect(self.live_view.set_source_state)
        self.live_runtime.level_changed.connect(self.live_view.set_level)
        self.live_runtime.finished.connect(self._on_live_finished)
        self.live_runtime.session_state_changed.connect(self.live_view.set_session_state)
        self.live_runtime.session_state_changed.connect(
            lambda state: self.start_view.set_live_session_active(
                str(getattr(state, "value", state)) in {"starting", "running", "paused", "finalizing"}
            )
        )
        self.live_view.open_record_requested.connect(self._open_completed_live)

    def _build_record_section(self) -> None:
        """Build the record view: document tabs, the new-draft screen and the shell."""
        self.record_view = RecordView()
        self.record_view.back_requested.connect(self._show_library)
        self.record_view.export_requested.connect(self._export_result)
        self.record_view.export_preset_requested.connect(self._export_preset)
        self.record_view.rename_requested.connect(self._rename_open_record)
        self.record_view.reveal_requested.connect(self._reveal_record_files)
        self.record_view.delete_requested.connect(self._delete_open_record)
        self.record_view.run_summary_clicked.connect(self._on_run_chip_clicked)
        # cover_view.set_segments() is already a DocumentSession consumer
        # (see _register_document_session_consumers) — the open record's
        # segments are already loaded by the time this button is clickable.
        self.record_view.cover_requested.connect(lambda: self._on_section_changed("cover"))
        self.record_view.versions_requested.connect(self._open_versions_dialog)

        # Audio player (hidden when multimedia backend unavailable)
        self.player = PlayerWidget()
        self.player.bookmark_menu_requested.connect(self._show_bookmark_menu)

        # One tab row holds the transcript and every generated material.
        self.main_tabs = QTabWidget()

        self.transcript_view = TranscriptView()
        self.main_tabs.addTab(self.transcript_view, tr("tab_transcript"))

        self.cleaned_view = CleanedTextView()
        self.cleaned_view.generate_requested.connect(self._start_text_cleaning)
        self.main_tabs.addTab(self.cleaned_view, tr("tab_cleaned"))

        self.article_view = ArticleView()
        self.article_view.generate_requested.connect(self._start_generate_all)

        self.chat_panel = ChatPanel()
        self._shutdownables.append(self.chat_panel)

        self.insights_panel = InsightsPanel()
        self.insights_panel.generate_requested.connect(self._start_insights_job)
        self._shutdownables.append(self.insights_panel)

        self.cut_view = CutView()
        self.cut_view.video_panel.export_edl_requested.connect(self._export_edl)
        self.cut_view.video_panel.mark_pauses_requested.connect(self._mark_pauses)
        self.cut_view.video_panel.assemble_requested.connect(self._assemble_draft)

        self.youtube_panel = YouTubePanel()
        self.youtube_panel.generate_requested.connect(self._start_youtube_job)
        self.transcript_view.set_chapter_check(self.youtube_panel.can_add_chapter)
        self.transcript_view.chapter_requested.connect(self._add_chapter_from_transcript)
        self.transcript_view.bookmark_requested.connect(lambda seconds: self._add_bookmark(seconds))
        self.transcript_view.cut_requested.connect(self.cut_view.set_cut)
        self.cut_view.plan_changed.connect(self._save_cut_plan)
        self.cut_view.cut_changed.connect(self._on_cut_changed)
        self._shutdownables.append(self.youtube_panel)

        # The generator panels plus Cut/Chat are plain tabs on the same
        # main_tabs widget as the transcript and cleaned text.
        self.main_tabs.addTab(self.article_view, tr("tab_articles"))
        self.main_tabs.addTab(self.youtube_panel, tr("tab_youtube"))
        self.main_tabs.addTab(self.book_panel, tr("tab_book"))
        self.main_tabs.addTab(self.insights_panel, tr("tab_insights"))
        self.subtitle_view = SubtitleView()
        self.subtitle_view.listen_requested.connect(self._listen_range)
        self.subtitle_view.message.connect(lambda text, kind: show_toast(self, text, kind=kind))
        self.main_tabs.addTab(self.subtitle_view, tr("tab_subtitles"))
        self.clips_view = ClipsView()
        self._shutdownables.append(self.clips_view)
        self.clips_view.listen_requested.connect(self._listen_range)
        self.clips_view.listen_sequence.connect(self._listen_sequence)
        self.clips_view.message.connect(lambda text, kind: show_toast(self, text, kind=kind))
        self.clips_view.playhead = self.player.current_position
        self.clips_view.passage = self.transcript_view.selected_passage
        self.transcript_view.passage_changed.connect(self.clips_view.update_passage_availability)
        self.clips_view.source = lambda: self._source_filepath or self.file_selector.get_file() or ""
        self.clips_view.kept = lambda: self.cut_view.get_kept_segments()
        self.clips_view.cues = self.subtitle_view.cues
        self.main_tabs.addTab(self.clips_view, tr("tab_clips"))
        self.main_tabs.addTab(self.cut_view, tr("tab_cut"))
        self.main_tabs.addTab(self.chat_panel, tr("tab_chat"))
        # (widget, key) pairs so _retranslate() can re-label the tabs by
        # widget rather than by a hard-coded index after a language switch.
        self._i18n_doc_tabs: list[tuple] = [
            (self.transcript_view, "tab_transcript"),
            (self.cleaned_view, "tab_cleaned"),
            (self.article_view, "tab_articles"),
            (self.youtube_panel, "tab_youtube"),
            (self.book_panel, "tab_book"),
            (self.insights_panel, "tab_insights"),
            (self.subtitle_view, "tab_subtitles"),
            (self.clips_view, "tab_clips"),
            (self.cut_view, "tab_cut"),
            (self.chat_panel, "tab_chat"),
        ]
        self._init_material_tabs()
        self.record_view.set_content_widgets(self.player, self.main_tabs)

        self._stack = QStackedWidget()
        folder_source = QWidget()
        folder_layout = QVBoxLayout(folder_source)
        folder_layout.setContentsMargins(0, 0, 0, 0)
        folder_hint = QLabel()
        folder_hint.setProperty("role", "muted")
        folder_hint.setWordWrap(True)
        folder_layout.addWidget(folder_hint)
        self._folder_hint_label = folder_hint
        queue_button = AnimatedButton(tr("draft_open_queue"))
        queue_button.clicked.connect(lambda: self.status_bar.toggle_queue())
        self._draft_queue_button = queue_button
        folder_layout.addWidget(queue_button)
        folder_layout.addStretch()
        self.start_view = StartView(
            self.file_selector,
            self.recorder_widget,
            self.live_view,
            self.live_view.options_panel,
            folder_source,
            self.transcribe_options,
            self._resolve_recipe,
        )
        self.start_view.process_requested.connect(self._start_transcription)
        self.start_view.configure_recipe_requested.connect(self._open_recipe_editor)
        self.start_view.fix_requested.connect(self._on_readiness_fix)
        self.start_view.profile_applied.connect(self._on_asr_profile_applied)
        self.start_view.recipe_changed.connect(lambda _key: self._refresh_folder_hint())
        self._refresh_folder_hint()
        self._start_index = self._stack.addWidget(self.start_view)
        self._record_index = self._stack.addWidget(self.record_view)
        self.cover_view = CoverView(insights_cache=self._insights_cache)
        self._shutdownables.append(self.cover_view)
        self._cover_return_index: int | None = None
        self.cover_view.back_requested.connect(self._leave_cover)
        self.cover_view.save_requested.connect(self._save_cover)
        self._cover_index = self._stack.addWidget(self.cover_view)
        # Run view (docs/UI_REDESIGN_PLAN_2026-09.ru.md, B4): one row per
        # step in the whole registry, fixed order — RunView.bind_run() hides
        # the rows the active recipe does not include. It stays a pure
        # status/retry feed (no per-row viewer, see ui/run_view.py's module
        # docstring): a step's content is shown on its own main_tabs tab
        # instead, since a widget already tabbed into RecordView can't also
        # be reparented into a RunView row.
        self.run_view = RunView(
            step_order=[d.name for d in STEP_DEFINITIONS],
            labels={d.name: tr(d.label_key) for d in STEP_DEFINITIONS},
        )
        self.recipe_run.wire()
        self.run_view.open_record_requested.connect(
            lambda: self._stack.setCurrentIndex(self._record_index)
        )
        self.run_view.back_requested.connect(self._leave_run)
        self.run_view.fix_requested.connect(self._on_readiness_fix)
        self.record_view.relink_requested.connect(self._relink_media)
        self.run_view.publish_requested.connect(self.youtube_publish.open_dialog)
        self.youtube_panel.publish_requested.connect(self.youtube_publish.open_dialog)
        self._run_index = self._stack.addWidget(self.run_view)

        self.workspace_shell = WorkspaceShell(self.library_view, self._stack)
        self.workspace_shell.new_requested.connect(self._show_new_draft)
        self.workspace_shell.palette_requested.connect(lambda: self.command_palette.open_palette())
        self.workspace_shell.queue_requested.connect(lambda: self.status_bar.toggle_queue())
        self._workspace_layout.addWidget(self.workspace_shell, stretch=1)

        self.status_bar = StatusBar()
        self.status_label = self.status_bar.status_label
        self.progress_bar = self.status_bar.progress
        self.cancel_btn = self.status_bar.cancel_button
        # Its tooltip names what it would stop. A filter object of its own,
        # parented to the button: the window itself is not a filter.
        self.operations = OperationController(self)
        self.export_flow = ExportFlowController(self)
        self.status_bar.device_selected.connect(self._set_use_gpu)
        self.status_bar.settings_requested.connect(self._open_settings)
        self.status_bar.llm_refresh_requested.connect(self.book_panel.refresh_connection)
        self.status_bar.set_whisper_model(get_config().default_model)
        self.transcribe_options.changed.connect(
            lambda: self.status_bar.set_whisper_model(get_config().default_model))
        self.status_bar.cancel_requested.connect(self._cancel_operation)
        self.status_bar.bind_queue(self.batch_panel)
        self.batch_panel.queue_changed.connect(self.status_bar.set_queue_count)
        self.status_bar.bind_course(self.course_capture_panel)
        self.course_capture_panel.queue_changed.connect(self.status_bar.set_course_count)
        # Course Capture sits on the same not-GA system-audio pipeline as
        # Live (see Config.live_transcription_enabled) and follows the same
        # opt-in gate rather than shipping ahead of it.
        self.status_bar.set_course_available(get_config().live_transcription_enabled)
        self.book_panel.connection_changed.connect(self.status_bar.set_llm_status)
        self.book_panel.connection_changed.connect(self.start_view.set_llm_status)
        self.progress_timeline = ProgressTimeline()
        self._timeline_stage_keys = (
            "timeline_select", "timeline_extract", "timeline_transcribe",
            "timeline_diarize", "timeline_clean", "timeline_generate",
        )
        self.progress_timeline.stages = [tr(k) for k in self._timeline_stage_keys]
        self.progress_timeline.setVisible(False)
        self.status_bar.add_detail_widget(self.progress_timeline)
        self._workspace_layout.addWidget(self.status_bar)
        self.transcribe_btn = self.start_view.process_button
        self._update_device_badge()

    def _on_section_changed(self, key: str) -> None:
        """Compatibility entry point: top-level destinations are start sources."""
        if key == "cover":
            if self._stack.currentIndex() != self._cover_index:
                self._cover_return_index = self._stack.currentIndex()
            self._stack.setCurrentIndex(self._cover_index)
            self.status_bar.show_queue(False)
            return
        self._stack.setCurrentIndex(self._start_index)
        self.status_bar.show_queue(key == "queue")
        if key in {"recorder", "live"}:
            self.start_view.set_source(key)
        elif key == "queue":
            self.start_view.set_source("folder")
        else:
            self.start_view.set_source("file")
        if key == "live" and os.environ.get("WHISPERED_UI_GALLERY") != "1":
            self.live_view.setup.refresh_targets()

    def _leave_cover(self) -> None:
        """The Cover workspace's Back: to the page it was opened from (the
        open record, usually), else the start page."""
        index = self._cover_return_index
        if index is None or index == self._cover_index:
            index = self._start_index
        self._stack.setCurrentIndex(index)
        self.status_bar.show_queue(False)

    def _save_cover(self) -> None:
        """Cover's "Save to record": write the record's ``cover.png`` through
        the recipe's own cover step (same PNG and manifest the YouTube
        package and the next recipe run reuse), on a worker."""
        from core.cover_worker import CoverWorker

        result, record_id = self._current_result, self._last_record_id
        if result is None or record_id is None:
            show_toast(self, tr("cover_save_needs_record"), kind="info")
            return
        self.cover_view.set_provenance(record_id, self._record_source_path or self._source_filepath)
        self.cover_view.render_preview()
        context = build_step_context(
            self._source_filepath or "",
            result,
            record_id,
            artifact_source=self._artifact_source(),
            params=self.cover_view.render_params(),
        )
        runner = STEP_REGISTRY["cover"].make_runner(context)
        worker = CoverWorker(lambda **_ignored: runner(), parent=self)
        self.cover_view.inspector.save_button.setEnabled(False)

        def finish(message: str, kind: Literal["success", "error"]) -> None:
            self.cover_view.inspector.save_button.setEnabled(self._last_record_id is not None)
            show_toast(self, message, kind=kind)

        def saved(_payload) -> None:
            self.cover_view.mark_cover_saved()
            finish(tr("cover_saved"), "success")

        worker.result.connect(saved)
        worker.error.connect(lambda msg: finish(tr("cover_save_failed", detail=msg), "error"))
        self._registry.register(worker, name=f"save_cover_{id(worker)}")
        worker.start()

    def _leave_run(self) -> None:
        """The run screen's Back: to the open record if there is one, else
        the start page. The run itself continues (the record's run chip
        leads back here)."""
        if self._current_result is not None:
            self._stack.setCurrentIndex(self._record_index)
        else:
            self._stack.setCurrentIndex(self._start_index)

    def _show_new_draft(self) -> None:
        if not self._prepare_leave():
            return
        self._stack.setCurrentIndex(self._start_index)
        self.start_view.set_source("file")

    def _show_library(self) -> None:
        """Navigate back to the Library page (from the Record view) and
        refresh the list in case anything changed while a record was open."""
        self._stack.setCurrentIndex(self._start_index)
        self.library_view.refresh()

    # ── Record tabs: shown when they have something to show ──────────
    # Transcript, Cut and Chat are always there. A material's tab (cleaned
    # text, articles, YouTube, insights, book) appears once it has content
    # or is being made, or after the user asks for it from the "+" menu at
    # the end of the tab row — where its own empty state offers to create
    # it. Nothing is generated by revealing a tab.

    def _init_material_tabs(self) -> None:
        self._material_tabs = (
            self.cleaned_view, self.article_view, self.youtube_panel,
            self.book_panel, self.insights_panel, self.subtitle_view, self.clips_view,
        )
        self._revealed_tabs: set[int] = set()
        self._record_artifacts: set[str] = set()
        self._tab_refresh_timer = QTimer(self)
        self._tab_refresh_timer.setSingleShot(True)
        self._tab_refresh_timer.setInterval(0)
        self._tab_refresh_timer.timeout.connect(self._refresh_tab_visibility)
        for panel in (self.cleaned_view, self.article_view, self.youtube_panel,
                      self.insights_panel, self.subtitle_view, self.clips_view):
            panel.content_changed.connect(self._schedule_tab_refresh)

        self._add_tab_btn = QToolButton()
        self._add_tab_btn.setProperty("role", "toolbar-icon")
        self._add_tab_btn.setIcon(get_icon("plus", IconColors.default(), 16))
        self._add_tab_btn.setToolTip(tr("record_add_tab_tooltip"))
        self._add_tab_btn.setAccessibleName(tr("record_add_tab_tooltip"))
        self._add_tab_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        # Named where there is room (UX-10): a bare "+" in the tab bar's
        # corner was easy to miss as the way to create a material.
        self._add_tab_btn.setText(tr("record_add_material"))
        self._add_tab_menu = QMenu(self._add_tab_btn)
        self._add_tab_menu.setToolTipsVisible(True)
        self._add_tab_btn.setMenu(self._add_tab_menu)
        self.main_tabs.setCornerWidget(self._add_tab_btn, Qt.Corner.TopRightCorner)
        self._refresh_tab_visibility()

    def _schedule_tab_refresh(self) -> None:
        self._tab_refresh_timer.start()

    def _tab_has_content(self, widget) -> bool:
        if widget is self.cleaned_view:
            return self.cleaned_view.has_content() or self.cleaned_view.is_busy()
        if widget is self.article_view:
            return self.article_view.has_articles() or self.article_view.is_busy()
        if widget is self.youtube_panel:
            return self.youtube_panel.has_content()
        if widget is self.insights_panel:
            return self.insights_panel.has_content()
        if widget is self.subtitle_view:
            return self.subtitle_view.has_content()
        if widget is self.clips_view:
            return self.clips_view.has_content()
        if widget is self.book_panel:
            return self.book_panel.has_book() or "book" in self._record_artifacts
        return True

    def _refresh_tab_visibility(self) -> None:
        hidden = []
        for widget in self._material_tabs:
            index = self.main_tabs.indexOf(widget)
            visible = self._tab_has_content(widget) or id(widget) in self._revealed_tabs
            self.main_tabs.setTabVisible(index, visible)
            if not visible:
                hidden.append(widget)
        if not self.main_tabs.isTabVisible(self.main_tabs.currentIndex()):
            self.main_tabs.setCurrentIndex(0)
        self._refresh_tab_markers()
        self._add_tab_menu.clear()
        for widget in hidden:
            label = self.main_tabs.tabText(self.main_tabs.indexOf(widget))
            action = must(self._add_tab_menu.addAction(label))
            # Opening a material's tab never starts its generation; the tab's
            # own empty state offers that.
            action.setToolTip(tr("record_add_material_item_tip"))
            action.triggered.connect(lambda _c=False, w=widget: self._show_tab(w))
        self._add_tab_btn.setVisible(bool(hidden))
        self._apply_add_tab_label()

    def _apply_add_tab_label(self) -> None:
        """Text beside the "+" when the record pane is wide enough, icon
        only (with tooltip and accessible name) when it is not."""
        button = self._add_tab_btn
        button.setText(tr("record_add_material"))
        style = button.toolButtonStyle()
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        labelled = button.sizeHint().width()
        button.setToolButtonStyle(style)
        tabs = must(self.main_tabs.tabBar()).sizeHint().width()
        # Labelled only when the tabs and the label both fit with room to
        # spare — the tab names must never be squeezed for it.
        wide = tabs + labelled + 48 <= self.main_tabs.width()
        button.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon if wide
            else Qt.ToolButtonStyle.ToolButtonIconOnly
        )
        self._add_tab_btn.setToolTip(tr("record_add_material_tip"))
        self._add_tab_btn.setAccessibleName(tr("record_add_material"))

    _TAB_STEPS = {
        "cleaned_view": "clean",
        "article_view": "article",
        "youtube_panel": "youtube_package",
        "insights_panel": "insights",
        "book_panel": "book",
    }

    def _refresh_tab_markers(self) -> None:
        """R1: a glyph on a material's tab — ✕ its step failed in the
        last run, ◐ it was made from an older version of the transcript
        (edited since) — with the reason in the tab's tooltip."""
        stale_context = None
        if self._last_record_id is not None and self._current_result is not None:

            stale_context = build_step_context(
                self._source_filepath or "",
                self._current_result,
                self._last_record_id,
                artifact_source=self._artifact_source(),
            )
        failed: set[str] = getattr(self, "_last_run_failed_steps", set())
        keys = dict((id(widget), key) for widget, key in self._i18n_doc_tabs)
        for attr, step in self._TAB_STEPS.items():
            widget = getattr(self, attr)
            index = self.main_tabs.indexOf(widget)
            label = tr(keys.get(id(widget), ""))
            glyph, tip = "", ""
            changed_at = getattr(self, "_record_media", {}).get("changed_at", "")
            if step in failed:
                glyph, tip = " ✕", tr("record_tab_failed")
            elif stale_context is not None and changed_at and self._made_before(
                stale_context, step, changed_at,
            ):
                glyph, tip = " ◐", tr("record_tab_stale_source")
            elif stale_context is not None:
                try:
                    from application.steps import step_artifact_is_stale

                    if step_artifact_is_stale(stale_context, step):
                        glyph, tip = " ◐", tr("record_tab_stale")
                except Exception as exc:  # noqa: BLE001 - a marker is never worth an error
                    logger.debug("Stale check for %s failed: %s", step, exc)
            self.main_tabs.setTabText(index, label + glyph)
            self.main_tabs.setTabToolTip(index, tip)

    @staticmethod
    def _made_before(context, step: str, changed_at: str) -> bool:
        try:
            from application.media_relink import made_before

            return made_before(context, step, changed_at)
        except Exception as exc:  # noqa: BLE001 - a marker is never worth an error
            logger.debug("Source-change check for %s failed: %s", step, exc)
            return False

    def _show_tab(self, widget) -> None:
        """Switch to *widget*'s tab, revealing it first if it was hidden."""
        index = self.main_tabs.indexOf(widget)
        if index < 0:
            return
        if not self.main_tabs.isTabVisible(index):
            self._revealed_tabs.add(id(widget))
            self._refresh_tab_visibility()
        self.main_tabs.setCurrentIndex(index)

    # ── Record header actions ────────────────────────────────────────

    def _refresh_run_chip(self) -> None:
        """The header chip: the open record's last recipe run at a glance
        (glyph + count, never colour alone), each step in the tooltip."""
        if self.recipe_run.is_running() and self.recipe_run.record_id == self._last_record_id:
            self.record_view.set_run_summary(
                tr("record_run_running"), tr("record_run_open_tooltip"), clickable=True,
            )
            return
        record_id = self._last_record_id
        if record_id is None:
            self._last_run_failed_steps = set()
            self.record_view.set_run_summary("")
            return
        try:
            from application import run_store
            stored = run_store.load_latest_run(record_id)
        except Exception as exc:
            logger.warning("Failed to load the last run for the header: %s", exc)
            stored = None
        self._last_run_failed_steps = {
            name for name, o in (stored.outcomes if stored else {}).items()
            if o.get("status") == StepStatus.FAILED.value
        }
        self._refresh_tab_markers()
        if stored is None or not stored.outcomes:
            self.record_view.set_run_summary("")
            return
        done = (StepStatus.SUCCEEDED.value, StepStatus.SKIPPED.value)
        ok = sum(1 for o in stored.outcomes.values() if o.get("status") in done)
        failed = sum(1 for o in stored.outcomes.values() if o.get("status") == StepStatus.FAILED.value)
        other = len(stored.outcomes) - ok - failed
        recipe = self._resolve_recipe(stored.recipe)
        parts = [f"✓ {ok}"]
        if failed:
            parts.append(f"✕ {failed}")
        if other:
            parts.append(f"– {other}")
        text = f"{recipe_label(recipe)} · " + "  ".join(parts)

        glyphs = {
            StepStatus.SUCCEEDED.value: "✓", StepStatus.SKIPPED.value: "✓",
            StepStatus.FAILED.value: "✕",
        }
        lines = []
        for name, outcome in stored.outcomes.items():
            step = STEP_REGISTRY.get(name)
            label = tr(step.label_key) if step is not None else name
            line = f"{glyphs.get(outcome.get('status'), '–')} {label}"
            if outcome.get("error"):
                line += f" — {str(outcome['error'])[:80]}"
            lines.append(line)
        resumable = stored.status in ("failed", "interrupted") and (failed or other)
        if resumable:
            text += f"  ·  {tr('library_resume_run')}"
            lines.append("")
            lines.append(tr("record_run_resume_tooltip"))
        self.record_view.set_run_summary(text, "\n".join(lines), clickable=bool(resumable))

    def _on_run_chip_clicked(self) -> None:
        if self.recipe_run.is_running():
            self._stack.setCurrentIndex(self._run_index)
        elif self._last_record_id is not None:
            self.recipe_run.resume(self._last_record_id)

    def _rename_open_record(self, title: str) -> None:
        record_id = self._last_record_id
        if record_id is None:
            return
        try:
            from core.history import get_history_store
            get_history_store().set_title(record_id, title)
        except Exception as exc:
            logger.warning("Failed to rename record %s: %s", record_id, exc)
            return
        self.library_view.refresh()

    def _reveal_record_files(self) -> None:
        """Open the record's output folder (or its source's folder when
        nothing was generated yet) in the system file manager."""
        from core.paths import artifact_dir

        record_id = self._last_record_id
        if record_id is None:
            return
        target = None
        try:
            folder = artifact_dir(record_id, self._artifact_source())
            if folder.is_dir():
                target = folder
        except Exception as exc:
            logger.warning("No output folder for record %s: %s", record_id, exc)
        if target is None and self._source_filepath and Path(self._source_filepath).exists():
            target = Path(self._source_filepath).parent
        if target is None:
            show_toast(self, tr("record_no_files_yet"), kind="info")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _delete_open_record(self) -> None:
        """Header delete: see DocumentLifecycleController."""
        self.lifecycle.delete_open_record()

    def _close_open_record(self) -> None:
        self.lifecycle.close_open_record()

    # ── Bookmarks (R3) ───────────────────────────────────────────────

    def _load_bookmarks(self) -> None:
        """Read the open record's bookmarks and show them on the player's
        timeline and in the transcript."""
        bookmarks: list = []
        if self._last_record_id is not None:
            try:
                from core.history import get_history_store
                bookmarks = get_history_store().list_bookmarks(self._last_record_id)
            except Exception as exc:
                logger.warning("Failed to load bookmarks: %s", exc)
        self._bookmarks = bookmarks
        self.player.set_bookmarks([(b.at_seconds, b.note, b.id) for b in bookmarks])
        self.transcript_view.set_bookmarks([b.at_seconds for b in bookmarks])

    def open_record_bookmarks(self) -> list:
        """The open record's bookmarks (for the command palette)."""
        return list(getattr(self, "_bookmarks", []))

    def _add_bookmark(self, seconds: float | None = None, note: str = "") -> None:
        """B: bookmark the player's position (or *seconds*) in the open
        record."""
        if self._last_record_id is None:
            show_toast(self, tr("bookmark_needs_record"), kind="info")
            return
        at = self.player.current_position() if seconds is None else seconds
        try:
            from core.history import get_history_store
            get_history_store().add_bookmark(self._last_record_id, at, note)
        except Exception as exc:
            logger.warning("Failed to add a bookmark: %s", exc)
            return
        self._load_bookmarks()
        show_toast(self, tr("bookmark_added", time=format_duration(at)), kind="success")

    def _show_bookmark_menu(self, bookmark_id: int, global_pos) -> None:
        bookmark = next((b for b in self._bookmarks if b.id == bookmark_id), None)
        if bookmark is None:
            return
        menu = QMenu(self)
        edit = menu.addAction(tr("bookmark_edit_note"))
        delete = menu.addAction(tr("bookmark_delete"))
        chosen = menu.exec(global_pos)
        from core.history import get_history_store

        try:
            if chosen is edit:
                text, ok = QInputDialog.getText(
                    self, tr("bookmark_edit_note"),
                    tr("bookmark_note_prompt", time=format_duration(bookmark.at_seconds)),
                    QLineEdit.EchoMode.Normal, bookmark.note,
                )
                if ok:
                    get_history_store().set_bookmark_note(bookmark_id, text)
            elif chosen is delete:
                get_history_store().delete_bookmark(bookmark_id)
            else:
                return
        except Exception as exc:
            logger.warning("Failed to change bookmark %s: %s", bookmark_id, exc)
        self._load_bookmarks()

    def _add_chapter_from_transcript(self, seconds: float, suggestion: str) -> None:
        """Transcript context menu: start a YouTube chapter at a segment
        (R4) — a user edit on the package's chapters (Y3 overlay)."""
        title, ok = QInputDialog.getText(
            self, tr("transcript_chapter_here"),
            tr("transcript_chapter_title_prompt", time=format_duration(seconds)),
            QLineEdit.EchoMode.Normal, suggestion,
        )
        if not ok or not title.strip():
            return
        if self.youtube_panel.add_chapter(seconds, title):
            show_toast(self, tr("transcript_chapter_added", time=format_duration(seconds)), kind="success")

    def _open_bookmark(self, record_id: int, seconds: float) -> None:
        """Command palette: open the record and play from the bookmark."""
        if record_id != self._last_record_id:
            self._open_record_view(record_id)
        else:
            self._stack.setCurrentIndex(self._record_index)
        self.player.seek_to(seconds)

    def _on_record_renamed(self, record_id: int, title: str) -> None:
        """The Library renamed a record — the open one's header follows."""
        if record_id == self._last_record_id:
            self.record_view.set_title(title)

    def _open_record_view(self, record_id: int, artifact_type: str = "") -> None:
        """Load a history record and switch to the Record page.

        *artifact_type* (B7, docs/IMPROVEMENT_PLAN_2026-08.ru.md) is the
        reverse of ``STEP_ARTIFACT_TYPES`` — set when the caller is a
        materials search hit (Library scope toggle or the Ctrl+K palette),
        so the record opens straight on the tab that hit's own generator
        writes to instead of always landing on the transcript.
        """
        if self._load_from_history(record_id):
            self.library_view.set_open_record(record_id)
            self._stack.setCurrentIndex(self._record_index)
            tab = self._ARTIFACT_TYPE_TO_TAB.get(artifact_type)
            if tab is not None:
                self._show_tab(getattr(self, tab))

    def _on_live_finished(self, result: TranscriptionResult, source_path: str):
        self.live_view.stop_clock()
        # Whatever record is open now is not the Live one: finish it first.
        self._prepare_leave(force=True)
        self._clear_open_record()
        self._source_filepath = source_path or None
        self._record_source_path = None
        self._source_kind = "live"
        self._transcription_start = self.live_runtime.started_at
        record_id = self.live_session.checkpoint.history_record_id
        if record_id is not None:
            # Even if this write fails the record exists, with the text of
            # the last checkpoint.
            self._last_record_id = record_id
            if finalize_live_record(record_id, result):
                self.library_view.refresh()
            self._save_live_notes()
            self._on_finished(result, open_record=False, save_history=False)
        else:
            self._save_to_history(
                result,
                source_path="",
                source_name=self.live_session.checkpoint.source_name,
                model=self.live_session.checkpoint.model_name,
                speaker_names=getattr(result, "speaker_names", {}) or {},
            )
            self._save_live_notes()
            self._on_finished(result, open_record=False, save_history=False)

    def _save_live_notes(self) -> None:
        """L1: the notes typed during the session become the new record's
        notes — written before its recipe runs, so Insights can use them."""
        notes = self.live_view.notes_text()
        if not notes.strip() or self._last_record_id is None:
            return
        from application.user_notes import save_notes
        from core.paths import artifact_dir

        try:
            save_notes(
                artifact_dir(self._last_record_id, self._artifact_source()),
                notes, self._last_record_id,
            )
        except OSError as exc:
            logger.warning("Failed to save live notes: %s", exc)
            return
        self.live_view.clear_notes()

    def _on_course_lesson_saved(self, _record_id: int) -> None:
        """Course Capture panel saves each finished lesson to history itself
        (it isn't the currently open document) — just refresh Library so
        the new row shows up."""
        self.library_view.refresh()

    def _open_completed_live(self):
        if self._current_result is not None:
            self._stack.setCurrentIndex(self._record_index)

    def _register_document_session_consumers(self) -> None:
        """Build the one list of "who gets told about a new result" that
        _on_finished, _load_from_history, and _on_transcript_changed all
        used to maintain separately (see DocumentSession's docstring).

        transcript_view is deliberately not registered here: it's the
        source of MANUAL_EDIT's result_changed signal, so re-applying
        set_result() from inside that same edit's handler would fight the
        widget's own in-progress state. FRESH_TRANSCRIPTION/HISTORY_OPEN/
        LIVE_FINISH still call transcript_view.set_result() directly at
        their own call sites.
        """
        self._document_session.register_consumer(
            self._update_chat_context
        )
        self._document_session.register_consumer(self.subtitle_view.set_result)
        self._document_session.register_consumer(self.clips_view.set_result)
        self._document_session.register_consumer(
            lambda result: self.insights_panel.set_segments(
                result.segments, transcript_language=result.language
            )
        )
        self._document_session.register_consumer(
            lambda result: self.youtube_panel.set_segments(
                result.segments, transcript_language=result.language
            )
        )
        self._document_session.register_consumer(
            lambda result: self.cover_view.set_segments(
                result.segments, transcript_language=result.language
            )
        )
        self._document_session.register_consumer(
            lambda result: self.cut_view.set_result(result)
        )
        self._document_session.register_consumer(
            lambda result: self.player.set_segments_envelope(
                result.segments,
                fallback_duration=result.duration or (result.segments[-1].end if result.segments else None),
            )
        )
        self._document_session.register_consumer(
            lambda result: self.book_panel.set_has_transcript(True)
        )

    def _on_cut_changed(self) -> None:
        cut_indices = self.cut_view.cut_indices()
        self.transcript_view.set_cut_indices(cut_indices)
        result = self._current_result
        if result is not None and result.segments:
            ranges = [
                (float(seg.start), float(seg.end))
                for idx, seg in enumerate(result.segments)
                if idx in cut_indices
            ]
            fallback = result.duration or result.segments[-1].end
            self.player.set_cut_ranges(ranges, fallback_duration=fallback)
        else:
            self.player.set_cut_ranges([])

    def _connect_signals(self):
        """Connect widget signals."""
        self.file_selector.file_selected.connect(self._on_file_selected)
        self.file_selector.file_cleared.connect(self._on_file_cleared)
        self.file_selector.sources_dropped.connect(
            lambda paths, non_local: self.import_sources(paths, non_local=non_local)
        )
        self.transcript_view.copy_requested.connect(self._copy_to_clipboard)
        self.transcript_view.result_changed.connect(self._on_transcript_changed)
        self.transcript_view.review_changed.connect(self._save_review_marks)
        self.transcript_view.listen_requested.connect(self._listen_range)
        self.transcript_view.edit_buffer_changed.connect(self._on_edit_buffer_changed)
        self.transcript_view.edit_finished.connect(self._on_edit_finished)

        # Article view signals
        self.article_view.copy_done.connect(lambda: show_toast(self, tr("toast_copied"), kind="success"))
        self.article_view.export_done.connect(lambda msg: show_toast(self, msg, kind="success"))
        self.cleaned_view.copy_requested.connect(lambda: show_toast(self, tr("toast_copied"), kind="success"))

        # Player ↔ transcript sync
        self.player.position_changed_sec.connect(self._on_player_position)
        self.player.position_changed_sec.connect(self.cover_view.set_playhead)
        self.transcript_view.seek_requested.connect(self.player.seek_to)
        self.cut_view.seek_requested.connect(self.player.seek_to)

        # Insights panel
        self.insights_panel.seek_requested.connect(self.player.seek_to)
        self.chat_panel.seek_requested.connect(self.player.seek_to)
        self.youtube_panel.seek_requested.connect(self.player.seek_to)
        self.youtube_panel.set_position_provider(self.player.current_position)
        # One chapter list per record (Y6): the YouTube tab's (edits
        # included) wins over the Insights step's own.
        self.youtube_panel.chapters_changed.connect(self._refresh_record_chapters)
        self.insights_panel.chapters_changed.connect(self._refresh_record_chapters)

        # Each completed batch item is saved to history (and its recipe's
        # later steps run) by the QueueController.
        # The status bar follows the batch from "starting" to its outcome.
        self.batch_panel.processor.item_progress.connect(self._on_batch_item_progress)
        self.batch_panel.processor.batch_finished.connect(self._on_batch_processing_finished)

        # ── Keyboard shortcuts ────────────────────────────────────
        def _sc(seq, slot):
            s = QShortcut(QKeySequence(seq), self)
            s.activated.connect(slot)

        # Ctrl+,/O/T/E/Shift+C/R/1/2/3/Space are QAction shortcuts on the
        # menu bar (_init_menu_bar) — registering them again here as bare
        # QShortcuts would make the key ambiguous between the two.
        _sc("Ctrl+Return",  self.transcribe_btn.click)
        _sc("Ctrl+Enter",   self.transcribe_btn.click)  # numpad Enter
        _sc("Ctrl+K",       self.command_palette.open_palette)

    def _select_recipe_from_palette(self, key: str) -> None:
        """Command palette "Run: <recipe>" (B8): pick the recipe and land
        on the start screen — a source still has to be chosen/confirmed
        before Launch, same as picking a chip there directly."""
        self.start_view.select_recipe(key)
        self._show_new_draft()

    def _retry_recipe_step_from_palette(self, name: str) -> None:
        """Command palette "Restart: <step>" (B8) — retry it and jump to
        the run screen so its progress is visible."""
        self.run_view.retry_step(name)
        self._stack.setCurrentIndex(self._run_index)

    def _set_use_gpu(self, use_gpu: bool) -> None:
        """The status bar's compute popover picked GPU or CPU."""
        if use_gpu and self._gpu_type == 'cpu':
            # No GPU available, can't switch to it
            self.status_label.setText(tr("status_no_gpu"))
            return

        self._use_gpu = use_gpu
        self._update_device_badge()

        device_name = self._gpu_name if self._use_gpu else "CPU"
        self.status_label.setText(tr("status_switched_device", device=device_name))

    def _start_gpu_detection(self) -> None:
        if self._gpu_worker and self._gpu_worker.isRunning():
            return
        worker = GPUDetectionWorker(self)
        self._gpu_worker = worker
        worker.detected.connect(self._on_gpu_detected)
        worker.finished.connect(lambda current=worker: self._on_gpu_worker_finished(current))
        worker.start()

    def _on_gpu_detected(self, gpu_type: str, gpu_name: str) -> None:
        self._gpu_type, self._gpu_name = gpu_type, gpu_name
        self.transcriber.gpu_type, self.transcriber.gpu_name = gpu_type, gpu_name
        if gpu_type == "cpu":
            self._use_gpu = False
        self._update_device_badge()

    def _on_gpu_worker_finished(self, worker: GPUDetectionWorker) -> None:
        if self._gpu_worker is worker:
            self._gpu_worker = None
        worker.deleteLater()

    def _update_device_badge(self):
        """Show the detected hardware and the GPU/CPU choice in the status bar."""
        self.status_bar.set_device(self._gpu_type, self._gpu_name, self._use_gpu)

    def _open_settings(self, category: str = ""):
        """Open the Settings dialog (on *category*, a settings_category_*
        key, when given) and apply any changes to the live UI."""
        from ui.settings_dialog import SettingsDialog
        dlg = SettingsDialog(self)
        if category:
            dlg.open_category(category)
        dlg.settings_applied.connect(self._on_settings_applied)
        dlg.history_cleared.connect(lambda: self.lifecycle.on_records_deleted([]))
        dlg.clear_blocked = lambda: self.lifecycle.delete_blocked(None)
        dlg.exec()

    def _on_readiness_fix(self, fix: str) -> None:
        """A readiness check's link on the start screen (S1)."""
        from application import readiness

        if fix == readiness.FIX_SETTINGS_AI:
            self._open_settings("settings_category_ai")
        elif fix == readiness.FIX_SETTINGS_DIARIZATION:
            self._open_settings("settings_category_diarization")
        elif fix == readiness.FIX_SETTINGS_TRANSCRIPTION:
            self._open_recipe_editor()
        elif fix == readiness.FIX_TRANSCRIPT_ONLY:
            # An explicit choice from the "will be skipped" line — the
            # recipe is never switched behind the user's back (UX-02).
            from domain.recipe import TRANSCRIPT_ONLY

            self.start_view.select_recipe(TRANSCRIPT_ONLY.builtin_key)
        elif fix == readiness.FIX_FFMPEG:
            from core.external_tools import ffmpeg_install_hint

            QMessageBox.information(
                self, tr("ready_ffmpeg_missing"),
                tr("ready_ffmpeg_install", command=ffmpeg_install_hint()),
            )

    def _on_settings_applied(self) -> None:
        """Apply saved preferences without requiring an application restart."""
        self.transcribe_options.reload_defaults()
        self.transcript_view.apply_display_settings()
        cfg = get_config()
        self.recorder_widget.set_device(cfg.mic_device_index)
        self.start_view.set_source_enabled("live", cfg.live_transcription_enabled)
        self.status_bar.set_course_available(cfg.live_transcription_enabled)
        self.live_session.apply_presentation_flag()
        self._apply_watch_folder_config()
        self._apply_recording_offer_config()
        self.file_selector.refresh_source_folder()
        self.youtube_panel.refresh_description()
        self.transcribe_options.refresh_model_state()
        self.status_bar.set_whisper_model(cfg.default_model)
        self.course_capture_panel.setup.refresh_model_state()
        self.live_view.setup.refresh_model_state()
        self.start_view.refresh_summary()
        self._apply_tray_config()

    def _refresh_folder_hint(self) -> None:
        """The Folder source says what the queue really does: each file goes
        through the selected recipe (audit 2026-11-04 W08 — it used to say
        recipe steps were not applied in the queue)."""
        from ui.option_labels import recipe_label

        recipe = self._resolve_recipe(self.start_view.current_recipe_key())
        self._folder_hint_label.setText(tr("draft_folder_hint", recipe=recipe_label(recipe)))

    def _apply_watch_folder_config(self) -> None:
        """Point _watch_folder_service at Config.watch_folder, or stop it
        entirely when disabled or unset — called at startup and again
        after Settings is applied (B5b)."""
        cfg = get_config()
        folder = cfg.watch_folder if cfg.watch_folder_enabled else ""
        self._watch_folder_service.set_folder(folder)

    def _on_watch_folder_file_found(self, path: str) -> None:
        """WatchFolderService.file_found (B5b): joins the same queue a
        multi-file drop does (B5a), with the watch folder's own recipe
        (Config.watch_folder_recipe, audit 2026-11-04 W26). After a start
        the service reports everything in the folder; what was transcribed
        before stays out."""
        from application import queue_store

        if queue_store.already_processed(path):
            return
        self.batch_panel.add_files([path], recipe_key=get_config().watch_folder_recipe or None)
        self.status_bar.show_queue(True)

    def _apply_recording_offer_config(self) -> None:
        """Watch Config.source_folder for finished recordings while the
        offer is enabled, else stop — called at startup and again after
        Settings is applied. No folder chosen means nothing is watched:
        reaching into ~/Documents/Zoom unasked makes macOS ask for the
        Documents permission out of the blue (audit 2026-11-04 W25);
        Settings fills Zoom's folder in when the offer is switched on."""
        cfg = get_config()
        folder = cfg.source_folder if cfg.recording_offer_enabled else ""
        self._recording_watch.set_folder(folder)

    def _recording_choices(self) -> "list[tuple[str, Recipe]]":
        """Every recipe the start screen offers, keyed the same way."""
        return recipe_choices(get_config().recipes)

    def _set_offer_waiting(self, path: str, waiting: bool) -> None:
        """Keep Config.recording_offers_waiting in step: a recording stays
        there until it is run, queued or dismissed (audit 2026-11-04 W07)."""
        cfg = get_config()
        paths = [p for p in cfg.recording_offers_waiting if p != path]
        if waiting:
            paths.append(path)
        if paths != cfg.recording_offers_waiting:
            cfg.recording_offers_waiting = paths
            save_config()

    def _reoffer_waiting_recordings(self) -> None:
        """Offer again what was left unanswered or put off with "Later";
        recordings whose file is gone are dropped."""
        if not get_config().recording_offer_enabled:
            return
        for path in list(get_config().recording_offers_waiting):
            if os.path.isfile(path):
                self._on_new_recording_ready(path)
            else:
                self._set_offer_waiting(path, False)

    def _on_new_recording_ready(self, path: str) -> None:
        """RecordingWatchService.recording_ready: offer the recording, one
        dialog at a time; draw attention when the window is in the back."""
        shown = self._recording_offer_dialog
        if path in self._recording_offers or (shown is not None and shown.path == path):
            return
        self._set_offer_waiting(path, True)
        self._recording_offers.append(path)
        self._show_next_recording_offer()
        if not self.isActiveWindow():
            QApplication.alert(self)
            if self._tray is not None:
                self._tray.notify(tr("recording_offer_title"), os.path.basename(path))

    def _show_next_recording_offer(self) -> None:
        if self._recording_offer_dialog is not None or not self._recording_offers:
            return
        path = self._recording_offers.pop(0)
        cfg = get_config()
        selected = (
            cfg.recording_offer_recipe or cfg.last_recipe
            or TRANSCRIPT_ONLY.builtin_key
        )
        dialog = RecordingOfferDialog(path, self._recording_choices(), selected, self)
        dialog.run_requested.connect(self._run_recording_offer)
        dialog.dismissed.connect(lambda p: self._set_offer_waiting(p, False))
        dialog.finished.connect(self._on_recording_offer_closed)
        self._recording_offer_dialog = dialog
        dialog.show()
        dialog.raise_()

    def _on_recording_offer_closed(self, _result: int) -> None:
        dialog = self._recording_offer_dialog
        self._recording_offer_dialog = None
        if dialog is not None and dialog.path in get_config().recording_offers_waiting:
            # "Later" (or the window closed): ask again in an hour.
            QTimer.singleShot(_RECORDING_OFFER_RETRY_MS, self._reoffer_waiting_recordings)
        QTimer.singleShot(0, self._show_next_recording_offer)

    def _run_recording_offer(self, path: str, recipe_key: str) -> None:
        """The offer's "Run": launch *recipe_key* on *path* the way the
        start screen does, or queue it when something is already running."""
        if not os.path.isfile(path):
            self._set_offer_waiting(path, False)
            show_toast(self, tr("recording_offer_missing"), kind="warning")
            return
        cfg = get_config()
        if self.recipe_run.is_running() or self.operations.asr_holder() is not None:
            # The queue snapshots this recipe explicitly — the start
            # screen's choice is left alone (audit 2026-11-04 W07). Start
            # stays the user's decision there, as for any queued file.
            self.batch_panel.add_files([path], recipe_key=recipe_key)
            self.status_bar.show_queue(True)
            show_toast(self, tr("recording_offer_queued"), kind="info")
        else:
            if not self._prepare_leave():
                return   # still waiting: offered again later
            self.start_view.select_recipe(recipe_key)
            self._stack.setCurrentIndex(self._start_index)
            self.start_view.set_source("file")
            self.file_selector.set_file(path)
            self._source_kind = "file"
            self._start_transcription()
        cfg.recording_offer_recipe = recipe_key
        save_config()
        self._set_offer_waiting(path, False)


    def _maybe_show_first_run(self) -> None:
        """The skippable first-launch card: only for an empty library."""
        try:
            from core.history import get_history_store
            count = get_history_store().count() if get_config().history_enabled else 0
        except Exception as exc:
            logger.warning("First-run check skipped: %s", exc)
            return
        if self.start_view.should_show_first_run(count):
            self.start_view.show_first_run()

    def _on_asr_profile_applied(self) -> None:
        self.transcribe_options.reload_defaults()
        self.status_bar.set_whisper_model(get_config().default_model)
        self.start_view.refresh_summary()

    # ------------------------------------------------------------------ drag & drop

    def dragEnterEvent(self, event: QDragEnterEvent | None):
        if event is None:
            return
        mime = event.mimeData()
        if mime is not None and mime.hasUrls():
            urls = mime.urls()
            if any(self._is_droppable(url) for url in urls):
                event.acceptProposedAction()
                self._show_drop_overlay(True)
                return
        event.ignore()

    def dragLeaveEvent(self, event):
        self._show_drop_overlay(False)

    @staticmethod
    def _is_droppable(url) -> bool:
        """A url dragEnterEvent should accept: a supported file, or a
        directory (expanded into its supported files on drop)."""
        from application.import_sources import is_droppable

        return url.isLocalFile() and is_droppable(url.toLocalFile(), is_supported_format)

    @staticmethod
    def _split_urls(urls) -> "tuple[list[str], int]":
        """Local paths of *urls*, plus how many weren't local files."""
        local = [url.toLocalFile() for url in urls if url.isLocalFile()]
        return local, len(urls) - len(local)

    def dropEvent(self, event: QDropEvent | None):
        self._show_drop_overlay(False)
        if event is None:
            return
        mime = event.mimeData()
        if mime is None or not mime.hasUrls():
            event.ignore()
            return
        paths, non_local = self._split_urls(mime.urls())
        if self.import_sources(paths, non_local=non_local):
            event.acceptProposedAction()
        else:
            event.ignore()

    def import_sources(self, paths: "list[str]", *, non_local: int = 0) -> bool:
        """The one import path for every drop target (UI/UX audit
        2026-10-18, UX-03): the start screen's drop zone used to take only
        the first URL while the window took them all. One supported file
        opens the start screen with it selected; several go to the queue.
        Nothing is generated by the drop itself. Returns whether anything
        was imported."""
        from application.import_sources import collect_import_sources

        batch = collect_import_sources(paths, is_supported_format, non_local=non_local)
        if batch.files:
            if len(batch.files) == 1:
                # The drop is accepted window-wide, but the selector it
                # fills and the Launch button that acts on it both live on
                # the start screen. Dropping a file while a record was open
                # used to leave the user looking at that record, with
                # nothing on screen having changed.
                self._show_new_draft()
                self.file_selector.set_file(batch.files[0])
            else:
                # The queue overlay opens on the list itself, with its count.
                self.batch_panel.add_files(batch.files)
                self.status_bar.show_queue(True)
        notes = []
        if batch.unsupported:
            notes.append(tr("toast_drop_skipped_unsupported", count=batch.unsupported))
        if batch.duplicates:
            notes.append(tr("toast_drop_skipped_duplicates", count=batch.duplicates))
        if batch.unreadable:
            notes.append(tr("toast_drop_unreadable_folders", count=len(batch.unreadable)))
        if batch.non_local:
            notes.append(tr("toast_drop_skipped_non_local", count=batch.non_local))
        if notes:
            show_toast(self, " · ".join(notes), kind="info")
        return bool(batch.files)

    def _show_drop_overlay(self, visible: bool):
        if not hasattr(self, "_drop_overlay"):
            overlay = QLabel(tr("drop_overlay"), self)
            overlay.setAlignment(Qt.AlignmentFlag.AlignCenter)
            overlay.setProperty("role", "drop-overlay")
            overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self._drop_overlay = overlay
        ov = self._drop_overlay
        if visible:
            ov.setGeometry(must(self.centralWidget()).geometry())
            ov.raise_()
            ov.show()
        else:
            ov.hide()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "file_selector"):
            self.file_selector.set_compact(event.size().height() < 650)
        if hasattr(self, "_drop_overlay") and self._drop_overlay.isVisible():
            self._drop_overlay.setGeometry(must(self.centralWidget()).geometry())
        if hasattr(self, "_add_tab_btn"):
            self._apply_add_tab_label()

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _focus_is_editable_text() -> bool:
        """Whether keyboard focus is somewhere typing goes. A read-only
        text view (the transcript in reading mode, which takes focus on
        every click-to-seek) is not — playback keys must work there."""
        focused = QApplication.focusWidget()
        if isinstance(focused, QLineEdit):
            return not focused.isReadOnly()
        if isinstance(focused, (QTextEdit, QPlainTextEdit)):
            return not focused.isReadOnly()
        return False

    def _playback_key(self, action) -> None:
        """Run a single-key playback shortcut unless the user is typing."""
        if not self._focus_is_editable_text():
            action()

    def _space_play_pause(self):
        """Space/K play/pause — only fires when focus is not in a text field."""
        self._playback_key(self.player.toggle_play)

    def _on_player_position(self, seconds: float):
        """Forward player position to transcript highlight (throttled by player timer)."""
        self.transcript_view.highlight_at(seconds)
        listening = getattr(self, "_listen", None)
        if listening is not None and seconds >= listening[1]:
            start, _end, loop = listening
            if loop:
                self.player.seek_to(start)
            elif self._listen_queue:
                next_start, next_end = self._listen_queue.pop(0)
                self._listen = (next_start, max(next_end, next_start + 0.5), False)
                self.player.seek_to(next_start)
            else:
                self._listen = None
                self.player.pause()

    def _listen_range(self, start: float, end: float, loop: bool) -> None:
        """Proofreading's "Listen": play one passage, then stop (or repeat
        it). Without media there is nothing to play — say so."""
        if not self._source_filepath and not self.file_selector.get_file():
            show_toast(self, tr("review_no_media"), kind="info")
            return
        self._listen_queue = []
        self._listen = (start, max(end, start + 0.5), loop)
        self.player.seek_to(start)
        self.player.play()

    def _listen_sequence(self, pieces: list) -> None:
        """Play a clip that spans a cut: every piece, in order, then stop."""
        if not pieces:
            return
        self._listen_range(pieces[0][0], pieces[0][1], False)
        if self._listen is not None:
            self._listen_queue = [(a, b) for a, b in pieces[1:]]

    # ── Proofreading marks (N01) ─────────────────────────────────────

    def _restore_review_marks(self, record_id: int) -> None:
        """Show *record_id*'s stored marks; a newer schema is left alone."""
        from domain import review

        marks: "tuple[review.ReviewMark, ...]" = ()
        self._review_readonly = False
        try:
            from core.history import get_history_store
            data = get_history_store().get_review_marks(record_id)
            if data is not None:
                loaded = review.from_dict(data)
                if loaded is None:
                    self._review_readonly = True
                    show_toast(self, tr("review_unsupported"), kind="warning")
                else:
                    marks = loaded
        except Exception as exc:
            logger.warning("Could not load review marks for record %s: %s", record_id, exc)
        self.transcript_view.set_review_marks(marks)

    def _save_review_marks(self) -> None:
        record_id = self._last_record_id
        result = self.transcript_view.get_result()
        if (record_id is None or result is None or getattr(self, "_review_readonly", False)
                or not get_config().history_enabled):
            return
        try:
            from core.history import get_history_store
            from domain import review
            from domain.artifact_provenance import transcript_revision

            revision = transcript_revision(
                result.segments, result.language, getattr(result, "speaker_names", None))
            marks = review.holding(result.segments, self.transcript_view.review_marks())
            get_history_store().save_review_marks(record_id, review.to_dict(marks, revision))
        except Exception as exc:
            logger.warning("Failed to save review marks for record %s: %s", record_id, exc)

    def _on_recording_ready(self, filepath: str):
        """Load a freshly-recorded WAV into the file selector — or queue it
        when a transcription is running: the selected file is that run's."""
        if self.operations.asr_holder() is not None:
            self.batch_panel.add_files([filepath])
            self.status_bar.show_queue(True)
            show_toast(self, tr("recording_offer_queued"), kind="info")
            return
        self.file_selector.set_file(filepath)
        self._source_kind = "recorder"

    def _on_recording_error(self, msg: str):
        QMessageBox.warning(self, tr("error_transcription"), msg)

    def _on_file_selected(self, filepath: str):
        """Handle file selection."""
        self._source_kind = "file"
        self._source_filepath = filepath
        self.start_view.set_process_enabled(True)
        self.status_label.setText(tr("status_ready_file", name=os.path.basename(filepath)))
        self.player.load(filepath)
        self.cover_view.set_video_source(self._cover_video_for(filepath))

    @staticmethod
    def _cover_video_for(source_path: str | None) -> str | None:
        """The video whose frames the Cover tab can grab: the source itself
        or the video recorded with an audio source."""
        from application.youtube_publish import find_video_source

        found = find_video_source(source_path)
        return str(found) if found else source_path

    def _on_file_cleared(self):
        """Drop every media-specific reference when selection is cleared."""
        self._source_filepath = None
        self._source_kind = "file"
        self.player.load("")
        self.cover_view.set_video_source(None)
        self.start_view.set_process_enabled(False)
        # Transcript-only records can still be exported, but cannot be cut.
        self.cut_view.video_panel.set_has_transcript(False)

    def _on_transcript_changed(self, _change_kind: str) -> None:
        """Propagate an in-place transcript edit to every dependent view."""
        result = self.transcript_view.get_result()
        if result is None:
            return
        self._cleaned_text = None
        self.cleaned_view.clear()
        self.article_view.clear()
        self._document_session.apply_result(result)
        self._persist_transcript(_change_kind)

    def _persist_transcript(self, change_kind: str = "structure") -> bool:
        """Write the open result to its record. Returns whether it reached
        the library; a failure is shown on the record ("✕ Not saved") and
        _prepare_leave() retries it before letting the user leave."""
        result = self.transcript_view.get_result()
        if result is None or not get_config().history_enabled:
            self._last_persist_ok = True
            return True
        try:
            from core.history import get_history_store
            store = get_history_store()
            if change_kind == "speakers":
                # A rename dialog's untouched fields fall back to the raw
                # speaker id itself (ui/transcript_view.py's
                # _SpeakerRenameDialog.get_names()) — only a name that
                # actually differs from its id is worth remembering as a
                # future suggestion (B6, docs/IMPROVEMENT_PLAN_2026-08.ru.md).
                for sid, alias in (result.speaker_names or {}).items():
                    if alias and alias != sid:
                        store.remember_speaker_alias(alias)
            if self._last_record_id is not None:
                if not store.update_result(
                    self._last_record_id,
                    result,
                    getattr(result, "speaker_names", {}),
                ):
                    # The row is gone (deleted from the Library or Settings).
                    logger.warning("Record %s no longer exists; edit not saved", self._last_record_id)
                    self._last_persist_ok = False
                    self._last_persist_error = tr("edit_record_gone")
                    self.record_view.mark_save_failed()
                    return False
                self.library_view.refresh()
                self.record_view.mark_saved()
                # Debounced version save (B8) — restarted on every edit so
                # a burst of keystrokes/renames produces one version 5s
                # after the last one, not one per edit.
                self._revision_record_id = self._last_record_id
                self._revision_save_timer.start()
            self._last_persist_ok = True
            return True
        except Exception as exc:
            logger.warning("Failed to persist transcript edit: %s", exc)
            self._last_persist_ok = False
            self._last_persist_error = str(exc)
            self.record_view.mark_save_failed()
            return False

    # ── Leaving a record: finish the edit first (UI/UX audit 2026-10-18,
    # UX-05). Library click, Ctrl+K, a new record or source, restoring a
    # version and closing the window all pass through _prepare_leave(): an
    # open edit is validated and saved for the record it belongs to before
    # anything else is loaded; if that fails the user stays on the record
    # with the text intact.

    def _prepare_leave(self, *, force: bool = False) -> bool:
        """Commit a pending transcript edit and flush the pending version.

        Returns ``False`` — the caller must not navigate — when the edit
        buffer is invalid or could not be written. With *force* (a new
        transcription result arriving: it can't be refused) an invalid
        buffer is kept as a draft instead and ``True`` is returned."""
        view = self.transcript_view
        if view.is_editing():
            record_id = self._last_record_id
            outcome = view.commit_pending_edit()
            if outcome is not None and not outcome.ok:
                if force:
                    self._save_edit_draft(record_id)
                    return True
                self._show_tab(view)
                self._stack.setCurrentIndex(self._record_index)
                from ui.transcript_view import edit_error_text

                QMessageBox.warning(self, tr("edit_error_title"), edit_error_text(outcome))
                return False
        # A failed write (now or on an earlier edit) is retried before
        # leaving: the record's text exists only on screen until it lands.
        if not self._last_persist_ok and not self._persist_transcript() and not force:
            self._show_tab(view)
            self._stack.setCurrentIndex(self._record_index)
            QMessageBox.warning(
                self, tr("edit_error_title"),
                tr("edit_save_failed", error=getattr(self, "_last_persist_error", "")),
            )
            return False
        self._flush_revision_save()
        return True

    def _flush_revision_save(self) -> None:
        """Write the debounced version now instead of 5s later."""
        if self._revision_save_timer.isActive():
            self._revision_save_timer.stop()
            self._save_transcript_revision()

    def _on_edit_buffer_changed(self) -> None:
        self._draft_record_id = self._last_record_id
        self._draft_timer.start()

    def _save_edit_draft(self, record_id: int | None = None) -> None:
        """Autosave the open edit buffer as a draft for the record it was
        typed into (captured when typing started, not "whatever is open")."""
        record_id = record_id if record_id is not None else self._draft_record_id
        self._draft_timer.stop()
        if record_id is None or record_id != self._last_record_id:
            return
        if not self.transcript_view.has_pending_edit():
            return
        if not get_config().history_enabled:
            return
        try:
            from core.history import get_history_store
            from domain.artifact_provenance import transcript_revision

            result = self.transcript_view.get_result()
            base = transcript_revision(
                result.segments, result.language, getattr(result, "speaker_names", None),
            ) if result is not None else ""
            get_history_store().save_draft(record_id, self.transcript_view.edit_buffer(), base)
            self.record_view.mark_draft_saved()
        except Exception as exc:
            logger.warning("Failed to keep the edit draft: %s", exc)

    def _on_edit_finished(self) -> None:
        """Committed or cancelled: the draft has served its purpose."""
        self._draft_timer.stop()
        record_id = self._last_record_id
        if record_id is None:
            return
        try:
            from core.history import get_history_store
            get_history_store().delete_draft(record_id)
        except Exception as exc:
            logger.warning("Failed to drop the edit draft: %s", exc)

    def _offer_draft_recovery(self, record_id: int) -> None:
        """A draft left by a crash or a failed save: offer it as a draft —
        it opens in the editor uncommitted, never as the saved text."""
        try:
            from core.history import get_history_store
            store = get_history_store()
            draft = store.get_draft(record_id)
        except Exception as exc:
            logger.warning("Failed to read the edit draft: %s", exc)
            return
        if draft is None:
            return
        if not draft["supported"]:
            show_toast(self, tr("draft_unsupported"), kind="warning")
            return
        from core.date_format import parse_iso

        when = parse_iso(draft["updated_at"])
        stamp = when.astimezone().strftime("%H:%M") if when is not None else draft["updated_at"]
        if self._ask_restore_draft(stamp):
            self._show_tab(self.transcript_view)
            self.transcript_view.restore_draft(draft["buffer"])
        else:
            store.delete_draft(record_id)

    def _ask_restore_draft(self, stamp: str) -> bool:
        reply = QMessageBox.question(
            self, tr("draft_restore_title"), tr("draft_restore_text", time=stamp),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _save_transcript_revision(self) -> None:
        """Fired by _revision_save_timer, 5s after the last transcript
        edit (B8, docs/IMPROVEMENT_PLAN_2026-08.ru.md item 2). A no-op
        write (the edit ended up producing the same transcript_revision
        as the last saved version) is silently skipped inside
        HistoryStore.save_current_revision() itself."""
        record_id = self._revision_record_id
        self._revision_record_id = None
        if record_id is None or record_id != self._last_record_id:
            # The record changed without a flush (_prepare_leave flushes);
            # the open result is not the one this version was for.
            if record_id is not None:
                logger.warning("Dropped a version save for record %s: no longer open", record_id)
            return
        result = self.transcript_view.get_result()
        if result is None:
            return
        try:
            from core.history import get_history_store
            get_history_store().save_current_revision(
                record_id, result,
                getattr(result, "speaker_names", {}),
                keep=get_config().transcript_revisions_kept,
            )
        except Exception as exc:
            logger.warning("Failed to save transcript version: %s", exc)

    def _open_versions_dialog(self) -> None:
        """B8: open (or raise) the non-modal "Версии" dialog for the
        currently open record."""
        if self._last_record_id is None:
            return
        from ui.transcript_versions_dialog import TranscriptVersionsDialog

        self._close_versions_dialog()
        dialog = TranscriptVersionsDialog(self._last_record_id, parent=self)
        dialog.restore_requested.connect(self._restore_transcript_revision)
        self._versions_dialog = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _close_versions_dialog(self) -> None:
        """The dialog lists the versions of one record; it goes away with
        that record instead of offering them for the next one."""
        if self._versions_dialog is not None:
            self._versions_dialog.close()
            self._versions_dialog = None

    def _restore_transcript_revision(self, revision_id: int) -> None:
        """Apply a saved transcript version through DocumentSession.
        apply_result() (B8 item 4) — the same fan-out every other path
        producing/loading a result uses, so every panel (cleaned text,
        article, cover, ...) sees the restored content, not just the
        transcript tab. Also persists it as the record's current text and
        writes a new version for it (B8 item 5): the restored content's
        own transcript_revision differs from whatever was last saved, so
        this legitimately produces one more entry in the version list,
        and (being a real revision change) correctly invalidates any
        generated material's cache the next time a recipe runs."""
        if self._last_record_id is None:
            return
        # An open edit is saved first — restoring must not swallow it.
        if not self._prepare_leave():
            return
        try:
            from core.history import get_history_store
            store = get_history_store()
            # Another record can open while the confirmation is still on
            # screen (a finished transcription does that): its text must not
            # be replaced with this one's.
            payload = store.get_transcript_revision(
                revision_id, record_id=self._last_record_id)
            if payload is None:
                show_toast(self, tr("versions_restore_unavailable"), kind="warning")
                return
            result = _result_from_payload(payload)
            self.transcript_view.set_result(result)
            self._document_session.apply_result(result)
            self._restore_review_marks(self._last_record_id)
            speaker_names = getattr(result, "speaker_names", {})
            store.update_result(self._last_record_id, result, speaker_names)
            store.save_current_revision(
                self._last_record_id, result, speaker_names,
                keep=get_config().transcript_revisions_kept,
            )
            self.library_view.refresh()
            if self._versions_dialog is not None:
                self._versions_dialog.reload()
        except Exception as exc:
            logger.warning("Failed to restore transcript version: %s", exc)

    def _header_transcription_values(self) -> dict:
        """Return the defaults used when a recipe omits a parameter."""
        return self.transcribe_options.params()

    def _start_transcription(self):
        """Start the transcription process."""
        # The Process button is disabled while a recipe run is active, but
        # the Ctrl+T / Ctrl+Return shortcuts call this directly — without
        # this guard they'd start a second transcription mid-run (and the
        # youtube_panel.clear() below would kill the run's workers while it
        # still waits on them, hanging the UI).
        if self.recipe_run.is_running():
            return
        filepath = self.file_selector.get_file()
        if not filepath:
            return
        if self.transcriber.is_busy():
            return
        # One whisper model at a time (audit 2026-11-04 W01): the queue,
        # Live and Course Capture each load their own.
        busy = self.operations.asr_holder()
        if busy is not None:
            if busy.key == "batch":
                self.batch_panel.add_files([filepath])
                self.status_bar.show_queue(True)
                show_toast(self, tr("asr_busy_queued", name=busy.label), kind="info")
            else:
                show_toast(self, tr("asr_busy", name=busy.label), kind="warning")
            return
        # Starting replaces the open record's panels: commit or refuse a
        # pending edit first, as every other navigation does.
        if not self._prepare_leave():
            return

        # Get settings from header controls, with the selected recipe's
        # own params (B4, docs/IMPROVEMENT_PLAN_2026-08.ru.md) overriding
        # when set — a recipe without an override for a given key falls
        # back to whatever the shared widget/Config already has, same as
        # every launch before B4.
        recipe = self._resolve_recipe(self.start_view.current_recipe_key())
        chosen = resolve_transcription(recipe.params, recipe.steps, self._header_transcription_values())
        model = chosen["model"]
        language = chosen["language"]
        translate = chosen["translate"]
        n_threads = get_thread_count(chosen["performance_mode"])
        enable_diarization = chosen["diarization"]

        # The model comes first: declining its download must leave the open
        # record exactly as it was.
        if not self._ensure_file_asr_models([(model, get_config().asr_engine, language, translate, None)]):
            self.status_label.setText(tr("status_cancelled"))
            return

        # Update UI for transcription mode
        self.transcribe_btn.setEnabled(False)
        self.transcribe_btn.setVisible(False)
        self.status_bar.set_busy(True)
        self.progress_bar.setValue(0)
        # Select is done (file chosen); Extract is the first active stage
        self.progress_timeline.setVisible(True)
        self.progress_timeline.set_stage(1, 0)
        self._clear_open_record()

        self._transcription_start = time.monotonic()
        self._language_fell_back = False
        self._speaker_models_skipped = False
        # Build initial prompt from custom vocabulary
        from core.glossary import recipe_whisper_terms

        vocab = recipe_whisper_terms(recipe.params.get("vocabulary")) + (get_config().custom_vocabulary or [])
        prompt = _build_initial_prompt(vocab) if vocab else None
        # What this run is about, fixed now: by the time it ends another
        # record, recording or file may be selected in the window.
        source = _TranscriptionSource(filepath, self._source_kind, model or "")
        # Start transcription
        cfg = get_config()
        self.transcriber.transcribe(
            filepath=filepath,
            model_name=model,
            language=language,
            translate=translate,
            n_threads=n_threads,
            enable_diarization=enable_diarization,
            num_speakers=None,  # Auto-detect
            initial_prompt=prompt,
            # Sentence-level segments, not per-word: word_timestamps=True
            # routes through _group_words_into_segments, whose ''.join
            # gluing loses inter-word spaces for Cyrillic BPE tokens and
            # wrecks the transcript. The Cut tab works fine on sentence
            # segments; finer word-level cutting needs that merge fixed
            # for non-Latin scripts first.
            word_timestamps=False,
            use_gpu=self._use_gpu,
            asr_engine=cfg.asr_engine,
            on_progress=self._on_progress,
            on_finished=lambda result: self._on_transcribed(source, result),
            on_error=self._on_error
        )

    def _clear_open_record(self) -> None:
        """Empty every panel of the open record before another takes its
        place; the caller has already saved a pending edit."""
        # First, so that closing the editor can't touch the record's draft.
        self._last_record_id = None
        self._close_versions_dialog()
        self.transcript_view.clear()
        self._cancel_clean_job()
        self.cleaned_view.clear()
        self._cancel_article_job()
        self.article_view.clear()
        self.chat_panel.clear_transcript()
        self._cancel_insights_job()
        self.insights_panel.clear()
        self.subtitle_view.clear()
        self.clips_view.clear()
        self._cancel_youtube_job()
        self.youtube_panel.clear()
        self._cancel_book_job()
        self.book_panel.clear_book()
        self.cut_view.clear()
        self._cleaned_text = None

    def _on_transcribed(self, source: "_TranscriptionSource", result: TranscriptionResult) -> None:
        """The file transcription finished: return the window to the file it
        was started with, then open the result."""
        # Another record may have been opened meanwhile: its edit is saved
        # to it (or kept as its draft) and its panels are emptied.
        self._prepare_leave(force=True)
        self._clear_open_record()
        if self._source_filepath != source.path:
            if os.path.isfile(source.path):
                self.file_selector.set_file(source.path)
            else:
                self.file_selector.clear_selection()
        self._source_filepath = source.path
        self._source_kind = source.kind
        from application import queue_store

        queue_store.mark_processed(source.path)
        self._on_finished(result, model=source.model)

    def _cancel_operation(self, key: "str | None" = None) -> None:
        """Cancel button / a panel's own Cancel: see OperationController."""
        self.operations.cancel(key)

    def _ensure_whisper_model(self, model: str) -> bool:
        """Offer to download a missing ASR model; True when it is present.

        Single-file, batch and recipe runs share this one path: the
        downloader dialog lives on the GUI thread, the workers only see
        already prepared models. The model checked is the one the selected
        ``Config.asr_engine`` needs.
        """
        return self._ensure_asr_model(model, get_config().asr_engine)

    def _ensure_ggml_whisper_model(self, model: str) -> bool:
        """Same offer for the GGML Whisper model, whatever ``asr_engine`` is.

        Live and Course Capture always decode with whisper.cpp.
        """
        from core.asr_engines import ASR_ENGINE_WHISPER

        return self._ensure_asr_model(model, ASR_ENGINE_WHISPER)

    def _check_cohere_bundle(self, variant: str, path: str) -> bool | None:
        """Check local hashes in a cancellable worker before offering a download."""
        from core.asr_engines import _find_verified_cohere_mlx
        from ui.call_worker import CallWorker
        from utils import get_models_dir

        directory = get_models_dir()
        dialog = QProgressDialog(tr("progress_checking_cohere"), tr("btn_cancel"), 0, 0, self)
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.setMinimumDuration(0)
        dialog.canceled.connect(dialog.reject)
        ready = None

        def checked(result: object) -> None:
            nonlocal ready
            ready = bool(result)
            dialog.accept()

        def failed(message: str) -> None:
            logger.warning("Cohere model verification failed: %s", message)
            show_toast(self, tr("download_error_integrity"), kind="warning")
            dialog.reject()

        worker = CallWorker(
            lambda cancelled: _find_verified_cohere_mlx(path, directory, variant=variant, is_cancelled=cancelled),
            parent=self,
        )
        worker.done.connect(checked)
        worker.failed.connect(failed)
        self._registry.register(worker, name="cohere_model_check")
        worker.start()
        try:
            dialog.exec()
            return ready
        finally:
            self._registry.retire(worker)
            dialog.deleteLater()

    def _ensure_asr_model(self, model: str, engine: str, *, cohere_bundle: tuple[str, str] | None = None) -> bool:
        from core.asr_engines import ASR_ENGINE_COHERE, ASR_ENGINE_GIGAAM_V4, required_manifest_keys

        if engine == ASR_ENGINE_COHERE:
            if cohere_bundle is None:
                cfg = get_config()
                cohere_bundle = (cfg.cohere_variant, cfg.cohere_model_dir)
                ready = self._check_cohere_bundle(*cohere_bundle)
                if ready is not False:
                    return bool(ready)
        elif Transcriber.prepare_models(model, asr_engine=engine):
            return True
        from ui.model_downloader import ModelDownloaderDialog

        keys = (required_manifest_keys(model, asr_engine=engine, cohere_variant=cohere_bundle[0])
                if cohere_bundle is not None else required_manifest_keys(model, asr_engine=engine))
        display_name = "GigaAM v4" if engine == ASR_ENGINE_GIGAAM_V4 else model
        if cohere_bundle is not None:
            if not keys:
                return False
            display_name = dict(cohere_variant_options())[cohere_bundle[0]]
        dialog = ModelDownloaderDialog(
            display_name,
            parent=self,
            manifest_keys=keys if len(keys) > 1 else None,
            manifest_key=keys[0] if len(keys) == 1 else None,
        )
        dialog.start_download()
        dialog.exec()
        return dialog.download_successful and (
            engine == ASR_ENGINE_COHERE or Transcriber.prepare_models(model, asr_engine=engine)
        )

    def _ensure_file_asr_models(
        self, requests: list[tuple[str, str, str, bool, tuple[str, str] | None]],
    ) -> bool:
        """Prepare the models used by single-file and queued launches."""
        from core.asr_engines import (
            ASR_ENGINE_COHERE, ASR_ENGINE_WHISPER, cohere_preflight_notice, required_manifest_keys,
        )

        cfg = get_config()
        self._offer_gigaam_for_auto(requests)
        cohere_ready: dict[tuple[str, str], bool] = {}
        prepared: set[tuple[str, str]] = set()
        for model, engine, language, translate, bundle in requests:
            if engine == ASR_ENGINE_COHERE:
                compatible = cohere_preflight_notice(language, translate) is None
                bundle = bundle or (cfg.cohere_variant, cfg.cohere_model_dir)
                if compatible and bundle not in cohere_ready:
                    ready = self._check_cohere_bundle(*bundle)
                    if ready is None:
                        return False
                    if not ready and required_manifest_keys(
                        model, asr_engine=engine, cohere_variant=bundle[0],
                    ):
                        label = dict(cohere_variant_options())[bundle[0]]
                        answer = QMessageBox.question(
                            self, tr("settings_asr_engine_cohere"), tr("download_cohere_offer", model=label),
                            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                            QMessageBox.StandardButton.No,
                        )
                        if answer == QMessageBox.StandardButton.Yes:
                            if not self._ensure_asr_model(model, engine, cohere_bundle=bundle):
                                return False
                            ready = True
                    cohere_ready[bundle] = ready
                if compatible and cohere_ready[bundle] and (language or "auto").strip().lower() != "auto":
                    continue
                engine = ASR_ENGINE_WHISPER
            if (model, engine) in prepared:
                continue
            ensure = (self._ensure_whisper_model(model) if engine == cfg.asr_engine
                      else self._ensure_asr_model(model, engine))
            if not ensure:
                return False
            prepared.add((model, engine))
        return True

    def _offer_gigaam_for_auto(
        self, requests: list[tuple[str, str, str, bool, tuple[str, str] | None]],
    ) -> None:
        """Offer the GigaAM v4 download once when auto mode could use it.

        Auto mode transcribes Russian with GigaAM v4 only when its model is on
        disk. "No" is remembered (``Config.gigaam_auto_offer_declined``); the
        run then goes on with Whisper and the progress line says so.
        """
        from core.asr_engines import ASR_ENGINE_AUTO, ASR_ENGINE_GIGAAM_V4

        cfg = get_config()
        if cfg.gigaam_auto_offer_declined:
            return
        if not any(
            engine == ASR_ENGINE_AUTO and not translate and (language or "auto").strip().lower() in ("auto", "ru")
            for _, engine, language, translate, _ in requests
        ):
            return
        if Transcriber.prepare_models("", asr_engine=ASR_ENGINE_GIGAAM_V4):
            return
        answer = QMessageBox.question(
            self, tr("settings_asr_engine_gigaam_v4"), tr("download_gigaam_auto_offer"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer == QMessageBox.StandardButton.Yes:
            # A failed or cancelled download just leaves Whisper in charge.
            self._ensure_asr_model("", ASR_ENGINE_GIGAAM_V4)
        else:
            cfg.gigaam_auto_offer_declined = True
            cfg.save()

    def _asr_busy_label(self) -> str:
        """Who holds the whisper model, "" when nobody (OperationController)."""
        busy = self.operations.asr_holder()
        return busy.label if busy is not None else ""

    def _choose_batch_folder(self) -> bool:
        """With the history off the queue has nowhere to keep its results:
        ask for a folder first. False = the user cancelled, don't start."""
        if get_config().history_enabled:
            self.queue_controller.export_folder = ""
            return True
        folder = QFileDialog.getExistingDirectory(
            self, tr("queue_choose_folder"), self.queue_controller.export_folder)
        if not folder:
            return False
        self.queue_controller.export_folder = folder
        return True

    def _start_batch_processing(self):
        """Start batch processing with current settings."""
        busy = self.operations.asr_holder()
        if busy is not None and busy.key != "batch":
            # The single-file transcriber, Live or Course Capture already
            # has a model loaded (audit 2026-11-04 W01).
            self.batch_panel.finish_batch()
            show_toast(self, tr("asr_busy", name=busy.label), kind="warning")
            return
        model = self.model_combo.currentData()
        language = self.language_combo.currentData()
        translate = self.translate_checkbox.isChecked()
        perf_mode = self.perf_combo.currentData()
        n_threads = get_thread_count(perf_mode)
        enable_diarization = self.diarization_checkbox.isChecked()
        cfg = get_config()

        # Downloader dialogs belong to the GUI thread.  BatchWorker only
        # transcribes already prepared models — exactly the ones the waiting
        # files use (UX-14: each keeps the settings it was queued with; a
        # file without a snapshot takes the controls'). The controls' model
        # alone is not asked for when no file needs it (audit 2026-11-04 W14).
        items = self.batch_panel.processor.items
        requests: list[tuple[str, str, str, bool, tuple[str, str] | None]] = [
            (own.get("model_name", model), own.get("asr_engine") or cfg.asr_engine,
             own.get("language", language), own.get("translate", translate),
             (own.get("cohere_variant", cfg.cohere_variant), own.get("cohere_model_dir", cfg.cohere_model_dir)))
            for item in items if item.status.value in ("pending", "error", "cancelled")
            for own in [item.transcription or {}]
        ]
        from core.asr_engines import ASR_ENGINE_COHERE

        if cfg.asr_engine != ASR_ENGINE_COHERE and not any(engine == ASR_ENGINE_COHERE for _, engine, _, _, _ in requests):
            requests = [(name, cfg.asr_engine, language, translate, None) for name in batch_models(items, model)]
        if not self._ensure_file_asr_models(requests):
            self.batch_panel.finish_batch()
            self.status_label.setText(tr("status_cancelled"))
            return

        if not self._choose_batch_folder():
            self.batch_panel.finish_batch()
            self.status_label.setText(tr("status_cancelled"))
            return

        self.status_label.setText(tr("status_batch_starting"))
        self.status_bar.set_operation(
            tr("status_batch_starting"), cancel_text=tr("btn_cancel")
        )
        # Restored items whose transcript is saved but whose steps didn't
        # finish resume their steps now.
        self.queue_controller.start_backlog()

        self.batch_panel.start_processing(
            model_name=model,
            language=language,
            translate=translate,
            n_threads=n_threads,
            enable_diarization=enable_diarization,
            num_speakers=None,
            use_gpu=self._use_gpu,
            asr_engine=cfg.asr_engine,
        )

    def _on_progress(self, percentage: int, message: str):
        """Handle progress updates with ETA calculation."""
        from core.asr_engines import (
            CUT_FALLBACK_WHISPER_CPP_MESSAGE,
            GIGAAM_AUTO_MODEL_MISSING_MESSAGE,
            GIGAAM_FALLBACK_LANG_MESSAGE,
            GIGAAM_FALLBACK_TRANSLATE_MESSAGE,
            GIGAAM_FALLBACK_UNAVAILABLE_MESSAGE,
        )

        if message == LANGUAGE_FALLBACK_MESSAGE:
            self._language_fell_back = True
        elif message == COHERE_SPEAKER_MODELS_SKIPPED:
            self._speaker_models_skipped = True
        elif message == LANGUAGE_UNCERTAIN_MESSAGE:
            show_toast(self, tr("progress_language_uncertain"), kind="warning")
        elif message in TRANSCRIPTION_WARNING_MESSAGES or message in (
            GIGAAM_FALLBACK_LANG_MESSAGE,
            GIGAAM_FALLBACK_TRANSLATE_MESSAGE,
            GIGAAM_FALLBACK_UNAVAILABLE_MESSAGE,
            GIGAAM_AUTO_MODEL_MISSING_MESSAGE,
            CUT_FALLBACK_WHISPER_CPP_MESSAGE,
        ):
            show_toast(self, localized_progress(message), kind="warning")
        self.progress_bar.setValue(percentage)
        stage, local_fill = timeline_stage_for_progress(percentage, message)
        self.progress_timeline.set_stage(stage, local_fill)
        message = localized_progress(message)
        if percentage > 5 and self._transcription_start > 0:
            elapsed = time.monotonic() - self._transcription_start
            eta_str = format_eta(elapsed, percentage)
            self.status_label.setText(f"{message}  ·  {eta_str}")
        else:
            self.status_label.setText(message)

    def _on_finished(
        self,
        result: TranscriptionResult,
        open_record: bool = True,
        save_history: bool = True,
        model: str | None = None,
    ):
        """Handle transcription completion. *model* is the one the run was
        started with (default: the controls' current choice)."""
        # A result can't be refused: an invalid open edit is kept as a draft.
        self._prepare_leave(force=True)
        self.transcript_view.set_result(result)
        self._reset_ui()

        elapsed = time.monotonic() - self._transcription_start if self._transcription_start else 0
        word_count = len(result.full_text.split())
        self.status_label.setText(tr("status_complete", words=word_count, seconds=int(elapsed)))
        if self._speaker_models_skipped:
            self._speaker_models_skipped = False
            show_toast(self, localized_progress(COHERE_SPEAKER_MODELS_SKIPPED), kind="warning")
        else:
            show_toast(self, tr("toast_complete", words=word_count), kind="success")
        if self._language_fell_back:
            # Audit 2026-11-04 W13: auto-detection failed and English was
            # used — say so rather than leave a garbled transcript unexplained.
            self._language_fell_back = False
            # A toast, not a modal box: a recipe run continues from here.
            show_toast(self, tr("transcribe_language_fallback_warning"), kind="warning")

        # Auto-save to history
        if save_history:
            self._save_to_history(
                result,
                source_path=self._source_filepath or "",
                model=(self.model_combo.currentData() or "") if model is None else model,
                speaker_names=getattr(self.transcript_view, "_speaker_names", {}),
            )

        # Feed the result to every registered consumer (chat, insights,
        # YouTube, Cover, Cut, AI/Book enable flags — see DocumentSession).
        self.cut_view.set_record(self._last_record_id)
        self._cut_plan_readonly = False
        self._record_media = {"fingerprint": "", "duration": result.duration, "changed_at": ""}
        self._review_readonly = False
        self._listen = None
        self._listen_queue = []
        self.record_view.set_missing_source("")
        self._document_session.apply_result(result)
        # _last_record_id is finalized by now regardless of path (set
        # directly above via _save_to_history, or by the live-checkpoint
        # branches in _on_live_finished before it calls this method).
        self.cover_view.set_provenance(self._last_record_id, self._source_filepath)
        self.cover_view.set_video_source(self._cover_video_for(self._source_filepath))
        self.article_view.set_provenance(
            self._last_record_id, self._source_filepath,
            result.segments, result.language,
        )
        self.youtube_panel.set_provenance(self._last_record_id, self._source_filepath)
        self.insights_panel.set_provenance(self._last_record_id, self._source_filepath)
        self.subtitle_view.set_provenance(self._last_record_id, self._source_filepath)
        self.clips_view.set_provenance(self._last_record_id, self._source_filepath)
        if self._source_filepath:
            self.youtube_panel.set_source_name(Path(self._source_filepath).stem)
            self.insights_panel.set_source_name(Path(self._source_filepath).stem)
        elif self._source_kind == "live":
            self.youtube_panel.set_source_name(self.live_session.checkpoint.source_name)
            self.insights_panel.set_source_name(self.live_session.checkpoint.source_name)

        # Cut tab's video actions depend on source media, not the result
        # content — cut_view.set_result() itself already ran via
        # apply_result() above.
        self.cut_view.video_panel.set_has_transcript(bool(self._source_filepath))
        self.main_tabs.setCurrentIndex(0)

        # A fresh transcription result is a record too — open the Record
        # view so the user immediately sees what they just produced.
        title = (
            Path(self._source_filepath).stem if self._source_filepath
            else self.live_session.checkpoint.source_name if self._source_kind == "live" else tr("app_title")
        )
        self.record_view.set_title(title)
        self.record_view.set_has_result(True)
        self.record_view.set_has_record(self._last_record_id is not None)
        self.record_view.set_subtitle(_record_subtitle({
            "duration": result.duration, "language": result.language,
        }))
        self._load_bookmarks()
        self._revealed_tabs.clear()
        self._record_artifacts = set()
        self._schedule_tab_refresh()

        self.recipe_run.start(result, show_run_screen=open_record)

    # Reverse of application.steps.STEP_ARTIFACT_TYPES (B7) — which main_tabs page a materials
    # search hit's artifact type opens on. Attribute names, resolved via
    # getattr() in _open_record_view() since main_tabs is built in
    # _setup_ui(), after this class body is read.
    _ARTIFACT_TYPE_TO_TAB = {
        "article": "article_view",
        "insights": "insights_panel",
        "notes": "insights_panel",
        "youtube": "youtube_panel",
        "book": "book_panel",
    }

    def _resolve_recipe(self, key: str) -> Recipe:
        """Look up *key* among the five built-ins first, then Config.recipes'
        saved custom recipes (B4, docs/IMPROVEMENT_PLAN_2026-08.ru.md —
        see ui/recipe_editor.py), matched by name; falls back to
        transcript-only for an unknown/missing key so a stale
        Config.last_recipe never breaks a launch. ``key == "custom"``
        matches the very first entry regardless of its own name — the
        pre-B4 single-slot format's saved name, kept for old configs."""
        builtin = BUILTIN_RECIPES_BY_KEY.get(key)
        if builtin is not None:
            return builtin
        for entry in get_config().recipes:
            recipe = Recipe.from_dict(entry)
            if key == "custom" or recipe.name == key:
                return recipe
        return TRANSCRIPT_ONLY

    @staticmethod
    def _unique_recipe_name(base: str, existing_names: "set[str]") -> str:
        """*base* if it's free, otherwise "*base* (2)", "(3)", … — what
        "Save as new" (B4) disambiguates a colliding name with instead of
        silently overwriting an unrelated recipe that happens to share
        the default-name text."""
        if base not in existing_names:
            return base
        n = 2
        while f"{base} ({n})" in existing_names:
            n += 1
        return f"{base} ({n})"

    def _open_recipe_editor(self) -> None:
        """"Настроить…"/"Изменить" on the start screen (see
        ui/recipe_editor.py). The dialog has its own transcription
        options widget, so Cancel cannot touch the default settings.

        Save/Save as new/Delete (B4, docs/IMPROVEMENT_PLAN_2026-08.ru.md)
        replaced the old single unnamed "custom" slot: a recipe is
        identified by its own name, "Save" upserts Config.recipes by that
        name (creating it the first time, updating it in place after),
        "Save as new" always inserts a fresh entry (disambiguating a
        colliding name via _unique_recipe_name), and "Delete" removes the
        matching entry. Cancel leaves Config.recipes untouched and the
        original chip checked.
        """
        original_key = self.start_view.current_recipe_key()
        recipe = self._resolve_recipe(original_key)
        cfg = get_config()
        # Built-in keys are taken too: a user recipe named "book" would be
        # shadowed by the built-in (audit 2026-11-04 W24).
        existing_names = {entry.get("name", "") for entry in cfg.recipes} | set(BUILTIN_RECIPES_BY_KEY)
        dialog = RecipeEditorDialog(recipe, existing_names, self)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        action = dialog.result_action if accepted else None
        steps = dialog.selected_steps() if accepted else None
        name = dialog.recipe_name() if accepted else None
        params = dialog.recipe_params() if accepted else None
        dialog.deleteLater()

        if action == "delete":
            last = TRANSCRIPT_ONLY.builtin_key if cfg.last_recipe == recipe.name else cfg.last_recipe
            if self._commit_recipes([e for e in cfg.recipes if e.get("name") != recipe.name], last):
                self.start_view.refresh_recipe_chips()
                self.library_view.refresh_recipe_filters()
            else:
                self.start_view.set_recipe(original_key)
        elif action in ("save", "save_as_new") and name is not None and steps is not None:
            final_name = (
                name if action == "save" and name not in BUILTIN_RECIPES_BY_KEY
                else self._unique_recipe_name(name, existing_names)
            )
            edited = Recipe(name=final_name, steps=steps, builtin_key="", params=params or {})
            if self._commit_recipes(
                [e for e in cfg.recipes if e.get("name") != final_name] + [edited.to_dict()], final_name,
            ):
                self.start_view.refresh_recipe_chips()
                self.library_view.refresh_recipe_filters()
            else:
                self.start_view.set_recipe(original_key)
        else:
            self.start_view.set_recipe(original_key)
        self.start_view.refresh_summary()

    def _commit_recipes(self, recipes: list, last_recipe: str) -> bool:
        """Store the recipe list and the chosen one. When the config file
        cannot be written the previous state is put back (so the chips never
        show a recipe that will be gone after a restart) and the user is
        told where it failed."""
        import config as config_module

        cfg = get_config()
        before = (cfg.recipes, cfg.last_recipe)
        cfg.recipes, cfg.last_recipe = recipes, last_recipe
        if save_config():
            return True
        cfg.recipes, cfg.last_recipe = before
        QMessageBox.warning(self, tr("recipe_editor_title"),
                            tr("settings_save_failed", path=str(config_module.CONFIG_FILE)))
        return False

    def _show_step_result(self, viewer: str, result) -> None:
        """Hand a step's result to the panel named by ``StepDefinition.viewer``."""
        if viewer == "transcript":
            # transcribe passes the open transcript through (a no-op);
            # diarize returns a labelled copy that becomes a new version.
            self.speaker_detection.apply(result, self._last_record_id)
        elif viewer == "cleaned_text":
            from text_processor import ProcessingResult
            if isinstance(result, ProcessingResult):
                self._cleaned_text = result.coherent.text
                self.cleaned_view.set_text(
                    result.coherent.text,
                    original_length=len(result.original),
                    removed_fillers=result.cleaned.removed_fillers,
                    paragraphs=len(result.coherent.paragraphs),
                )
        elif viewer == "article":
            from article_generator import GenerationResult
            if isinstance(result, GenerationResult):
                self.article_view.set_articles(result.articles)
        elif viewer == "insights":
            if isinstance(result, dict):
                self.insights_panel.set_result(result)
        elif viewer == "youtube":
            if isinstance(result, dict):
                self.youtube_panel.set_result(result)
        elif viewer == "book":
            from book_pipeline import BookResult
            # The book has its own tab (UX-08): it used to overwrite the
            # cleaned text, which the article step then read as its input.
            if isinstance(result, BookResult) and result.final_text:
                self._show_book(result.final_text)

    def _save_to_history(self, result: TranscriptionResult, source_path: str,
                         model: str, speaker_names: dict,
                         source_name: str | None = None):
        """Persist a result to history (if enabled). Remembers the new
        row id in self._last_record_id so a preset chain (Phase C.3) that
        runs afterward can attach its artifacts to the right record."""
        self._record_source_path = source_path or None
        self._last_record_id = save_new_record(
            result,
            source_path=source_path,
            model=model,
            speaker_names=speaker_names,
            source_kind=self._source_kind,
            source_name=source_name,
        )
        if self._last_record_id is not None:
            self.library_view.refresh()
            self.record_view.set_has_record(True)

    def _on_batch_item_progress(self, index: int, percentage: int, _message: str) -> None:
        """Status bar: which file of the batch runs and how far it is."""
        items = self.batch_panel.processor.items
        name = items[index].filename if 0 <= index < len(items) else ""
        self.status_bar.set_operation(
            tr("status_batch_item", current=index + 1, total=len(items), name=name),
            progress=percentage,
            cancel_text=tr("btn_cancel"),
        )

    def _on_batch_processing_finished(self) -> None:
        """Status bar: the batch's outcome replaces its running operation."""
        from batch_processor import BatchStatus

        items = self.batch_panel.processor.items
        done = sum(item.status is BatchStatus.COMPLETE for item in items)
        cancelled = any(item.status is BatchStatus.CANCELLED for item in items)
        self.status_bar.clear()
        self.status_label.setText(tr(
            "status_batch_cancelled" if cancelled else "status_batch_done",
            done=done, total=len(items),
        ))
        self._reset_ui()

    def _load_from_history(self, record_id: int) -> bool:
        """Restore a history record and its media context atomically.

        Returns ``False`` without changing the visible page for a missing or
        malformed row.  This prevents a Library click from exposing the
        previous record under a new title.
        """
        if not self._prepare_leave():
            return False
        try:
            from core.history import get_history_store
            store = get_history_store()
            record = store.get_record(record_id)
            if record is None:
                return False
            payload = record["payload"]
            source_name = record["source_name"] or ""
            source_path = record["source_path"] or ""
            self._record_source_path = source_path or None

            result = _result_from_payload(payload)
            self._last_record_id = record_id
            self._close_versions_dialog()
            self._source_kind = record.get("source_kind", "file")
            # set_result honours result.speaker_names, restoring renames.
            self.transcript_view.set_result(result)

            # A history row may be transcript-only (Live) or point at media
            # that has since been moved/deleted.  Never leave the old media
            # selected in that case.
            # The media may have been relinked to a new place (UX-09);
            # source_path stays the original — it names the output folder.
            media_path = record.get("media_path") or source_path
            has_media = bool(media_path and Path(media_path).is_file())
            if has_media:
                self.file_selector.set_file(media_path)
                # _set_file emits file_selected and updates the player.
            else:
                self.file_selector.clear_selection()
                self.player.load("")
            self._record_media = {
                "fingerprint": record.get("media_fingerprint") or "",
                "duration": record.get("duration"),
                "changed_at": record.get("media_changed_at") or "",
            }
            expects_media = bool(source_path) and record.get("source_kind") != "live"
            self.record_view.set_missing_source(
                media_path if expects_media and not has_media else ""
            )
            if has_media and not self._record_media["fingerprint"]:
                self._check_media(media_path, record_id, backfill=True)

            # The YouTube and Insights tabs otherwise keep the previous
            # record's results — and the YouTube tab's edits are saved per
            # record, so editing a stale one would write them into this
            # record's folder. A single-step job still running for the
            # previous record is cancelled so its result can't land here.
            self._listen = None
            self._listen_queue = []
            self._cancel_youtube_job()
            self.youtube_panel.clear()
            self._cancel_insights_job()
            self.insights_panel.clear()
            self.subtitle_view.clear()
            self.clips_view.clear()
            # The same goes for cleaned text and articles — and the cleaned
            # text also feeds the next article generation
            # (_get_text_for_ai), so a stale one would write the previous
            # record's text into this record's articles.
            self._cancel_clean_job()
            self._cancel_article_job()
            self._cleaned_text = None
            self.cleaned_view.clear()
            self.article_view.clear()
            self._cancel_book_job()
            self.book_panel.clear_book()
            # Before the restore below, which asks whether this record
            # should have a book (not the previously open record).
            self._record_artifacts = set(record.get("artifacts") or [])
            self.cut_view.set_record(record_id)
            self._document_session.apply_result(result)
            self._restore_cut_plan(record_id)
            self._restore_review_marks(record_id)
            self.cover_view.set_provenance(record_id, source_path or None)
            self.cover_view.set_video_source(
                self._cover_video_for(media_path) if has_media else None
            )
            self.article_view.set_provenance(
                record_id, source_path or None, result.segments, result.language,
            )
            self.youtube_panel.set_provenance(record_id, source_path or None)
            self.insights_panel.set_provenance(record_id, source_path or None)
            self.subtitle_view.set_provenance(record_id, source_path or None)
            self.clips_view.set_provenance(record_id, source_path or None)
            stem = Path(source_path or source_name).stem if (source_path or source_name) else ""
            self.youtube_panel.set_source_name(stem)
            self.insights_panel.set_source_name(stem)
            self._restore_saved_results(record_id, source_path, result)
            self.cut_view.video_panel.set_has_transcript(has_media)
            word_count = len(result.full_text.split())
            self.status_label.setText(tr("toast_loaded_history", words=word_count))
            self.main_tabs.setCurrentIndex(0)
            self.record_view.set_title(
                record.get("title")
                or (Path(source_name).stem if source_name else tr("app_title"))
            )
            self.record_view.set_has_result(True)
            self.record_view.set_has_record(True)
            self.record_view.set_subtitle(_record_subtitle(record))
            self._revealed_tabs.clear()
            self._record_artifacts = set(record.get("artifacts") or [])
            self._refresh_tab_visibility()
            self._refresh_run_chip()
            self._load_bookmarks()
            self._offer_draft_recovery(record_id)
            return True
        except Exception as e:
            logger.warning("Failed to load history record %d: %s", record_id, e)
            return False

    def _refresh_record_chapters(self) -> None:
        """Hand the record's chapters to every place that shows them —
        the Insights tab and the player's timeline: the YouTube tab's (with
        the user's edits) when it has a package, else the Insights step's
        own."""
        shared = self.youtube_panel.record_chapters()
        self.insights_panel.set_shared_chapters(shared or None)
        # Ticks on the player's timeline; the transcript's end stands in
        # for the duration until (or unless) the media reports its own.
        result = self._current_result
        duration = result.segments[-1].end if result is not None and result.segments else None
        self.player.set_chapters(shared or self.insights_panel.own_chapters(), duration)

    def _restore_saved_results(
        self, record_id: int, source_path: str, result: TranscriptionResult,
    ) -> None:
        """Show the record's own saved cleaned text, articles, Insights and
        YouTube package, if it has them — the package with its
        chapter/title/description edits and offset — on opening, not only
        after running the steps again. Read from the same folder the steps
        write to; a missing or unreadable result leaves its tab empty,
        offering to create one."""

        context = build_step_context(
            source_path,
            result,
            record_id,
            artifact_source=source_path or "recording",
        )
        from article_generator import GenerationResult
        from text_processor import ProcessingResult

        try:
            cleaned = load_step_result(context, "clean")
        except Exception as exc:
            logger.warning("Could not restore clean of record %d: %s", record_id, exc)
            cleaned = None
        if isinstance(cleaned, ProcessingResult) and cleaned.coherent.text:
            self._cleaned_text = cleaned.coherent.text
            self.cleaned_view.set_text(
                cleaned.coherent.text, paragraphs=len(cleaned.coherent.paragraphs),
            )
        try:
            articles = load_step_result(context, "article")
        except Exception as exc:
            logger.warning("Could not restore articles of record %d: %s", record_id, exc)
            articles = None
        if isinstance(articles, GenerationResult) and articles.articles:
            self.article_view.set_articles(articles.articles)

        # The book — read from book.md, no LLM call. A record that lists a
        # book whose file is gone says so instead of showing nothing.
        try:
            book = load_step_result(context, "book")
        except Exception as exc:
            logger.warning("Could not restore the book of record %d: %s", record_id, exc)
            book = None
        book_text: str = str(getattr(book, "final_text", "") or "") if book is not None else ""
        if book_text:
            self._show_book(book_text, context)
        elif "book" in self._record_artifacts:
            self.book_panel.set_book_missing()

        # Insights first: the YouTube package's chapters, when present,
        # then take over the shared chapter list (_refresh_record_chapters).
        for name, panel in (("insights", self.insights_panel), ("youtube_package", self.youtube_panel)):
            try:
                saved = load_step_result(context, name)
            except Exception as exc:
                logger.warning("Could not restore %s of record %d: %s", name, record_id, exc)
                continue
            if isinstance(saved, dict):
                panel.set_result(saved)

    def _show_book(self, text: str, context=None) -> None:
        """Put the record's book in the Book tab with its freshness."""
        state = self.book_panel.BOOK_UNKNOWN
        try:
            if context is None and self._current_result is not None:
                record_id = self._last_record_id if self._last_record_id is not None else "unsaved"
                context = build_step_context(
                    self._source_filepath or "", self._current_result, record_id,
                    artifact_source=self._artifact_source(),
                )
            if context is not None:
                from application.steps import step_artifact_is_stale

                state = (self.book_panel.BOOK_STALE if step_artifact_is_stale(context, "book")
                         else self.book_panel.BOOK_CURRENT)
        except Exception as exc:  # noqa: BLE001 - freshness is a hint, not a gate
            logger.debug("Book freshness unknown: %s", exc)
        self.book_panel.set_book(text, state)
        self._refresh_tab_visibility()

    def _on_error(self, error_message: str):
        """Handle transcription error."""
        self._speaker_models_skipped = False
        self._reset_ui()
        self.status_label.setText(tr("status_error", error=f"{error_message[:50]}..."))

        QMessageBox.critical(
            self,
            tr("error_transcription"),
            tr("error_occurred", detail=error_message),
        )

    def _reset_ui(self):
        """Reset UI to ready state — unless a recipe run is still going
        (see RecipeRunController), in which case Cancel must stay reachable and
        Process must stay disabled so the user can't start a second
        transcription mid-run."""
        run_active = self.recipe_run.is_running()
        self.start_view.set_process_enabled(
            not run_active and self.file_selector.get_file() is not None
        )
        self.transcribe_btn.setVisible(True)
        # Cancel belongs to whatever still runs: a finished transcription
        # must not hide it from a single-step job or a project export.
        self.cancel_btn.setVisible(run_active or self.operations.others_running())
        self.progress_bar.setVisible(False)
        self.progress_timeline.setVisible(False)

    def _copy_to_clipboard(self):
        """Copy transcription to clipboard."""
        text = self.transcript_view.get_text()
        if text:
            clipboard = QApplication.clipboard()
            clipboard.setText(text)
            show_toast(self, tr("toast_copied"), kind="success")

    def _export_result(self):
        """Export menu: see ExportFlowController."""
        self.export_flow.export_result()

    def _export_preset(self, preset_key: str) -> None:
        """Export presets (bundle of formats and materials): see ExportFlowController."""
        self.export_flow.export_preset(preset_key)

    # ===== AI Processing Methods =====

    def _artifact_source(self) -> str:
        """What the open record's output folder is named after: the source
        path stored with the record, else the loaded media, else
        "recording" (live and unsaved results)."""
        return self._record_source_path or self._source_filepath or "recording"

    def _get_text_for_ai(self) -> str | None:
        """Get text to use for AI processing (cleaned if available, else raw)."""
        if self._cleaned_text:
            return self._cleaned_text
        if self._current_result:
            return self._current_result.full_text
        return None

    def _start_text_cleaning(self):
        """Start text cleaning — routed through application/steps.py's
        "clean" step via JobRunner (see docs/UI_REDESIGN_PLAN_2026-09.ru.md,
        B5a) instead of the generic AIProcessingWorker, so its output gets
        full provenance the same way every other job-engine step does, and
        the run screen's "clean" row (when a JobRun is bound there)
        reflects this very run rather than a second, disconnected
        progress source."""
        if not self._current_result:
            self.status_label.setText(tr("status_no_transcription_to_clean"))
            return

        self.cleaned_view.set_busy(True)
        self.cancel_btn.setVisible(True)
        self.transcribe_btn.setVisible(False)
        self.progress_timeline.setVisible(True)
        self.progress_timeline.set_stage(4, 0)   # Clean

        from core.paths import artifact_dir

        record_id = self._last_record_id if self._last_record_id is not None else "unsaved"
        out_dir = artifact_dir(record_id, self._artifact_source())

        spec = build_job_spec("clean-only", ("clean",))
        self._clean_job = JobRunner(spec)
        context = build_step_context(
            self._source_filepath or "",
            self._current_result,
            record_id,
            out_dir=out_dir,
            params=llm_params(get_config()),
            is_cancelled=self._clean_job.run_state.is_cancelled,
        )
        self._clean_job_context = context
        self._launch_step_job(
            self._clean_job, "clean", context,
            self._on_clean_progress, self._on_clean_job_finished,
        )

    def _launch_step_job(self, job, step: str, context, on_progress, on_finished) -> None:
        """Wire and start a single-step JobRunner (clean, article, insights,
        youtube_package, book): its runner and cache check, progress and
        completion slots. The caller keeps the context for the finished slot."""
        runners = build_runners(
            context, (step,), progress_factory=job.make_progress_callback
        )
        job.set_runners(runners, cache_checks=build_cache_checks(context, (step,)))
        # The status bar's bar moves with the step (indeterminate until the
        # first report) so a long LLM call never looks like nothing is on.
        self._step_jobs.add(job)
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setVisible(True)
        job.step_progress.connect(self._on_step_job_progress)
        job.step_progress.connect(on_progress)
        job.job_finished.connect(lambda _run, j=job: self._on_step_job_ended(j))
        job.job_finished.connect(on_finished)
        job.start()

    def _on_step_job_progress(self, _name: str, percent: int, _message: str) -> None:
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(max(0, min(100, percent)))

    def _on_step_job_ended(self, job) -> None:
        self._step_jobs.discard(job)
        if not self._step_jobs and not self.recipe_run.is_running():
            self.progress_bar.setVisible(False)

    def _cancel_clean_job(self) -> None:
        """Cancel the running "clean" JobRunner, mirroring
        RecipeRunController.cancel()'s non-blocking retire-through-the-registry
        pattern (see its docstring)."""
        if self._clean_job is not None and self._clean_job.isRunning():
            self._on_step_job_ended(self._clean_job)
            self._registry.retire(self._clean_job)
            self._clean_job = None
        self.cleaned_view.set_busy(False)

    def _start_generate_all(self):
        """Start generation of all article formats — routed through
        application/steps.py's "article" step via JobRunner (see
        docs/UI_REDESIGN_PLAN_2026-09.ru.md, B5b), the same migration
        B5a did for clean. This is a standalone one-step job (article
        alone, not run alongside clean in the same JobRun), so it
        replicates _get_text_for_ai()'s own "cleaned text if available,
        else raw" fallback via a get_result("clean") shim, rather than
        relying on the step registry's real clean->article dependency
        edge — that edge only matters once a caller actually runs both
        steps in one JobRun (B6's recipe-driven jobs)."""
        text = self._get_text_for_ai()
        if not text:
            self.status_label.setText(tr("status_no_text_to_process"))
            return

        self.article_view.set_busy(True)
        self.cancel_btn.setVisible(True)
        self.transcribe_btn.setVisible(False)
        self.progress_timeline.setVisible(True)
        self.progress_timeline.set_stage(5, 0)   # Generate

        from core.paths import artifact_dir

        record_id = self._last_record_id if self._last_record_id is not None else "unsaved"
        out_dir = artifact_dir(record_id, self._artifact_source())

        cleaned_stub = None
        if self._cleaned_text:
            from types import SimpleNamespace
            cleaned_stub = SimpleNamespace(
                coherent=SimpleNamespace(text=self._cleaned_text)
            )

        spec = build_job_spec("article-only", ("article",))
        self._article_job = JobRunner(spec)
        context = build_step_context(
            self._source_filepath or "",
            self._current_result,
            record_id,
            out_dir=out_dir,
            params=llm_params(get_config()),
            get_result=lambda name: cleaned_stub if name == "clean" else None,
            is_cancelled=self._article_job.run_state.is_cancelled,
        )
        self._article_job_context = context
        self._launch_step_job(
            self._article_job, "article", context,
            self._on_article_progress, self._on_article_job_finished,
        )

    def _cancel_article_job(self) -> None:
        """Cancel the running "article" JobRunner — see
        _cancel_clean_job()'s docstring for the retire-through-the-
        registry pattern this mirrors."""
        if self._article_job is not None and self._article_job.isRunning():
            self._on_step_job_ended(self._article_job)
            self._registry.retire(self._article_job)
            self._article_job = None
        self.article_view.set_busy(False)

    def _start_insights_job(self) -> None:
        """Start chapters/action items/key moments — routed through
        application/steps.py's "insights" step via JobRunner (see
        docs/UI_REDESIGN_PLAN_2026-09.ru.md, B5c), the same migration B5a
        did for clean. InsightsPanel no longer creates any worker itself;
        this is what both its own "Generate" button (via
        generate_requested) and the recipe-driven insights step now call.

        One behavior change from the three-separate-InsightsWorker path
        this replaces: the three insight types used to fail independently
        (one type's LM error left the other two displayed); the step
        generates all three in one pass, so a failure now fails the whole
        run. Matches every other already-migrated step's all-or-nothing
        shape (B5a/B5b) — see application/steps.py's _insights_runner.
        """
        if not self._current_result:
            return

        cfg = get_config()
        if not cfg.lm_studio_url:
            self.insights_panel.set_error(tr("insights_no_lm"))
            return

        self.insights_panel.begin_generating()
        self.cancel_btn.setVisible(True)

        from core.paths import artifact_dir

        record_id = self._last_record_id if self._last_record_id is not None else "unsaved"
        out_dir = artifact_dir(record_id, self._artifact_source())

        spec = build_job_spec("insights-only", ("insights",))
        self._insights_job = JobRunner(spec)
        context = build_step_context(
            self._source_filepath or "",
            self._current_result,
            record_id,
            out_dir=out_dir,
            params=llm_params(
                cfg,
                self._current_result,
                # Shared with YouTubePanel so a type both generate (e.g.
                # "chapters") isn't recomputed — see core/insights_cache.py.
                insights_cache=self._insights_cache,
            ),
            is_cancelled=self._insights_job.run_state.is_cancelled,
        )
        self._insights_job_context = context
        self._launch_step_job(
            self._insights_job, "insights", context,
            self._on_insights_progress, self._on_insights_job_finished,
        )

    def _cancel_insights_job(self) -> None:
        """Cancel the running "insights" JobRunner — see
        _cancel_clean_job()'s docstring for the retire-through-the-
        registry pattern this mirrors."""
        if self._insights_job is not None and self._insights_job.isRunning():
            self._on_step_job_ended(self._insights_job)
            self._registry.retire(self._insights_job)
            self._insights_job = None

    def _on_insights_progress(self, _name: str, percentage: int, message: str) -> None:
        """JobRunner.step_progress for the single-step "insights" job."""
        self.status_label.setText(message)

    def _on_insights_job_finished(self, run: JobRun) -> None:
        """JobRunner.job_finished for the single-step "insights" job
        started by _start_insights_job() — hands the outcome to the panel."""
        self._insights_job = None
        context = self._insights_job_context
        self._insights_job_context = None
        # _start_insights_job() showed the status bar's Cancel button;
        # nothing here used to hide it again, so it stayed on screen
        # offering to cancel a job that had already finished.
        self._reset_ui()

        result, error = step_outcome_result(run, "insights", context, dict)
        if result is not None:
            self.insights_panel.set_result(result)
            return

        # _cancel_insights_job() disconnects this very signal before the
        # run can reach a CANCELLED outcome (see _on_clean_job_finished's
        # matching comment), so the only other case reaching here is a
        # real failure.
        self.insights_panel.set_error(error)

    def _start_youtube_job(self) -> None:
        """Start the YouTube package (chapters/titles/description/tags/
        questions) — routed through application/steps.py's
        "youtube_package" step via JobRunner (see
        docs/UI_REDESIGN_PLAN_2026-09.ru.md, B5d), the same migration
        B5a/B5b/B5c did for clean/article/insights. YouTubePanel no longer
        creates any worker itself; this is what both its own "Generate"
        button (via generate_requested) and the publish wizard now call.

        Provider and output language come from Settings
        (Config.yt_provider / Config.yt_language), the same values a
        recipe run uses — the panel no longer has controls of its own."""
        if not self._current_result:
            return
        # The menu/palette action and the panel's link both land here; a
        # second start while one runs would orphan the first JobRunner.
        if self._youtube_job is not None and self._youtube_job.isRunning():
            return

        from core.ai_provider import provider_from_config

        cfg = get_config()
        provider = provider_from_config(cfg)

        if provider.kind != "lmstudio" and not provider.api_key:
            self.youtube_panel.set_error(tr("youtube_no_api_key"))
            return
        if provider.kind == "lmstudio" and not cfg.lm_studio_url:
            self.youtube_panel.set_error(tr("youtube_no_lm"))
            return

        self.youtube_panel.begin_generating()
        self.cancel_btn.setVisible(True)

        from core.paths import artifact_dir

        record_id = self._last_record_id if self._last_record_id is not None else "unsaved"
        out_dir = artifact_dir(record_id, self._artifact_source())

        spec = build_job_spec("youtube-only", ("youtube_package",))
        self._youtube_job = JobRunner(spec)
        context = build_step_context(
            self._source_filepath or "",
            self._current_result,
            record_id,
            out_dir=out_dir,
            params=llm_params(
                cfg,
                self._current_result,
                provider=provider,
                # Shared with InsightsPanel so a type both generate (e.g.
                # "chapters") isn't recomputed — see core/insights_cache.py.
                insights_cache=self._insights_cache,
            ),
            is_cancelled=self._youtube_job.run_state.is_cancelled,
        )
        self._youtube_job_context = context
        self._launch_step_job(
            self._youtube_job, "youtube_package", context,
            self._on_youtube_progress, self._on_youtube_job_finished,
        )

    def _cancel_youtube_job(self) -> None:
        """Cancel the running "youtube_package" JobRunner — see
        _cancel_clean_job()'s docstring for the retire-through-the-
        registry pattern this mirrors."""
        if self._youtube_job is not None and self._youtube_job.isRunning():
            self._on_step_job_ended(self._youtube_job)
            self._registry.retire(self._youtube_job)
            self._youtube_job = None

    def _on_youtube_progress(self, _name: str, percentage: int, message: str) -> None:
        """JobRunner.step_progress for the single-step "youtube_package" job."""
        self.status_label.setText(message)

    def _on_youtube_job_finished(self, run: JobRun) -> None:
        """JobRunner.job_finished for the single-step "youtube_package"
        job started by _start_youtube_job() — hands the outcome to the panel."""
        self._youtube_job = None
        context = self._youtube_job_context
        self._youtube_job_context = None
        # Same as the insights job above: _start_youtube_job() showed the
        # Cancel button and nothing here took it back down.
        self._reset_ui()

        result, error = step_outcome_result(run, "youtube_package", context, dict)
        if result is not None:
            self.youtube_panel.set_result(result)
            return

        # _cancel_youtube_job() disconnects this very signal before the
        # run can reach a CANCELLED outcome (see _on_clean_job_finished's
        # matching comment), so the only other case reaching here is a
        # real failure.
        self.youtube_panel.set_error(error)

    def _on_clean_progress(self, _name: str, percentage: int, message: str) -> None:
        """JobRunner.step_progress for the single-step "clean" job."""
        self.progress_timeline.set_progress(percentage)
        self.status_label.setText(message)

    def _on_clean_job_finished(self, run: JobRun) -> None:
        """JobRunner.job_finished for the single-step "clean" job started
        by _start_text_cleaning() — mirrors the success/error split the
        old AIProcessingWorker.finished/.error signals drove, including
        both preset-chain hooks (consume_auto_article/on_ai_error)."""
        from text_processor import ProcessingResult

        self._clean_job = None
        context = self._clean_job_context
        self._clean_job_context = None
        self.cleaned_view.set_busy(False)
        result, error = step_outcome_result(run, "clean", context, ProcessingResult)
        if result is not None:
            self._reset_ui()
            self._cleaned_text = result.coherent.text

            self.cleaned_view.set_text(
                result.coherent.text,
                original_length=len(result.original),
                removed_fillers=result.cleaned.removed_fillers,
                paragraphs=len(result.coherent.paragraphs)
            )

            self._show_tab(self.cleaned_view)

            self.status_label.setText(tr(
                "status_cleaned",
                seconds=f"{result.processing_time:.1f}",
                fillers=result.cleaned.removed_fillers,
            ))
            return

        # _cancel_clean_job() disconnects this very signal before the run
        # can reach a CANCELLED outcome, so the only other case reaching
        # here is a real failure.
        self._reset_ui()
        self.status_label.setText(
            tr("status_ai_error", error=f"{error[:50]}...")
        )
        QMessageBox.warning(
            self, tr("error_ai"), tr("error_occurred", detail=error),
        )

    def _on_article_progress(self, _name: str, percentage: int, message: str) -> None:
        """JobRunner.step_progress for the single-step "article" job."""
        self.progress_timeline.set_progress(percentage)
        self.status_label.setText(message)

    def _on_article_job_finished(self, run: JobRun) -> None:
        """JobRunner.job_finished for the single-step "article" job
        started by _start_generate_all() — mirrors the success/error split
        the old AIProcessingWorker.finished/.error signals drove for
        "generate_all", including both preset-chain hooks
        (on_generate_all_finished/on_ai_error)."""
        from article_generator import GenerationResult

        self._article_job = None
        context = self._article_job_context
        self._article_job_context = None
        self.article_view.set_busy(False)
        result, error = step_outcome_result(run, "article", context, GenerationResult)
        if result is not None:
            self._reset_ui()
            self.article_view.set_articles(result.articles)

            # Switch to articles tab
            self._show_tab(self.article_view)

            self.status_label.setText(tr(
                "status_articles_generated",
                count=len(result.articles),
                seconds=f"{result.generation_time:.1f}",
            ))
            return

        # _cancel_article_job() disconnects this very signal before the
        # run can reach a CANCELLED outcome (see _on_clean_job_finished's
        # matching comment), so the only other case reaching here is a
        # real failure.
        self._reset_ui()
        self.status_label.setText(
            tr("status_ai_error", error=f"{error[:50]}...")
        )
        QMessageBox.warning(
            self, tr("error_ai"), tr("error_occurred", detail=error),
        )

    # ===== Video Pipeline Methods =====

    def _update_chat_context(self, result: TranscriptionResult) -> None:
        """The chat follows the open *record* (UX-07), not its text: same
        record + new revision keeps the conversation, another record
        switches to that record's own."""
        from domain.artifact_provenance import transcript_revision

        revision = transcript_revision(
            result.segments, result.language, getattr(result, "speaker_names", None),
        )
        self.chat_panel.set_record_context(
            self._last_record_id, revision, result.full_text, result.segments,
            persist=bool(get_config().history_enabled),
        )

    # ── Relinking a record's moved media (UX-09) ─────────────────────

    def _relink_media(self) -> None:
        """The missing-source banner's "Find file…": pick the file, check
        it in the background, then relink, replace or leave it."""
        record_id = self._last_record_id
        if record_id is None:
            return
        from utils import SUPPORTED_FORMATS

        formats = " ".join(f"*{ext}" for ext in SUPPORTED_FORMATS)
        path, _ = QFileDialog.getOpenFileName(
            self, tr("record_relink"), "", tr("file_dialog_filter", formats=formats),
        )
        if path:
            self._check_media(path, record_id, backfill=False)

    def _check_media(self, path: str, record_id: int, *, backfill: bool) -> None:
        from core.media_check_worker import MediaCheckWorker

        worker = MediaCheckWorker(path, self)
        worker.checked.connect(
            lambda info, r=record_id, b=backfill: self._on_media_checked(info, r, b))
        worker.failed.connect(
            lambda msg, b=backfill: None if b else QMessageBox.warning(
                self, tr("record_relink"), tr("record_relink_unreadable", error=msg)))
        self._registry.register(worker, name=f"media_check_{id(worker)}")
        worker.start()

    def _on_media_checked(self, info: dict, record_id: int, backfill: bool) -> None:
        """Decide what the checked file is to the record it was picked for —
        which may no longer be the open one (then nothing happens)."""
        if record_id != self._last_record_id:
            return
        from core.history import get_history_store
        from core.media_identity import DIFFERENT, LIKELY, SAME, compare_media

        store = get_history_store()
        if backfill:
            store.set_media_fingerprint(record_id, info["fingerprint"])
            self._record_media["fingerprint"] = self._record_media["fingerprint"] or info["fingerprint"]
            return
        media = getattr(self, "_record_media", {})
        verdict = compare_media(media.get("fingerprint", ""), media.get("duration"),
                                info["fingerprint"], info["duration"])
        replaced = False
        if verdict == SAME:
            pass
        elif verdict == DIFFERENT:
            if not self._confirm_media(tr("record_relink_different")):
                return
            replaced = True
        else:
            key = "record_relink_likely" if verdict == LIKELY else "record_relink_unknown"
            if not self._confirm_media(tr(key)):
                return
        try:
            store.relink_media(record_id, info["path"], info["fingerprint"], replaced=replaced)
        except Exception as exc:
            logger.warning("Relinking record %s failed: %s", record_id, exc)
            QMessageBox.warning(self, tr("record_relink"), tr("record_relink_unreadable", error=str(exc)))
            return
        self._record_media["fingerprint"] = info["fingerprint"]
        if replaced:
            from datetime import datetime, timezone

            self._record_media["changed_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.file_selector.set_file(info["path"])
        self.cut_view.video_panel.set_has_transcript(True)
        self.record_view.set_missing_source("")
        self._refresh_tab_markers()
        show_toast(self, tr("record_replaced" if replaced else "record_relinked"), kind="success")

    def _confirm_media(self, text: str) -> bool:
        reply = QMessageBox.question(
            self, tr("record_relink"), text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _restore_cut_plan(self, record_id: int) -> None:
        """Show *record_id*'s saved cut (UX-06) — none means all kept."""
        from domain.cut_plan import CutPlan

        plan = None
        # A plan from a newer schema is shown as unsupported and never
        # overwritten by whatever this version would save over it.
        self._cut_plan_readonly = False
        try:
            from core.history import get_history_store
            data = get_history_store().get_cut_plan(record_id)
            if data is not None:
                plan = CutPlan.from_dict(data)
                if plan is None:
                    self._cut_plan_readonly = True
                    show_toast(self, tr("cut_plan_unsupported"), kind="warning")
        except Exception as exc:
            logger.warning("Failed to load the cut for record %s: %s", record_id, exc)
        self.cut_view.apply_plan(plan)

    def _save_cut_plan(self) -> None:
        """Persist the open record's cut decision with its revision."""
        record_id = self._last_record_id
        result = self._current_result
        if record_id is None or result is None or getattr(self, "_cut_plan_readonly", False):
            return
        if not get_config().history_enabled:
            return
        try:
            from core.history import get_history_store
            from domain.artifact_provenance import transcript_revision

            revision = transcript_revision(
                result.segments, result.language, getattr(result, "speaker_names", None),
            )
            get_history_store().save_cut_plan(
                record_id, self.cut_view.current_plan(revision).to_dict(),
            )
        except Exception as exc:
            logger.warning("Failed to save the cut for record %s: %s", record_id, exc)

    def _cut_ready_for_export(self) -> bool:
        """A cut flagged for review after a transcript edit is exported only
        on an explicit yes — never guessed and exported silently."""
        if not self.cut_view.needs_review():
            return True
        reply = QMessageBox.question(
            self, tr("cut_export_review_title"), tr("cut_export_review_text"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _export_edl(self):
        """Export kept segments from the Cut view as a CMX3600 EDL file."""
        if not self._cut_ready_for_export():
            return
        segs = self.cut_view.get_kept_segments()
        if not segs:
            self.status_label.setText(tr("status_no_segments"))
            return
        cfg = get_config()
        src = self._source_filepath or "clip"
        clip_name = os.path.basename(src)
        default_name = os.path.splitext(clip_name)[0] + ".edl"
        filepath, _ = QFileDialog.getSaveFileName(
            self, "Export EDL", default_name, "EDL (*.edl);;All Files (*)"
        )
        if not filepath:
            return
        chosen, drop_frame = cfg.video_fps, cfg.video_drop_frame

        def write(_cancelled) -> None:
            from video_input import probe_frame_rate

            write_edl(
                segs, filepath,
                fps=rate_for_source(chosen, probe_frame_rate(src)),
                drop_frame=drop_frame,
                title=os.path.splitext(clip_name)[0],
                clip_name=clip_name,
            )

        self.export_flow.run_call(
            write,
            lambda _r: show_toast(
                self, tr("toast_edl_exported", name=os.path.basename(filepath)), kind="success"),
            tr("status_exporting_edl"),
        )

    def _mark_pauses(self, threshold: float):
        """Run algorithmic pause/filler detection and uncheck matched segments."""
        if not self._current_result:
            return
        segs = self._current_result.segments
        indices = mark_pauses(segs, min_duration=threshold)
        self.cut_view.mark_indices(indices)
        logger.info("Mark pauses (threshold=%.2fs): %d segments marked", threshold, len(indices))

    def _assemble_draft(self):
        """Cut and concatenate kept segments into a draft MP4 via ffmpeg."""
        if self._draft_worker and self._draft_worker.isRunning():
            return
        src = getattr(self, "_source_filepath", None)
        if not src:
            return
        if not self._cut_ready_for_export():
            return
        segs = self.cut_view.get_kept_segments()
        if not segs:
            self.status_label.setText(tr("status_no_segments"))
            return
        base = os.path.splitext(os.path.basename(src))[0]
        default_name = base + "_draft.mp4"
        out_path, _ = QFileDialog.getSaveFileName(
            self, tr("video_assemble_draft"), default_name, "MP4 (*.mp4);;All Files (*)"
        )
        if not out_path:
            return
        show_toast(self, tr("toast_assembling"), kind="info")
        self.status_bar.set_operation(tr("toast_assembling"))
        self._draft_worker = DraftAssemblyWorker(src, segs, out_path, self)
        self._draft_worker.progress.connect(self.status_label.setText)
        self._draft_worker.assembled.connect(self._on_draft_assembled)
        self._draft_worker.error.connect(self._on_draft_assembly_error)
        self._draft_worker.start()

    def _on_draft_assembled(self, output_path: str) -> None:
        self._draft_worker = None
        self.status_bar.clear()
        show_toast(self, tr("toast_assembled", name=os.path.basename(output_path)), kind="success")

    def _on_draft_assembly_error(self, error: str) -> None:
        self._draft_worker = None
        self.status_bar.clear()
        show_toast(self, tr("toast_assemble_error", detail=error[:80]), kind="error")

    # ===== Book Pipeline Methods =====

    def _start_book_job(self, do_unwrap: bool, do_custom: bool, custom_prompt_path: str):
        """Start book pipeline processing for the current transcript —
        routed through application/steps.py's "book" step via JobRunner
        (see docs/UI_REDESIGN_PLAN_2026-09.ru.md, B5e), the same migration
        B5a did for clean. BookPanel never created its own worker for a
        single-file run (only its now-hidden folder-batch section did,
        untouched here) — run_single_requested already just asked
        MainWindow to do it, so this is called from the panel's Run button.

        Stage output moves from next to the source file (BookPipeline's
        own default when no output_dir is given, which the legacy
        AIProcessingWorker path relied on) to this record's artifact_dir
        — matches every other already-migrated generator's convention
        (application/steps.py's _book_runner passes output_dir itself).
        Per-stage provenance manifests (with an incomplete provider/model/
        prompt_version) stop being written; only the one wrapper book.md
        file gets a complete manifest now — already true since B0, this
        phase just starts actually exercising it.
        """
        if not self._current_result:
            self.status_label.setText(tr("status_no_transcript_for_book"))
            return

        self.book_panel.set_processing(True)
        self.cancel_btn.setVisible(True)
        self.transcribe_btn.setVisible(False)

        from core.paths import artifact_dir

        record_id = self._last_record_id if self._last_record_id is not None else "unsaved"
        out_dir = artifact_dir(record_id, self._artifact_source())

        spec = build_job_spec("book-only", ("book",))
        self._book_job = JobRunner(spec)
        context = build_step_context(
            self._source_filepath or "transcript",
            self._current_result,
            record_id,
            out_dir=out_dir,
            params=llm_params(
                get_config(), do_unwrap=do_unwrap, do_custom=do_custom,
                custom_prompt_path=custom_prompt_path,
            ),
            is_cancelled=self._book_job.run_state.is_cancelled,
        )
        self._book_job_context = context
        self._launch_step_job(
            self._book_job, "book", context,
            self._on_book_progress, self._on_book_job_finished,
        )

    def _cancel_book_job(self) -> None:
        """Cancel the running "book" JobRunner — see _cancel_clean_job()'s
        docstring for the retire-through-the-registry pattern this
        mirrors."""
        if self._book_job is not None and self._book_job.isRunning():
            self._on_step_job_ended(self._book_job)
            self._registry.retire(self._book_job)
            self._book_job = None

    def _on_book_progress(self, _name: str, percentage: int, message: str) -> None:
        """JobRunner.step_progress for the single-step "book" job."""
        self.book_panel.update_progress(percentage, message)
        self.status_label.setText(message)

    def _on_book_job_finished(self, run: JobRun) -> None:
        """JobRunner.job_finished for the single-step "book" job started
        by _start_book_job() — mirrors the success/error split the old
        AIProcessingWorker.finished/.error signals drove."""
        from book_pipeline import BookResult

        self.book_panel.set_processing(False)
        self._reset_ui()
        self._book_job = None
        context = self._book_job_context
        self._book_job_context = None

        result, error_message = step_outcome_result(run, "book", context, BookResult)
        if result is not None:
            if result.stages:
                saved_paths = [s.output_path for s in result.stages if s.success and s.output_path]
                if saved_paths:
                    files = ", ".join(os.path.basename(p) for p in saved_paths)
                    self.status_label.setText(tr("status_book_saved", files=files))
                    if result.final_text:
                        self._show_book(result.final_text)
                        self._show_tab(self.book_panel)
                else:
                    # A stage failed internally (caught by BookPipeline
                    # itself, not an exception) — status text only, same
                    # as a fully successful run; no popup either way.
                    failed = [s.error for s in result.stages if not s.success]
                    error = failed[0] if failed else tr("error_unknown")
                    self.status_label.setText(tr("status_book_error", error=error))
            else:
                self.status_label.setText(tr("status_book_pipeline_done"))
        else:
            # _cancel_book_job() disconnects this very signal before the
            # run can reach a CANCELLED outcome (see
            # _on_clean_job_finished's matching comment), so the only
            # other case reaching here is the pipeline itself raising
            # (not a per-stage failure — that's the "succeeded" branch
            # above, since BookPipeline catches those itself).
            self.status_label.setText(tr("status_book_error", error=error_message[:60]))
            QMessageBox.warning(
                self,
                tr("error_book_pipeline_title"),
                tr("error_occurred", detail=error_message),
            )
