"""SQLite persistence for calendar sources and synced events.

Uses the sqlite3 standard library directly: the schema is two small tables,
there are no relations beyond one foreign key, and the add-on runs on a
Raspberry Pi for a single household — an ORM (or SQLAlchemy Core) would add
a dependency without buying anything here.

Datetime encoding: timed events are stored as ISO 8601 strings normalized
to UTC; all-day events are stored as plain ISO dates. The ``all_day``
column decides how to decode.
"""

import json
import os
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime
from functools import cache
from pathlib import Path

from app.models import (
    DISPLAY_MODES,
    MAX_TAGS_PER_DAY,
    SOURCE_TYPES,
    TAG_OPTIONS,
    AuditEntry,
    BirthdayBlock,
    BusyBlock,
    CalendarEvent,
    DartsMatch,
    EventChange,
    GroundwaterStation,
    MirrorEvent,
    ReadingCoverage,
    Source,
    StoredEvent,
    TagLimitError,
    UnknownTagError,
    as_local_datetime,
    is_valid_feed_priority,
    is_valid_shortcode,
    is_valid_source_color,
)

DB_FILENAME = "familienkalender.db"

# How long change-log entries are kept before the periodic prune drops them
# (Roland wants "the last 4 weeks"). Shared with the admin API window.
AUDIT_RETENTION_DAYS = 28

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    name TEXT NOT NULL,
    config TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1,
    display_mode TEXT NOT NULL DEFAULT 'full',
    last_sync_at TEXT,
    last_sync_error TEXT,
    shortcode TEXT NOT NULL DEFAULT '',
    color TEXT NOT NULL DEFAULT '',
    include_in_feed INTEGER NOT NULL DEFAULT 0,
    feed_priority INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    uid TEXT NOT NULL,
    title TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    all_day INTEGER NOT NULL DEFAULT 0,
    location TEXT,
    description TEXT,
    organizer TEXT,
    attendees TEXT,
    last_synced TEXT NOT NULL,
    UNIQUE (source_id, uid, start)
);
CREATE INDEX IF NOT EXISTS idx_events_source ON events(source_id);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS day_tags (
    date TEXT NOT NULL,
    position INTEGER NOT NULL,
    emoji TEXT NOT NULL,
    PRIMARY KEY (date, position)
);
CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    mtime REAL NOT NULL,
    shown INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'image'
);
CREATE TABLE IF NOT EXISTS photo_flags (
    path TEXT PRIMARY KEY,
    rotation INTEGER NOT NULL DEFAULT 0,
    delete_requested_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS busy_blocks (
    source_key TEXT PRIMARY KEY,
    google_event_id TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    all_day INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mirror_events (
    source_key TEXT PRIMARY KEY,
    resource_url TEXT NOT NULL,
    etag TEXT NOT NULL DEFAULT '',
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    all_day INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    location TEXT,
    description TEXT,
    organizer TEXT,
    attendees TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS birthday_blocks (
    person_key TEXT NOT NULL,
    target TEXT NOT NULL,
    remote_id TEXT NOT NULL,
    etag TEXT NOT NULL DEFAULT '',
    start TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (person_key, target)
);
CREATE TABLE IF NOT EXISTS groundwater_stations (
    number TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    aquifer TEXT NOT NULL DEFAULT '',
    tier TEXT NOT NULL,
    level_m_nn REAL,
    depth_m REAL,
    measured_at TEXT,
    uri TEXT NOT NULL DEFAULT '',
    situation TEXT,
    situation_class INTEGER,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS groundwater_readings (
    number TEXT NOT NULL,
    day TEXT NOT NULL,
    level_m_nn REAL NOT NULL,
    PRIMARY KEY (number, day)
);
CREATE TABLE IF NOT EXISTS darts_matches (
    key TEXT PRIMARY KEY,
    start TEXT NOT NULL,
    round_name TEXT NOT NULL,
    player1 TEXT NOT NULL,
    player2 TEXT NOT NULL,
    sets_to_win INTEGER NOT NULL,
    tip_p1 INTEGER,
    tip_p2 INTEGER,
    summary TEXT,
    analysed_at TEXT,
    notified_at TEXT,
    reminded_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_darts_matches_start ON darts_matches(start);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    direction TEXT NOT NULL,
    scope TEXT NOT NULL,
    action TEXT NOT NULL,
    title TEXT NOT NULL,
    event_start TEXT,
    details TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts);
"""

# Emojis allowed in day_tags — everything else is rejected before it ever
# reaches the database (guards against XSS payloads and junk strings).
_ALLOWED_TAG_EMOJIS = frozenset(option.emoji for option in TAG_OPTIONS)

# The only display rotations a photo flag may carry (quarter turns,
# clockwise, degrees). Stored as an integer and re-validated on read.
PHOTO_ROTATIONS = (0, 90, 180, 270)

# Rows of photo_flags whose delete request is set are invisible to the
# slideshow rotation — both to the pick and to the "everything shown" reset.
# Spliced into the photos queries as a constant fragment, never from input.
_PENDING_DELETE_EXCLUSION = (
    " AND path NOT IN"
    " (SELECT path FROM photo_flags WHERE delete_requested_at IS NOT NULL)"
)


def normalize_rotation(value: object) -> int:
    """A stored rotation re-validated to one of PHOTO_ROTATIONS, else 0.

    Defense in depth on the read path (same idea as settings.get_* and
    get_slideshow_dirs): a value that somehow ended up outside the quarter
    turns must degrade to "not rotated", never reach the frontend as a junk
    angle.
    """
    try:
        rotation = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return rotation if rotation in PHOTO_ROTATIONS else 0


def resolve_data_dir() -> Path:
    """Directory for all persistent data.

    Configurable via DATA_DIR; defaults to /data inside the add-on container
    and ./data for local development.
    """
    env_value = os.environ.get("DATA_DIR")
    if env_value:
        return Path(env_value)
    container_dir = Path("/data")
    if container_dir.is_dir():
        return container_dir
    return Path("data")


def default_db_path() -> Path:
    return resolve_data_dir() / DB_FILENAME


def _encode_moment(value: datetime | date) -> str:
    """Encode a start/end value for storage (timed → UTC ISO, all-day → date)."""
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return value.isoformat()


def _decode_moment(raw: str, all_day: bool) -> datetime | date:
    if all_day:
        return date.fromisoformat(raw)
    return datetime.fromisoformat(raw)


def _row_to_event(row: sqlite3.Row) -> CalendarEvent:
    all_day = bool(row["all_day"])
    return CalendarEvent(
        uid=row["uid"],
        title=row["title"],
        start=_decode_moment(row["start"], all_day),
        end=_decode_moment(row["end"], all_day),
        all_day=all_day,
        location=row["location"],
        description=row["description"],
        organizer=row["organizer"],
        attendees=row["attendees"],
    )


def _row_to_source(row: sqlite3.Row) -> Source:
    last_sync_at = row["last_sync_at"]
    return Source(
        id=row["id"],
        type=row["type"],
        name=row["name"],
        config=json.loads(row["config"]),
        enabled=bool(row["enabled"]),
        display_mode=row["display_mode"],
        last_sync_at=datetime.fromisoformat(last_sync_at) if last_sync_at else None,
        last_sync_error=row["last_sync_error"],
        shortcode=row["shortcode"],
        color=row["color"],
        include_in_feed=bool(row["include_in_feed"]),
        feed_priority=row["feed_priority"],
    )


class Storage:
    """All database access goes through this class.

    Every operation opens a short-lived connection: the load is tiny
    (one household, sync every five minutes) and this sidesteps any
    cross-thread connection sharing issues with the async web app.
    """

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_private_db_file()
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            self._migrate(conn)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Bring a database created by an older version up to the schema.

        CREATE TABLE IF NOT EXISTS never touches existing tables, so columns
        added later must be retrofitted here.
        """
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(sources)")}
        if "shortcode" not in columns:
            conn.execute(
                "ALTER TABLE sources ADD COLUMN shortcode TEXT NOT NULL DEFAULT ''"
            )
        if "color" not in columns:
            conn.execute(
                "ALTER TABLE sources ADD COLUMN color TEXT NOT NULL DEFAULT ''"
            )
        if "include_in_feed" not in columns:
            # Existing installations keep the historical feed content:
            # until this column existed, exactly the filtered sources
            # (Roland's work calendars) fed the ICS feed.
            conn.execute(
                "ALTER TABLE sources ADD COLUMN include_in_feed"
                " INTEGER NOT NULL DEFAULT 0"
            )
            conn.execute(
                "UPDATE sources SET include_in_feed = (display_mode = 'filtered')"
            )
        if "feed_priority" not in columns:
            # De-duplication precedence for the ICS feed; existing sources
            # start at the neutral default (ties broken by source id).
            conn.execute(
                "ALTER TABLE sources ADD COLUMN feed_priority"
                " INTEGER NOT NULL DEFAULT 0"
            )

        event_columns = {row["name"] for row in conn.execute("PRAGMA table_info(events)")}
        for column in ("description", "organizer", "attendees"):
            if column not in event_columns:
                # Etappe 45: the mirror sync now carries the appointment
                # details into MoreValue. Nullable and without a backfill —
                # an existing row simply has no details known yet, and the
                # next sync fills them in from the source.
                # The column name is spliced from the literal tuple above,
                # never from input — not an injection surface.
                conn.execute(f"ALTER TABLE events ADD COLUMN {column} TEXT")

        mirror_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(mirror_events)")
        }
        for column in ("description", "organizer", "attendees"):
            if column not in mirror_columns:
                # Etappe 45: the mapping remembers the details the copy
                # carries. NULL on the existing rows means "not known yet",
                # which makes the mirror diff rewrite each live copy once
                # with the details and then compare equal again.
                conn.execute(f"ALTER TABLE mirror_events ADD COLUMN {column} TEXT")

        photo_columns = {row["name"] for row in conn.execute("PRAGMA table_info(photos)")}
        if "kind" not in photo_columns:
            # Etappe 33: the index now also holds videos. Every row written
            # before this column existed came from an image-only scan, so the
            # DEFAULT 'image' backfills them correctly — no data migration
            # beyond the ALTER is needed.
            conn.execute(
                "ALTER TABLE photos ADD COLUMN kind TEXT NOT NULL DEFAULT 'image'"
            )

    def _ensure_private_db_file(self) -> None:
        """Make sure the DB file exists with owner-only permissions (0600).

        The database stores source configs including app passwords, so it
        must be private to the app user. The mode is applied atomically at
        creation via os.open (same pattern as token files — no window in
        which a fresh file is world-readable); a pre-existing file from an
        older version is tightened via chmod. SQLite creates journal/WAL
        siblings with the DB file's permissions, so they inherit 0600.
        """
        fd = os.open(self.db_path, os.O_RDWR | os.O_CREAT, 0o600)
        os.close(fd)
        self.db_path.chmod(0o600)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        # Wait up to 5s for a concurrent writer instead of failing with
        # "database is locked" (periodic sync vs. manual sync/API access).
        conn.execute("PRAGMA busy_timeout = 5000")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    # -- sources ---------------------------------------------------------

    def add_source(
        self,
        *,
        type: str,
        name: str,
        config: dict,
        enabled: bool = True,
        display_mode: str = "full",
        shortcode: str = "",
        color: str = "",
        include_in_feed: bool | None = None,
        feed_priority: int = 0,
    ) -> int:
        if type not in SOURCE_TYPES:
            raise ValueError(f"unknown source type: {type!r}")
        if display_mode not in DISPLAY_MODES:
            raise ValueError(f"unknown display mode: {display_mode!r}")
        if not is_valid_shortcode(shortcode):
            raise ValueError(f"invalid shortcode: {shortcode!r}")
        if not is_valid_source_color(color):
            raise ValueError(f"invalid source color: {color!r}")
        if not is_valid_feed_priority(feed_priority):
            raise ValueError(f"invalid feed priority: {feed_priority!r}")
        if include_in_feed is None:
            # Historical default: filtered sources (work calendars) feed
            # the ICS subscription, fully displayed ones do not.
            include_in_feed = display_mode == "filtered"
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO sources"
                " (type, name, config, enabled, display_mode, shortcode, color,"
                " include_in_feed, feed_priority)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    type,
                    name,
                    json.dumps(config),
                    int(enabled),
                    display_mode,
                    shortcode,
                    color,
                    int(include_in_feed),
                    feed_priority,
                ),
            )
            return int(cursor.lastrowid or 0)

    def list_sources(self) -> list[Source]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM sources ORDER BY id").fetchall()
        return [_row_to_source(row) for row in rows]

    def get_source(self, source_id: int) -> Source | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
        return _row_to_source(row) if row else None

    def update_source(
        self,
        source_id: int,
        *,
        name: str | None = None,
        config: dict | None = None,
        enabled: bool | None = None,
        display_mode: str | None = None,
        shortcode: str | None = None,
        color: str | None = None,
        include_in_feed: bool | None = None,
        feed_priority: int | None = None,
    ) -> bool:
        """Partially update a source; returns False if it does not exist."""
        if display_mode is not None and display_mode not in DISPLAY_MODES:
            raise ValueError(f"unknown display mode: {display_mode!r}")
        if shortcode is not None and not is_valid_shortcode(shortcode):
            raise ValueError(f"invalid shortcode: {shortcode!r}")
        if color is not None and not is_valid_source_color(color):
            raise ValueError(f"invalid source color: {color!r}")
        if feed_priority is not None and not is_valid_feed_priority(feed_priority):
            raise ValueError(f"invalid feed priority: {feed_priority!r}")
        assignments: list[str] = []
        values: list = []
        if name is not None:
            assignments.append("name = ?")
            values.append(name)
        if config is not None:
            assignments.append("config = ?")
            values.append(json.dumps(config))
        if enabled is not None:
            assignments.append("enabled = ?")
            values.append(int(enabled))
        if display_mode is not None:
            assignments.append("display_mode = ?")
            values.append(display_mode)
        if shortcode is not None:
            assignments.append("shortcode = ?")
            values.append(shortcode)
        if color is not None:
            assignments.append("color = ?")
            values.append(color)
        if include_in_feed is not None:
            assignments.append("include_in_feed = ?")
            values.append(int(include_in_feed))
        if feed_priority is not None:
            assignments.append("feed_priority = ?")
            values.append(feed_priority)
        if not assignments:
            return self.get_source(source_id) is not None
        with self._connect() as conn:
            # The f-string only splices column names from the literals
            # above — every value goes through a ? placeholder, so this
            # is not an injection surface.
            cursor = conn.execute(
                f"UPDATE sources SET {', '.join(assignments)} WHERE id = ?",
                (*values, source_id),
            )
            return cursor.rowcount > 0

    def delete_source(self, source_id: int) -> bool:
        """Delete a source and (via FK cascade) all its events."""
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))
            return cursor.rowcount > 0

    def count_events_by_source(self) -> dict[int, int]:
        """Stored event count per source id (0 for sources without events)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT s.id AS id, COUNT(e.id) AS n"
                " FROM sources s LEFT JOIN events e ON e.source_id = s.id"
                " GROUP BY s.id"
            ).fetchall()
        return {row["id"]: row["n"] for row in rows}

    def update_sync_status(
        self, source_id: int, *, synced_at: datetime, error: str | None
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE sources SET last_sync_at = ?, last_sync_error = ? WHERE id = ?",
                (synced_at.astimezone(UTC).isoformat(), error, source_id),
            )

    # -- settings --------------------------------------------------------

    def get_setting(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def delete_setting(self, key: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))

    # -- day tags --------------------------------------------------------

    def set_day_tags(self, day: date, emojis: list[str]) -> list[str]:
        """Replace the tags of one day with the given emoji list.

        Only whitelisted emojis (TAG_OPTIONS) are accepted, duplicates are
        collapsed (first occurrence wins) and at most MAX_TAGS_PER_DAY tags
        are allowed. Returns the stored list. Raises UnknownTagError or
        TagLimitError on invalid input — before anything is written. This is
        the single place that enforces these rules; callers (the API layer)
        only translate the exception types into HTTP responses.
        """
        deduped = list(dict.fromkeys(emojis))
        for emoji in deduped:
            if emoji not in _ALLOWED_TAG_EMOJIS:
                raise UnknownTagError(f"emoji not in whitelist: {emoji!r}")
        if len(deduped) > MAX_TAGS_PER_DAY:
            raise TagLimitError(f"at most {MAX_TAGS_PER_DAY} tags per day")
        day_iso = day.isoformat()
        with self._connect() as conn:
            conn.execute("DELETE FROM day_tags WHERE date = ?", (day_iso,))
            conn.executemany(
                "INSERT INTO day_tags (date, position, emoji) VALUES (?, ?, ?)",
                [(day_iso, position, emoji) for position, emoji in enumerate(deduped)],
            )
        return deduped

    def get_day_tags(self, from_date: date, to_date: date) -> dict[str, list[str]]:
        """Tags per ISO date for [from_date, to_date] (inclusive), in set order.

        Only days that actually have tags appear in the result.
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT date, emoji FROM day_tags WHERE date >= ? AND date <= ?"
                " ORDER BY date, position",
                (from_date.isoformat(), to_date.isoformat()),
            ).fetchall()
        result: dict[str, list[str]] = {}
        for row in rows:
            result.setdefault(row["date"], []).append(row["emoji"])
        return result

    # -- photos (slideshow) ----------------------------------------------

    def replace_photos(self, photos: list[tuple[str, float, str]]) -> int:
        """Replace the media index with the given (path, mtime, kind) triples.

        ``kind`` is ``"image"`` or ``"video"`` (see slideshow.MEDIA_KINDS).
        It is stored as its own column rather than derived from the file
        extension at query time: the rotation has to filter by kind in SQL
        (videos are only served when the admin switched them on), and a
        LIKE-chain over the extension whitelist would duplicate that list
        in SQL and defeat any index. The kind is decided exactly once, by
        the same whitelist that admitted the file during the scan.

        Called after a filesystem scan. The index is RECONCILED against the
        scan result in a single transaction, not rebuilt: a path already
        known keeps its row, a new one is inserted, a vanished one is
        deleted. Returns the number of rows stored. Duplicate paths within
        one scan are collapsed on the way in.

        KEEPING THE ROW KEEPS THE ID, AND THE ID IS WHAT THE KIOSK HOLDS.
        Until 2026-11-17 this method deleted every row and inserted the lot
        again, so AUTOINCREMENT handed out 54,627 brand-new ids on each of
        the hourly scans. The browser carries the id of the picture on
        screen for the length of a slide plus however long the control
        icons stay up, and rotating or flagging it posts that id back - so
        for about half a minute after every scan each of those taps hit a
        404. Roland saw it on 2026-11-17: the rebuild ran at 16:59:38 and
        his tap on the trash came back "Vormerken fehlgeschlagen". Note
        what AUTOINCREMENT bought us in the meantime: reissued ids were
        always ABOVE every id ever handed out, so a stale tap failed
        loudly instead of silently flagging some other family photo.

        KEEPING THE ROW ALSO KEEPS ``shown``, which is the whole point of
        the shuffle bag. Until 2026-10-30 the rebuild hard-coded
        ``shown = 0``, so the "every photo once before any repeat" promise
        only ever covered a single hour - about 120 pictures (measured on
        the Pi at the time: 29 of 53,460 marked shown, against a full pass
        of some 18 days of continuous running). That used to need an
        explicit carry-over by path; with the row surviving, it simply
        falls out of the upsert, which deliberately leaves ``shown``
        alone. A new file still enters at ``shown = 0`` and joins the cycle
        already under way, and a file that vanished and came back is a new
        row - due again, and with a new id.

        ``photo_flags`` stays keyed by PATH all the same: a path is the
        durable identity of a picture, an id only the identity of a row.
        """
        with self._connect() as conn:
            # A temp table rather than a NOT IN over 50k bound parameters.
            conn.execute(
                "CREATE TEMP TABLE incoming"
                " (path TEXT PRIMARY KEY, mtime REAL NOT NULL, kind TEXT NOT NULL)"
            )
            try:
                conn.executemany(
                    "INSERT OR REPLACE INTO incoming (path, mtime, kind)"
                    " VALUES (?, ?, ?)",
                    photos,
                )
                conn.execute(
                    "DELETE FROM photos WHERE path NOT IN (SELECT path FROM incoming)"
                )
                # "WHERE true" is not decoration: SQLite cannot otherwise tell
                # an upsert clause from a join constraint after a SELECT.
                conn.execute(
                    "INSERT INTO photos (path, mtime, kind, shown)"
                    " SELECT path, mtime, kind, 0 FROM incoming WHERE true"
                    " ON CONFLICT(path) DO UPDATE SET"
                    " mtime = excluded.mtime, kind = excluded.kind"
                )
                row = conn.execute("SELECT COUNT(*) AS n FROM photos").fetchone()
            finally:
                conn.execute("DROP TABLE incoming")
        return int(row["n"])

    def list_photo_entries(self) -> list[tuple[str, float, str]]:
        """Every indexed medium as a (path, mtime, kind) triple.

        Used by the scan to carry entries of *currently unavailable*
        directories over into the rebuilt index (see slideshow._scan_sync):
        an unmounted share must not silently shrink the index.
        """
        with self._connect() as conn:
            rows = conn.execute("SELECT path, mtime, kind FROM photos").fetchall()
        return [(row["path"], float(row["mtime"]), row["kind"]) for row in rows]

    def count_photos(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM photos").fetchone()
        return int(row["n"])

    def get_photo_path(self, photo_id: int) -> str | None:
        """The stored filesystem path for a photo id, or None if unknown."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT path FROM photos WHERE id = ?", (photo_id,)
            ).fetchone()
        return row["path"] if row else None

    def delete_photo(self, photo_id: int) -> None:
        """Drop a single photo from the index (e.g. its file vanished)."""
        with self._connect() as conn:
            conn.execute("DELETE FROM photos WHERE id = ?", (photo_id,))

    def pick_next_photo(
        self,
        rng_random: Callable[[], float] | None = None,
        kinds: Sequence[str] = ("image", "video"),
    ) -> dict | None:
        """Pick a random not-yet-shown medium, mark it shown, return it.

        Rotation with memory: only rows with ``shown = 0`` are eligible.
        When none are left the rotation state is reset and a pick is retried
        once — one full pass before any repeats, surviving restarts because
        the state lives in the DB.

        ``kinds`` restricts both the pick *and* the reset to the currently
        eligible media kinds. That is what keeps the rotation correct while
        videos are switched off: the ineligible rows are simply invisible,
        so "everything has been shown" is decided over the images alone and
        the cycle never stalls waiting for a video that can never be picked.
        Resetting only the eligible kinds also means switching videos back on
        does not replay the images that were just shown.

        A photo marked for deletion is invisible in exactly the same sense
        (see ``_PENDING_DELETE_EXCLUSION``): it is excluded from the pick and
        from the reset. Excluding it only from the pick would be the same bug
        the ``kinds`` filter avoids — the reset would keep clearing rows that
        can never be chosen, and with nothing but marked photos left the
        rotation would spin instead of answering "nothing to show".

        ``rng_random`` is an injectable ``random.random``-style callable
        (returns a float in [0, 1)) so tests get deterministic ordering;
        production passes ``None`` and SQLite's own ``RANDOM()`` is used.
        Returns ``{"id", "name", "path", "kind"}`` (name = basename for
        display, path = stored filesystem path for server-side metadata
        lookups — the API layer must never expose it) or None when no
        eligible medium is indexed.
        """
        if not kinds:
            return None
        with self._connect() as conn:
            row = self._pick_unshown(conn, rng_random, kinds)
            if row is None:
                placeholders = ",".join("?" for _ in kinds)
                conn.execute(
                    f"UPDATE photos SET shown = 0 WHERE kind IN ({placeholders})"
                    f"{_PENDING_DELETE_EXCLUSION}",
                    tuple(kinds),
                )
                row = self._pick_unshown(conn, rng_random, kinds)
            if row is None:
                return None
            conn.execute("UPDATE photos SET shown = 1 WHERE id = ?", (row["id"],))
            return {
                "id": row["id"],
                "name": Path(row["path"]).name,
                "path": row["path"],
                "kind": row["kind"],
            }

    @staticmethod
    def _pick_unshown(
        conn: sqlite3.Connection,
        rng_random: Callable[[], float] | None,
        kinds: Sequence[str],
    ) -> sqlite3.Row | None:
        """One random unshown row of an eligible kind, or None if all shown.

        Photos marked for deletion are skipped — Roland must not keep seeing
        the picture he just asked to get rid of.
        """
        placeholders = ",".join("?" for _ in kinds)
        where = (
            f"WHERE shown = 0 AND kind IN ({placeholders})"
            f"{_PENDING_DELETE_EXCLUSION}"
        )
        params = tuple(kinds)
        if rng_random is None:
            return conn.execute(
                f"SELECT id, path, kind FROM photos {where} ORDER BY RANDOM() LIMIT 1",
                params,
            ).fetchone()
        rows = conn.execute(
            f"SELECT id, path, kind FROM photos {where} ORDER BY id", params
        ).fetchall()
        if not rows:
            return None
        return rows[int(rng_random() * len(rows)) % len(rows)]

    # -- photo flags (display rotation / delete requests) ------------------
    #
    # WHY A SEPARATE TABLE AND NOT TWO MORE COLUMNS ON ``photos``:
    # ``replace_photos`` rebuilds the whole index with ``DELETE FROM photos``
    # after every scan (hourly, plus every admin save). Anything stored in
    # that table is gone an hour later unless the rebuild carries it over by
    # hand — which is what a rotation Roland dialled in or a deletion he
    # requested must survive, and what the ``shown`` state needs too (see
    # ``replace_photos``). Flags get their own table rather than two more
    # columns, so that neither the scan nor the rotation has to know of them.
    #
    # The key is therefore the PATH, not the photos.id: the id is reassigned
    # on every rescan (AUTOINCREMENT over a freshly emptied table), while the
    # path is what identifies the same file across scans. Flags survive every
    # scan without ``replace_photos`` having to know they exist.
    #
    # Rows that carry neither a rotation nor a delete request are meaningless
    # and are deleted rather than kept as zero rows, so the table stays as
    # small as the handful of photos actually flagged.

    def get_photo_rotation(self, path: str) -> int:
        """The stored display rotation for a path (0/90/180/270; 0 if none)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT rotation FROM photo_flags WHERE path = ?", (path,)
            ).fetchone()
        return normalize_rotation(row["rotation"]) if row else 0

    def set_photo_rotation(self, path: str, rotation: int) -> int:
        """Store the display rotation for a path; returns the stored value.

        ``rotation`` is normalized to a quarter turn (anything else becomes
        0). Setting 0 drops the row unless it still carries a delete request.
        """
        value = normalize_rotation(rotation)
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            if value == 0:
                conn.execute(
                    "DELETE FROM photo_flags WHERE path = ?"
                    " AND delete_requested_at IS NULL",
                    (path,),
                )
                conn.execute(
                    "UPDATE photo_flags SET rotation = 0, updated_at = ?"
                    " WHERE path = ?",
                    (now, path),
                )
            else:
                conn.execute(
                    "INSERT INTO photo_flags (path, rotation, updated_at)"
                    " VALUES (?, ?, ?)"
                    " ON CONFLICT(path) DO UPDATE SET rotation = excluded.rotation,"
                    " updated_at = excluded.updated_at",
                    (path, value, now),
                )
        return value

    def mark_photo_for_deletion(self, path: str) -> str:
        """Flag a path for deletion; returns the request timestamp (UTC ISO).

        Idempotent: marking an already marked photo keeps the ORIGINAL
        timestamp, so the admin list stays ordered by when Roland first
        asked — a second tap on the same picture must not move it.
        """
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO photo_flags (path, rotation, delete_requested_at,"
                " updated_at) VALUES (?, 0, ?, ?)"
                " ON CONFLICT(path) DO UPDATE SET delete_requested_at ="
                " COALESCE(photo_flags.delete_requested_at,"
                " excluded.delete_requested_at), updated_at = excluded.updated_at",
                (path, now, now),
            )
            row = conn.execute(
                "SELECT delete_requested_at FROM photo_flags WHERE path = ?", (path,)
            ).fetchone()
        return row["delete_requested_at"]

    def photo_delete_requested_at(self, path: str) -> str | None:
        """When this path was marked for deletion, or None if it is not.

        The authority behind the final deletion: nothing is unlinked for a
        path this returns None for.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT delete_requested_at FROM photo_flags WHERE path = ?", (path,)
            ).fetchone()
        return row["delete_requested_at"] if row else None

    def unmark_photo_for_deletion(self, path: str) -> None:
        """Withdraw a deletion request, keeping any rotation that was set."""
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            conn.execute(
                "UPDATE photo_flags SET delete_requested_at = NULL, updated_at = ?"
                " WHERE path = ?",
                (now, path),
            )
            conn.execute(
                "DELETE FROM photo_flags WHERE path = ? AND rotation = 0"
                " AND delete_requested_at IS NULL",
                (path,),
            )

    def clear_photo_flags(self, path: str) -> None:
        """Drop the whole flag row for a path (file deleted, or orphaned)."""
        with self._connect() as conn:
            conn.execute("DELETE FROM photo_flags WHERE path = ?", (path,))

    def list_photo_flags(self) -> list[dict]:
        """Every flag row joined to the index, ordered by request time.

        Each entry is ``{path, rotation, delete_requested_at, photo_id,
        kind}``; ``photo_id``/``kind`` are None when the path is no longer in
        the index (an orphan — the file was deleted or unconfigured since).
        Serves both the admin's pending-delete list and the orphan sweep, so
        one query answers both questions.
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT f.path, f.rotation, f.delete_requested_at,"
                " p.id AS photo_id, p.kind AS kind"
                " FROM photo_flags f LEFT JOIN photos p ON p.path = f.path"
                " ORDER BY f.delete_requested_at, f.path"
            ).fetchall()
        return [
            {
                "path": row["path"],
                "rotation": normalize_rotation(row["rotation"]),
                "delete_requested_at": row["delete_requested_at"],
                "photo_id": row["photo_id"],
                "kind": row["kind"],
            }
            for row in rows
        ]

    # -- events ----------------------------------------------------------

    def sync_events(
        self,
        source_id: int,
        events: list[CalendarEvent],
        window_start: datetime,
        window_end: datetime,
        *,
        synced_at: datetime,
    ) -> list[EventChange]:
        """Upsert the fetched events, delete vanished ones, return the diff.

        ``events`` is the complete fetch result for [window_start, window_end);
        stored events of this source starting inside the window that are not in
        the result set were deleted upstream and are removed here too. Events
        outside the window are left alone.

        The returned diff (against the CURRENT database state, computed from the
        rows and events already in hand — no extra query) drives the change log:
        - ``added``: a fetched event whose key (uid|start) was not stored before.
        - ``removed``: a stored, in-window event no longer present upstream.
        - ``updated``: a still-present event whose title/end/all_day/location
          changed. A pure time shift is not an update — it changes the key and
          thus shows as removed(old)+added(new). When nothing changed the diff
          is empty (no change-log noise); a first sync against an already
          populated DB (e.g. right after a redeploy) therefore logs nothing.

        The detail fields (description, organizer, attendees) are persisted but
        deliberately do NOT count as a change here: virtually every Google event
        carries an organizer, so the single sync that introduced the columns
        would have logged one "updated" entry per existing appointment and
        pushed the real four weeks of history out of the capped log. The change
        log stays on the appointment-level facts (title, time, place); the
        mirror sync compares the details itself and logs the copies it rewrites.
        """
        fetched_keys = {(event.uid, _encode_moment(event.start)) for event in events}
        synced_at_raw = synced_at.astimezone(UTC).isoformat()
        changes: list[EventChange] = []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, uid, title, start, end, all_day, location"
                " FROM events WHERE source_id = ?",
                (source_id,),
            ).fetchall()
            existing = {(row["uid"], row["start"]): row for row in rows}
            stale_ids = []
            for row in rows:
                if (row["uid"], row["start"]) in fetched_keys:
                    continue
                if (
                    window_start
                    <= as_local_datetime(
                        _decode_moment(row["start"], bool(row["all_day"]))
                    )
                    < window_end
                ):
                    stale_ids.append(row["id"])
                    changes.append(
                        EventChange("removed", row["title"], row["start"])
                    )
            for event in events:
                encoded_start = _encode_moment(event.start)
                row = existing.get((event.uid, encoded_start))
                if row is None:
                    changes.append(EventChange("added", event.title, encoded_start))
                elif (
                    row["title"] != event.title
                    or row["end"] != _encode_moment(event.end)
                    or bool(row["all_day"]) != event.all_day
                    or row["location"] != event.location
                ):
                    changes.append(EventChange("updated", event.title, encoded_start))
            if stale_ids:
                conn.executemany(
                    "DELETE FROM events WHERE id = ?", [(item,) for item in stale_ids]
                )
            conn.executemany(
                "INSERT INTO events"
                " (source_id, uid, title, start, end, all_day, location,"
                " description, organizer, attendees, last_synced)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (source_id, uid, start) DO UPDATE SET"
                " title = excluded.title, end = excluded.end,"
                " all_day = excluded.all_day, location = excluded.location,"
                " description = excluded.description,"
                " organizer = excluded.organizer, attendees = excluded.attendees,"
                " last_synced = excluded.last_synced",
                [
                    (
                        source_id,
                        event.uid,
                        event.title,
                        _encode_moment(event.start),
                        _encode_moment(event.end),
                        int(event.all_day),
                        event.location,
                        event.description,
                        event.organizer,
                        event.attendees,
                        synced_at_raw,
                    )
                    for event in events
                ],
            )
        return changes

    # -- audit log (Änderungsprotokoll) ----------------------------------

    def add_audit_entries(self, entries: list[AuditEntry]) -> None:
        """Append change-log entries in one batch (no-op on an empty list)."""
        if not entries:
            return
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO audit_log"
                " (ts, direction, scope, action, title, event_start, details)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        entry.ts,
                        entry.direction,
                        entry.scope,
                        entry.action,
                        entry.title,
                        entry.event_start,
                        entry.details,
                    )
                    for entry in entries
                ],
            )

    def get_audit_entries(self, since_ts: str, *, limit: int = 1000) -> list[AuditEntry]:
        """Change-log entries with ``ts >= since_ts``, newest first, capped.

        ``ts`` is an ISO-8601 UTC string; all entries are written in the same
        UTC format, so the lexicographic comparison matches chronological order.
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT ts, direction, scope, action, title, event_start, details"
                " FROM audit_log WHERE ts >= ? ORDER BY ts DESC, id DESC LIMIT ?",
                (since_ts, limit),
            ).fetchall()
        return [_row_to_audit_entry(row) for row in rows]

    def prune_audit_log(self, before_ts: str) -> int:
        """Delete change-log entries older than ``before_ts``; return the count."""
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM audit_log WHERE ts < ?", (before_ts,))
            return cursor.rowcount

    def get_events(self, range_start: datetime, range_end: datetime) -> list[StoredEvent]:
        """All stored events of enabled sources overlapping [range_start, range_end).

        Sorted by start. Events of disabled sources stay in the database
        (a re-enabled source's history is not lost) but never surface here —
        this is the single choke point behind both /api/events and the ICS
        feed, so disabling a source hides it from both consistently.

        Range filtering happens in Python, not in SQL: the start/end
        columns mix UTC ISO datetimes (timed events) with plain ISO dates
        (all-day events), so a lexicographic SQL comparison would be wrong
        across the two encodings. The table is tiny (one household).
        The enabled filter has no such issue and is applied in SQL.
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT e.*, s.name AS source_name, s.display_mode AS source_display_mode,"
                " s.shortcode AS source_shortcode, s.color AS source_color,"
                " s.include_in_feed AS source_include_in_feed,"
                " s.feed_priority AS source_feed_priority"
                " FROM events e JOIN sources s ON s.id = e.source_id"
                " WHERE s.enabled = 1"
            ).fetchall()
        result = []
        for row in rows:
            event = _row_to_event(row)
            if (
                as_local_datetime(event.start) < range_end
                and as_local_datetime(event.end) > range_start
            ):
                result.append(
                    StoredEvent(
                        source_id=row["source_id"],
                        source_name=row["source_name"],
                        display_mode=row["source_display_mode"],
                        event=event,
                        shortcode=row["source_shortcode"],
                        color=row["source_color"],
                        include_in_feed=bool(row["source_include_in_feed"]),
                        feed_priority=row["source_feed_priority"],
                    )
                )
        result.sort(key=lambda item: as_local_datetime(item.event.start))
        return result

    # -- busy blocks (one-way "Busy MV" sync into Xalt) ------------------

    def list_busy_blocks(self) -> list[BusyBlock]:
        """All persisted busy-block mappings (source_key → Google event id)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT source_key, google_event_id, start, end, all_day"
                " FROM busy_blocks ORDER BY source_key"
            ).fetchall()
        return [_row_to_busy_block(row) for row in rows]

    def upsert_busy_block(self, block: BusyBlock, *, updated_at: datetime) -> None:
        """Insert or update the mapping for one source key."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO busy_blocks"
                " (source_key, google_event_id, start, end, all_day, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (source_key) DO UPDATE SET"
                " google_event_id = excluded.google_event_id,"
                " start = excluded.start, end = excluded.end,"
                " all_day = excluded.all_day, updated_at = excluded.updated_at",
                (
                    block.source_key,
                    block.google_event_id,
                    _encode_moment(block.start),
                    _encode_moment(block.end),
                    int(block.all_day),
                    updated_at.astimezone(UTC).isoformat(),
                ),
            )

    def delete_busy_block(self, source_key: str) -> None:
        """Drop the mapping for one source key (the block was deleted upstream)."""
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM busy_blocks WHERE source_key = ?", (source_key,)
            )

    def count_busy_blocks(self) -> int:
        """Number of active busy-block mappings (for the admin status view)."""
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM busy_blocks").fetchone()
        return int(row["n"])

    def clear_busy_blocks(self) -> None:
        """Drop ALL busy-block mappings (a deliberate local state reset).

        Used when the write token is disconnected: the Google-side "Busy MV"
        blocks are intentionally left in place (see delete_google_write_token
        in app.admin), but the local mapping must not survive an account
        switch — otherwise a later reconnect could patch/delete google_event_ids
        that now belong to a different Google account's calendar.
        """
        with self._connect() as conn:
            conn.execute("DELETE FROM busy_blocks")

    # -- mirror events (one-way mirror into a CalDAV calendar) -----------

    def list_mirror_events(self) -> list[MirrorEvent]:
        """All persisted mirror mappings (source_key → CalDAV resource)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT source_key, resource_url, etag, start, end, all_day,"
                " title, location, description, organizer, attendees"
                " FROM mirror_events ORDER BY source_key"
            ).fetchall()
        return [_row_to_mirror_event(row) for row in rows]

    def upsert_mirror_event(self, entry: MirrorEvent, *, updated_at: datetime) -> None:
        """Insert or update the mapping for one source key."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO mirror_events"
                " (source_key, resource_url, etag, start, end, all_day,"
                " title, location, description, organizer, attendees, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (source_key) DO UPDATE SET"
                " resource_url = excluded.resource_url, etag = excluded.etag,"
                " start = excluded.start, end = excluded.end,"
                " all_day = excluded.all_day, title = excluded.title,"
                " location = excluded.location,"
                " description = excluded.description,"
                " organizer = excluded.organizer, attendees = excluded.attendees,"
                " updated_at = excluded.updated_at",
                (
                    entry.source_key,
                    entry.resource_url,
                    entry.etag,
                    _encode_moment(entry.start),
                    _encode_moment(entry.end),
                    int(entry.all_day),
                    entry.title,
                    entry.location,
                    entry.description,
                    entry.organizer,
                    entry.attendees,
                    updated_at.astimezone(UTC).isoformat(),
                ),
            )

    def delete_mirror_event(self, source_key: str) -> None:
        """Drop the mapping for one source key (the copy was deleted)."""
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM mirror_events WHERE source_key = ?", (source_key,)
            )

    def count_mirror_events(self) -> int:
        """Number of active mirror mappings (for the admin status view)."""
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM mirror_events").fetchone()
        return int(row["n"])

    def clear_mirror_events(self) -> None:
        """Drop ALL mirror mappings (a deliberate local state reset).

        Used when the mirror target changes: the resource URLs of the old
        mapping point into a different calendar collection, so reconciliation
        must start from an empty mapping rather than risk deleting resources
        by a URL that no longer belongs to the configured target.
        """
        with self._connect() as conn:
            conn.execute("DELETE FROM mirror_events")

    # -- groundwater (GKD Bayern monitoring stations) ---------------------

    def replace_groundwater_stations(self, stations: list[GroundwaterStation]) -> int:
        """Replace the station list wholesale; returns the number of rows stored.

        PROTECTION RULE (same lesson as the photo index in Etappe 31 and the
        mirror sync in Etappe 41b): an EMPTY list never touches the table. A
        failed or empty scrape must leave the last known-good stations in
        place rather than blanking the map — availability, not emptiness, is
        the criterion. Deliberately silent here (returns 0); the caller knows
        why the list is empty and logs the warning.

        The readings table is NOT touched: the history behind a station is
        expensive to rebuild and must survive every daily refresh.
        Duplicate numbers in the input collapse (last one wins) — the number
        is the identity, never the position (an upper and a deep station can
        share the exact same coordinates).
        """
        if not stations:
            return 0
        updated_at = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            conn.execute("DELETE FROM groundwater_stations")
            conn.executemany(
                "INSERT INTO groundwater_stations"
                " (number, name, lat, lon, aquifer, tier, level_m_nn, depth_m,"
                " measured_at, uri, situation, situation_class, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (number) DO UPDATE SET"
                " name = excluded.name, lat = excluded.lat, lon = excluded.lon,"
                " aquifer = excluded.aquifer, tier = excluded.tier,"
                " level_m_nn = excluded.level_m_nn, depth_m = excluded.depth_m,"
                " measured_at = excluded.measured_at, uri = excluded.uri,"
                " situation = excluded.situation,"
                " situation_class = excluded.situation_class,"
                " updated_at = excluded.updated_at",
                [
                    (
                        item.number,
                        item.name,
                        item.lat,
                        item.lon,
                        item.aquifer,
                        item.tier,
                        item.level_m_nn,
                        item.depth_m,
                        item.measured_at,
                        item.uri,
                        item.situation,
                        item.situation_class,
                        updated_at,
                    )
                    for item in stations
                ],
            )
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM groundwater_stations"
            ).fetchone()
        return int(row["n"])

    def list_groundwater_stations(self) -> list[GroundwaterStation]:
        """Every stored monitoring station, ordered by number."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM groundwater_stations ORDER BY number"
            ).fetchall()
        return [_row_to_groundwater_station(row) for row in rows]

    def get_groundwater_station(self, number: str) -> GroundwaterStation | None:
        """One station by its number, or None when it is unknown."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM groundwater_stations WHERE number = ?", (number,)
            ).fetchone()
        return _row_to_groundwater_station(row) if row else None

    def count_groundwater_stations(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM groundwater_stations"
            ).fetchone()
        return int(row["n"])

    def add_groundwater_readings(self, rows: list[tuple[str, str, float]]) -> int:
        """Add or replace daily levels given as ``(number, ISO day, m ü. NN)``.

        One transaction for the whole batch — the daily station refresh files
        a value for every one of the ~165 stations at once, and a connection
        per row would be absurd. The upsert on the (number, day) primary key
        is what makes BOTH filling paths (the scraped table page and the
        manually imported ZIP) idempotent: re-reading the same period can
        neither duplicate a row nor change one.
        """
        if not rows:
            return 0
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO groundwater_readings (number, day, level_m_nn)"
                " VALUES (?, ?, ?)"
                " ON CONFLICT (number, day) DO UPDATE SET"
                " level_m_nn = excluded.level_m_nn",
                rows,
            )
        return len(rows)

    def upsert_groundwater_readings(
        self, number: str, readings: list[tuple[str, float]]
    ) -> None:
        """Add or replace one station's daily levels (``[(ISO date, m ü. NN), …]``).

        Additive on purpose: the history is filled in per station and must not
        be lost when a later import covers a shorter period.
        """
        self.add_groundwater_readings([(number, day, level) for day, level in readings])

    def count_groundwater_readings(self) -> int:
        """Total number of stored daily readings (all stations)."""
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM groundwater_readings").fetchone()
        return int(row["n"])

    def groundwater_reading_coverage(self) -> dict[str, ReadingCoverage]:
        """Per station: how many readings it has and which period they span.

        One grouped query for all stations — the backfill has to make this
        decision for ~165 stations on every run, and a query per station
        would turn that into a needless storm of round trips.
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT number, COUNT(*) AS n, MIN(day) AS oldest, MAX(day) AS newest"
                " FROM groundwater_readings GROUP BY number"
            ).fetchall()
        return {
            row["number"]: ReadingCoverage(int(row["n"]), row["oldest"], row["newest"])
            for row in rows
        }

    def list_groundwater_readings(self, number: str) -> list[tuple[str, float]]:
        """One station's daily levels as ``[(ISO date, m ü. NN), …]``, oldest first.

        ``day`` is an ISO date, so the lexicographic sort is chronological
        (same trick as the audit log's ``ts``).
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT day, level_m_nn FROM groundwater_readings"
                " WHERE number = ? ORDER BY day",
                (number,),
            ).fetchall()
        return [(row["day"], float(row["level_m_nn"])) for row in rows]

    def groundwater_readings_since(self, since_day: str) -> dict[str, list[float]]:
        """Every station's daily levels from ``since_day`` on: ``{number: [m ü. NN]}``.

        ONE grouped query for all stations, ordered by day (an ISO date, so
        the lexicographic sort is chronological). The sparkline endpoint
        draws ~165 curves at once; a query per station would turn opening
        the view into a storm of round trips — the same reasoning as
        ``groundwater_reading_coverage``.
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT number, level_m_nn FROM groundwater_readings"
                " WHERE day >= ? ORDER BY number, day",
                (since_day,),
            ).fetchall()
        series: dict[str, list[float]] = {}
        for row in rows:
            series.setdefault(row["number"], []).append(float(row["level_m_nn"]))
        return series

    # -- birthday blocks (yearly series in Xalt and/or MoreValue) ---------

    def list_birthday_blocks(self) -> list[BirthdayBlock]:
        """All persisted birthday mappings ((person, target) → remote object)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT person_key, target, remote_id, etag, start, title"
                " FROM birthday_blocks ORDER BY person_key, target"
            ).fetchall()
        return [_row_to_birthday_block(row) for row in rows]

    def upsert_birthday_block(
        self, block: BirthdayBlock, *, updated_at: datetime
    ) -> None:
        """Insert or update the mapping for one (person, target) pair."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO birthday_blocks"
                " (person_key, target, remote_id, etag, start, title, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (person_key, target) DO UPDATE SET"
                " remote_id = excluded.remote_id, etag = excluded.etag,"
                " start = excluded.start, title = excluded.title,"
                " updated_at = excluded.updated_at",
                (
                    block.person_key,
                    block.target,
                    block.remote_id,
                    block.etag,
                    block.start.isoformat(),
                    block.title,
                    updated_at.astimezone(UTC).isoformat(),
                ),
            )

    def delete_birthday_block(self, person_key: str, target: str) -> None:
        """Drop the mapping for one (person, target) pair."""
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM birthday_blocks WHERE person_key = ? AND target = ?",
                (person_key, target),
            )

    def count_birthday_blocks(self, target: str | None = None) -> int:
        """Number of birthday mappings, optionally for one target only."""
        with self._connect() as conn:
            if target is None:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM birthday_blocks"
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM birthday_blocks WHERE target = ?",
                    (target,),
                ).fetchone()
        return int(row["n"])

    def clear_birthday_blocks(self, target: str | None = None) -> None:
        """Drop birthday mappings (all, or one target's).

        Used when a target is switched off or repointed: the remote ids/URLs
        of the old mapping address a different calendar and must never drive a
        delete in the new one (same rationale as clear_mirror_events).
        """
        with self._connect() as conn:
            if target is None:
                conn.execute("DELETE FROM birthday_blocks")
            else:
                conn.execute(
                    "DELETE FROM birthday_blocks WHERE target = ?", (target,)
                )

    # --- darts tip assistant (app/darts_tips.py) -------------------------

    def upsert_darts_fixtures(self, matches: list[DartsMatch]) -> None:
        """Insert new matches; refresh only the schedule of known ones.

        A known match keeps its tip and its notification stamps — a moved
        session start must never cost an analysis that was already paid for.
        """
        if not matches:
            return
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO darts_matches"
                " (key, start, round_name, player1, player2, sets_to_win)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (key) DO UPDATE SET start = excluded.start,"
                " round_name = excluded.round_name, sets_to_win = excluded.sets_to_win",
                [
                    (
                        m.key,
                        m.start.astimezone(UTC).isoformat(),
                        m.round_name,
                        m.player1,
                        m.player2,
                        m.sets_to_win,
                    )
                    for m in matches
                ],
            )

    def get_darts_matches(self, since: datetime, until: datetime) -> list[DartsMatch]:
        """Matches whose session starts in [since, until), earliest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM darts_matches WHERE start >= ? AND start < ? ORDER BY start, key",
                (since.astimezone(UTC).isoformat(), until.astimezone(UTC).isoformat()),
            ).fetchall()
        return [_darts_match_from_row(row) for row in rows]

    def set_darts_tip(
        self, key: str, tip_p1: int, tip_p2: int, summary: str, analysed_at: datetime
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE darts_matches SET tip_p1 = ?, tip_p2 = ?, summary = ?,"
                " analysed_at = ? WHERE key = ?",
                (tip_p1, tip_p2, summary, analysed_at.astimezone(UTC).isoformat(), key),
            )

    def mark_darts_matches(self, column: str, keys: list[str], at: datetime) -> None:
        """Stamp ``notified_at`` or ``reminded_at`` on the given matches."""
        if column not in ("notified_at", "reminded_at"):
            raise ValueError(f"unknown darts column {column!r}")
        with self._connect() as conn:
            conn.executemany(
                f"UPDATE darts_matches SET {column} = ? WHERE key = ?",  # allow-listed
                [(at.astimezone(UTC).isoformat(), key) for key in keys],
            )


