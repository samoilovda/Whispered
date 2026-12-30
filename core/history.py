"""
Whispered – Transcription History Store
SQLite-backed persistence for past transcription results.
FTS5 full-text search with unicode61 tokeniser (Cyrillic-aware).
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Generator, List, Optional

from core.logger import get_logger
from core.paths import history_path

logger = get_logger(__name__)

_DB_PATH = history_path()


def _v1_initial_schema(conn: sqlite3.Connection) -> None:
    """The table as first shipped. Kept exactly as-is — including the
    absence of ``artifacts``/``source_kind`` — so ``user_version`` reflects
    a database's real migration history rather than its current shape."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS transcripts (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at  TEXT    NOT NULL,
            source_path TEXT    NOT NULL,
            source_name TEXT    NOT NULL,
            duration    REAL    NOT NULL DEFAULT 0,
            language    TEXT    NOT NULL DEFAULT '',
            model       TEXT    NOT NULL DEFAULT '',
            json_payload TEXT   NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_transcripts_created ON transcripts(created_at DESC);
    """)


def _v2_add_artifacts_column(conn: sqlite3.Connection) -> None:
    """Records which generated artifacts (transcript/youtube/article) exist
    for a row, as a JSON array of type strings. NULL for rows written
    before this migration or for records where no preset chain (Phase C.3)
    has run yet; the Library falls back to showing just the guaranteed
    "transcript" chip in that case."""
    conn.execute("ALTER TABLE transcripts ADD COLUMN artifacts TEXT")


def _v3_add_source_kind_column(conn: sqlite3.Connection) -> None:
    """Explicit source kind (e.g. "file" vs "live"), so callers can filter
    without guessing from the filename."""
    conn.execute(
        "ALTER TABLE transcripts ADD COLUMN source_kind TEXT NOT NULL DEFAULT 'file'"
    )


def _v4_add_job_runs_table(conn: sqlite3.Connection) -> None:
    """Persisted JobRun state (see docs/UI_REDESIGN_PLAN_2026-09.ru.md,
    B3, and application/run_store.py) — which steps of a recipe run
    succeeded/failed for a given history record, so "retry one step"
    survives an app restart and the Library can show a run's composition
    without the JobRun object still being held in memory. Read/written
    exclusively through application/run_store.py; this migration only
    creates the table."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS job_runs (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            record_id     INTEGER NOT NULL,
            recipe        TEXT    NOT NULL,
            started_at    TEXT    NOT NULL,
            finished_at   TEXT,
            status        TEXT    NOT NULL DEFAULT 'running',
            outcomes_json TEXT    NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_job_runs_record ON job_runs(record_id);
    """)


def _v5_add_speaker_aliases_table(conn: sqlite3.Connection) -> None:
    """Speaker names a user has typed while renaming a diarized speaker in
    any record (B6, docs/IMPROVEMENT_PLAN_2026-08.ru.md) — a reusable
    hint list, not cross-record identity: diarization gives no speaker
    embedding, so "SPEAKER_00" in two different files are unrelated
    objects and this table never claims otherwise. Read/written
    exclusively through HistoryStore.remember_speaker_alias()/
    list_speaker_aliases()."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS speaker_aliases (
            alias       TEXT PRIMARY KEY,
            used_count  INTEGER NOT NULL DEFAULT 1,
            updated_at  TEXT    NOT NULL
        );
    """)


def _v6_add_artifact_texts(conn: sqlite3.Connection) -> None:
    """Flat, searchable text extracted from generated materials — article
    bodies, insight titles/bullets, a YouTube package's fields, a book's
    chapters (B7, docs/IMPROVEMENT_PLAN_2026-08.ru.md item 1). FTS5 only
    ever indexed transcripts(source_name, json_payload); this is what
    lets "where did I talk about pricing" also find "where was the
    article about pricing". Written exclusively through
    application/steps.py's per-type extractors (via
    HistoryStore.set_artifact_text()), one row per (record, type) —
    UNIQUE enforces that a step's re-run replaces its own row rather
    than accumulating stale copies."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS artifact_texts (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            record_id  INTEGER NOT NULL,
            type       TEXT    NOT NULL,
            path       TEXT    NOT NULL,
            text       TEXT    NOT NULL,
            updated_at TEXT    NOT NULL,
            UNIQUE(record_id, type)
        );
        CREATE INDEX IF NOT EXISTS idx_artifact_texts_record ON artifact_texts(record_id);
    """)


def _v7_add_transcript_revisions(conn: sqlite3.Connection) -> None:
    """Non-destructive transcript edit history (B8,
    docs/IMPROVEMENT_PLAN_2026-08.ru.md) — a full ``json_payload`` per
    saved version, the same shape ``transcripts.json_payload`` already
    uses, so a version can be handed straight to ``DocumentSession.
    apply_result()`` on restore without a separate deserialization path.
    Written exclusively through ``HistoryStore.add_transcript_revision()``,
    which also prunes old rows down to ``Config.transcript_revisions_kept``
    — a full transcript per version) is the "start simple" option B8's own
    risk note accepts, not an oversight; diffing instead of storing full
    copies is the fallback if this turns out to bloat the database.
    """
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS transcript_revisions (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            record_id    INTEGER NOT NULL,
            revision     TEXT    NOT NULL,
            created_at   TEXT    NOT NULL,
            json_payload TEXT    NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_revisions_record ON transcript_revisions(record_id, id DESC);
    """)


def _v8_add_record_title(conn: sqlite3.Connection) -> None:
    """A display name the user gives a record ("Интервью с Валерией"
    instead of "audio1868123432.m4a"). Empty means "use source_name":
    the source file, its path and the record's output folder keep their
    names — renaming is presentation only."""
    conn.execute("ALTER TABLE transcripts ADD COLUMN title TEXT NOT NULL DEFAULT ''")


def _v9_add_bookmarks(conn: sqlite3.Connection) -> None:
    """Bookmarks (R3, docs/archive/UI_CONCEPT_IMPLEMENTATION_PLAN_2026-10.ru.md):
    a moment in a record the user wants to come back to, with an
    optional note. Kept per record; deleted with it."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS bookmarks (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            record_id   INTEGER NOT NULL,
            at_seconds  REAL    NOT NULL,
            note        TEXT    NOT NULL DEFAULT '',
            created_at  TEXT    NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_bookmarks_record ON bookmarks(record_id, at_seconds);
    """)


def _v10_add_transcript_drafts(conn: sqlite3.Connection) -> None:
    """The transcript editor's unsaved buffer, per record (UI/UX audit
    2026-10-18, UX-05): autosaved while editing, deleted once the edit is
    committed or cancelled. Kept apart from the accepted transcript and
    its versions — a recovered draft is offered as a draft, never shown as
    if it had been saved. ``base_revision`` is the transcript revision the
    buffer was made from."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS transcript_drafts (
            record_id      INTEGER PRIMARY KEY,
            base_revision  TEXT    NOT NULL DEFAULT '',
            buffer         TEXT    NOT NULL,
            schema_version INTEGER NOT NULL DEFAULT 1,
            updated_at     TEXT    NOT NULL
        );
    """)


def _v11_add_cut_plans(conn: sqlite3.Connection) -> None:
    """A record's cut (UI/UX audit 2026-10-18, UX-06): which segments are
    left out of the edit, stored as anchors (time range, speaker, text
    fingerprint) plus the transcript revision they were made on — see
    domain/cut_plan.py. One row per record, deleted with it."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS cut_plans (
            record_id   INTEGER PRIMARY KEY,
            plan_json   TEXT    NOT NULL,
            updated_at  TEXT    NOT NULL
        );
    """)


def _v12_add_chat_messages(conn: sqlite3.Connection) -> None:
    """A record's chat (UI/UX audit 2026-10-18, UX-07): one conversation
    per record, messages in a stable order (id). ``revision`` is the
    transcript revision a message was asked/answered against, so answers
    about an earlier text stay labelled as such after an edit; ``status``
    is complete / cancelled / failed; ``model`` is the provider/model
    snapshot. Deleted with the record."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS chat_messages (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            record_id   INTEGER NOT NULL,
            revision    TEXT    NOT NULL DEFAULT '',
            role        TEXT    NOT NULL,
            content     TEXT    NOT NULL,
            status      TEXT    NOT NULL DEFAULT 'complete',
            model       TEXT    NOT NULL DEFAULT '',
            created_at  TEXT    NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_chat_messages_record ON chat_messages(record_id, id);
    """)


def _v13_add_media_relink(conn: sqlite3.Connection) -> None:
    """Where a record's media lives now, apart from where it was
    transcribed (UI/UX audit 2026-10-18, UX-09). ``source_path`` keeps the
    original — the record's output folder is named after it, so a moved or
    renamed file no longer "loses" the generated results. ``media_path``
    is the relinked file (empty = the original); ``media_fingerprint``
    identifies its content (core.media_identity); ``media_changed_at`` is
    set when the source was *replaced* by different content — results
    made before it are out of date."""
    conn.execute("ALTER TABLE transcripts ADD COLUMN media_path TEXT NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE transcripts ADD COLUMN media_fingerprint TEXT NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE transcripts ADD COLUMN media_changed_at TEXT NOT NULL DEFAULT ''")


