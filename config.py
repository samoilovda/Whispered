"""
Whispered - Configuration Management
Store and load user settings
"""

import json
import os
import stat
import tempfile
from dataclasses import dataclass, field, asdict
from typing import Optional
from urllib.parse import urlparse

from core import secrets_store
from core.logger import get_logger
from core.paths import config_dir, config_path

logger = get_logger(__name__)

CONFIG_DIR = config_dir()
CONFIG_FILE = config_path()

# Fields kept out of config.json when an OS keyring is available (see
# core/secrets_store.py). Config.hf_token/yt_openai_api_key/
# yt_anthropic_api_key hold the real value in memory either way — this
# only changes where save()/load() persist it.
_SECRET_FIELDS = (
    "hf_token", "yt_openai_api_key", "yt_anthropic_api_key", "yt_oauth_client_secret",
)

# What this process knows to be in the OS keyring per secret field ("" =
# known absent); save() skips keyring calls that would change nothing.
_keyring_state: dict[str, str] = {}

# Current schema version written to config.json under "schema_version".
# Increment when load() gains a new migration step.
_CURRENT_SCHEMA_VERSION = 2

# Allowed enum values for validated fields.
_VALID_PROVIDERS = frozenset({"lmstudio", "openai", "anthropic"})
_VALID_PUBLISH_MODES = frozenset({"off", "handoff", "api"})
_VALID_YT_LANGUAGES = frozenset({"", "Russian", "English"})
_VALID_THEMES = frozenset({"dark", "light"})
_VALID_TEXT_SCALES = frozenset({100, 125, 150, 200})
_VALID_PERFORMANCE_MODES = frozenset({"efficiency", "balanced", "performance"})  # utils.PERFORMANCE_MODES
_VALID_FPS = frozenset({23.976, 24, 25, 29.97, 30, 59.94, 60})
_VALID_UI_LANGUAGES = frozenset({"auto", "en", "ru"})
_VALID_ASR_ENGINES = frozenset({"auto", "whisper", "gigaam-v4", "cohere-t2"})
_VALID_COHERE_VARIANTS = frozenset({"cohere-t2-nano", "cohere-t2"})
_VALID_COHERE_TRANSCRIPT_MODES = frozenset({"clean", "verbatim"})