def _row_to_audit_entry(row: sqlite3.Row) -> AuditEntry:
    return AuditEntry(
        ts=row["ts"],
        direction=row["direction"],
        scope=row["scope"],
        action=row["action"],
        title=row["title"],
        event_start=row["event_start"],
        details=row["details"],
    )


def _row_to_mirror_event(row: sqlite3.Row) -> MirrorEvent:
    all_day = bool(row["all_day"])
    return MirrorEvent(
        source_key=row["source_key"],
        resource_url=row["resource_url"],
        etag=row["etag"],
        start=_decode_moment(row["start"], all_day),
        end=_decode_moment(row["end"], all_day),
        all_day=all_day,
        title=row["title"],
        location=row["location"],
        description=row["description"],
        organizer=row["organizer"],
        attendees=row["attendees"],
    )


def _row_to_groundwater_station(row: sqlite3.Row) -> GroundwaterStation:
    return GroundwaterStation(
        number=row["number"],
        name=row["name"],
        lat=float(row["lat"]),
        lon=float(row["lon"]),
        tier=row["tier"],
        aquifer=row["aquifer"],
        level_m_nn=row["level_m_nn"],
        depth_m=row["depth_m"],
        measured_at=row["measured_at"],
        uri=row["uri"],
        situation=row["situation"],
        situation_class=row["situation_class"],
    )