def _v14_add_queue_items(conn: sqlite3.Connection) -> None:
    """The persistent recipe queue (UI/UX audit 2026-10-18, UX-14): one row
    per queued source with an immutable snapshot of the recipe and
    transcription settings it was queued with (domain/queue.py), its
    state, and the record / job run it produced. Survives restarts; a row
    left ``running`` by a crash becomes ``interrupted`` on the next launch."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS queue_items (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id      TEXT    NOT NULL DEFAULT '',
            position      INTEGER NOT NULL DEFAULT 0,
            source_path   TEXT    NOT NULL,
            snapshot_json TEXT    NOT NULL,
            state         TEXT    NOT NULL DEFAULT 'pending',
            stage         TEXT    NOT NULL DEFAULT '',
            record_id     INTEGER,
            run_id        INTEGER,
            error         TEXT    NOT NULL DEFAULT '',
            created_at    TEXT    NOT NULL,
            updated_at    TEXT    NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_queue_items_state ON queue_items(state, position);
    """)


def _v15_add_review_marks(conn: sqlite3.Connection) -> None:
    """Proofreading marks per record (N01): which passages were checked or
    flagged, as anchors (domain/review.py). Deleted with the record."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS review_marks (
            record_id   INTEGER PRIMARY KEY,
            marks_json  TEXT    NOT NULL,
            updated_at  TEXT    NOT NULL
        );
    """)


def _v16_add_collections(conn: sqlite3.Connection) -> None:
    """Collections and saved searches (N03): named groups a record can be
    in any number of — nothing is copied or moved, deleting a collection
    never deletes a record — and named Library searches (text + filters)."""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS collections (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT    NOT NULL,
            created_at TEXT    NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_collections_name ON collections(name COLLATE NOCASE);
        CREATE TABLE IF NOT EXISTS record_collections (
            record_id     INTEGER NOT NULL,
            collection_id INTEGER NOT NULL,
            PRIMARY KEY (record_id, collection_id)
        );
        CREATE INDEX IF NOT EXISTS idx_record_collections_c ON record_collections(collection_id);
        CREATE TABLE IF NOT EXISTS saved_searches (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT    NOT NULL,
            query_json TEXT    NOT NULL,
            created_at TEXT    NOT NULL
        );
    """)


def _search_text(payload: str) -> str:
    """What the transcript search indexes: the words spoken (one segment
    per line) and the speakers' names — never the JSON around them, whose
    keys ("text", "start", "speaker"…) and numbers matched every record
    (audit 2026-11-04 W04)."""
    data = _payload_to_dict(payload)
    lines = [str(seg.get("text") or "").strip() for seg in data.get("segments") or []
             if isinstance(seg, dict)]
    names = data.get("speaker_names") or {}
    if isinstance(names, dict):
        lines.extend(str(name).strip() for name in names.values() if str(name).strip())
    return "\n".join(line for line in lines if line)


def _v17_add_search_text(conn: sqlite3.Connection) -> None:
    """``transcripts.search_text`` — the plain text the FTS index covers
    instead of ``json_payload`` (audit 2026-11-04 W04). The old index and
    its triggers are dropped here; ``_init_fts`` recreates and rebuilds
    them over the new column."""
    for statement in (
        "DROP TRIGGER IF EXISTS transcripts_fts_ai",
        "DROP TRIGGER IF EXISTS transcripts_fts_ad",
        "DROP TRIGGER IF EXISTS transcripts_fts_au",
        "DROP TABLE IF EXISTS transcripts_fts",
    ):
        try:
            conn.execute(statement)
        except sqlite3.OperationalError as exc:  # no FTS5 module: nothing to drop
            logger.debug("search_text migration: %s: %s", statement, exc)
    conn.execute("ALTER TABLE transcripts ADD COLUMN search_text TEXT NOT NULL DEFAULT ''")
    rows = conn.execute("SELECT id, json_payload FROM transcripts").fetchall()
    conn.executemany(
        "UPDATE transcripts SET search_text = ? WHERE id = ?",
        [(_search_text(row[1]), row[0]) for row in rows],
    )


def _v18_add_engine_column(conn: sqlite3.Connection) -> None:
    """Record which ASR engine produced the transcript (e.g.
    ``whisper.cpp``, ``gigaam-v4``). Empty for legacy records."""
    conn.execute("ALTER TABLE transcripts ADD COLUMN engine TEXT NOT NULL DEFAULT ''")


def _v19_add_processed_sources(conn: sqlite3.Connection) -> None:
    """Which version of a source file (path + size + mtime) was already
    transcribed, so a watched folder doesn't queue its whole content again
    after a restart. Outlives the record and the queue item on purpose."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS processed_sources (
            source_path  TEXT PRIMARY KEY,
            fingerprint  TEXT NOT NULL,
            processed_at TEXT NOT NULL
        )
    """)


# Applied in order, tracked via SQLite's built-in `PRAGMA user_version`
# (see HistoryStore._migrate). Append new migrations here — never edit or
# reorder an existing one, since a database's user_version records exactly
# how many of these it has already run.
_MIGRATIONS: tuple[Callable[[sqlite3.Connection], None], ...] = (
    _v1_initial_schema,
    _v2_add_artifacts_column,
    _v3_add_source_kind_column,
    _v4_add_job_runs_table,
    _v5_add_speaker_aliases_table,
    _v6_add_artifact_texts,
    _v7_add_transcript_revisions,
    _v8_add_record_title,
    _v9_add_bookmarks,
    _v10_add_transcript_drafts,
    _v11_add_cut_plans,
    _v12_add_chat_messages,
    _v13_add_media_relink,
    _v14_add_queue_items,
    _v15_add_review_marks,
    _v16_add_collections,
    _v17_add_search_text,
    _v18_add_engine_column,
    _v19_add_processed_sources,
)

# A transcript_drafts row this code understands; a newer one is left alone.
DRAFT_SCHEMA_VERSION = 1

# FTS5 schema — created separately so failures (no FTS5 compile) are handled gracefully.
_CREATE_FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS transcripts_fts USING fts5(
    source_name,
    search_text,
    content=transcripts,
    content_rowid=id,
    tokenize="unicode61"
);

CREATE TRIGGER IF NOT EXISTS transcripts_fts_ai
AFTER INSERT ON transcripts BEGIN
    INSERT INTO transcripts_fts(rowid, source_name, search_text)
    VALUES (new.id, new.source_name, new.search_text);
END;

CREATE TRIGGER IF NOT EXISTS transcripts_fts_ad
AFTER DELETE ON transcripts BEGIN
    INSERT INTO transcripts_fts(transcripts_fts, rowid, source_name, search_text)
    VALUES ('delete', old.id, old.source_name, old.search_text);
END;

CREATE TRIGGER IF NOT EXISTS transcripts_fts_au
AFTER UPDATE ON transcripts BEGIN
    INSERT INTO transcripts_fts(transcripts_fts, rowid, source_name, search_text)
    VALUES ('delete', old.id, old.source_name, old.search_text);
    INSERT INTO transcripts_fts(rowid, source_name, search_text)
    VALUES (new.id, new.source_name, new.search_text);
END;
"""

# Second FTS5 mirror, over artifact_texts (B7) — generated materials
# (article/insights/youtube/book), not the transcript itself. Same
# content-table/triggers shape as _CREATE_FTS_SQL above, just over a
# different source table and column set.
_CREATE_ARTIFACT_FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS artifact_texts_fts USING fts5(
    text,
    content=artifact_texts,
    content_rowid=id,
    tokenize="unicode61"
);

CREATE TRIGGER IF NOT EXISTS artifact_texts_fts_ai
AFTER INSERT ON artifact_texts BEGIN
    INSERT INTO artifact_texts_fts(rowid, text) VALUES (new.id, new.text);
END;

CREATE TRIGGER IF NOT EXISTS artifact_texts_fts_ad
AFTER DELETE ON artifact_texts BEGIN
    INSERT INTO artifact_texts_fts(artifact_texts_fts, rowid, text)
    VALUES ('delete', old.id, old.text);
END;

CREATE TRIGGER IF NOT EXISTS artifact_texts_fts_au
AFTER UPDATE ON artifact_texts BEGIN
    INSERT INTO artifact_texts_fts(artifact_texts_fts, rowid, text)
    VALUES ('delete', old.id, old.text);
    INSERT INTO artifact_texts_fts(rowid, text) VALUES (new.id, new.text);