@dataclass
class Config:
    """User configuration settings."""

    # Hugging Face token (no longer used by diarization; kept as a stored secret)
    hf_token: Optional[str] = None

    # Diarization settings
    diarization_enabled: bool = False
    default_num_speakers: Optional[int] = None  # None = auto-detect

    # LM Studio settings
    lm_studio_url: str = "http://localhost:1234/v1"
    # Unload LM Studio models that a job loaded, once it is done
    lm_restore_state: bool = True

    # Named LM Studio profiles (domain/ai_profile.py as dicts) and the one in
    # use; empty = the plain settings above ("Default"). The profile's
    # endpoint/model/context/temperature replace them for LLM steps.
    lm_profiles: list = field(default_factory=list)
    lm_profile_active: str = ""
    # Which of the user's prompt templates stands in for a built-in prompt:
    # {"cleaning": "my-cleaning"} (core/prompt_templates.py). Empty = built-ins.
    prompt_template_active: dict = field(default_factory=dict)

    # Book pipeline settings
    book_lm_url: str = "http://localhost:1234/v1"
    book_model_name: str = ""             # empty = auto-detect
    book_temperature: float = 0.3         # low temp for precision, not creativity

    # Video pipeline settings
    video_fps: float = 30                 # one of _VALID_FPS
    video_drop_frame: bool = False        # DF timecode (only meaningful for 30/60 == 29.97/59.94)

    # Transcription defaults (used by settings dialog)
    # "auto" (GigaAM v4 for Russian when downloaded, else Whisper) |
    # "whisper" | "gigaam-v4" | "cohere-t2"
    asr_engine: str = "auto"
    # The user said "No" to downloading GigaAM v4 for auto mode: don't ask again.
    gigaam_auto_offer_declined: bool = False
    default_model: str = "large-v3-turbo-q5_0"
    default_language: str = "auto"
    performance_mode: str = "balanced"
    batch_vad_enabled: bool = False
    file_language_windows: bool = False
    # Split file transcription around silence stretches >= this many seconds
    # (0 disables splitting). Guards whisper.cpp against post-pause loops.
    long_pause_min_seconds: float = 20.0
    # LLM package (tools/llm_package.py): local ONNX models, found in the
    # models folder or the Hugging Face cache when left empty.
    silero_vad_onnx_path: str = ""
    gigaam_model_dir: str = ""
    cohere_variant: str = "cohere-t2-nano"
    cohere_transcript_mode: str = "clean"
    cohere_model_dir: str = ""

    # UI preferences
    # Text size in percent of the design size: 100 / 125 / 150 / 200.
    text_scale: int = 100
    theme: str = "dark"
    show_timestamps: bool = True
    show_speaker_labels: bool = True
    sidebar_collapsed: bool = False
    live_diagnostics_expanded: bool = False
    library_collapsed: bool = False
    # The first-run card on the start screen (task, model size, where files
    # live, what is installed) was shown and skipped/finished. Skipping
    # never blocks work; it only stops the card from reappearing.
    first_run_done: bool = False
    # Window position/size (QWidget.saveGeometry, base64) and the Library
    # column's width as the user left them; empty/0 = defaults.
    window_geometry: str = ""
    library_width: int = 0
    # A menu-bar (macOS) / tray icon with the recorder, live session,
    # open file and recent records (ui/tray.py).
    tray_icon_enabled: bool = False

    # UI language
    ui_language: str = "auto"   # "auto" | "en" | "ru"

    # Custom vocabulary / initial prompt for whisper
    custom_vocabulary: list = field(default_factory=list)   # list[str]

    # Recording settings
    mic_device_index: Optional[int] = None   # None = system default

    # Live transcription remains opt-in until the standalone release gate.
    # The batch pipeline never reads this flag.
    live_transcription_enabled: bool = False
    # Presentation window for Live (N08): off until the hardware and
    # Zoom/Meet/Teams validation of the Live plan is done.
    live_presentation_enabled: bool = False

    # Course Capture panel: last-used course name, prefixed onto each saved
    # lesson's history title (see ui/course_capture_panel.py). Gated by
    # live_transcription_enabled like the rest of the Live pipeline.
    course_capture_course_name: str = ""

    # AI Chat settings
    chat_context_chars: int = 48_000   # max transcript chars sent as system context

    # Insights / YouTube generation settings
    insights_context_chars: int = 48_000   # max transcript chars sent per insight prompt

    # History / privacy
    history_enabled: bool = True

    # Transcript versions (B8, docs/IMPROVEMENT_PLAN_2026-08.ru.md): how
    # many transcript_revisions rows HistoryStore.add_transcript_revision()
    # keeps per record before pruning the oldest — the very first version
    # ("as transcribed") is always kept regardless of this limit.
    transcript_revisions_kept: int = 20

    # Watch folder (B5b, docs/IMPROVEMENT_PLAN_2026-08.ru.md): a local
    # directory core/watch_folder.py polls for new supported files and
    # queues automatically. Off by default, and the Settings page warns
    # the folder must be local — a network/cloud-synced one produces a
    # flood of filesystem events the debounce alone can't absorb.
    watch_folder: str = ""
    watch_folder_enabled: bool = False
    # The recipe new watch-folder files are queued with (a recipe key, see
    # domain/recipe.recipe_key) — not whatever the start screen shows when
    # a file appears (audit 2026-11-04 W26).
    watch_folder_recipe: str = "transcript_only"

    # Recurring source folder (e.g. where Zoom saves recordings): the
    # start screen's "Latest" button picks the most recently modified
    # file or sub-folder from here (domain/latest_source.py). Empty = unset.
    source_folder: str = ""

    # "New recording" offer (core/recording_watch.py): when a new recording
    # in source_folder finishes (Zoom's conversion after the meeting), ask
    # which recipe to run it through. Off by default; nothing starts
    # without the user's click. recording_offer_recipe is the recipe last
    # chosen there, preselected next time ("" = Config.last_recipe).
    recording_offer_enabled: bool = False
    recording_offer_recipe: str = ""
    # Recordings offered but not answered yet, or put off with "Later":
    # offered again at the next start and an hour later (audit 2026-11-04
    # W07 — "Later" used to mean "never").
    recording_offers_waiting: list = field(default_factory=list)
    # The app's own recordings the user declined to process: file names
    # that are not offered again at startup (ui/recording_recovery_controller.py).
    recordings_dismissed: list = field(default_factory=list)

    # Export formats last selected in the Record view's Export menu
    # (see ui/record_view.py). Persisted so the choice survives restarts.
    export_formats: list = field(default_factory=lambda: ["txt"])

    # Recipes (domain/recipe.py): named step sets. `recipes` holds
    # user-authored Recipe.to_dict() entries; built-ins
    # (domain.recipe.BUILTIN_RECIPES) aren't stored here. `last_recipe` is
    # a Recipe.name — either a built-in's or one from `recipes`. Replaces
    # the pre-redesign launch_preset/chain_steps fields (see
    # docs/UI_REDESIGN_PLAN_2026-09.ru.md, B2/B9) — the loader still
    # migrates an old config's launch_preset/chain_steps JSON keys into
    # last_recipe (see load() below) even though neither is a field here
    # any more.
    recipes: list = field(default_factory=list)
    last_recipe: str = "transcript_only"

    # YouTube AI provider (feature-scoped; local LM Studio stays the default)
    yt_provider: str = "lmstudio"                       # "lmstudio" | "openai" | "anthropic"
    yt_openai_base_url: str = "https://api.openai.com/v1"
    yt_openai_api_key: str = ""
    yt_openai_model: str = "gpt-4o-mini"                 # editable default
    yt_anthropic_api_key: str = ""
    yt_anthropic_model: str = "claude-sonnet-5"          # editable default
    # Language the YouTube package is written in: "" follows the recording,
    # otherwise the language name the prompts ask for. Read only by the
    # youtube_package step, so it never changes other steps' language.
    yt_language: str = ""                                # "" | "Russian" | "English"
    # The channel's fixed footer (links, a sign-off) for the YouTube
    # description's "Channel signature" block. Empty = no such block.
    yt_channel_signature: str = ""
    # Show the local model the titles and descriptions the user approved or
    # edited on other records as examples of their style
    # (application/style_examples.py).
    yt_style_examples: bool = True

    # What happens after a "Video for YouTube" run: nothing, open the
    # hand-off dialog (copy text, reveal video, open Studio), or also allow
    # uploading through the YouTube Data API.
    yt_publish_mode: str = "off"                         # "off" | "handoff" | "api"
    # Where tools/hermes_push.py copies finished records over SSH, as
    # "user@host:/path/to/inbox". Empty = off (application/hermes_push.py).
    hermes_push_target: str = ""
    # The user's own Google Cloud OAuth client ("Desktop app"); the refresh
    # token itself lives in the OS keyring (core/youtube_oauth.py).
    yt_oauth_client_id: str = ""
    yt_oauth_client_secret: str = ""
    yt_channel_title: str = ""                           # display only

    # Cover generator
    cover_template: str = "prosvet_16x9"
    cover_variant: str = "auto"
    cover_layout: str = "duo"
    cover_host_photo: str = ""
    cover_host_name: str = ""
    cover_image_provider: str = "local"
    cover_comfy_url: str = "http://127.0.0.1:8188"
    cover_comfy_workflow: str = ""
    cover_restore_model: str = "gfpgan-1.4"
    cover_upscale_enabled: bool = True
    # The brand-owner has not visually approved the authored 9:16 layout yet.
    cover_export_shorts: bool = False
    cover_jpeg_max_bytes: int = 2_000_000

    def validate(self) -> list[str]:
        """Check field values for common mistakes; return a list of warning
        strings.  Never raises — a config with invalid values is still
        usable; callers decide how to surface the warnings."""
        warnings: list[str] = []

        if self.yt_provider not in _VALID_PROVIDERS:
            warnings.append(
                f"yt_provider={self.yt_provider!r} is not one of"
                f" {sorted(_VALID_PROVIDERS)}"
            )
        if self.yt_language not in _VALID_YT_LANGUAGES:
            warnings.append(
                f"yt_language={self.yt_language!r} is not one of"
                f" {sorted(_VALID_YT_LANGUAGES)}"
            )
        if self.yt_publish_mode not in _VALID_PUBLISH_MODES:
            warnings.append(
                f"yt_publish_mode={self.yt_publish_mode!r} is not one of"
                f" {sorted(_VALID_PUBLISH_MODES)}"
            )
        if self.text_scale not in _VALID_TEXT_SCALES:
            warnings.append(
                f"text_scale={self.text_scale!r} is not one of {sorted(_VALID_TEXT_SCALES)}"
            )
        if self.theme not in _VALID_THEMES:
            warnings.append(
                f"theme={self.theme!r} is not one of {sorted(_VALID_THEMES)}"
            )
        if self.performance_mode not in _VALID_PERFORMANCE_MODES:
            warnings.append(
                f"performance_mode={self.performance_mode!r} is not one of"
                f" {sorted(_VALID_PERFORMANCE_MODES)}"
            )
        if self.video_fps not in _VALID_FPS:
            warnings.append(
                f"video_fps={self.video_fps} is not one of {sorted(_VALID_FPS)}"
            )
        if self.ui_language not in _VALID_UI_LANGUAGES:
            warnings.append(
                f"ui_language={self.ui_language!r} is not one of"
                f" {sorted(_VALID_UI_LANGUAGES)}"
            )
        if self.asr_engine not in _VALID_ASR_ENGINES:
            warnings.append(
                f"asr_engine={self.asr_engine!r} is not one of"
                f" {sorted(_VALID_ASR_ENGINES)}"
            )
        if self.cohere_variant not in _VALID_COHERE_VARIANTS:
            warnings.append(f"cohere_variant={self.cohere_variant!r} is not one of {sorted(_VALID_COHERE_VARIANTS)}")
        if self.cohere_transcript_mode not in _VALID_COHERE_TRANSCRIPT_MODES:
            warnings.append(
                f"cohere_transcript_mode={self.cohere_transcript_mode!r} is not one of "
                f"{sorted(_VALID_COHERE_TRANSCRIPT_MODES)}"
            )
        if self.long_pause_min_seconds < 0:
            warnings.append(
                f"long_pause_min_seconds={self.long_pause_min_seconds!r}: expected >= 0"
            )

        for url_field in ("lm_studio_url", "book_lm_url", "yt_openai_base_url"):
            url = getattr(self, url_field, "")
            if url:
                parsed = urlparse(url)
                if parsed.scheme not in ("http", "https"):
                    warnings.append(
                        f"{url_field}={url!r}: expected http or https scheme"
                    )

        return warnings

    def save(self) -> bool:
        """Save configuration to file.

        Secret fields are stored in the OS keyring when one is available
        (see core/secrets_store.py) — config.json gets a sentinel in
        their place instead of the plaintext value. Falls back to storing
        the plaintext value directly, exactly as before, whenever keyring
        isn't available.
        """
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            data = asdict(self)
            # Persist schema version alongside the rest of the config so
            # future load() can run targeted migrations.
            data["schema_version"] = _CURRENT_SCHEMA_VERSION
            for name in _SECRET_FIELDS:
                value = data.get(name)
                if value == secrets_store.KEYRING_SENTINEL:
                    # The keyring could not be read at load: keep pointing
                    # at it, never write the sentinel itself into it.
                    continue
                if value and _keyring_state.get(name) == value:
                    # Already in the keyring: no Keychain call on every
                    # save (widgets auto-persist; audit 2026-11-04 W23).
                    data[name] = secrets_store.KEYRING_SENTINEL
                elif value:
                    if secrets_store.set_secret(name, value):
                        data[name] = secrets_store.KEYRING_SENTINEL
                        _keyring_state[name] = value
                elif _keyring_state.get(name):
                    # The field was emptied: clear its keyring entry — once,
                    # not on every save. Only an entry this session has seen:
                    # an empty field that was never read proves nothing.
                    secrets_store.delete_secret(name)
                    _keyring_state[name] = ""

            # Create the temporary file privately before any secret-bearing
            # bytes are written, then atomically replace the old config.
            fd, temporary = tempfile.mkstemp(prefix=".config-", dir=CONFIG_DIR)
            fd_open = True
            try:
                # mkstemp already opens the file 0600; fchmod restates that
                # intent but only exists on POSIX — on Windows the file is
                # created inside the per-user profile and there is no
                # equivalent bit to set.
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    # fdopen owns the descriptor from here on: closing it
                    # again in the handler could hit an unrelated file that
                    # reused the number.
                    fd_open = False
                    json.dump(data, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(temporary, CONFIG_FILE)
            except Exception:
                if fd_open:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                raise

            return True
        except Exception as e:
            logger.warning("Failed to save config: %s", e)
            return False

    @classmethod
    def load(cls) -> 'Config':
        """Load configuration from file, resolving any secret field that
        was moved into the OS keyring back to its real value."""
        if not CONFIG_FILE.exists():
            return cls()

        try:
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)

            # Only use known fields
            known_fields = {f.name for f in cls.__dataclass_fields__.values()}
            filtered_data = {k: v for k, v in data.items() if k in known_fields}

            for name in _SECRET_FIELDS:
                raw = filtered_data.get(name)
                if raw == secrets_store.KEYRING_SENTINEL:
                    result = secrets_store.read_secret(name)
                    if result.found:
                        filtered_data[name] = result.value
                        _keyring_state[name] = result.value
                    elif result.backend_error:
                        # Keyring backend is broken — preserve the sentinel so
                        # the next save() does not overwrite the keyring entry
                        # with an empty string.
                        filtered_data[name] = secrets_store.KEYRING_SENTINEL
                        _keyring_state[name] = secrets_store.KEYRING_SENTINEL
                        logger.warning(
                            "Keyring backend error reading %s — keeping sentinel",
                            name,
                        )
                    else:
                        # Missing from keyring (entry deleted externally)
                        filtered_data[name] = ""

            # A config saved before recipes existed (docs/UI_REDESIGN_PLAN_2026-09.ru.md,
            # B2) gets last_recipe inferred from whatever legacy step list
            # it has: an explicit chain_steps (the old StepChecklist) if
            # present, else one derived from the older launch_preset.
            # Neither chain_steps nor launch_preset is a Config field any
            # more (B9) — this reads them straight from the raw JSON
            # instead of round-tripping through filtered_data.
            if "last_recipe" not in data:
                raw_steps = data.get("chain_steps")
                if not raw_steps:
                    preset_steps = {
                        "transcribe_only": ["transcript"],
                        "youtube": ["transcript", "youtube"],
                        "article": ["transcript", "article"],
                        "full": ["transcript", "youtube", "article", "insights"],
                    }
                    raw_steps = preset_steps.get(
                        data.get("launch_preset", "transcribe_only"), ["transcript"]
                    )
                steps = set(raw_steps)
                if "youtube" in steps:
                    filtered_data["last_recipe"] = "youtube_video"
                elif "article" in steps:
                    filtered_data["last_recipe"] = "podcast_article"
                elif "book" in steps:
                    filtered_data["last_recipe"] = "book"
                elif "insights" in steps:
                    filtered_data["last_recipe"] = "meeting_notes"
                else:
                    filtered_data["last_recipe"] = "transcript_only"

            # Schema 2: "whisper" was the only default before the automatic
            # engine choice existed and could not be told apart from a
            # deliberate choice, so old configs move to "auto".
            if int(data.get("schema_version", 0) or 0) < 2 and filtered_data.get("asr_engine") == "whisper":
                filtered_data["asr_engine"] = "auto"

            instance = cls(**filtered_data)
            warnings = instance.validate()
            for w in warnings:
                logger.warning("Config validation: %s", w)
            return instance
        except Exception as e:
            logger.warning("Failed to load config: %s", e)
            _set_broken_file_aside()
            return cls._defaults_with_stored_secrets()

    @classmethod
    def _defaults_with_stored_secrets(cls) -> 'Config':
        """Defaults for an unreadable config file. The keys in the keyring
        are not part of what broke, so they are kept in use."""
        instance = cls()
        for name in _SECRET_FIELDS:
            result = secrets_store.read_secret(name)
            if result.found:
                value = result.value
            elif result.backend_error:
                value = secrets_store.KEYRING_SENTINEL
            else:
                continue
            setattr(instance, name, value)
            _keyring_state[name] = value
        return instance

    def has_hf_token(self) -> bool:
        """Check if Hugging Face token is configured."""
        return bool(self.hf_token and len(self.hf_token) > 10)


