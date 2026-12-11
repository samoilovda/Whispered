"""
Whispered - Settings Dialog
Unified settings window (Ctrl+,).
"""

import os
import subprocess
import sys
from typing import TYPE_CHECKING, Callable, Optional

from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QListWidget, QStackedWidget, QWidget,
    QPushButton, QLabel, QComboBox, QCheckBox, QLineEdit,
    QDialogButtonBox, QSpinBox, QFormLayout,
    QDoubleSpinBox, QMessageBox, QPlainTextEdit, QFileDialog, QFrame, QScrollArea,
)
from PyQt6.QtCore import QSize, Qt, pyqtSignal

from config import get_config, save_config
from utils import get_models_dir
from ui.option_labels import (
    COVER_VARIANT_CHOICES,
    performance_mode_options,
    whisper_language_options,
    whisper_model_options,
)
from ui.components import ElidedLabel, FlowLayout
from ui.theme import apply_theme, set_role
from core.lm_status_worker import LMStatusWorker
from core.youtube_oauth_worker import YouTubeLoginWorker
from core.worker_registry import WorkerRegistry
from core.logger import get_logger
from core.i18n import on_language_changed, set_locale, tr
from domain.recording_settle import default_recording_folder


if TYPE_CHECKING:
    from ui.call_worker import CallWorker

logger = get_logger(__name__)

# The photo-processing controls (image provider, ComfyUI address, upscaling)
# are not read by anything yet (covers/providers.py and covers/restore.py
# are experimental). Their widgets still load and store the Config fields so
# saved values survive, but they are not shown.
_SHOW_EXPERIMENTAL_PHOTO = False