END;
"""

# Persistent key-value metadata table used to track FTS state.
# Stored inside the same SQLite file to avoid a separate sidecar.
_CREATE_SCHEMA_META_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Values stored under an FTS state key ("fts_state" for transcripts_fts,
# "fts_state_artifacts" for artifact_texts_fts).
_FTS_STATE_OK = "ok"
_FTS_STATE_REPAIR = "repair_needed"

# Cap on how much text of one material gets indexed (B7's own risk note):
# a book's assembled text can run to megabytes, an order of magnitude
# more than search needs to be useful. Article/insights/YouTube fields
# are nowhere close to this in practice.
_MAX_INDEXED_ARTIFACT_CHARS = 200_000


def _result_to_payload(
    result: Any, model: str = "", speaker_names: dict | None = None, engine: str = ""
) -> str:
    """Serialize a TranscriptionResult to a JSON string for storage."""
    segments = [
        {
            "start": seg.start,
            "end": seg.end,
            "text": seg.text,
            "speaker": seg.speaker,
            "words": [
                {"start": word.start, "end": word.end, "text": word.text}
                for word in getattr(seg, "words", [])
            ],
            # Older payloads simply lack the key (read back as None).
            **(
                {"confidence": round(seg.confidence, 4)}
                if getattr(seg, "confidence", None) is not None else {}
            ),
        }
        for seg in result.segments
    ]
    # Prefer explicit names; fall back to whatever the result carries.
    names = speaker_names or getattr(result, "speaker_names", None) or {}
    resolved_engine = engine or getattr(result, "engine", "") or ""
    resolved_model = model or getattr(result, "model", "") or ""
    data = {
        "language": result.language,
        "duration": result.duration,
        "model": resolved_model,
        **({"engine": resolved_engine} if resolved_engine else {}),
        "speaker_names": names,
        "segments": segments,
    }
    return json.dumps(data, ensure_ascii=False)


def _payload_to_dict(payload: str) -> dict:
    """Deserialize stored JSON payload."""
    try:
        return json.loads(payload)
    except Exception as exc:
        logger.warning("Failed to deserialize history payload: %s", exc)
        return {}


def _like_pattern(text: str) -> str:
    """``%text%`` for ``LIKE ? ESCAPE '\\'`` with the user's own ``%``, ``_``
    and ``\\`` taken literally (audit 2026-11-04 W27: "_" matched every
    title)."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _fts_query(text: str) -> str:
    """Build a safe FTS5 query from user input.

    Appends '*' for prefix matching; escapes double-quotes.
    """
    # Quote every token as a literal prefix term. Strip FTS5 syntax characters
    # from user input before adding our own quotes and trailing wildcard.
    clean = text.replace('"', '').replace('*', '').replace('^', '').strip()
    if not clean:
        return '""'
    # Each whitespace-separated token is prefix-matched
    tokens = clean.split()
    return " ".join(f'"{t}"*' for t in tokens)


class HistoryRecord:
    """Lightweight metadata record returned by list()/search().

    Uses sqlite3.Row (dict-like) so field access is by name, not position.
    This is robust to future changes in SQL column order.
    """

    __slots__ = ("id", "created_at", "source_path", "source_name", "source_kind",
                 "duration", "language", "model", "engine", "preview", "artifacts", "title")

    def __init__(self, row: sqlite3.Row):
        self.id          = row["id"]
        self.created_at  = row["created_at"]
        self.source_path = row["source_path"]
        self.source_name = row["source_name"]
        self.source_kind = row["source_kind"] if "source_kind" in row.keys() else "file"
        self.title       = (row["title"] if "title" in row.keys() else "") or ""
        self.duration    = row["duration"]
        self.language    = row["language"]
        self.model       = row["model"]
        self.engine      = (row["engine"] if "engine" in row.keys() else "") or ""
        self.preview     = row["preview"]
        raw_artifacts = row["artifacts"]
        try:
            self.artifacts: list[str] | None = json.loads(raw_artifacts) if raw_artifacts else None
        except (TypeError, json.JSONDecodeError):
            logger.warning("Ignoring malformed history artifacts for record %s", self.id)
            self.artifacts = None


# How the Library classifies a record's source — the SQL twin of
# ui.library_view._record_kind: the explicit column wins; rows written
# before it existed fall back to the file-name conventions.
_KIND_SQL = """(CASE
    WHEN t.source_kind IN ('file', 'recorder', 'live') THEN t.source_kind
    WHEN lower(t.source_name) LIKE 'live-%' OR lower(t.source_name) LIKE 'zoom-%' THEN 'live'
    WHEN substr(t.source_name, 1, 4) = 'REC_'
         OR replace(t.source_path, '\\', '/') LIKE '%/recordings/%' THEN 'recorder'
    ELSE 'file' END)"""


@dataclass(frozen=True)
class RecordQuery:
    """What the Library asks for: search text, filters, one page."""

    text: str = ""
    source_kind: str = ""    # "" = any; "file" | "recorder" | "live"
    recipe: str = ""         # "" = any; the record's latest run's recipe
    collection_id: int = 0   # 0 = any; only records in this collection
    limit: int = 200
    offset: int = 0


@dataclass
class RecordPage:
    """One page of records plus the counts the Library shows."""

    items: List["HistoryRecord"]
    matched: int        # records matching text + filters, all pages
    total: int          # records in the library at all
    has_more: bool