def _set_broken_file_aside() -> None:
    """Rename an unreadable config.json to config.json.broken (.broken-2…):
    the next save would otherwise replace it, and it may need only a small
    fix by hand."""
    target = CONFIG_FILE.with_name(CONFIG_FILE.name + ".broken")
    n = 2
    while target.exists():
        target = CONFIG_FILE.with_name(f"{CONFIG_FILE.name}.broken-{n}")
        n += 1
    try:
        os.rename(CONFIG_FILE, target)
        logger.warning("The unreadable settings file was kept as %s", target)
    except OSError as exc:
        logger.warning("Could not set the unreadable settings file aside: %s", exc)


# Global config instance (lazy loaded)
_config: Optional[Config] = None


def get_config() -> Config:
    """Get the global configuration instance."""
    global _config
    if _config is None:
        _config = Config.load()
    return _config


def save_config() -> bool:
    """Save the global configuration."""
    global _config
    if _config is None:
        return False
    return _config.save()


def reset_config() -> Config:
    """Reset configuration to defaults."""
    global _config
    _config = Config()
    _config.save()
    return _config


# CLI for testing
if __name__ == "__main__":
    print(f"Config directory: {CONFIG_DIR}")
    print(f"Config file: {CONFIG_FILE}")

    config = get_config()
    print("\nCurrent config:")
    for key, value in asdict(config).items():
        # Use the same classification as persistence; no secret prefixes.
        if key in _SECRET_FIELDS:
            value = "configured" if value else "empty"
        print(f"  {key}: {value}")

    print(f"\nHF token configured: {config.has_hf_token()}")