def _row_to_birthday_block(row: sqlite3.Row) -> BirthdayBlock:
    return BirthdayBlock(
        person_key=row["person_key"],
        target=row["target"],
        remote_id=row["remote_id"],
        start=date.fromisoformat(row["start"]),
        title=row["title"],
        etag=row["etag"],
    )


def _row_to_busy_block(row: sqlite3.Row) -> BusyBlock:
    all_day = bool(row["all_day"])
    return BusyBlock(
        source_key=row["source_key"],
        google_event_id=row["google_event_id"],
        start=_decode_moment(row["start"], all_day),
        end=_decode_moment(row["end"], all_day),
        all_day=all_day,
    )


# Unbounded cache (equivalent to lru_cache(maxsize=None)): there is
# exactly one DATA_DIR in production and one per test; a bounded cache
# could evict (and later recreate) a Storage that is still in use, which
# buys nothing and costs re-initialization.
@cache
def _storage_for(db_path: Path) -> Storage:
    return Storage(db_path)


def get_storage() -> Storage:
    """Storage for the current DATA_DIR (env is re-read so tests can vary it)."""
    return _storage_for(default_db_path())

def _optional_datetime(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _darts_match_from_row(row: sqlite3.Row) -> DartsMatch:
    return DartsMatch(
        key=row["key"],
        start=datetime.fromisoformat(row["start"]),
        round_name=row["round_name"],
        player1=row["player1"],
        player2=row["player2"],
        sets_to_win=row["sets_to_win"],
        tip_p1=row["tip_p1"],
        tip_p2=row["tip_p2"],
        summary=row["summary"],
        analysed_at=_optional_datetime(row["analysed_at"]),
        notified_at=_optional_datetime(row["notified_at"]),
        reminded_at=_optional_datetime(row["reminded_at"]),
    )