class HistoryStore:
    """
    Thin SQLite wrapper for transcription history.
    Thread-safe via check_same_thread=False (caller must not share connections).
    FTS5 is used when available (compiled in); falls back to LIKE search.
    """

    def __init__(self, db_path: Path = _DB_PATH):
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._fts_available: bool = False
        self._artifact_fts_available: bool = False
        self._init_db()
        if os.name != "nt":
            try:
                self._db_path.chmod(0o600)
            except OSError:
                logger.warning(
                    "Could not restrict history database permissions: %s",
                    self._db_path,
                )

    # ------------------------------------------------------------------ init

    def _init_db(self):
        with self._connect() as conn:
            # journal_mode is persistent DB state, so set it once during
            # initialization rather than issuing a write-like PRAGMA for every
            # short-lived connection.
            conn.execute("PRAGMA journal_mode=WAL")
        self._migrate()
        self._init_fts()

    def _migrate(self) -> None:
        """Bring the database schema up to date.

        Tracked via SQLite's own ``PRAGMA user_version`` rather than the
        former "attempt every ALTER TABLE, swallow duplicate-column errors"
        approach: that made a database's schema history implicit and meant
        each new column needed its own hand-written idempotency check. A
        fresh database starts at user_version 0 and runs every migration in
        ``_MIGRATIONS``; an existing one only runs what's new, then records
        how far it got so the next launch skips straight to the check.

        A database written by that older code may already carry the
        ``artifacts``/``source_kind`` columns from a direct ALTER TABLE, but
        with ``user_version`` still at 0 — it never touched the pragma. The
        duplicate-column/table catch below is exactly for that one-time
        bridge; once it has run, this database's user_version matches
        ``len(_MIGRATIONS)`` and every future launch takes the fast path.
        """
        with self._connect() as conn:
            current_version = conn.execute("PRAGMA user_version").fetchone()[0]
            if 0 < current_version < len(_MIGRATIONS):
                self._backup_before_migration(conn, current_version)
            for version, migrate in enumerate(_MIGRATIONS, start=1):
                if version <= current_version:
                    continue
                try:
                    migrate(conn)
                except sqlite3.OperationalError as exc:
                    message = str(exc).lower()
                    if "duplicate column" not in message and "already exists" not in message:
                        raise
                    logger.debug(
                        "History migration %d already applied on disk: %s", version, exc
                    )
                # PRAGMA does not accept bound parameters; `version` is our
                # own loop counter, never external input.
                conn.execute(f"PRAGMA user_version = {version}")

    def _backup_before_migration(self, conn: sqlite3.Connection, version: int) -> None:
        """Copy the database aside before an existing one's schema changes
        (``history.sqlite3.v<N>.bak``, one per schema version upgraded
        from). A failed backup is logged and the upgrade goes ahead — the
        migrations only add tables/columns."""
        target = self._db_path.with_name(f"{self._db_path.name}.v{version}.bak")
        if target.exists():
            return
        try:
            backup = sqlite3.connect(str(target))
            try:
                conn.backup(backup)
            finally:
                backup.close()
            if os.name != "nt":
                target.chmod(0o600)
        except (sqlite3.Error, OSError) as exc:
            logger.warning("Could not back up history before migration: %s", exc)

    def _init_fts(self) -> None:
        """Create both FTS5 indexes if needed; set _fts_available /
        _artifact_fts_available accordingly (B7 — two indexes,
        transcripts_fts and artifact_texts_fts, sharing the same
        create-and-rebuild-if-needed logic via _init_one_fts())."""
        try:
            with self._connect() as conn:
                # Ensure the metadata tracking table exists.
                conn.executescript(_CREATE_SCHEMA_META_SQL)
                self._init_one_fts(
                    conn, table="transcripts_fts",
                    create_sql=_CREATE_FTS_SQL, state_key="fts_state",
                )
            self._fts_available = True
        except sqlite3.OperationalError as exc:
            logger.warning("FTS5 not available — falling back to LIKE search: %s", exc)
            self._fts_available = False

        try:
            with self._connect() as conn:
                conn.executescript(_CREATE_SCHEMA_META_SQL)
                self._init_one_fts(
                    conn, table="artifact_texts_fts",
                    create_sql=_CREATE_ARTIFACT_FTS_SQL, state_key="fts_state_artifacts",
                )
            self._artifact_fts_available = True
        except sqlite3.OperationalError as exc:
            logger.warning(
                "Artifact-text FTS5 not available — falling back to LIKE search: %s", exc
            )
            self._artifact_fts_available = False

    @staticmethod
    def _init_one_fts(
        conn: sqlite3.Connection, *, table: str, create_sql: str, state_key: str,
    ) -> None:
        """Create *table* if needed and rebuild it exactly once — the
        first time it's created, or when *state_key* in schema_meta reads
        ``repair_needed`` (set by :meth:`repair_fts`). Every subsequent
        launch skips the rebuild and takes the fast path. Shared by
        _init_fts() for both transcripts_fts and artifact_texts_fts (B7)
        rather than duplicated per index."""
        fts_state_row = conn.execute(
            "SELECT value FROM schema_meta WHERE key = ?", (state_key,)
        ).fetchone()
        current_state = fts_state_row[0] if fts_state_row else None

        fts_exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name = ?", (table,)
        ).fetchone() is not None

        conn.executescript(create_sql)

        need_rebuild = (
            not fts_exists  # first time — table just created
            or current_state == _FTS_STATE_REPAIR  # explicit repair request
        )
        if need_rebuild:
            logger.debug("FTS5 (%s): running full index rebuild (state=%s)", table, current_state)
            conn.execute(f"INSERT INTO {table}({table}) VALUES ('rebuild')")
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
                (state_key, _FTS_STATE_OK),
            )
        else:
            logger.debug("FTS5 (%s): index already up-to-date, skipping rebuild", table)

    def repair_fts(self) -> None:
        """Schedule a full rebuild of both FTS5 indexes on the next
        :class:`HistoryStore` init.

        Call this when an index is suspected to be corrupt (e.g. after an
        unclean shutdown interrupted a rebuild). The repair itself is
        deferred to the next time :meth:`_init_fts` runs so this method is
        safe to call from any thread without holding a connection.
        """
        try:
            with self._connect() as conn:
                for state_key in ("fts_state", "fts_state_artifacts"):
                    conn.execute(
                        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
                        (state_key, _FTS_STATE_REPAIR),
                    )
            logger.info("FTS5: repair scheduled — will rebuild on next HistoryStore init")
        except sqlite3.OperationalError as exc:
            logger.warning("Could not schedule FTS repair: %s", exc)

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection, None, None]:
        conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row   # named-column access
        conn.execute("PRAGMA busy_timeout=5000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------ public API

    def add(self, result: Any, source_path: str, model: str = "",
            speaker_names: dict | None = None, source_kind: str = "file",
            source_name: str | None = None, engine: str = "") -> int:
        """Persist a TranscriptionResult; returns the new row id."""
        resolved_engine = engine or getattr(result, "engine", "") or ""
        resolved_model = model or getattr(result, "model", "") or ""
        payload = _result_to_payload(result, resolved_model, speaker_names, engine=resolved_engine)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        source_name = source_name or Path(source_path).name or "Live transcript"
        with self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO transcripts
                   (created_at, source_path, source_name, source_kind, duration, language, model,
                    engine, json_payload, search_text)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (now, source_path, source_name, source_kind, result.duration,
                 result.language, resolved_model, resolved_engine, payload, _search_text(payload)),
            )
            # lastrowid is Optional only before a successful INSERT; the
            # execute() above either inserted a row or raised.
            assert cur.lastrowid is not None
            return cur.lastrowid

    # NB: this method shadows the builtin inside the class body, so every
    # annotation below must spell the type as List[...] from typing.
    def list(self, limit: int = 200, offset: int = 0) -> List[HistoryRecord]:
        """Return lightweight metadata rows, newest first."""
        sql = """
            SELECT id, created_at, source_path, source_name, source_kind, duration, language, model,
                   engine, artifacts, title, substr(json_payload, 1, 300) AS preview
            FROM transcripts
            ORDER BY created_at DESC, id DESC
            LIMIT ? OFFSET ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (limit, offset)).fetchall()
        return [HistoryRecord(r) for r in rows]

    def get(self, record_id: int) -> Optional[dict]:
        """Return the full JSON payload dict for a given id, or None."""
        record = self.get_record(record_id)
        return record["payload"] if record is not None else None

    def get_record(self, record_id: int) -> Optional[dict[str, Any]]:
        """Return a complete history record, including its media metadata.

        Loading a transcript without its stored ``source_path`` is unsafe: a
        caller can otherwise retain the player and export context of the
        previously opened recording.  Keep the payload and the metadata in a
        single read so callers can switch that context atomically.
        """
        with self._connect() as conn:
            row = conn.execute(
                """SELECT id, created_at, source_path, source_name, source_kind, duration,
                          language, model, engine, artifacts, title, json_payload,
                          media_path, media_fingerprint, media_changed_at
                   FROM transcripts WHERE id = ?""",
                (record_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            artifacts = json.loads(row["artifacts"]) if row["artifacts"] else ["transcript"]
        except (TypeError, json.JSONDecodeError):
            artifacts = ["transcript"]
        return {
            "id": row["id"],
            "created_at": row["created_at"],
            "source_path": row["source_path"],
            "source_name": row["source_name"],
            "source_kind": row["source_kind"],
            "title": row["title"] or "",
            "duration": row["duration"],
            "language": row["language"],
            "model": row["model"],
            "engine": row["engine"] or "",
            "artifacts": artifacts,
            "payload": _payload_to_dict(row["json_payload"]),
            "media_path": row["media_path"] or "",
            "media_fingerprint": row["media_fingerprint"] or "",
            "media_changed_at": row["media_changed_at"] or "",
        }

    def get_source_name(self, record_id: int) -> Optional[str]:
        """Return the stored source_name (original filename) for a record, or None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT source_name FROM transcripts WHERE id = ?", (record_id,)
            ).fetchone()
        return row["source_name"] if row else None

    def get_title(self, record_id: int) -> Optional[str]:
        """The record's display name: the user's title if set, else its
        source_name. ``None`` for an unknown record."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT title, source_name FROM transcripts WHERE id = ?", (record_id,)
            ).fetchone()
        if row is None:
            return None
        return row["title"] or row["source_name"]

    def set_title(self, record_id: int, title: str) -> None:
        """Rename a record for display. An empty *title* returns it to its
        source name."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE transcripts SET title = ? WHERE id = ?", (title.strip(), record_id)
            )

    def set_artifacts(self, record_id: int, artifact_types: List[str]) -> None:
        """Record which artifact types (e.g. ["transcript", "youtube",
        "article"]) exist for a record — written once a preset chain
        (Phase C.3) finishes generating them. The Library's chip line
        reads this back via HistoryRecord.artifacts."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE transcripts SET artifacts = ? WHERE id = ?",
                (json.dumps(artifact_types, ensure_ascii=False), record_id),
            )

    def remember_speaker_alias(self, alias: str) -> None:
        """Record a name typed while renaming a diarized speaker, for
        reuse as a hint in a later record (B6, docs/IMPROVEMENT_PLAN_2026-08.ru.md).

        Upserts by *alias* — a name used again bumps its own count and
        timestamp rather than creating a duplicate row, so
        list_speaker_aliases()'s "most used, most recent" order reflects
        real usage. A blank alias is silently ignored: nothing useful to
        remember, and it would otherwise become the top suggestion for
        every future rename.
        """
        alias = alias.strip()
        if not alias:
            return
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO speaker_aliases (alias, used_count, updated_at)
                   VALUES (?, 1, ?)
                   ON CONFLICT(alias) DO UPDATE SET
                       used_count = used_count + 1,
                       updated_at = excluded.updated_at""",
                (alias, now),
            )

    def list_speaker_aliases(self, limit: int = 20) -> List[str]:
        """Previously used speaker names, most-used first (ties broken by
        most recent) — what a rename dialog elsewhere pre-fills as
        suggestions. Not cross-record speaker identity (diarization gives
        no such thing — see the B6 module note above
        _v5_add_speaker_aliases_table): a hint list only, never applied
        automatically."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT alias FROM speaker_aliases "
                "ORDER BY used_count DESC, updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [row["alias"] for row in rows]

    def update_result(self, record_id: int, result: Any,
                      speaker_names: dict | None = None) -> bool:
        """Replace a stored result without creating a duplicate history row.
        The record's material badges stay: whether a material is out of date
        is the provenance revision's business, not a reason to hide it."""
        payload = _result_to_payload(result, speaker_names=speaker_names)
        with self._connect() as conn:
            cur = conn.execute(
                """UPDATE transcripts
                   SET duration = ?, language = ?, json_payload = ?, search_text = ?
                   WHERE id = ?""",
                (result.duration, result.language, payload, _search_text(payload), record_id),
            )
            return cur.rowcount > 0

    def delete(self, record_id: int) -> bool:
        """Delete a single record (and everything keyed off it — material
        texts, transcript versions) so those don't linger as orphans once
        the record itself is gone. Returns True if the transcript row was
        removed."""
        with self._connect() as conn:
            conn.execute("DELETE FROM job_runs WHERE record_id = ?", (record_id,))
            conn.execute("DELETE FROM artifact_texts WHERE record_id = ?", (record_id,))
            conn.execute("DELETE FROM transcript_revisions WHERE record_id = ?", (record_id,))
            conn.execute("DELETE FROM bookmarks WHERE record_id = ?", (record_id,))
            conn.execute("DELETE FROM transcript_drafts WHERE record_id = ?", (record_id,))
            conn.execute("DELETE FROM cut_plans WHERE record_id = ?", (record_id,))
            conn.execute("DELETE FROM chat_messages WHERE record_id = ?", (record_id,))
            conn.execute("DELETE FROM review_marks WHERE record_id = ?", (record_id,))
            conn.execute("DELETE FROM record_collections WHERE record_id = ?", (record_id,))
            # A queue item that produced this record keeps its own history.
            conn.execute("UPDATE queue_items SET record_id = NULL WHERE record_id = ?", (record_id,))
            cur = conn.execute("DELETE FROM transcripts WHERE id = ?", (record_id,))
            return cur.rowcount > 0

    def record_ids(self) -> set[int]:
        """The ids of every record in the history."""
        with self._connect() as conn:
            return {int(row[0]) for row in conn.execute("SELECT id FROM transcripts")}

    def clear(self) -> int:
        """Delete all records. Returns the number of rows removed."""
        with self._connect() as conn:
            conn.execute("DELETE FROM job_runs")
            cur = conn.execute("DELETE FROM transcripts")
            if self._fts_available:
                try:
                    # Rebuild the empty index to free disk space
                    conn.execute(
                        "INSERT INTO transcripts_fts(transcripts_fts) VALUES ('rebuild')"
                    )
                except Exception as exc:
                    logger.debug("FTS5 rebuild after clear failed (non-critical): %s", exc)
            conn.execute("DELETE FROM artifact_texts")
            if self._artifact_fts_available:
                try:
                    conn.execute(
                        "INSERT INTO artifact_texts_fts(artifact_texts_fts) VALUES ('rebuild')"
                    )
                except Exception as exc:
                    logger.debug(
                        "Artifact FTS5 rebuild after clear failed (non-critical): %s", exc
                    )
            conn.execute("DELETE FROM transcript_revisions")
            conn.execute("DELETE FROM bookmarks")
            conn.execute("DELETE FROM transcript_drafts")
            conn.execute("DELETE FROM cut_plans")
            conn.execute("DELETE FROM chat_messages")
            conn.execute("DELETE FROM review_marks")
            conn.execute("DELETE FROM record_collections")
            conn.execute("UPDATE queue_items SET record_id = NULL")
            return cur.rowcount

    def search(self, text: str, limit: int = 100) -> List[HistoryRecord]:
        """Search across transcripts; uses FTS5 when available, else LIKE."""
        if not text.strip():
            return self.list(limit=limit)
        if self._fts_available:
            return self._search_fts(text, limit)
        return self._search_like(text, limit)

    def _search_fts(self, text: str, limit: int) -> List[HistoryRecord]:
        query = _fts_query(text)
        # snippet() highlights column 1 (search_text); column 0 is source_name
        sql = """
            SELECT t.id, t.created_at, t.source_path, t.source_name, t.source_kind,
                   t.duration, t.language, t.model, t.engine, t.artifacts, t.title,
                   snippet(transcripts_fts, 1, '**', '**', '…', 20) AS preview
            FROM transcripts_fts
            JOIN transcripts t ON t.id = transcripts_fts.rowid
            WHERE transcripts_fts MATCH ?
            ORDER BY rank
            LIMIT ?
        """
        try:
            with self._connect() as conn:
                rows = conn.execute(sql, (query, limit)).fetchall()
        except sqlite3.OperationalError as exc:
            logger.warning("FTS5 search failed, falling back to LIKE: %s", exc)
            return self._search_like(text, limit)
        records = [HistoryRecord(r) for r in rows]
        # The FTS index doesn't cover user titles (they change without the
        # payload changing); a title match ranks first.
        seen = {record.id for record in records}
        titled = [r for r in self._search_titles(text, limit) if r.id not in seen]
        return (titled + records)[:limit]

    def _search_titles(self, text: str, limit: int) -> List[HistoryRecord]:
        sql = """
            SELECT id, created_at, source_path, source_name, source_kind, duration, language, model,
                   engine, artifacts, title, substr(json_payload, 1, 300) AS preview
            FROM transcripts
            WHERE title != '' AND title LIKE ? ESCAPE '\\'
            ORDER BY created_at DESC, id DESC
            LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (_like_pattern(text), limit)).fetchall()
        return [HistoryRecord(r) for r in rows]

    def _search_like(self, text: str, limit: int) -> List[HistoryRecord]:
        pattern = _like_pattern(text)
        sql = """
            SELECT id, created_at, source_path, source_name, source_kind, duration, language, model,
                   engine, artifacts, title, substr(json_payload, 1, 300) AS preview
            FROM transcripts
            WHERE search_text LIKE ? ESCAPE '\\' OR source_name LIKE ? ESCAPE '\\' OR title LIKE ? ESCAPE '\\'
            ORDER BY created_at DESC, id DESC
            LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (pattern, pattern, pattern, limit)).fetchall()
        return [HistoryRecord(r) for r in rows]

    def query_records(self, query: "RecordQuery") -> "RecordPage":
        """One page of the Library: every filter applied in SQL *before*
        the limit (UI/UX audit 2026-10-18, UX-04 — a 200-row page used to
        be fetched first and filtered after, so the 205th record and any
        match past the first page were unreachable).

        Browsing sorts newest first; a search ranks title matches first
        (newest first), then full-text hits by relevance. Ties always break
        on ``id DESC`` so pages neither repeat nor skip rows.
        """
        if query.text.strip() and self._fts_available:
            try:
                return self._query_records(query, use_fts=True)
            except sqlite3.OperationalError as exc:
                logger.warning("FTS5 library query failed, falling back to LIKE: %s", exc)
        return self._query_records(query, use_fts=False)

    def _query_records(self, query: "RecordQuery", *, use_fts: bool) -> "RecordPage":
        where: list[str] = []
        params: list[Any] = []
        if query.source_kind:
            where.append(f"{_KIND_SQL} = ?")
            params.append(query.source_kind)
        if query.collection_id:
            where.append("t.id IN (SELECT record_id FROM record_collections WHERE collection_id = ?)")
            params.append(query.collection_id)
        if query.recipe:
            where.append(
                "(SELECT r.recipe FROM job_runs r WHERE r.record_id = t.id "
                "ORDER BY r.id DESC LIMIT 1) = ?"
            )
            params.append(query.recipe)

        text = query.text.strip()
        columns = (
            "t.id, t.created_at, t.source_path, t.source_name, t.source_kind, "
            "t.duration, t.language, t.model, t.engine, t.artifacts, t.title"
        )
        if not text:
            sql_from = "FROM transcripts t"
            preview = "substr(t.json_payload, 1, 300) AS preview"
            order = "t.created_at DESC, t.id DESC"
            base_params: list[Any] = []
        elif use_fts:
            # Ids and rank only: snippet() is the expensive part, so it runs
            # once more below for the rows of this *page*, not for every
            # match — 10 000 matching records took ~140 ms otherwise. A
            # title match ranks first and keeps a plain preview.
            fts_query = _fts_query(text)
            sql_from = """FROM (
                    SELECT id, MIN(ord) AS ord FROM (
                        SELECT id, -1e12 AS ord
                        FROM transcripts WHERE title != '' AND title LIKE ? ESCAPE '\\'
                        UNION ALL
                        SELECT rowid AS id, rank AS ord
                        FROM transcripts_fts WHERE transcripts_fts MATCH ?
                    ) GROUP BY id
                ) hits JOIN transcripts t ON t.id = hits.id"""
            preview = "substr(t.json_payload, 1, 300) AS preview, hits.ord AS ord"
            order = "hits.ord, t.created_at DESC, t.id DESC"
            base_params = [_like_pattern(text), fts_query]
        else:
            sql_from = "FROM transcripts t"
            preview = "substr(t.json_payload, 1, 300) AS preview"
            order = "t.created_at DESC, t.id DESC"
            pattern = _like_pattern(text)
            where.insert(0, "(t.search_text LIKE ? ESCAPE '\\' OR t.source_name LIKE ? ESCAPE '\\' OR t.title LIKE ? ESCAPE '\\')")
            params[:0] = [pattern, pattern, pattern]
            base_params = []

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        limit = max(1, int(query.limit))
        offset = max(0, int(query.offset))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {columns}, {preview} {sql_from} {where_sql} "
                f"ORDER BY {order} LIMIT ? OFFSET ?",
                (*base_params, *params, limit, offset),
            ).fetchall()
            matched = conn.execute(
                f"SELECT COUNT(*) {sql_from} {where_sql}", (*base_params, *params),
            ).fetchone()[0]
            total = conn.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0]
            snippets: dict[int, str] = {}
            fts_rows = [r["id"] for r in rows if use_fts and text and r["ord"] > -1e11]
            if fts_rows:
                marks = ",".join("?" * len(fts_rows))
                snippets = dict(conn.execute(
                    "SELECT rowid, snippet(transcripts_fts, 1, '**', '**', '…', 20) "
                    f"FROM transcripts_fts WHERE transcripts_fts MATCH ? AND rowid IN ({marks})",
                    (_fts_query(text), *fts_rows),
                ).fetchall())
        items = []
        for row in rows:
            record = HistoryRecord(row)
            if record.id in snippets:
                record.preview = snippets[record.id]
            items.append(record)
        return RecordPage(
            items=items, matched=matched, total=total,
            has_more=offset + len(items) < matched,
        )

    def count(self) -> int:
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0]

    @property
    def fts_available(self) -> bool:
        return self._fts_available

    @property
    def artifact_fts_available(self) -> bool:
        return self._artifact_fts_available

    # ------------------------------------------------------------------ artifact text (B7)

    def set_artifact_text(self, record_id: int, artifact_type: str, path: str, text: str) -> None:
        """Upsert the flat, searchable text for one generated material
        (article/insights/youtube/book) belonging to *record_id*.

        Called from application/steps.py's per-type extractors after a
        step succeeds. Truncates to _MAX_INDEXED_ARTIFACT_CHARS (a book's
        assembled text can run to megabytes) — search still works on the
        truncated text, it just won't match a hit past the cap.
        """
        text = text[:_MAX_INDEXED_ARTIFACT_CHARS]
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO artifact_texts (record_id, type, path, text, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(record_id, type) DO UPDATE SET
                       path = excluded.path,
                       text = excluded.text,
                       updated_at = excluded.updated_at""",
                (record_id, artifact_type, path, text, now),
            )

    def search_artifacts(self, text: str, limit: int = 100) -> List["ArtifactSearchResult"]:
        """Search generated materials (article/insights/youtube/book text
        indexed via set_artifact_text()); uses FTS5 when available, else
        LIKE. An empty query returns no results — unlike search(), there
        is no "browse all materials" view backing this."""
        if not text.strip():
            return []
        if self._artifact_fts_available:
            return self._search_artifacts_fts(text, limit)
        return self._search_artifacts_like(text, limit)

    def _search_artifacts_fts(self, text: str, limit: int) -> List["ArtifactSearchResult"]:
        query = _fts_query(text)
        sql = """
            SELECT a.record_id, a.type, a.path,
                   COALESCE(NULLIF(t.title, ''), t.source_name) AS source_name, t.source_kind,
                   snippet(artifact_texts_fts, 0, '**', '**', '…', 20) AS snippet
            FROM artifact_texts_fts
            JOIN artifact_texts a ON a.id = artifact_texts_fts.rowid
            JOIN transcripts t ON t.id = a.record_id
            WHERE artifact_texts_fts MATCH ?
            ORDER BY rank
            LIMIT ?
        """
        try:
            with self._connect() as conn:
                rows = conn.execute(sql, (query, limit)).fetchall()
            return [ArtifactSearchResult(r) for r in rows]
        except sqlite3.OperationalError as exc:
            logger.warning("Artifact FTS5 search failed, falling back to LIKE: %s", exc)
            return self._search_artifacts_like(text, limit)

    def _search_artifacts_like(self, text: str, limit: int) -> List["ArtifactSearchResult"]:
        pattern = _like_pattern(text)
        sql = """
            SELECT a.record_id, a.type, a.path,
                   COALESCE(NULLIF(t.title, ''), t.source_name) AS source_name, t.source_kind,
                   substr(a.text, 1, 300) AS snippet
            FROM artifact_texts a
            JOIN transcripts t ON t.id = a.record_id
            WHERE a.text LIKE ? ESCAPE '\\'
            ORDER BY a.updated_at DESC
            LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (pattern, limit)).fetchall()
        return [ArtifactSearchResult(r) for r in rows]

    # ------------------------------------------------------------------ review marks (N01)

    def save_review_marks(self, record_id: int, data: dict) -> None:
        """Store *record_id*'s marks (``domain.review.to_dict``); none left
        removes the row."""
        if not data.get("marks"):
            with self._connect() as conn:
                conn.execute("DELETE FROM review_marks WHERE record_id = ?", (record_id,))
            return
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO review_marks (record_id, marks_json, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(record_id) DO UPDATE SET
                       marks_json = excluded.marks_json, updated_at = excluded.updated_at""",
                (record_id, json.dumps(data, ensure_ascii=False), now),
            )

    def get_review_marks(self, record_id: int) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT marks_json FROM review_marks WHERE record_id = ?", (record_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["marks_json"])
        except (TypeError, json.JSONDecodeError):
            logger.warning("Ignoring malformed review marks for record %s", record_id)
            return None
        return data if isinstance(data, dict) else None

    # ------------------------------------------------------------------ collections (N03)

    def create_collection(self, name: str) -> Optional[int]:
        """A new collection, or ``None`` when the name is empty or taken
        (names are unique ignoring case)."""
        name = name.strip()
        if not name:
            return None
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            with self._connect() as conn:
                cur = conn.execute("INSERT INTO collections (name, created_at) VALUES (?, ?)",
                                   (name, now))
                return cur.lastrowid
        except sqlite3.IntegrityError:
            return None

    def list_collections(self) -> List[dict]:
        """Every collection with how many records it holds."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT c.id, c.name, COUNT(rc.record_id) AS records FROM collections c "
                "LEFT JOIN record_collections rc ON rc.collection_id = c.id "
                "GROUP BY c.id ORDER BY c.name COLLATE NOCASE").fetchall()
        return [dict(row) for row in rows]

    def rename_collection(self, collection_id: int, name: str) -> bool:
        name = name.strip()
        if not name:
            return False
        try:
            with self._connect() as conn:
                return conn.execute("UPDATE collections SET name = ? WHERE id = ?",
                                    (name, collection_id)).rowcount > 0
        except sqlite3.IntegrityError:
            return False

    def delete_collection(self, collection_id: int) -> None:
        """Remove the collection; its records stay where they are."""
        with self._connect() as conn:
            conn.execute("DELETE FROM record_collections WHERE collection_id = ?", (collection_id,))
            conn.execute("DELETE FROM collections WHERE id = ?", (collection_id,))

    def set_record_in_collection(self, record_id: int, collection_id: int, member: bool) -> None:
        with self._connect() as conn:
            if member:
                conn.execute("INSERT OR IGNORE INTO record_collections (record_id, collection_id) "
                             "VALUES (?, ?)", (record_id, collection_id))
            else:
                conn.execute("DELETE FROM record_collections WHERE record_id = ? AND collection_id = ?",
                             (record_id, collection_id))

    def collections_of(self, record_id: int) -> List[int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT collection_id FROM record_collections WHERE record_id = ?",
                                (record_id,)).fetchall()
        return [row["collection_id"] for row in rows]

    # -- saved searches

    def save_search(self, name: str, query: dict) -> Optional[int]:
        name = name.strip()
        if not name:
            return None
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute("DELETE FROM saved_searches WHERE name = ? COLLATE NOCASE", (name,))
            cur = conn.execute("INSERT INTO saved_searches (name, query_json, created_at) VALUES (?, ?, ?)",
                               (name, json.dumps(query, ensure_ascii=False), now))
            return cur.lastrowid

    def list_saved_searches(self) -> List[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT id, name, query_json FROM saved_searches "
                                "ORDER BY name COLLATE NOCASE").fetchall()
        out = []
        for row in rows:
            try:
                query = json.loads(row["query_json"])
            except (TypeError, ValueError):
                continue
            if isinstance(query, dict):
                out.append({"id": row["id"], "name": row["name"], "query": query})
        return out

    def delete_saved_search(self, search_id: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM saved_searches WHERE id = ?", (search_id,))

    def match_time(self, record_id: int, text: str) -> Optional[float]:
        """Where in the recording *text* (every word of it) is first said:
        the start of the first segment containing all the words, else of the
        first containing any; ``None`` when no segment does. Read from the
        record's current text, so it never points at an edited-away match."""
        words = [w.casefold() for w in text.split() if w.strip()]
        if not words:
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT json_payload FROM transcripts WHERE id = ?",
                               (record_id,)).fetchone()
        if row is None:
            return None
        segments = _payload_to_dict(row["json_payload"]).get("segments") or []
        any_hit: Optional[float] = None
        for seg in segments:
            body = str(seg.get("text", "")).casefold()
            hits = [w for w in words if w in body]
            if len(hits) == len(words):
                return float(seg.get("start", 0.0))
            if hits and any_hit is None:
                any_hit = float(seg.get("start", 0.0))
        return any_hit

    # ------------------------------------------------------------------ portable project (N06)

    def export_record_rows(self, record_id: int) -> Optional[dict]:
        """Everything the database holds about *record_id*, as plain JSON
        values — the record's own row (without its machine path), its
        versions, bookmarks, cut, review marks, chat and runs — for a
        project archive. ``None`` for an unknown record."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT created_at, source_name, source_kind, duration, language, model,
                          artifacts, title, json_payload, media_fingerprint
                   FROM transcripts WHERE id = ?""", (record_id,),
            ).fetchone()
            if row is None:
                return None
            def rows(sql: str) -> list:
                return [dict(r) for r in conn.execute(sql, (record_id,)).fetchall()]
            plan = conn.execute("SELECT plan_json FROM cut_plans WHERE record_id = ?",
                                (record_id,)).fetchone()
            marks = conn.execute("SELECT marks_json FROM review_marks WHERE record_id = ?",
                                 (record_id,)).fetchone()
            return {
                "record": dict(row),
                "versions": rows("SELECT revision, json_payload, created_at "
                                 "FROM transcript_revisions WHERE record_id = ? ORDER BY id"),
                "bookmarks": rows("SELECT at_seconds, note, created_at FROM bookmarks "
                                  "WHERE record_id = ? ORDER BY at_seconds, id"),
                "cut_plan": json.loads(plan["plan_json"]) if plan else None,
                "review_marks": json.loads(marks["marks_json"]) if marks else None,
                "chat": rows("SELECT revision, role, content, status, model, created_at "
                             "FROM chat_messages WHERE record_id = ? ORDER BY id"),
                "runs": rows("SELECT recipe, started_at, finished_at, status, outcomes_json "
                             "FROM job_runs WHERE record_id = CAST(? AS TEXT) ORDER BY id"),
            }

    def import_record_rows(self, data: dict, source_path: str) -> int:
        """Add the record described by *data* (``export_record_rows``'s
        shape) as a **new** record with a new local id — one transaction:
        either all of it is stored or none. *source_path* is where its
        media would live (it names the output folder). Existing records are
        never touched."""
        record = data["record"]
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO transcripts (created_at, source_path, source_name, source_kind,
                       duration, language, model, json_payload, artifacts, title, media_fingerprint,
                       search_text)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (record.get("created_at") or now, source_path, record.get("source_name") or "",
                 record.get("source_kind") or "file", float(record.get("duration") or 0),
                 record.get("language") or "", record.get("model") or "",
                 record["json_payload"], record.get("artifacts"), record.get("title") or "",
                 record.get("media_fingerprint") or "", _search_text(record["json_payload"])),
            )
            new_id = cur.lastrowid
            assert new_id is not None
            for v in data.get("versions", []):
                conn.execute(
                    "INSERT INTO transcript_revisions (record_id, revision, json_payload, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (new_id, v["revision"], v["json_payload"], v.get("created_at") or now))
            for b in data.get("bookmarks", []):
                conn.execute(
                    "INSERT INTO bookmarks (record_id, at_seconds, note, created_at) VALUES (?, ?, ?, ?)",
                    (new_id, float(b["at_seconds"]), b.get("note") or "", b.get("created_at") or now))
            if data.get("cut_plan"):
                conn.execute("INSERT INTO cut_plans (record_id, plan_json, updated_at) VALUES (?, ?, ?)",
                             (new_id, json.dumps(data["cut_plan"], ensure_ascii=False), now))
            if data.get("review_marks"):
                conn.execute("INSERT INTO review_marks (record_id, marks_json, updated_at) VALUES (?, ?, ?)",
                             (new_id, json.dumps(data["review_marks"], ensure_ascii=False), now))
            for m in data.get("chat", []):
                conn.execute(
                    "INSERT INTO chat_messages (record_id, revision, role, content, status, model, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (new_id, m.get("revision") or "", m["role"], m["content"],
                     m.get("status") or "complete", m.get("model") or "", m.get("created_at") or now))
            for r in data.get("runs", []):
                status = "interrupted" if r.get("status") == "running" else (r.get("status") or "done")
                conn.execute(
                    "INSERT INTO job_runs (record_id, recipe, started_at, finished_at, status, outcomes_json) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (str(new_id), r["recipe"], r.get("started_at") or now, r.get("finished_at"),
                     status, r.get("outcomes_json") or "{}"))
            return new_id

    # ------------------------------------------------------------------ queue (UX-14)

    _QUEUE_FIELDS = frozenset({"state", "stage", "record_id", "run_id", "error", "snapshot_json"})

    def queue_enqueue(self, batch_id: str, source_path: str, snapshot_json: str) -> Optional[int]:
        """Add a source to the queue; ``None`` when the same file is already
        waiting (a watch-folder event seen twice, a re-dropped file)."""
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            dup = conn.execute(
                "SELECT id FROM queue_items WHERE source_path = ? "
                "AND state IN ('pending', 'running', 'interrupted')", (source_path,),
            ).fetchone()
            if dup is not None:
                return None
            position = conn.execute(
                "SELECT COALESCE(MAX(position), 0) + 1 FROM queue_items").fetchone()[0]
            cur = conn.execute(
                """INSERT INTO queue_items (batch_id, position, source_path, snapshot_json,
                       created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)""",
                (batch_id, position, source_path, snapshot_json, now, now),
            )
            assert cur.lastrowid is not None
            return cur.lastrowid

    def mark_source_processed(self, source_path: str, fingerprint: str) -> None:
        """Remember that this version of the file has been transcribed."""
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO processed_sources (source_path, fingerprint, processed_at) "
                "VALUES (?, ?, ?) ON CONFLICT(source_path) DO UPDATE SET "
                "fingerprint = excluded.fingerprint, processed_at = excluded.processed_at",
                (source_path, fingerprint, now))

    def processed_fingerprint(self, source_path: str) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute("SELECT fingerprint FROM processed_sources WHERE source_path = ?",
                               (source_path,)).fetchone()
        return row[0] if row is not None else None

    def known_sources(self) -> "set[str]":
        """Every file a record, a queue item or a finished run came from."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT source_path FROM transcripts UNION SELECT media_path FROM transcripts "
                "UNION SELECT source_path FROM queue_items UNION SELECT source_path FROM processed_sources"
            ).fetchall()
        return {row[0] for row in rows if row[0]}

    def last_transcribed_at(self, source_path: str) -> Optional[str]:
        """When *source_path* last became a record or a finished queue item
        (for files done before ``processed_sources`` existed)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT MAX(at) FROM (SELECT created_at AS at FROM transcripts WHERE source_path = ? "
                "UNION ALL SELECT updated_at FROM queue_items WHERE source_path = ? AND state = 'done')",
                (source_path, source_path)).fetchone()
        return row[0]

    def queue_list(self, *, unfinished_only: bool = False) -> List[dict]:
        sql = "SELECT * FROM queue_items"
        if unfinished_only:
            sql += " WHERE state IN ('pending', 'running', 'interrupted')"
        with self._connect() as conn:
            rows = conn.execute(sql + " ORDER BY position, id").fetchall()
        return [dict(row) for row in rows]

    def queue_get(self, item_id: int) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM queue_items WHERE id = ?", (item_id,)).fetchone()
        return dict(row) if row is not None else None

    def queue_update(self, item_id: int, **fields: Any) -> None:
        unknown = set(fields) - self._QUEUE_FIELDS
        if unknown:
            raise ValueError(f"unknown queue fields: {sorted(unknown)}")
        if not fields:
            return
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE queue_items SET {assignments}, updated_at = ? WHERE id = ?",
                (*fields.values(), now, item_id),
            )

    def queue_mark_interrupted(self) -> int:
        """Items a crash left ``running`` become ``interrupted`` (offered
        for resuming, never resumed on their own)."""
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            return conn.execute(
                "UPDATE queue_items SET state = 'interrupted', updated_at = ? "
                "WHERE state = 'running'", (now,),
            ).rowcount

    def queue_reorder(self, item_ids: List[int]) -> None:
        """Give *item_ids* the positions 1..n in that order."""
        with self._connect() as conn:
            for position, item_id in enumerate(item_ids, start=1):
                conn.execute("UPDATE queue_items SET position = ? WHERE id = ?",
                             (position, item_id))

    def queue_remove(self, item_id: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM queue_items WHERE id = ?", (item_id,))

    def queue_clear_finished(self) -> int:
        with self._connect() as conn:
            return conn.execute(
                "DELETE FROM queue_items WHERE state IN ('done', 'failed', 'cancelled')"
            ).rowcount

    # ------------------------------------------------------------------ media relink (UX-09)

    def relink_media(
        self, record_id: int, media_path: str, fingerprint: str, *, replaced: bool = False,
    ) -> None:
        """Point *record_id* at *media_path* (one transaction). With
        *replaced* the file is different content: ``media_changed_at`` is
        stamped so results made from the previous source read as stale.
        ``source_path`` (the output folder's name) never changes."""
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            if replaced:
                conn.execute(
                    "UPDATE transcripts SET media_path = ?, media_fingerprint = ?, "
                    "media_changed_at = ? WHERE id = ?",
                    (media_path, fingerprint, now, record_id),
                )
            else:
                conn.execute(
                    "UPDATE transcripts SET media_path = ?, media_fingerprint = ? WHERE id = ?",
                    (media_path, fingerprint, record_id),
                )

    def set_media_fingerprint(self, record_id: int, fingerprint: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE transcripts SET media_fingerprint = ? WHERE id = ? AND media_fingerprint = ''",
                (fingerprint, record_id),
            )

    # ------------------------------------------------------------------ editor drafts (UX-05)

    def save_draft(self, record_id: int, buffer: str, base_revision: str = "") -> None:
        """Upsert the editor's unsaved *buffer* for *record_id*."""
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO transcript_drafts
                       (record_id, base_revision, buffer, schema_version, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(record_id) DO UPDATE SET
                       base_revision = excluded.base_revision,
                       buffer = excluded.buffer,
                       schema_version = excluded.schema_version,
                       updated_at = excluded.updated_at""",
                (record_id, base_revision, buffer, DRAFT_SCHEMA_VERSION, now),
            )

    def get_draft(self, record_id: int) -> Optional[dict[str, Any]]:
        """The stored draft for *record_id* (``buffer``, ``base_revision``,
        ``updated_at``, ``supported``), or ``None``. A draft written by a
        newer schema is returned with ``supported=False`` — shown as such,
        never overwritten with an empty one."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT buffer, base_revision, schema_version, updated_at "
                "FROM transcript_drafts WHERE record_id = ?",
                (record_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "buffer": row["buffer"],
            "base_revision": row["base_revision"],
            "updated_at": row["updated_at"],
            "supported": int(row["schema_version"]) <= DRAFT_SCHEMA_VERSION,
        }

    def delete_draft(self, record_id: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM transcript_drafts WHERE record_id = ?", (record_id,))

    # ------------------------------------------------------------------ cut plans (UX-06)

    def save_cut_plan(self, record_id: int, plan: dict) -> None:
        """Store *record_id*'s cut (``domain.cut_plan.CutPlan.to_dict()``);
        an empty cut removes the row."""
        if not plan.get("cuts") and not plan.get("unresolved"):
            with self._connect() as conn:
                conn.execute("DELETE FROM cut_plans WHERE record_id = ?", (record_id,))
            return
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO cut_plans (record_id, plan_json, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(record_id) DO UPDATE SET
                       plan_json = excluded.plan_json, updated_at = excluded.updated_at""",
                (record_id, json.dumps(plan, ensure_ascii=False), now),
            )

    def get_cut_plan(self, record_id: int) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT plan_json FROM cut_plans WHERE record_id = ?", (record_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["plan_json"])
        except (TypeError, json.JSONDecodeError):
            logger.warning("Ignoring malformed cut plan for record %s", record_id)
            return None
        return data if isinstance(data, dict) else None

    # ------------------------------------------------------------------ chat (UX-07)

    def add_chat_message(
        self, record_id: int, role: str, content: str, *,
        revision: str = "", status: str = "complete", model: str = "",
    ) -> int:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            cur = conn.execute(
                """INSERT INTO chat_messages
                       (record_id, revision, role, content, status, model, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (record_id, revision, role, content, status, model, now),
            )
            assert cur.lastrowid is not None
            return cur.lastrowid

    def set_chat_message_status(self, message_id: int, status: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE chat_messages SET status = ? WHERE id = ?", (status, message_id))

    def list_chat_messages(self, record_id: int) -> List[dict]:
        """Every message of *record_id*'s conversation, oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, revision, role, content, status, model, created_at "
                "FROM chat_messages WHERE record_id = ? ORDER BY id",
                (record_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def clear_chat(self, record_id: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM chat_messages WHERE record_id = ?", (record_id,))

    # ------------------------------------------------------------------ bookmarks (R3)

    def add_bookmark(self, record_id: int, at_seconds: float, note: str = "") -> int:
        """Remember *at_seconds* in *record_id*; returns the bookmark id."""
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO bookmarks (record_id, at_seconds, note, created_at) VALUES (?, ?, ?, ?)",
                (record_id, max(0.0, float(at_seconds)), note.strip(), now),
            )
            assert cur.lastrowid is not None
            return cur.lastrowid

    def list_bookmarks(self, record_id: int) -> List["Bookmark"]:
        """A record's bookmarks in time order."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, record_id, at_seconds, note, created_at FROM bookmarks "
                "WHERE record_id = ? ORDER BY at_seconds, id",
                (record_id,),
            ).fetchall()
        return [Bookmark(r) for r in rows]

    def set_bookmark_note(self, bookmark_id: int, note: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE bookmarks SET note = ? WHERE id = ?", (note.strip(), bookmark_id))

    def delete_bookmark(self, bookmark_id: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM bookmarks WHERE id = ?", (bookmark_id,))

    def search_bookmarks(self, text: str, limit: int = 20) -> List["Bookmark"]:
        """Bookmarks whose note contains *text*, across records (for the
        command palette), newest first; each carries its record's name."""
        if not text.strip():
            return []
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT b.id, b.record_id, b.at_seconds, b.note, b.created_at,
                          COALESCE(NULLIF(t.title, ''), t.source_name) AS record_name
                   FROM bookmarks b JOIN transcripts t ON t.id = b.record_id
                   WHERE b.note LIKE ? ESCAPE '\\'
                   ORDER BY b.created_at DESC, b.id DESC
                   LIMIT ?""",
                (_like_pattern(text.strip()), limit),
            ).fetchall()
        return [Bookmark(r) for r in rows]

    # ------------------------------------------------------------------ transcript versions (B8)

    def add_transcript_revision(
        self, record_id: int, revision: str, json_payload: str, keep: int = 20,
    ) -> Optional[int]:
        """Save a new transcript version, unless *revision* matches the
        most recently saved one for this record (nothing actually
        changed — a debounced caller re-firing on an edit that ended up a
        no-op, or a version write racing a duplicate save). Returns the
        new row id, or ``None`` when the write was skipped.

        Prunes down to *keep* rows afterwards, oldest first, but never
        deletes the very first version ("as transcribed") — that one is
        the baseline every later diff/restore ultimately traces back to.
        """
        with self._connect() as conn:
            last = conn.execute(
                "SELECT revision FROM transcript_revisions "
                "WHERE record_id = ? ORDER BY id DESC LIMIT 1",
                (record_id,),
            ).fetchone()
            if last is not None and last["revision"] == revision:
                return None

            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            cur = conn.execute(
                "INSERT INTO transcript_revisions (record_id, revision, created_at, json_payload) "
                "VALUES (?, ?, ?, ?)",
                (record_id, revision, now, json_payload),
            )
            new_id = cur.lastrowid
            assert new_id is not None

            ids = [
                row["id"] for row in conn.execute(
                    "SELECT id FROM transcript_revisions WHERE record_id = ? ORDER BY id ASC",
                    (record_id,),
                ).fetchall()
            ]
            if len(ids) > keep:
                # Keep the very first version plus the newest (keep - 1);
                # drop whatever's left in between.
                newest = ids[-(keep - 1):] if keep > 1 else []
                keep_ids = {ids[0], *newest}
                to_delete = [i for i in ids if i not in keep_ids]
                if to_delete:
                    conn.executemany(
                        "DELETE FROM transcript_revisions WHERE id = ?",
                        [(i,) for i in to_delete],
                    )
            return new_id

    def list_transcript_revisions(self, record_id: int) -> List["TranscriptRevisionMeta"]:
        """Lightweight metadata for every kept version of *record_id*,
        newest first — what the "Версии" dialog lists. Word count is
        computed from each version's own payload; a version's size delta
        is measured against the version immediately before it
        chronologically (the previous row in ``list()`` order, i.e. the
        next-oldest one), not against the very first version."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, revision, created_at, json_payload FROM transcript_revisions "
                "WHERE record_id = ? ORDER BY id DESC",
                (record_id,),
            ).fetchall()
        metas = [TranscriptRevisionMeta(r) for r in rows]
        for i, meta in enumerate(metas):
            older = metas[i + 1] if i + 1 < len(metas) else None
            meta.size_delta = meta.char_count - older.char_count if older is not None else 0
        return metas

    def get_transcript_revision(
        self, revision_id: int, *, record_id: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """Full payload dict for one saved version, or ``None`` — the
        shape ``DocumentSession.apply_result()`` needs to restore it (via
        the same ``_payload_to_dict``/reconstruction path as a normal
        history record). With *record_id*, a version of any other record
        counts as missing."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT json_payload, record_id FROM transcript_revisions WHERE id = ?",
                (revision_id,),
            ).fetchone()
        if row is None or (record_id is not None and row["record_id"] != record_id):
            return None
        return _payload_to_dict(row["json_payload"])

    def save_current_revision(
        self, record_id: int, result: Any, speaker_names: dict | None = None, keep: int = 20,
        *, include_speakers: bool = False,
    ) -> Optional[int]:
        """Compute *result*'s ``transcript_revision`` hash and save it as
        a new version if it differs from the last saved one — used by the
        debounced auto-save on manual edits (B8) and by the initial "as
        transcribed" version written right after a fresh transcription
        (or a live capture) is added to history. Keeps the revision-hash/
        payload-serialization logic in one place instead of MainWindow
        duplicating ``_result_to_payload`` and
        ``domain.artifact_provenance.transcript_revision`` itself.

        Versions include timing, labels and display names even when no
        text changed. ``include_speakers`` is retained for compatibility;
        full document revisions now always include the speaker information.
        """
        from domain.artifact_provenance import transcript_revision as _revision

        revision = _revision(
            result.segments, result.language,
            speaker_names if speaker_names is not None else getattr(result, "speaker_names", {}),
        )
        payload = _result_to_payload(result, speaker_names=speaker_names)
        return self.add_transcript_revision(record_id, revision, payload, keep=keep)


class TranscriptRevisionMeta:
    """One row from HistoryStore.list_transcript_revisions() — what the
    "Версии" dialog shows per version: id, timestamp, word count, and how
    much the text grew/shrank versus the version right before it.
    ``size_delta`` starts at 0 and is filled in by the caller (needs the
    whole list to know each version's neighbour), not computed here."""

    __slots__ = ("id", "revision", "created_at", "word_count", "char_count", "size_delta")

    def __init__(self, row: sqlite3.Row):
        self.id         = row["id"]
        self.revision   = row["revision"]
        self.created_at = row["created_at"]
        payload = _payload_to_dict(row["json_payload"])
        text = " ".join(
            str(seg.get("text", "")) for seg in payload.get("segments", [])
            if isinstance(seg, dict)
        )
        self.word_count = len(text.split())
        self.char_count = len(text)
        self.size_delta = 0


class Bookmark:
    """One row of the bookmarks table (R3)."""

    __slots__ = ("id", "record_id", "at_seconds", "note", "created_at", "record_name")

    def __init__(self, row: sqlite3.Row):
        self.id          = row["id"]
        self.record_id   = row["record_id"]
        self.at_seconds  = float(row["at_seconds"])
        self.note        = row["note"] or ""
        self.created_at  = row["created_at"]
        self.record_name = row["record_name"] if "record_name" in row.keys() else ""


class ArtifactSearchResult:
    """One hit from HistoryStore.search_artifacts()."""

    __slots__ = ("record_id", "type", "path", "source_name", "source_kind", "snippet")

    def __init__(self, row: sqlite3.Row):
        self.record_id   = row["record_id"]
        self.type        = row["type"]
        self.path        = row["path"]
        self.source_name = row["source_name"]
        self.source_kind = row["source_kind"] if "source_kind" in row.keys() else "file"
        self.snippet     = row["snippet"]


# Module-level singleton (lazy)
_store: Optional[HistoryStore] = None


def get_history_store() -> HistoryStore:
    global _store
    if _store is None:
        _store = HistoryStore()
    return _store