class SettingsDialog(QDialog):
    """Unified settings dialog (Ctrl+,)."""

    settings_applied = pyqtSignal()
    history_cleared = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.clear_blocked: Callable[[], bool] = lambda: False
        self._reindex = None
        self._cfg = get_config()
        self._checker: Optional[LMStatusWorker] = None
        self._yt_login: Optional[YouTubeLoginWorker] = None
        self._registry = WorkerRegistry(parent=self)
        self._pending_theme: Optional[str] = None
        self._lang_changed: bool = False
        self._retranslating: bool = False
        # Retranslation bookkeeping (live UI-language switch). Populated by
        # the _tt/_row/_combo_items helpers as the UI is built and replayed
        # by retranslate().
        self._i18n_texts: list[tuple] = []       # (widget, setter, key)
        self._i18n_rows: list[tuple] = []        # (form_layout, field, key)
        self._i18n_combos: list = []             # list[Callable[[], None]]
        self._setup_ui()
        self._load_values()
        self._connect_dirty_signals()
        on_language_changed(self.retranslate)
        self._apply_button.setEnabled(False)
        # Qt otherwise hands initial keyboard focus to _categories (the
        # first focusable widget in tab order) — its QSS focus ring then
        # stays lit for as long as the dialog is open, reading as a
        # permanently "stuck" selection outline rather than a transient
        # keyboard-focus indicator. OK is the conventional initial-focus
        # target for a dialog anyway.
        self._ok_button.setFocus()

    # ------------------------------------------------------------------ i18n

    def _tt(self, widget, key: str, setter: str = "setText", **fmt):
        """Set a translatable caption now and remember it for retranslate()."""
        getattr(widget, setter)(tr(key, **fmt))
        self._i18n_texts.append((widget, setter, key))
        return widget

    def _row(self, layout: QFormLayout, key: str, field) -> None:
        """QFormLayout.addRow with a translatable label tracked for retranslate()."""
        layout.addRow(tr(key), field)
        self._i18n_rows.append((layout, field, key))

    def _combo_items(self, combo: QComboBox, items) -> None:
        """Populate *combo* from (locale_key, data) pairs, tracked for
        retranslate(). The selected row (by data) is preserved when the
        items are rebuilt in another language."""
        pairs = list(items)
        self._combo_from(combo, lambda: [(tr(k), d) for k, d in pairs])

    def _combo_from(self, combo: QComboBox, options_fn) -> None:
        """Populate *combo* from ``options_fn() -> [(label, data), ...]`` and
        re-run that callable (preserving the selected data) on every
        language switch. Use for option lists whose labels come from
        ``ui.option_labels`` rather than a bare locale key."""
        def _apply() -> None:
            blocked = combo.blockSignals(True)
            current = combo.currentData()
            combo.clear()
            for label, data in options_fn():
                combo.addItem(label, data)
            if current is not None:
                idx = combo.findData(current)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            combo.blockSignals(blocked)

        _apply()
        self._i18n_combos.append(_apply)

    def retranslate(self) -> None:
        """Re-pull every caption after a live UI-language switch."""
        self._retranslating = True
        try:
            self.setWindowTitle(tr("settings_title"))
            self._categories.setAccessibleName(tr("settings_title"))
            self._fill_watch_recipes()
            for widget, setter, key in self._i18n_texts:
                try:
                    getattr(widget, setter)(tr(key))
                except RuntimeError:
                    pass  # C++ side gone
            for layout, field, key in self._i18n_rows:
                label = layout.labelForField(field)
                if label is not None:
                    label.setText(tr(key))
            for apply_combo in self._i18n_combos:
                apply_combo()
            self._refresh_cohere_options()
            for i in range(self._categories.count()):
                self._categories.item(i).setText(tr(self._category_keys[i]))
            self._refresh_yt_status()
            self._rebuild_search_index()
            self._filter_categories(self._search_edit.text())
        finally:
            self._retranslating = False

    # ------------------------------------------------------------------ setup

    @staticmethod
    def _scrolling(page: QWidget) -> QScrollArea:
        """A page that scrolls instead of being cut off when the dialog is
        smaller than its content (the minimum window is 900×550)."""
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        area.setWidget(page)
        return area

    def _setup_ui(self):
        self.setWindowTitle(tr("settings_title"))
        self.setModal(True)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 12)
        root.setSpacing(12)

        content = QHBoxLayout()
        content.setSpacing(16)

        sidebar = QVBoxLayout()
        sidebar.setContentsMargins(0, 0, 0, 0)
        sidebar.setSpacing(8)
        self._search_edit = QLineEdit()
        self._tt(self._search_edit, "settings_search_placeholder", "setPlaceholderText")
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.textChanged.connect(self._filter_categories)
        self._search_edit.setFixedWidth(190)
        sidebar.addWidget(self._search_edit)
        self._categories = QListWidget()
        self._categories.setProperty("role", "sidebar")
        self._categories.setFixedWidth(190)
        self._categories.setAccessibleName(tr("settings_title"))
        sidebar.addWidget(self._categories, stretch=1)

        self._pages = QStackedWidget()
        # General has far fewer controls than its siblings; the stack
        # sizes every page to the tallest one, so wrapping its form in its
        # own compact card (instead of letting the page itself be the
        # full-height card) keeps the "boxed" area hugging its content
        # instead of stretching into ~400px of bordered empty space.
        pages = (
            ("settings_category_general", self._build_general_tab()),
            ("settings_category_transcription", self._build_transcription_tab()),
            ("settings_category_recording_live", self._build_recording_live_tab()),
            ("settings_category_diarization", self._build_diarization_tab()),
            ("settings_category_ai", self._build_ai_tab()),
            ("settings_category_covers", self._build_covers_tab()),
        )
        self._category_search_text: list[str] = []
        self._category_keys: list[str] = [k for k, _ in pages]
        for label_key, page in pages:
            self._categories.addItem(tr(label_key))
            self._pages.addWidget(self._scrolling(page))
        self._rebuild_search_index()
        self._categories.currentRowChanged.connect(self._pages.setCurrentIndex)
        self._categories.setCurrentRow(0)
        content.addLayout(sidebar)
        content.addWidget(self._pages, stretch=1)
        root.addLayout(content, stretch=1)

        # Button box
        btn_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
            | QDialogButtonBox.StandardButton.Apply
        )
        btn_box.setContentsMargins(0, 0, 0, 0)
        btn_box.accepted.connect(self._on_ok)
        btn_box.rejected.connect(self.reject)
        self._ok_button = btn_box.button(QDialogButtonBox.StandardButton.Ok)
        self._tt(self._ok_button, "settings_ok")
        self._tt(btn_box.button(QDialogButtonBox.StandardButton.Cancel), "settings_cancel")
        self._apply_button = btn_box.button(QDialogButtonBox.StandardButton.Apply)
        self._tt(self._apply_button, "settings_apply")
        self._apply_button.clicked.connect(self._on_apply)
        root.addWidget(btn_box)

        # The stack sizes every page to its tallest (Транскрипция/Обложки,
        # ~320px), so a dialog hardcoded to 840x680 left ~280px of empty
        # space below EVERY tab's content, not just General's (see
        # docs/UI_REDESIGN_PLAN_2026-09.ru.md, A7). Size to what the
        # content actually needs instead of a fixed guess; the floor stays
        # comfortably below that so a user can still shrink it a bit.
        # The pages scroll (a scroll area reports a capped size hint), so the
        # content's own size is measured here and capped to the screen.
        hint = self.sizeHint()
        content = QSize(0, 0)
        for row in range(self._pages.count()):
            area = self._pages.widget(row)
            inner = area.widget().sizeHint() if isinstance(area, QScrollArea) and area.widget() else QSize()
            content = content.expandedTo(inner)
        chrome = hint - self._pages.sizeHint()
        wanted = hint.expandedTo(chrome + content + QSize(4, 4))
        screen = self.screen()
        if screen is not None:
            available = screen.availableGeometry()
            wanted = wanted.boundedTo(QSize(int(available.width() * 0.9), int(available.height() * 0.9)))
        self.setMinimumSize(620, 360)
        self.resize(wanted)

    def _rebuild_search_index(self) -> None:
        """Index every child with a plain .text() — QLabel/QCheckBox/
        QPushButton, which also covers QFormLayout's own auto-built
        row-label QLabels — so a search for a control's own label (e.g.
        "Диаризация" typed while on another tab, or "HF token") finds the
        category that has it, not just a search matching the category name
        itself. Rebuilt after a language switch (UX-16): the index used to
        keep the old language's words."""
        self._category_search_text = []
        for row, label_key in enumerate(self._category_keys):
            page = self._pages.widget(row)
            words = [tr(label_key)]
            for widget in page.findChildren(QWidget) if page is not None else []:
                text_fn = getattr(widget, "text", None)
                if callable(text_fn):
                    value = text_fn()
                    if value:
                        words.append(value)
            self._category_search_text.append(" ".join(words).casefold())

    def _filter_categories(self, query: str) -> None:
        needle = query.strip().casefold()
        first_visible = None
        for row in range(self._categories.count()):
            item = self._categories.item(row)
            visible = not needle or needle in self._category_search_text[row]
            item.setHidden(not visible)
            if visible and first_visible is None:
                first_visible = row
        if needle and first_visible is not None:
            current = self._categories.currentRow()
            if current < 0 or self._categories.item(current).isHidden():
                self._categories.setCurrentRow(first_visible)

    # ------------------------------------------------------------------ tabs

    def open_category(self, key: str) -> None:
        """Show the page for *key* (a settings_category_* i18n key)."""
        if key in self._category_keys:
            self._categories.setCurrentRow(self._category_keys.index(key))

    def _build_general_tab(self) -> QWidget:
        tab = QWidget()
        tab_layout = QVBoxLayout(tab)
        tab_layout.setContentsMargins(0, 0, 0, 0)
        tab_layout.setSpacing(0)

        card = QWidget()
        card.setProperty("role", "form-section")
        layout = QFormLayout(card)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        # Theme
        self._theme_combo = QComboBox()
        self._combo_items(self._theme_combo, [
            ("settings_theme_dark", "dark"),
            ("settings_theme_light", "light"),
        ])
        self._theme_combo.currentIndexChanged.connect(self._on_theme_changed)
        self._row(layout, "settings_theme", self._theme_combo)

        # Text size (UX-12): previewed at once, saved with Apply/OK, undone
        # by Cancel — and "Reset" is simply picking 100% again.
        self._scale_combo = QComboBox()
        self._scale_combo.setAccessibleName(tr("settings_text_scale"))
        for percent in (100, 125, 150, 200):
            self._scale_combo.addItem(f"{percent}%", percent)
        self._scale_combo.currentIndexChanged.connect(self._on_scale_changed)
        self._row(layout, "settings_text_scale", self._scale_combo)

        # Menu-bar / tray icon (ui/tray.py)
        self._tray_chk = QCheckBox()
        self._tt(self._tray_chk, "settings_tray_icon")
        layout.addRow(self._tray_chk)

        # History
        self._history_chk = QCheckBox()
        self._tt(self._history_chk, "settings_history_enabled")
        layout.addRow(self._history_chk)

        clear_btn = QPushButton()
        self._tt(clear_btn, "settings_clear_history")
        clear_btn.clicked.connect(self._clear_history)
        layout.addRow(clear_btn)

        # B7, docs/IMPROVEMENT_PLAN_2026-08.ru.md item 6: a one-shot
        # manual rebuild of artifact_texts from whatever's already on
        # disk, not run automatically — useful after upgrading from a
        # build that predates the materials search index.
        self._reindex_btn = QPushButton()
        self._tt(self._reindex_btn, "library_reindex_materials")
        self._reindex_btn.clicked.connect(self._reindex_materials)
        layout.addRow(self._reindex_btn)

        # Files of deleted records: deleting a record (or clearing the
        # history) keeps them; this finds and trashes them on request
        # (audit 2026-11-04 AR3).
        self._orphans_btn = QPushButton()
        self._tt(self._orphans_btn, "settings_orphan_files")
        self._orphans_btn.clicked.connect(self._find_orphan_files)
        layout.addRow(self._orphans_btn)
        self._orphans: "Optional[CallWorker]" = None

        # UI language
        self._lang_ui_combo = QComboBox()
        self._lang_ui_combo.addItem("Auto", "auto")
        self._lang_ui_combo.addItem("English", "en")
        self._lang_ui_combo.addItem("Русский", "ru")
        self._row(layout, "settings_ui_language", self._lang_ui_combo)

        # Watch folder (B5b): a local directory that gets polled for new
        # supported files, which are then queued the same way a
        # multi-file drop is (B5a).
        self._watch_enabled_chk = QCheckBox()
        self._tt(self._watch_enabled_chk, "settings_watch_folder_enabled")
        layout.addRow(self._watch_enabled_chk)

        watch_row = QHBoxLayout()
        self._watch_folder_edit = QLineEdit()
        self._tt(self._watch_folder_edit, "settings_watch_folder_placeholder", "setPlaceholderText")
        watch_row.addWidget(self._watch_folder_edit, stretch=1)
        watch_browse_btn = QPushButton()
        self._tt(watch_browse_btn, "settings_watch_folder_browse")
        watch_browse_btn.clicked.connect(self._browse_watch_folder)
        watch_row.addWidget(watch_browse_btn)
        watch_container = QWidget()
        watch_container.setLayout(watch_row)
        self._row(layout, "settings_watch_folder", watch_container)

        # Its own recipe: files found later must not take whatever recipe
        # the start screen happens to show then (audit 2026-11-04 W26).
        self._watch_recipe_combo = QComboBox()
        self._fill_watch_recipes()
        self._row(layout, "settings_watch_folder_recipe", self._watch_recipe_combo)

        watch_hint = QLabel()
        self._tt(watch_hint, "settings_watch_folder_hint")
        watch_hint.setProperty("role", "muted")
        watch_hint.setProperty("size", "small")
        watch_hint.setWordWrap(True)
        layout.addRow(watch_hint)

        # "New recording" offer (core/recording_watch.py): when a new
        # recording in the source folder (Zoom's) finishes converting,
        # ask which recipe to run it through.
        self._recording_offer_chk = QCheckBox()
        self._tt(self._recording_offer_chk, "settings_recording_offer_enabled")
        layout.addRow(self._recording_offer_chk)
        # Turning it on fills in Zoom's folder visibly: the watch never
        # reaches into ~/Documents on its own (macOS asks for that folder's
        # permission; audit 2026-11-04 W25).
        self._recording_offer_chk.toggled.connect(self._on_recording_offer_toggled)

        source_row = QHBoxLayout()
        self._source_folder_edit = QLineEdit()
        self._source_folder_edit.setPlaceholderText(default_recording_folder())
        source_row.addWidget(self._source_folder_edit, stretch=1)
        source_browse_btn = QPushButton()
        self._tt(source_browse_btn, "settings_watch_folder_browse")
        source_browse_btn.clicked.connect(self._browse_source_folder)
        source_row.addWidget(source_browse_btn)
        source_container = QWidget()
        source_container.setLayout(source_row)
        self._row(layout, "settings_recording_offer_folder", source_container)

        offer_hint = QLabel()
        self._tt(offer_hint, "settings_recording_offer_hint")
        offer_hint.setProperty("role", "muted")
        offer_hint.setProperty("size", "small")
        offer_hint.setWordWrap(True)
        layout.addRow(offer_hint)

        tab_layout.addWidget(card)
        tab_layout.addStretch()
        return tab

    def _fill_watch_recipes(self) -> None:
        from domain.recipe import recipe_choices
        from ui.option_labels import recipe_label

        combo = self._watch_recipe_combo
        current = combo.currentData() or self._cfg.watch_folder_recipe
        combo.blockSignals(True)
        combo.clear()
        for key, recipe in recipe_choices(self._cfg.recipes):
            combo.addItem(recipe_label(recipe), key)
        index = combo.findData(current)
        combo.setCurrentIndex(index if index >= 0 else 0)
        combo.blockSignals(False)

    def _browse_watch_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, tr("settings_watch_folder"), self._watch_folder_edit.text()
        )
        if folder:
            self._watch_folder_edit.setText(folder)

    def _on_recording_offer_toggled(self, checked: bool) -> None:
        if checked and not self._source_folder_edit.text().strip():
            self._source_folder_edit.setText(default_recording_folder())

    def _browse_source_folder(self) -> None:
        start = self._source_folder_edit.text() or default_recording_folder()
        folder = QFileDialog.getExistingDirectory(
            self, tr("settings_recording_offer_folder"), start
        )
        if folder:
            self._source_folder_edit.setText(folder)

    def _refresh_cohere_options(self) -> None:
        from PyQt6.QtGui import QStandardItemModel

        from core.asr_engines import ASR_ENGINE_COHERE, cohere_platform_supported

        supported = cohere_platform_supported()
        selected = self._engine_combo.currentData() == ASR_ENGINE_COHERE
        combo_model = self._engine_combo.model()
        if isinstance(combo_model, QStandardItemModel):
            item = combo_model.item(self._engine_combo.findData(ASR_ENGINE_COHERE))
            if item is not None:
                item.setEnabled(supported)
                item.setText(tr("settings_asr_engine_cohere" if supported else "settings_cohere_unavailable"))
        for combo in (self._cohere_variant_combo, self._cohere_mode_combo):
            self._transcription_form.setRowVisible(combo, selected)
            combo.setEnabled(supported)

    def _build_transcription_tab(self) -> QWidget:
        from core.asr_engines import ASR_ENGINE_AUTO, ASR_ENGINE_COHERE, ASR_ENGINE_GIGAAM_V4, ASR_ENGINE_WHISPER
        from ui.option_labels import cohere_variant_options

        tab = QWidget()
        layout = QFormLayout(tab)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        self._engine_combo = QComboBox()
        self._combo_items(self._engine_combo, [
            ("settings_asr_engine_auto", ASR_ENGINE_AUTO),
            ("settings_asr_engine_whisper", ASR_ENGINE_WHISPER),
            ("settings_asr_engine_gigaam_v4", ASR_ENGINE_GIGAAM_V4),
            ("settings_asr_engine_cohere", ASR_ENGINE_COHERE),
        ])
        self._row(layout, "settings_asr_engine", self._engine_combo)

        self._engine_hint = QLabel()
        self._tt(self._engine_hint, "settings_asr_engine_hint")
        self._engine_hint.setProperty("role", "muted")
        self._engine_hint.setProperty("size", "small")
        self._engine_hint.setWordWrap(True)
        layout.addRow(self._engine_hint)
        gigaam_download = QPushButton()
        self._tt(gigaam_download, "settings_gigaam_download")
        gigaam_download.clicked.connect(self._download_gigaam)
        layout.addRow(gigaam_download)

        self._cohere_variant_combo = QComboBox()
        self._combo_from(self._cohere_variant_combo, lambda: [(label, key) for key, label in cohere_variant_options()])
        self._row(layout, "settings_cohere_variant", self._cohere_variant_combo)
        self._cohere_mode_combo = QComboBox()
        self._combo_items(self._cohere_mode_combo, [
            ("settings_cohere_mode_clean", "clean"),
            ("settings_cohere_mode_verbatim", "verbatim"),
        ])
        self._row(layout, "settings_cohere_mode", self._cohere_mode_combo)
        self._transcription_form = layout
        self._engine_combo.currentIndexChanged.connect(self._refresh_cohere_options)
        self._refresh_cohere_options()

        # Default model
        self._model_combo = QComboBox()
        self._combo_from(
            self._model_combo,
            lambda: [(label, key) for key, label in whisper_model_options()],
        )
        self._row(layout, "settings_default_model", self._model_combo)

        # Default language
        self._lang_combo = QComboBox()
        self._combo_from(
            self._lang_combo,
            lambda: [(label, key) for key, label in whisper_language_options()],
        )
        self._row(layout, "settings_default_language", self._lang_combo)

        # Performance mode
        self._perf_combo = QComboBox()
        self._combo_from(
            self._perf_combo,
            lambda: [(label, key) for key, label, *_ in performance_mode_options()],
        )
        self._row(layout, "settings_performance", self._perf_combo)

        self._batch_vad_chk = QCheckBox()
        self._tt(self._batch_vad_chk, "settings_batch_vad")
        layout.addRow(self._batch_vad_chk)
        vad_download = QPushButton()
        self._tt(vad_download, "settings_vad_download")
        vad_download.clicked.connect(self._download_vad)
        layout.addRow(vad_download)
        self._language_windows_chk = QCheckBox()
        self._tt(self._language_windows_chk, "settings_language_windows")
        layout.addRow(self._language_windows_chk)

        # Models directory (read-only)
        models_row = QHBoxLayout()
        self._models_dir_label = ElidedLabel(mode=Qt.TextElideMode.ElideMiddle)
        self._models_dir_label.setProperty("role", "muted")
        self._models_dir_label.setProperty("size", "small")
        self._models_dir_label.setText(get_models_dir())
        models_row.addWidget(self._models_dir_label, stretch=1)

        open_btn = QPushButton()
        self._tt(open_btn, "btn_open_folder")
        open_btn.clicked.connect(self._open_models_dir)
        models_row.addWidget(open_btn)

        models_container = QWidget()
        models_container.setLayout(models_row)
        self._row(layout, "settings_models_dir", models_container)

        # Custom vocabulary
        self._vocab_edit = QPlainTextEdit()
        self._tt(self._vocab_edit, "settings_vocab_hint", "setPlaceholderText")
        self._vocab_edit.setMaximumHeight(90)
        self._row(layout, "settings_vocab", self._vocab_edit)

        return tab

    def _build_recording_live_tab(self) -> QWidget:
        tab = QWidget()
        layout = QFormLayout(tab)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        self._mic_combo = QComboBox()
        self._populate_mic_devices()
        self._row(layout, "settings_mic_device", self._mic_combo)

        self._live_chk = QCheckBox()
        self._tt(self._live_chk, "settings_live_enabled")
        layout.addRow(self._live_chk)
        self._live_present_chk = QCheckBox()
        self._tt(self._live_present_chk, "settings_live_presentation")
        layout.addRow(self._live_present_chk)

        hint = QLabel()
        self._tt(hint, "settings_live_hint")
        hint.setProperty("role", "muted")
        hint.setWordWrap(True)
        layout.addRow(hint)
        return tab

    def _build_covers_tab(self) -> QWidget:
        tab = QWidget()
        layout = QFormLayout(tab)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        self._cover_layout_combo = QComboBox()
        self._combo_items(self._cover_layout_combo, [
            ("cover_layout_duo", "duo"),
            ("cover_layout_solo", "solo"),
            ("cover_layout_text", "text_only"),
        ])
        self._cover_variant_combo = QComboBox()
        self._combo_items(self._cover_variant_combo, COVER_VARIANT_CHOICES)
        self._cover_host_name_edit = QLineEdit()
        self._cover_host_photo_edit = QLineEdit()
        self._cover_provider_combo = QComboBox()
        self._cover_provider_combo.addItem("Local", "local")
        self._cover_provider_combo.addItem("ComfyUI", "comfyui")
        self._cover_provider_combo.addItem("HTTP", "http")
        self._cover_comfy_edit = QLineEdit()
        self._cover_upscale_chk = QCheckBox()
        self._tt(self._cover_upscale_chk, "settings_cover_upscale")
        self._cover_shorts_chk = QCheckBox()
        self._tt(self._cover_shorts_chk, "settings_cover_shorts")
        self._row(layout, "cover_layout", self._cover_layout_combo)
        self._row(layout, "cover_variant", self._cover_variant_combo)
        self._row(layout, "settings_cover_host_name", self._cover_host_name_edit)
        self._row(layout, "settings_cover_host_photo", self._cover_host_photo_edit)
        if _SHOW_EXPERIMENTAL_PHOTO:
            self._row(layout, "settings_cover_provider", self._cover_provider_combo)
            layout.addRow("ComfyUI URL", self._cover_comfy_edit)
            layout.addRow(self._cover_upscale_chk)
        layout.addRow(self._cover_shorts_chk)
        return tab

    def _build_diarization_tab(self) -> QWidget:
        tab = QWidget()
        layout = QFormLayout(tab)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        self._diarization_chk = QCheckBox()
        self._tt(self._diarization_chk, "settings_diarization_enable")
        layout.addRow(self._diarization_chk)

        # Number of speakers
        self._speakers_spin = QSpinBox()
        self._tt(self._speakers_spin, "speakers_auto", "setSpecialValueText")
        self._speakers_spin.setRange(0, 8)   # 0 = auto
        self._speakers_spin.setValue(0)
        self._row(layout, "settings_num_speakers", self._speakers_spin)

        note = QLabel()
        self._tt(note, "diarization_note")
        note.setProperty("role", "muted")
        note.setProperty("size", "small")
        note.setWordWrap(True)
        layout.addRow(note)

        return tab

    def _build_ai_tab(self) -> QWidget:
        tab = QWidget()
        layout = QFormLayout(tab)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        # Posts / AI panel URL
        self._lm_url_edit = QLineEdit()
        self._lm_url_edit.setPlaceholderText("http://localhost:1234/v1")
        self._row(layout, "settings_lm_url", self._lm_url_edit)

        check_row = QHBoxLayout()
        self._check_btn = QPushButton()
        self._tt(self._check_btn, "btn_test_connection")
        self._check_btn.setProperty("variant", "primary")
        self._check_btn.clicked.connect(self._check_connection)
        check_row.addWidget(self._check_btn)
        self._check_result = QLabel("")
        self._check_result.setProperty("size", "small")
        check_row.addWidget(self._check_result, stretch=1)
        check_container = QWidget()
        check_container.setLayout(check_row)
        layout.addRow(check_container)

        # Named model profiles and prompt templates (N05).
        self._profiles_btn = QPushButton()
        self._tt(self._profiles_btn, "settings_ai_profiles")
        self._profiles_btn.clicked.connect(self._open_ai_profiles)
        layout.addRow(self._profiles_btn)

        # Book pipeline URL
        self._book_lm_url_edit = QLineEdit()
        self._book_lm_url_edit.setPlaceholderText("http://localhost:1234/v1")
        self._row(layout, "settings_book_lm_url", self._book_lm_url_edit)

        # Book model name
        self._book_model_edit = QLineEdit()
        self._tt(self._book_model_edit, "settings_book_model_placeholder", "setPlaceholderText")
        self._row(layout, "settings_book_model", self._book_model_edit)

        # Book temperature
        self._book_temp_spin = QDoubleSpinBox()
        self._book_temp_spin.setRange(0.0, 2.0)
        self._book_temp_spin.setSingleStep(0.1)
        self._book_temp_spin.setDecimals(1)
        self._row(layout, "settings_book_temp", self._book_temp_spin)

        # Provider for Insights and the YouTube package — moved here from
        # the YouTube tab: recipe runs read it too, so it is a default, not
        # a per-panel choice. Local LM Studio stays the default (rule 1).
        self._yt_provider_combo = QComboBox()
        self._combo_items(self._yt_provider_combo, [
            ("provider_lmstudio", "lmstudio"),
            ("provider_openai", "openai"),
            ("provider_anthropic", "anthropic"),
        ])
        self._yt_provider_combo.currentIndexChanged.connect(self._on_yt_provider_changed)
        self._yt_configure_btn = QPushButton()
        self._tt(self._yt_configure_btn, "provider_configure")
        self._yt_configure_btn.clicked.connect(self._open_yt_provider_dialog)
        provider_row = QHBoxLayout()
        provider_row.setContentsMargins(0, 0, 0, 0)
        provider_row.addWidget(self._yt_provider_combo, stretch=1)
        provider_row.addWidget(self._yt_configure_btn)
        provider_line = QWidget()
        provider_line.setLayout(provider_row)
        self._yt_privacy_notice = QLabel()
        self._tt(self._yt_privacy_notice, "youtube_privacy_notice")
        self._yt_privacy_notice.setWordWrap(True)
        self._yt_privacy_notice.setProperty("role", "warning-text")
        self._yt_privacy_notice.setProperty("size", "small")
        provider_box = QVBoxLayout()
        provider_box.setContentsMargins(0, 0, 0, 0)
        provider_box.addWidget(provider_line)
        provider_box.addWidget(self._yt_privacy_notice)
        provider_widget = QWidget()
        provider_widget.setLayout(provider_box)
        self._row(layout, "settings_yt_provider", provider_widget)

        # Language the YouTube package is written in
        self._yt_language_combo = QComboBox()
        self._combo_items(self._yt_language_combo, [
            ("settings_yt_language_auto", ""),
            ("settings_yt_language_russian", "Russian"),
            ("settings_yt_language_english", "English"),
        ])
        self._row(layout, "settings_yt_language", self._yt_language_combo)

        # Footer appended to YouTube descriptions (the "Channel signature" block)
        self._yt_signature_edit = QPlainTextEdit()
        self._yt_signature_edit.setMaximumHeight(70)
        self._tt(self._yt_signature_edit, "settings_yt_signature_placeholder", "setPlaceholderText")
        self._row(layout, "settings_yt_signature", self._yt_signature_edit)

        # What to do after a "Video for YouTube" run
        self._yt_publish_combo = QComboBox()
        self._combo_items(self._yt_publish_combo, [
            ("settings_yt_publish_off", "off"),
            ("settings_yt_publish_handoff", "handoff"),
            ("settings_yt_publish_api", "api"),
        ])
        self._row(layout, "settings_yt_publish_mode", self._yt_publish_combo)

        # YouTube account (own Google Cloud OAuth client) for API uploads
        yt_row = FlowLayout()          # wraps instead of widening the page
        self._yt_import_btn = QPushButton()
        self._tt(self._yt_import_btn, "settings_yt_import")
        self._yt_import_btn.clicked.connect(self._import_yt_client)
        yt_row.addWidget(self._yt_import_btn)
        self._yt_connect_btn = QPushButton()
        self._tt(self._yt_connect_btn, "settings_yt_connect")
        self._yt_connect_btn.clicked.connect(self._connect_youtube)
        yt_row.addWidget(self._yt_connect_btn)
        self._yt_disconnect_btn = QPushButton()
        self._tt(self._yt_disconnect_btn, "settings_yt_disconnect")
        self._yt_disconnect_btn.clicked.connect(self._disconnect_youtube)
        yt_row.addWidget(self._yt_disconnect_btn)
        yt_container = QWidget()
        yt_container.setLayout(yt_row)
        self._yt_status = QLabel("")
        self._yt_status.setWordWrap(True)
        self._yt_status.setProperty("size", "small")
        yt_box = QVBoxLayout()
        yt_box.addWidget(yt_container)
        yt_box.addWidget(self._yt_status)
        yt_widget = QWidget()
        yt_widget.setLayout(yt_box)
        self._row(layout, "settings_yt_account", yt_widget)
        self._refresh_yt_status()

        return tab

    # ------------------------------------------------------------------ helpers

    def _load_values(self):
        """Populate widgets from current config."""
        cfg = self._cfg

        # General
        idx = self._theme_combo.findData(cfg.theme)
        self._theme_combo.setCurrentIndex(idx if idx >= 0 else 0)
        scale_idx = self._scale_combo.findData(cfg.text_scale)
        self._scale_combo.setCurrentIndex(scale_idx if scale_idx >= 0 else 0)
        self._history_chk.setChecked(cfg.history_enabled)
        self._tray_chk.setChecked(cfg.tray_icon_enabled)
        self._live_chk.setChecked(cfg.live_transcription_enabled)
        self._live_present_chk.setChecked(cfg.live_presentation_enabled)
        idx = self._lang_ui_combo.findData(cfg.ui_language)
        self._lang_ui_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._watch_enabled_chk.setChecked(cfg.watch_folder_enabled)
        self._watch_folder_edit.setText(cfg.watch_folder)
        index = self._watch_recipe_combo.findData(cfg.watch_folder_recipe)
        self._watch_recipe_combo.setCurrentIndex(index if index >= 0 else 0)
        self._recording_offer_chk.setChecked(cfg.recording_offer_enabled)
        self._source_folder_edit.setText(cfg.source_folder)

        # Transcription
        idx = self._engine_combo.findData(cfg.asr_engine)
        self._engine_combo.setCurrentIndex(idx if idx >= 0 else 0)
        idx = self._cohere_variant_combo.findData(cfg.cohere_variant)
        self._cohere_variant_combo.setCurrentIndex(idx if idx >= 0 else 0)
        idx = self._cohere_mode_combo.findData(cfg.cohere_transcript_mode)
        self._cohere_mode_combo.setCurrentIndex(idx if idx >= 0 else 0)
        idx = self._model_combo.findData(cfg.default_model)
        self._model_combo.setCurrentIndex(idx if idx >= 0 else 0)
        idx = self._lang_combo.findData(cfg.default_language)
        self._lang_combo.setCurrentIndex(idx if idx >= 0 else 0)
        idx = self._perf_combo.findData(cfg.performance_mode)
        self._perf_combo.setCurrentIndex(idx if idx >= 0 else 1)
        self._batch_vad_chk.setChecked(cfg.batch_vad_enabled)
        self._language_windows_chk.setChecked(cfg.file_language_windows)
        vocab = cfg.custom_vocabulary or []
        self._vocab_edit.setPlainText("\n".join(vocab))
        saved_mic = cfg.mic_device_index
        idx = self._mic_combo.findData(saved_mic)
        self._mic_combo.setCurrentIndex(idx if idx >= 0 else 0)

        # Diarization
        self._diarization_chk.setChecked(cfg.diarization_enabled)
        self._speakers_spin.setValue(cfg.default_num_speakers or 0)

        # AI
        self._lm_url_edit.setText(cfg.lm_studio_url)
        self._book_lm_url_edit.setText(cfg.book_lm_url)
        self._book_model_edit.setText(cfg.book_model_name or "")
        self._book_temp_spin.setValue(cfg.book_temperature)
        idx = self._yt_publish_combo.findData(cfg.yt_publish_mode)
        self._yt_publish_combo.setCurrentIndex(idx if idx >= 0 else 0)
        idx = self._yt_provider_combo.findData(cfg.yt_provider)
        self._yt_provider_combo.setCurrentIndex(idx if idx >= 0 else 0)
        idx = self._yt_language_combo.findData(cfg.yt_language)
        self._yt_language_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._on_yt_provider_changed()
        self._yt_signature_edit.setPlainText(cfg.yt_channel_signature)

        for combo, value in (
            (self._cover_layout_combo, cfg.cover_layout),
            (self._cover_variant_combo, cfg.cover_variant),
            (self._cover_provider_combo, cfg.cover_image_provider),
        ):
            index = combo.findData(value)
            combo.setCurrentIndex(index if index >= 0 else 0)
        self._cover_host_name_edit.setText(cfg.cover_host_name)
        self._cover_host_photo_edit.setText(cfg.cover_host_photo)
        self._cover_comfy_edit.setText(cfg.cover_comfy_url)
        self._cover_upscale_chk.setChecked(cfg.cover_upscale_enabled)
        self._cover_shorts_chk.setChecked(cfg.cover_export_shorts)

    def _save_to_disk(self) -> bool:
        """Write the config file; tell the user, with the path, when it fails."""
        import config as config_module

        if save_config():
            return True
        QMessageBox.warning(self, tr("settings_title"), tr(
            "settings_save_failed", path=str(config_module.CONFIG_FILE)))
        return False

    def _save_values(self) -> bool:
        """Write widget values back to config; False when the file could
        not be written (the dialog then stays open and unapplied)."""
        cfg = self._cfg
        prev_lang = cfg.ui_language

        # General
        cfg.theme = self._theme_combo.currentData() or "dark"
        cfg.text_scale = self._scale_combo.currentData() or 100
        cfg.history_enabled = self._history_chk.isChecked()
        cfg.tray_icon_enabled = self._tray_chk.isChecked()
        cfg.live_transcription_enabled = self._live_chk.isChecked()
        cfg.live_presentation_enabled = self._live_present_chk.isChecked()
        cfg.ui_language = self._lang_ui_combo.currentData() or "auto"
        cfg.watch_folder_enabled = self._watch_enabled_chk.isChecked()
        cfg.watch_folder = self._watch_folder_edit.text().strip()
        cfg.watch_folder_recipe = self._watch_recipe_combo.currentData() or "transcript_only"
        cfg.recording_offer_enabled = self._recording_offer_chk.isChecked()
        cfg.source_folder = self._source_folder_edit.text().strip()

        # Transcription
        cfg.asr_engine = self._engine_combo.currentData() or "auto"
        cfg.cohere_variant = self._cohere_variant_combo.currentData() or "cohere-t2-nano"
        cfg.cohere_transcript_mode = self._cohere_mode_combo.currentData() or "clean"
        cfg.default_model = self._model_combo.currentData() or "large-v3-turbo"
        cfg.default_language = self._lang_combo.currentData() or "auto"
        cfg.performance_mode = self._perf_combo.currentData() or "balanced"
        cfg.batch_vad_enabled = self._batch_vad_chk.isChecked()
        cfg.file_language_windows = self._language_windows_chk.isChecked()
        raw_vocab = self._vocab_edit.toPlainText()
        cfg.custom_vocabulary = [t.strip() for t in raw_vocab.splitlines() if t.strip()]
        cfg.mic_device_index = self._mic_combo.currentData()

        # Diarization
        cfg.diarization_enabled = self._diarization_chk.isChecked()
        speakers = self._speakers_spin.value()
        cfg.default_num_speakers = speakers if speakers > 0 else None

        # AI
        cfg.lm_studio_url = self._lm_url_edit.text().strip() or "http://localhost:1234/v1"
        cfg.book_lm_url = self._book_lm_url_edit.text().strip() or "http://localhost:1234/v1"
        cfg.book_model_name = self._book_model_edit.text().strip()
        cfg.book_temperature = self._book_temp_spin.value()
        cfg.yt_publish_mode = self._yt_publish_combo.currentData() or "off"
        cfg.yt_provider = self._yt_provider_combo.currentData() or "lmstudio"
        cfg.yt_language = self._yt_language_combo.currentData() or ""
        cfg.yt_channel_signature = self._yt_signature_edit.toPlainText().strip()

        cfg.cover_layout = self._cover_layout_combo.currentData() or "duo"
        cfg.cover_variant = self._cover_variant_combo.currentData() or "auto"
        cfg.cover_host_name = self._cover_host_name_edit.text().strip()
        cfg.cover_host_photo = self._cover_host_photo_edit.text().strip()
        cfg.cover_image_provider = self._cover_provider_combo.currentData() or "local"
        cfg.cover_comfy_url = self._cover_comfy_edit.text().strip() or "http://127.0.0.1:8188"
        cfg.cover_upscale_enabled = self._cover_upscale_chk.isChecked()
        cfg.cover_export_shorts = self._cover_shorts_chk.isChecked()

        saved = self._save_to_disk()
        if cfg.ui_language != prev_lang:
            self._lang_changed = True
        return saved

    def _on_yt_provider_changed(self, *_args) -> None:
        is_cloud = (self._yt_provider_combo.currentData() or "lmstudio") != "lmstudio"
        self._yt_configure_btn.setEnabled(is_cloud)
        self._yt_privacy_notice.setVisible(is_cloud)

    def _open_yt_provider_dialog(self) -> None:
        from ui.provider_dialog import ProviderDialog
        kind = self._yt_provider_combo.currentData() or "lmstudio"
        ProviderDialog(kind=kind, parent=self).exec()

    def _connect_dirty_signals(self) -> None:
        for combo in self.findChildren(QComboBox):
            combo.currentIndexChanged.connect(self._mark_dirty)
        for check in self.findChildren(QCheckBox):
            check.toggled.connect(self._mark_dirty)
        # _search_edit filters the category list; it holds no setting of
        # its own and must not enable Apply just because the user searched.
        for line in self.findChildren(QLineEdit):
            if line is self._search_edit:
                continue
            line.textChanged.connect(self._mark_dirty)
        for text in self.findChildren(QPlainTextEdit):
            text.textChanged.connect(self._mark_dirty)
        for spin in self.findChildren(QSpinBox):
            spin.valueChanged.connect(self._mark_dirty)
        for dspin in self.findChildren(QDoubleSpinBox):
            dspin.valueChanged.connect(self._mark_dirty)

    def _mark_dirty(self, *_args) -> None:
        if self._retranslating:
            return
        self._apply_button.setEnabled(True)

    def _on_theme_changed(self, _index: int):
        """Apply theme immediately for preview."""
        from PyQt6.QtWidgets import QApplication
        name = self._theme_combo.currentData() or "dark"
        app = QApplication.instance()
        if app:
            apply_theme(app, name)
        self._pending_theme = name

    def _on_scale_changed(self, _index: int) -> None:
        """Preview the text size immediately (same as the theme)."""
        if self._retranslating:
            return
        from PyQt6.QtWidgets import QApplication
        app = QApplication.instance()
        if app:
            apply_theme(app, self._theme_combo.currentData() or "dark",
                        self._scale_combo.currentData() or 100)
        self._pending_theme = self._theme_combo.currentData() or "dark"

    def _apply_language_change(self) -> None:
        """Switch the UI language in-place (no restart) when it changed.

        ``set_locale`` reloads the strings and fans the change out to every
        open widget registered with ``core.i18n.on_language_changed``,
        including this dialog (see ``retranslate``)."""
        if self._lang_changed:
            set_locale(self._cfg.ui_language)

    def _on_apply(self):
        self._lang_changed = False
        if not self._save_values():
            return
        self._apply_button.setEnabled(False)
        self.settings_applied.emit()
        self._apply_language_change()

    def _on_ok(self):
        self._stop_checker()
        self._lang_changed = False
        if not self._save_values():
            return
        self.settings_applied.emit()
        self._apply_language_change()
        self.accept()

    # ------------------------------------------------------------ YouTube account

    def _refresh_yt_status(self) -> None:
        """Rebuild the account line + button states from config/keyring."""
        from core import youtube_oauth
        cfg = self._cfg
        configured = bool(cfg.yt_oauth_client_id and cfg.yt_oauth_client_secret)
        connected = configured and youtube_oauth.is_connected()
        busy = self._yt_login is not None
        if busy:
            text, role = tr("settings_yt_connecting"), "muted"
        elif connected:
            text, role = tr("settings_yt_connected", channel=cfg.yt_channel_title or "\u2014"), "success-text"
            if not youtube_oauth.login_is_persistent():
                # Without a keyring the login is gone at quit, and the
                # upload CLI never sees it (audit 2026-11-04 W05).
                text, role = f"{text}\n{tr('settings_yt_login_session_only')}", "warning-text"
        elif configured:
            text, role = tr("settings_yt_not_connected"), "muted"
        else:
            text, role = tr("settings_yt_no_client"), "muted"
        self._yt_status.setText(text)
        set_role(self._yt_status, role)
        self._yt_status.setProperty("size", "small")
        self._yt_import_btn.setEnabled(not busy)
        self._yt_connect_btn.setEnabled(configured and not connected and not busy)
        self._yt_disconnect_btn.setEnabled(connected and not busy)

    def _import_yt_client(self) -> None:
        from core.youtube_oauth import parse_client_secret_json
        path, _ = QFileDialog.getOpenFileName(
            self, tr("settings_yt_import_title"), "", "JSON (*.json);;All Files (*)")
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as fh:
                client_id, client_secret = parse_client_secret_json(fh.read())
        except (OSError, ValueError) as exc:
            QMessageBox.warning(
                self, tr("settings_yt_import_title"), tr("settings_yt_import_failed", detail=str(exc)))
            return
        self._cfg.yt_oauth_client_id = client_id
        self._cfg.yt_oauth_client_secret = client_secret
        self._save_to_disk()
        self._refresh_yt_status()

    def _connect_youtube(self) -> None:
        if self._yt_login is not None:
            return
        self._yt_login = YouTubeLoginWorker(
            self._cfg.yt_oauth_client_id, self._cfg.yt_oauth_client_secret, parent=self)
        self._yt_login.connected.connect(self._on_yt_connected)
        self._yt_login.cancelled.connect(self._on_yt_login_ended)
        self._yt_login.failed.connect(self._on_yt_login_failed)
        self._registry.register(self._yt_login, name="youtube_login")
        self._refresh_yt_status()
        self._yt_login.start()

    def _on_yt_connected(self, channel_title: str) -> None:
        self._cfg.yt_channel_title = channel_title
        self._save_to_disk()
        self._on_yt_login_ended()

    def _on_yt_login_failed(self, message: str) -> None:
        self._on_yt_login_ended()
        QMessageBox.warning(
            self, tr("settings_yt_connect"), tr("settings_yt_connect_failed", detail=message))

    def _on_yt_login_ended(self) -> None:
        self._yt_login = None
        self._refresh_yt_status()

    def _disconnect_youtube(self) -> None:
        from core import youtube_oauth
        youtube_oauth.disconnect()
        self._cfg.yt_channel_title = ""
        self._save_to_disk()
        self._refresh_yt_status()

    def _stop_yt_login(self) -> None:
        if self._yt_login is not None:
            self._registry.retire(self._yt_login)
            self._yt_login = None

    def _stop_checker(self) -> None:
        """Retire any in-flight connection check through ``WorkerRegistry``.

        Retirement disconnects ``status_ready`` and calls ``cancel()``
        immediately but keeps a strong reference to the QThread until it
        actually finishes, then ``deleteLater()``s it. That's the part a
        bare ``self._checker.wait(1000); self._checker = None`` got wrong:
        the network probe's socket timeout can outlast a 1 s wait, and
        dropping the last reference to a still-running QThread — or later
        letting the dialog itself be destroyed while it's still alive — is
        what Qt aborts the process for.
        """
        if self._checker is not None:
            self._registry.retire(self._checker)
            self._checker = None
        if self._reindex is not None:
            self._registry.retire(self._reindex)    # cancelled; it stops at the next record
            self._reindex = None
        self._stop_yt_login()

    def reject(self):
        """Cancel: revert theme preview and stop any running connection check."""
        self._stop_checker()

        if self._pending_theme is not None:
            from PyQt6.QtWidgets import QApplication
            app = QApplication.instance()
            if app:
                apply_theme(app, self._cfg.theme, self._cfg.text_scale)
        super().reject()

    def _open_ai_profiles(self) -> None:
        from ui.ai_profiles_dialog import AiProfilesDialog

        AiProfilesDialog(self).exec()

    def _download_gigaam(self) -> None:
        from core.asr_engines import ASR_ENGINE_GIGAAM_V4, required_manifest_keys
        from ui.model_downloader import ModelDownloaderDialog

        keys = required_manifest_keys("", asr_engine=ASR_ENGINE_GIGAAM_V4)
        dialog = ModelDownloaderDialog("GigaAM v4", parent=self, manifest_keys=keys)
        dialog.start_download()
        dialog.exec()

    def _download_vad(self) -> None:
        from core.model_manifest import VAD_MODEL_KEY
        from ui.model_downloader import ModelDownloaderDialog

        dialog = ModelDownloaderDialog("Silero VAD", parent=self, manifest_key=VAD_MODEL_KEY)
        dialog.start_download()
        dialog.exec()

    def _open_models_dir(self):
        path = get_models_dir()
        if sys.platform == "win32":
            os.startfile(path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])

    def _check_connection(self):
        if self._checker and self._checker.isRunning():
            return
        url = self._lm_url_edit.text().strip() or "http://localhost:1234/v1"
        self._check_result.setText(tr("connection_checking"))
        set_role(self._check_result, "muted")
        self._check_result.setProperty("size", "small")
        self._check_btn.setEnabled(False)

        self._checker = LMStatusWorker(url, parent=self)
        self._checker.status_ready.connect(self._on_check_result)
        self._registry.register(self._checker, name="lm_status_checker")
        self._checker.start()

    def _on_check_result(self, connected: bool, detail: str):
        self._check_btn.setEnabled(True)
        if connected:
            # detail is empty when the server answers with no model loaded.
            detail = detail or tr("connection_ok_no_model")
            self._check_result.setText(tr("connection_ok", detail=detail))
            set_role(self._check_result, "success-text")
        else:
            self._check_result.setText(tr("connection_fail", detail=detail[:60]))
            set_role(self._check_result, "danger-text")
        self._check_result.setProperty("size", "small")

    def _populate_mic_devices(self):
        """Fill the mic device combo with available input devices."""
        self._mic_combo.clear()
        self._mic_combo.addItem(tr("settings_mic_default"), None)
        try:
            from core.recorder import list_input_devices
            for dev in list_input_devices():
                self._mic_combo.addItem(dev["name"], dev["index"])
        except Exception as exc:  # noqa: BLE001 - "default microphone" stays available
            logger.warning("Could not list input devices: %s", exc)

    def _clear_history(self):
        if self.clear_blocked():
            QMessageBox.information(self, tr("history_clear_title"), tr("history_delete_busy"))
            return
        reply = QMessageBox.question(
            self,
            tr("history_clear_title"),
            tr("history_clear_msg"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            from application.records import clear_records

            n = clear_records()
            logger.info("History cleared from settings: %d records", n)
            self.history_cleared.emit()
        except Exception as e:
            logger.warning("History clear failed: %s", e)
            # Audit 2026-11-04 W11: say it, don't just log it.
            QMessageBox.warning(self, tr("history_clear_title"),
                                tr("history_clear_failed", error=str(e)))

    def _reindex_materials(self):
        """Rebuild the materials index in the background; the button shows
        that it is working and the dialog stays usable."""
        if self._reindex is not None:
            return
        from application.steps import reindex_artifacts
        from ui.call_worker import CallWorker

        self._reindex_btn.setEnabled(False)
        self._reindex_btn.setText(tr("library_reindex_running"))
        worker = CallWorker(reindex_artifacts, parent=self)
        worker.done.connect(self._on_reindexed)
        worker.failed.connect(self._on_reindex_failed)
        self._reindex = worker
        self._registry.register(worker, name="reindex")
        worker.start()

    def _end_reindex(self) -> None:
        self._reindex = None
        self._reindex_btn.setEnabled(True)
        self._reindex_btn.setText(tr("library_reindex_materials"))

    def _find_orphan_files(self) -> None:
        """Measure the folders of deleted records in the background, then
        offer to move them to the Trash."""
        if self._orphans is not None:
            return
        from application.records import orphan_folders
        from ui.call_worker import CallWorker

        self._orphans_btn.setEnabled(False)
        self._orphans_btn.setText(tr("settings_orphan_files_scanning"))
        worker = CallWorker(lambda cancelled: orphan_folders(is_cancelled=cancelled), parent=self)
        worker.done.connect(self._on_orphans_found)
        worker.failed.connect(self._on_orphans_failed)
        self._orphans = worker
        self._registry.register(worker, name="orphan_files")
        worker.start()

    def _end_orphans(self) -> None:
        self._orphans = None
        self._orphans_btn.setEnabled(True)
        self._orphans_btn.setText(tr("settings_orphan_files"))

    def _on_orphans_failed(self, message: str) -> None:
        self._end_orphans()
        QMessageBox.warning(self, tr("settings_orphan_files"), message)

    def _on_orphans_found(self, found: object) -> None:
        from PyQt6.QtCore import QFile

        from ui.project_dialogs import human_size

        self._end_orphans()
        folders = list(found) if isinstance(found, list) else []
        if not folders:
            QMessageBox.information(self, tr("settings_orphan_files"), tr("settings_orphan_files_none"))
            return
        size = sum(item[1] for item in folders)
        files = sum(item[2] for item in folders)
        reply = QMessageBox.question(
            self, tr("settings_orphan_files"),
            tr("settings_orphan_files_confirm", count=len(folders), files=files, size=human_size(size)),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        failed = [str(path) for path, _size, _files in folders if not QFile.moveToTrash(str(path))]
        if failed:
            QMessageBox.warning(self, tr("settings_orphan_files"),
                                tr("settings_orphan_files_failed", paths="\n".join(failed[:10])))
        else:
            QMessageBox.information(self, tr("settings_orphan_files"),
                                    tr("settings_orphan_files_done", count=len(folders)))

    def _on_reindexed(self, count: object) -> None:
        self._end_reindex()
        logger.info("Materials reindexed from settings: %s", count)
        QMessageBox.information(
            self, tr("library_reindex_materials"),
            tr("library_reindex_materials_done", count=count),
        )

    def _on_reindex_failed(self, message: str) -> None:
        self._end_reindex()
        logger.warning("Materials reindex failed: %s", message)
        QMessageBox.warning(self, tr("library_reindex_materials"), message)
