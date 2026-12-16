"""Archive storage (spec 001): `data/index.db` + one folder per chat with `messages.db`.

Messages are stored as the raw API JSON keyed by message id — `INSERT OR IGNORE` makes every
write reentrant, and the resume cursors (`oldest`/`newest`) are derived from the data itself,
so there is no separate sync state that can desync after a crash. One transaction per page:
an interrupted run loses at most the in-flight page.
"""

import json
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

import structlog

from .messages import fold, message_text

log = structlog.get_logger()

# Only `/` (and NUL) are illegal in a Linux path component; `:`/`@` stay readable.
_UNSAFE_RE = re.compile(r"[/\x00]")


def chat_dir_name(thread_id: str) -> str:
    """Filesystem-safe folder name for a thread; the authoritative id lives in index.db."""
    return _UNSAFE_RE.sub("_", thread_id)


def message_version(message: dict[str, Any]) -> int:
    """Message version (ms epoch string); 0 when absent so any real version beats it."""
    try:
        return int(message.get("version") or 0)
    except TypeError, ValueError:
        return 0


def merge_dicts(old: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Shallow merge, one level deeper for dicts: live updates can be partial (`properties`)."""
    merged = dict(old)
    for key, value in patch.items():
        prev = merged.get(key)
        merged[key] = {**prev, **value} if isinstance(prev, dict) and isinstance(value, dict) else value
    return merged


def _connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    # WAL: readers don't block the writer, and a crash mid-transaction rolls back cleanly.
    db.execute("PRAGMA journal_mode=WAL")
    return db


def read_chats(data_dir: Path) -> Iterator[dict[str, Any]]:
    """Every indexed chat, read-only, one at a time.

    Not `Index.chats()`: that constructor creates the directory and the table, and a reader must
    never bring an archive into existence — nor block the writer. Raises OSError when there is no
    index and sqlite3.Error when it cannot be read; both mean "no archive" to the caller.

    Streamed, not a list: `raw` holds the whole conversation object, so materialising the table
    costs several times the file (67 MiB peak for a 12 MiB index) for rows the caller drops at once.
    """
    path = data_dir / "index.db"
    if not path.is_file():
        raise FileNotFoundError(path)
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        for r in db.execute(
            "SELECT id, label, topic, participants, raw, backfill_done, history_denied_at, last_fetch_at, dir"
            " FROM chats"
        ):
            yield {
                "id": r[0],
                "label": r[1],
                "topic": r[2],
                "participants": json.loads(r[3] or "[]"),
                "raw": json.loads(r[4] or "{}"),
                "backfill_done": bool(r[5]),
                "history_denied": bool(r[6]),
                "synced_at": r[7] or "",
                "dir": r[8] or "",
            }
    finally:
        db.close()


def read_meta(data_dir: Path) -> dict[str, str]:
    """The archiver's `meta` rows, read-only; `{}` for an index without the table.

    Same rule as `read_chats`: a reader never creates the archive. Raises OSError when there is no
    index and sqlite3.Error when it cannot be read.
    """
    path = data_dir / "index.db"
    if not path.is_file():
        raise FileNotFoundError(path)
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "meta" not in tables:
            return {}
        return {str(k): str(v) for k, v in db.execute("SELECT key, value FROM meta")}
    finally:
        db.close()


def find_chat_dir(data_dir: Path, thread_id: str) -> Path | None:
    """Folder of an indexed chat, read-only; None when the index does not know the thread.

    Same rule as `read_chats`: raises OSError without an index, sqlite3.Error when unreadable.
    """
    path = data_dir / "index.db"
    if not path.is_file():
        raise FileNotFoundError(path)
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        row = db.execute("SELECT dir FROM chats WHERE id = ?", (thread_id,)).fetchone()
    finally:
        db.close()
    return None if row is None else data_dir / (row[0] or chat_dir_name(thread_id))


def chat_label(data_dir: Path, thread_id: str) -> str:
    """The index's label for a chat, else its topic; "" when it has neither or does not know it.

    Same rule as `read_chats`: raises OSError without an index, sqlite3.Error when unreadable.
    """
    path = data_dir / "index.db"
    if not path.is_file():
        raise FileNotFoundError(path)
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        row = db.execute("SELECT label, topic FROM chats WHERE id = ?", (thread_id,)).fetchone()
    finally:
        db.close()
    return "" if row is None else str(row[0] or row[1] or "")


def open_untouched(path: Path) -> sqlite3.Connection:
    """`path` read-only, creating nothing beside it: a `mode=ro` open of a WAL database creates its -wal
    and -shm and, read-only, never removes them.

    Without a -wal every committed row is in the main file, read `immutable` (no sidecar, no lock): a
    writer checkpointing meanwhile can make the read fail with sqlite3.Error, which callers skip on. With
    one, its rows are only there: a plain read-only open, beside sidecars that already exist."""
    if Path(f"{path}-wal").exists():
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    return sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)


def chat_dirs(data_dir: Path) -> list[Path]:
    """Folder of every indexed chat, read-only and creating nothing; same errors as `read_chats`."""
    path = data_dir / "index.db"
    if not path.is_file():
        raise FileNotFoundError(path)
    db = open_untouched(path)
    try:
        rows = db.execute("SELECT id, dir FROM chats").fetchall()
    finally:
        db.close()
    return [data_dir / (d or chat_dir_name(i)) for i, d in rows]


# What `messages.message_names` reads; `content` only where it names people. A row that is not JSON
# reads as NULLs: json_extract would fail the whole page.
_NAME_FIELDS = """
SELECT r, json_extract(j, '$.messagetype'), json_extract(j, '$.from'), json_extract(j, '$.imdisplayname'),
    json_extract(j, '$.composetime'), json_extract(j, '$.originalarrivaltime'),
    CASE WHEN json_extract(j, '$.messagetype') = 'Event/Call'
        OR json_extract(j, '$.messagetype') LIKE 'ThreadActivity/%'
        THEN json_extract(j, '$.content') END
FROM (SELECT rowid AS r, CASE WHEN json_valid(raw) THEN raw END AS j FROM messages
    WHERE rowid > ? ORDER BY rowid LIMIT ?)
ORDER BY r
"""
_NAME_KEYS = ("messagetype", "from", "imdisplayname", "composetime", "originalarrivaltime", "content")


def name_fields(chat_dir: Path, page: int = 500) -> Iterator[list[dict[str, Any]]]:
    """The fields of every stored message `message_names` reads, a page at a time, read-only and
    creating nothing (`open_untouched`).

    Keyset pages by rowid, each its own short read: the archiver writes on, its WAL checkpoints."""
    path = chat_dir / "messages.db"
    if not path.is_file():
        raise FileNotFoundError(path)
    db = open_untouched(path)
    try:
        after = 0
        while True:
            rows = db.execute(_NAME_FIELDS, (after, page)).fetchall()
            if rows:
                yield [{k: v for k, v in zip(_NAME_KEYS, r[1:], strict=True) if v is not None} for r in rows]
            if len(rows) < page:
                return
            after = rows[-1][0]
    finally:
        db.close()


_COLS = "SELECT id, composetime, raw FROM messages"
# ponytail: unreachable in practice (the real archive's largest same-composetime group is 1); a bound,
# not a size.
_TIES_MAX = 200
_SKIP_PAGES = 5  # windows read past when every row of one is unreadable


def _row_message(raw: str) -> dict[str, Any] | None:
    """A stored row's message; None when it is not a JSON object."""
    try:
        message = json.loads(raw)
    except ValueError:
        return None
    return message if isinstance(message, dict) else None


def _parsed(chat_dir: Path, rows: list[Any]) -> list[dict[str, Any]]:
    """The readable messages of `rows`, oldest first, once each."""
    messages = []
    for msg_id, _, raw in sorted({r[0]: r for r in rows}.values(), key=lambda r: (r[1], r[0])):
        if (message := _row_message(raw)) is not None:
            messages.append(message)
        else:
            log.warning("archive_row_unreadable", chat_dir=str(chat_dir), msg_id=msg_id)
    return messages


def _with_ties(db: sqlite3.Connection, rows: list[Any]) -> list[Any]:
    """Messages sharing the far edge's time join the page: a cursor at that time would otherwise
    skip the ones left out."""
    if not rows:
        return rows
    ties = db.execute(f"{_COLS} WHERE composetime = ? ORDER BY id LIMIT ?", (rows[-1][1], _TIES_MAX))
    return [*rows, *ties]


class Page(NamedTuple):
    messages: list[dict[str, Any]]
    older: bool
    newer: bool
    cursor: str = ""  # an empty page with more beyond: where reading past unreadable windows stopped


def read_page(chat_dir: Path, limit: int, *, before: str = "", after: str = "", around: str = "") -> Page:
    """A page of messages oldest first, and whether older and newer ones exist.

    `before` ("" = the latest): the `limit` newest composed before it; `after`: the `limit` oldest
    composed after it; `around`: about `limit / 2` on each side, those at the anchor time on the
    newer side, a short side's share going to the other. Past _SKIP_PAGES unreadable windows the page
    is empty and `cursor` is the `before` (or `after`) to ask next.
    """
    path = chat_dir / "messages.db"
    if not path.is_file():
        raise FileNotFoundError(path)
    latest = not (before or after or around)
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)

    def older(cursor: str, size: int) -> list[Any]:
        return _with_ties(
            db,
            db.execute(
                f"{_COLS} WHERE composetime < ? ORDER BY composetime DESC, id DESC LIMIT ?", (cursor, size)
            ).fetchall(),
        )

    def newer(cursor: str, size: int, op: str) -> list[Any]:
        return _with_ties(
            db,
            db.execute(
                f"{_COLS} WHERE composetime {op} ? ORDER BY composetime, id LIMIT ?", (cursor, size)
            ).fetchall(),
        )

    try:
        for _ in range(_SKIP_PAGES):
            if around:
                n_up, n_down = (
                    db.execute(
                        f"SELECT COUNT(*) FROM (SELECT 1 FROM messages WHERE composetime {op} ? LIMIT ?)",
                        (around, limit),
                    ).fetchone()[0]
                    for op in ("<", ">=")
                )
                up = min(n_up, max(limit // 2, limit - n_down))
                rows = older(around, up) + newer(around, limit - up, ">=")
            elif after:
                rows = newer(after, limit, ">")
            else:
                rows = older(before or "\uffff", limit)
            if not rows:
                return Page([], False, False)
            first, last = min(r[1] for r in rows), max(r[1] for r in rows)
            has_older = bool(
                db.execute("SELECT 1 FROM messages WHERE composetime < ? LIMIT 1", (first,)).fetchone()
            )
            has_newer = bool(
                db.execute("SELECT 1 FROM messages WHERE composetime > ? LIMIT 1", (last,)).fetchone()
            )
            messages = _parsed(chat_dir, rows)
            # "Empty, but more" would have the page ask the same edge again: read past the bad window.
            if messages or around or not (has_newer if after else has_older):
                break
            if after:
                after = last
            else:
                before = first
    finally:
        db.close()
    # Newer than the latest: unreadable rows only.
    page = Page(messages, has_older, has_newer and not latest)
    if messages or around or not (page.newer if after else page.older):
        return page
    return page._replace(cursor=after or before)


def messages_by_id(chat_dir: Path, ids: list[str]) -> dict[str, dict[str, Any]]:
    """The archived messages among `ids`, by id, read-only; same errors as `read_page`."""
    path = chat_dir / "messages.db"
    if not path.is_file():
        raise FileNotFoundError(path)
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        marks = ",".join("?" * len(ids))
        rows = db.execute(f"SELECT id, raw FROM messages WHERE id IN ({marks})", ids).fetchall()
    finally:
        db.close()
    return {str(msg_id): message for msg_id, raw in rows if (message := _row_message(raw)) is not None}


def latest_message(chat_dir: Path, *, exclude_types: frozenset[str] = frozenset()) -> dict[str, Any] | None:
    """Newest readable message in `chat_dir/messages.db` skipping `exclude_types` and `Control/*`.

    Read-only, creating no sidecars (`open_untouched`). Returns None when absent or unreadable.
    """
    path = chat_dir / "messages.db"
    if not path.is_file():
        return None
    try:
        db = open_untouched(path)
    except OSError, sqlite3.Error:
        return None
    try:
        for (raw,) in db.execute("SELECT raw FROM messages ORDER BY composetime DESC, id DESC"):
            message = _row_message(raw)
            if message is None:
                continue
            msgtype = str(message.get("messagetype") or "")
            if msgtype.startswith("Control/") or msgtype in exclude_types:
                continue
            return message
    except sqlite3.Error:
        return None
    finally:
        db.close()
    return None


def _saved_files(db: sqlite3.Connection, urls: list[str]) -> dict[str, str]:
    """{url: media file name} of the `urls` a download recorded."""
    marks = ",".join("?" * len(urls))
    return dict(db.execute(f"SELECT url, name FROM sp_files WHERE url IN ({marks})", urls).fetchall())


def saved_files(chat_dir: Path, urls: list[str]) -> dict[str, str]:
    """`ChatStore.saved_files`, read-only; {} for an archive older than the table, same errors as
    `read_page` otherwise."""
    path = chat_dir / "messages.db"
    if not path.is_file():
        raise FileNotFoundError(path)
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'sp_files'").fetchone() is None:
            return {}  # not opened for writing since phase 3: nothing recorded yet
        return _saved_files(db, urls)
    finally:
        db.close()


def search_chat(
    chat_dir: Path, query: str, limit: int, *, since: str = "", until: str = ""
) -> tuple[list[dict[str, Any]], bool]:
    """The chat's messages whose text holds `query` (case and accents folded), newest first, at most
    `limit`, and whether more match. Read-only; ([], False) without a `messages.db`."""
    path = chat_dir / "messages.db"
    if not path.is_file():
        return [], False
    needle = fold(query)
    hits: list[dict[str, Any]] = []
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = db.execute(
            "SELECT raw FROM messages WHERE composetime >= ? AND composetime < ? ORDER BY composetime DESC",
            (since, until or "\uffff"),
        )
        for (raw,) in rows:
            message = json.loads(raw)
            if needle in fold(message_text(message)):
                if len(hits) == limit:
                    return hits, True
                hits.append(message)
    finally:
        db.close()
    return hits, False


class Index:
    """`data/index.db` — one row per known chat; enumeration metadata + backfill flag."""

    def __init__(self, data_dir: Path) -> None:
        data_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir = data_dir
        self._db = _connect(data_dir / "index.db")
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS chats (
                id TEXT PRIMARY KEY,
                dir TEXT NOT NULL UNIQUE,  -- two ids sanitizing to one dir must fail loudly
                label TEXT NOT NULL DEFAULT '',
                topic TEXT NOT NULL DEFAULT '',
                participants TEXT NOT NULL DEFAULT '[]',
                raw TEXT NOT NULL DEFAULT '{}',  -- full conversation object (lastMessage, version…)
                backfill_done INTEGER NOT NULL DEFAULT 0,
                last_fetch_at TEXT NOT NULL DEFAULT '',
                history_denied_at TEXT NOT NULL DEFAULT '',  -- 403 on history; skip until forced
                synced_version INTEGER NOT NULL DEFAULT 0  -- conv version at the last complete pass
            )"""
        )
        # Migrate an index.db created before these columns existed.
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(chats)")}
        if "raw" not in cols:
            self._db.execute("ALTER TABLE chats ADD COLUMN raw TEXT NOT NULL DEFAULT '{}'")
        if "history_denied_at" not in cols:
            self._db.execute("ALTER TABLE chats ADD COLUMN history_denied_at TEXT NOT NULL DEFAULT ''")
        if "synced_version" not in cols:
            self._db.execute("ALTER TABLE chats ADD COLUMN synced_version INTEGER NOT NULL DEFAULT 0")
        # Archiver liveness for readers (spec 008): archiver_seen, archiver_state, sync_started_at.
        self._db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self._db.commit()

    def set_meta(self, key: str, value: str) -> None:
        with self._db:
            self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    def get_meta(self, key: str) -> str:
        row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row else ""

    def upsert_chat(
        self,
        thread_id: str,
        label: str = "",
        topic: str = "",
        participants: list[Any] | None = None,
        raw: dict[str, Any] | None = None,
    ) -> None:
        """Insert or refresh enumeration metadata; never touches backfill_done/last_fetch_at.

        participants/raw=None means "leave as stored" — enumeration doesn't know the roster,
        and a single-thread run has no conversation object to store.
        """
        with self._db:
            self._db.execute(
                "INSERT INTO chats (id, dir) VALUES (?, ?) ON CONFLICT(id) DO NOTHING",
                (thread_id, chat_dir_name(thread_id)),
            )
            sets, values = ["label = ?", "topic = ?"], [label, topic]
            if participants is not None:
                sets.append("participants = ?")
                values.append(json.dumps(participants, ensure_ascii=False))
            if raw is not None:
                sets.append("raw = ?")
                values.append(json.dumps(raw, ensure_ascii=False))
            self._db.execute(f"UPDATE chats SET {', '.join(sets)} WHERE id = ?", (*values, thread_id))

    def ensure_chat(self, thread_id: str) -> None:
        """Row for a chat first seen live; the next pass fills label and roster."""
        with self._db:
            self._db.execute(
                "INSERT INTO chats (id, dir) VALUES (?, ?) ON CONFLICT(id) DO NOTHING",
                (thread_id, chat_dir_name(thread_id)),
            )

    def merge_raw(self, thread_id: str, patch: dict[str, Any]) -> None:
        """Fold a live update into the stored conversation object.

        `lastMessage` is replaced, never merged (it is another message), and only by a newer one:
        events can arrive after the pass stored a fresher conversation object.
        """
        self.ensure_chat(thread_id)
        with self._db:
            (stored,) = self._db.execute("SELECT raw FROM chats WHERE id = ?", (thread_id,)).fetchone()
            raw = json.loads(stored)
            patch = dict(patch)
            last = patch.pop("lastMessage", None)
            raw = merge_dicts(raw, patch)
            if isinstance(last, dict) and str(last.get("composetime") or "") >= str(
                (raw.get("lastMessage") or {}).get("composetime") or ""
            ):
                raw["lastMessage"] = last
            self._db.execute(
                "UPDATE chats SET raw = ? WHERE id = ?", (json.dumps(raw, ensure_ascii=False), thread_id)
            )

    def chats(self) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT id, dir, label, topic, participants, backfill_done, last_fetch_at, raw"
            " FROM chats ORDER BY id"
        ).fetchall()
        return [
            {
                "id": r[0],
                "dir": r[1],
                "label": r[2],
                "topic": r[3],
                "participants": json.loads(r[4]),
                "backfill_done": bool(r[5]),
                "last_fetch_at": r[6],
                "raw": json.loads(r[7]),
            }
            for r in rows
        ]

    def chat_ids(self, after: str = "") -> list[str]:
        """Ids sorting after `after`, in order: a resumable walk over every indexed chat."""
        return [r[0] for r in self._db.execute("SELECT id FROM chats WHERE id > ? ORDER BY id", (after,))]

    def backfill_done(self, thread_id: str) -> bool:
        row = self._db.execute("SELECT backfill_done FROM chats WHERE id = ?", (thread_id,)).fetchone()
        return bool(row and row[0])

    def mark_backfill_done(self, thread_id: str) -> None:
        with self._db:
            self._db.execute("UPDATE chats SET backfill_done = 1 WHERE id = ?", (thread_id,))

    def touch(self, thread_id: str, when_iso: str) -> None:
        with self._db:
            self._db.execute("UPDATE chats SET last_fetch_at = ? WHERE id = ?", (when_iso, thread_id))

    def label_topic(self, thread_id: str) -> tuple[str, str]:
        row = self._db.execute("SELECT label, topic FROM chats WHERE id = ?", (thread_id,)).fetchone()
        return (str(row[0] or ""), str(row[1] or "")) if row else ("", "")

    def participants(self, thread_id: str) -> list[Any]:
        row = self._db.execute("SELECT participants FROM chats WHERE id = ?", (thread_id,)).fetchone()
        try:
            found = json.loads(row[0]) if row else []
        except ValueError:
            return []
        return found if isinstance(found, list) else []

    def synced_version(self, thread_id: str) -> int:
        row = self._db.execute("SELECT synced_version FROM chats WHERE id = ?", (thread_id,)).fetchone()
        return int(row[0]) if row else 0

    def mark_synced(self, thread_id: str, version: int) -> None:
        with self._db:
            self._db.execute("UPDATE chats SET synced_version = ? WHERE id = ?", (version, thread_id))

    def history_denied_ids(self) -> set[str]:
        return {r[0] for r in self._db.execute("SELECT id FROM chats WHERE history_denied_at != ''")}

    def mark_history_denied(self, thread_id: str, when_iso: str) -> None:
        with self._db:
            self._db.execute("UPDATE chats SET history_denied_at = ? WHERE id = ?", (when_iso, thread_id))

    def clear_history_denied(self, thread_id: str) -> None:
        with self._db:
            self._db.execute("UPDATE chats SET history_denied_at = '' WHERE id = ?", (thread_id,))

    def close(self) -> None:
        self._db.close()


class ChatStore:
    """`data/<chat>/messages.db` — every message of one conversation, raw JSON keyed by id."""

    def __init__(self, data_dir: Path, thread_id: str) -> None:
        self.thread_id = thread_id
        self.dir = data_dir / chat_dir_name(thread_id)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.media_dir = self.dir / "media"
        self._db = _connect(self.dir / "messages.db")
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                composetime TEXT NOT NULL,
                raw TEXT NOT NULL,
                pending INTEGER NOT NULL DEFAULT 0  -- not yet covered by a complete top-up walk
            )"""
        )
        if "pending" not in {r[1] for r in self._db.execute("PRAGMA table_info(messages)")}:
            # Rows written live before this column are indistinguishable: `archive --recheck-since`.
            self._db.execute("ALTER TABLE messages ADD COLUMN pending INTEGER NOT NULL DEFAULT 0")
        self._db.execute("CREATE INDEX IF NOT EXISTS idx_messages_composetime ON messages (composetime)")
        # Negative cache for assets the archive gave up on; `--retry-assets` forces them all.
        # 403 (deleted object, lost share permission) and 413 (transcript over the size cap) are
        # permanent — `retry_after` stays ''. 404 backs off instead of being permanent: a transcript
        # can still be generating when the recording message lands, and a permanent verdict would
        # lose it for good. 415 (transcript of the wrong content type or encoding) backs off the same way.
        # `url` holds a cache KEY, not always a bare URL: assets fetched in several renditions key
        # as `<url>#<ext>`, so one dead rendition never suppresses the one that still serves.
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS denied_assets (
                url TEXT PRIMARY KEY,
                status INTEGER NOT NULL,
                at TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 1,
                retry_after TEXT NOT NULL DEFAULT ''
            )"""
        )
        # Versions a live update replaced (edits, reactions, deletes): `messages.raw` holds the latest.
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS message_versions (
                id TEXT NOT NULL,
                version TEXT NOT NULL,
                raw TEXT NOT NULL,
                replaced_at TEXT NOT NULL,
                PRIMARY KEY (id, version)
            )"""
        )
        # Which media file each SharePoint URL was saved as (027-AC7/AC8): names alone collide.
        # `item_id` is SharePoint's id of the file, '' when unknown: two URLs of one file, one copy.
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS sp_files (
                url TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                item_id TEXT NOT NULL DEFAULT '',
                at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            )"""
        )
        self._db.execute("CREATE INDEX IF NOT EXISTS idx_sp_files_name ON sp_files (name)")
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(denied_assets)")}
        for name, decl in (
            ("attempts", "INTEGER NOT NULL DEFAULT 1"),
            ("retry_after", "TEXT NOT NULL DEFAULT ''"),
        ):
            if name not in cols:
                # Pre-existing rows are all 403s: the '' default is exactly their semantics.
                self._db.execute(f"ALTER TABLE denied_assets ADD COLUMN {name} {decl}")
        self._db.commit()

    def insert_page(self, messages: list[dict[str, Any]], *, pending: bool = False) -> int:
        """Store one API page atomically; returns how many were actually new."""
        rows = []
        for message in messages:
            msg_id = str(message.get("id") or "")
            if not msg_id:
                # No stable id → can't dedup; extremely rare (malformed control events).
                log.warning("message_without_id_skipped", thread=self.thread_id)
                continue
            rows.append(
                (
                    msg_id,
                    str(message.get("composetime") or ""),
                    json.dumps(message, ensure_ascii=False),
                    int(pending),
                )
            )
        # total_changes delta, not COUNT(*) before/after: COUNT is O(rows) and this runs per page.
        before = self._db.total_changes
        with self._db:
            self._db.executemany(
                "INSERT OR IGNORE INTO messages (id, composetime, raw, pending) VALUES (?, ?, ?, ?)", rows
            )
        return self._db.total_changes - before

    def apply_message(self, message: dict[str, Any], now_iso: str) -> str:
        """Store one live message: `new`, `updated` (newer version, old raw kept) or `stale`."""
        msg_id = str(message.get("id") or "")
        if not msg_id:
            log.warning("message_without_id_skipped", thread=self.thread_id)
            return "stale"
        with self._db:
            row = self._db.execute("SELECT composetime, raw FROM messages WHERE id = ?", (msg_id,)).fetchone()
            if row is None:
                self._db.execute(
                    # Pending: a live message says nothing of the ones before it (see `newest`).
                    "INSERT INTO messages (id, composetime, raw, pending) VALUES (?, ?, ?, 1)",
                    (msg_id, str(message.get("composetime") or ""), json.dumps(message, ensure_ascii=False)),
                )
                return "new"
            old = json.loads(row[1])
            if message_version(message) <= message_version(old):
                if 0 < message_version(message) < message_version(old):
                    # Arrived late (buffer order, redelivery): history, not current.
                    self._db.execute(
                        "INSERT OR IGNORE INTO message_versions (id, version, raw, replaced_at)"
                        " VALUES (?, ?, ?, ?)",
                        (
                            msg_id,
                            str(message.get("version") or ""),
                            json.dumps(message, ensure_ascii=False),
                            now_iso,
                        ),
                    )
                return "stale"
            self._db.execute(
                "INSERT OR IGNORE INTO message_versions (id, version, raw, replaced_at) VALUES (?, ?, ?, ?)",
                (msg_id, str(old.get("version") or ""), row[1], now_iso),
            )
            # Live updates carry the whole message: replacing drops a removed reaction, merging
            # would keep it. A resource without `content` would be partial, so merge that one.
            merged = dict(message) if "content" in message else merge_dicts(old, message)
            self._db.execute(
                "UPDATE messages SET composetime = ?, raw = ? WHERE id = ?",
                (
                    str(merged.get("composetime") or row[0]),
                    json.dumps(merged, ensure_ascii=False),
                    msg_id,
                ),
            )
            return "updated"

    def oldest(self) -> str | None:
        """Backfill resume cursor: composetime of the oldest stored message."""
        row = self._db.execute("SELECT MIN(composetime) FROM messages").fetchone()
        return row[0] if row and row[0] else None

    def newest(self) -> str | None:
        """Top-up overlap bound: composetime of the newest message a complete walk reached. A live
        write or a half-done top-up can hold a newer one past a hole the next top-up must cross."""
        row = self._db.execute("SELECT MAX(composetime) FROM messages WHERE pending = 0").fetchone()
        return row[0] if row and row[0] else None

    def confirm(self, upto: str) -> None:
        """A top-up walked down to the bound without a hole: everything up to `upto` is covered."""
        with self._db:
            self._db.execute(
                "UPDATE messages SET pending = 0 WHERE pending = 1 AND composetime <= ?", (upto,)
            )

    def iter_messages(self, page: int = 500) -> Iterator[dict[str, Any]]:
        """Yield every stored message (raw JSON), oldest first.

        Keyset pages, each read whole: an open statement pins a WAL read snapshot, and once another
        connection commits, every write on this one fails `database is locked` (BUSY_SNAPSHOT)."""
        after = ("", "")
        while True:
            rows = self._db.execute(
                "SELECT composetime, id, raw FROM messages WHERE (composetime, id) > (?, ?)"
                " ORDER BY composetime, id LIMIT ?",
                (*after, page),
            ).fetchall()
            for _, _, raw in rows:
                yield json.loads(raw)
            if len(rows) < page:
                return
            after = (rows[-1][0], rows[-1][1])

    def count(self) -> int:
        return int(self._db.execute("SELECT COUNT(*) FROM messages").fetchone()[0])

    def denied_urls(self, now_iso: str) -> set[str]:
        """Cache keys still suppressed at `now_iso`: permanent ones, plus backoffs not yet due."""
        return {
            r[0]
            for r in self._db.execute(
                "SELECT url FROM denied_assets WHERE retry_after = '' OR retry_after > ?", (now_iso,)
            )
        }

    def denied_attempts(self, key: str) -> int:
        row = self._db.execute("SELECT attempts FROM denied_assets WHERE url = ?", (key,)).fetchone()
        return int(row[0]) if row else 0

    def mark_denied(
        self, key: str, status: int, when_iso: str, attempts: int = 1, retry_after: str = ""
    ) -> None:
        """Record a give-up. `retry_after` empty ⇒ permanent (403, 413); an ISO stamp ⇒ retry past it
        (404, 415)."""
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO denied_assets (url, status, at, attempts, retry_after) "
                "VALUES (?, ?, ?, ?, ?)",
                (key, status, when_iso, attempts, retry_after),
            )

    def saved_files(self, urls: list[str]) -> dict[str, str]:
        return _saved_files(self._db, urls)

    def file_owners(self, name: str) -> set[str]:
        """SharePoint ids of the files saved as `name` ('' for an unknown one); empty when none is."""
        return {r[0] for r in self._db.execute("SELECT item_id FROM sp_files WHERE name = ?", (name,))}

    def save_file(self, urls: list[str], name: str, item_id: str) -> None:
        with self._db:
            self._db.executemany(
                "INSERT OR REPLACE INTO sp_files (url, name, item_id) VALUES (?, ?, ?)",
                [(url, name, item_id) for url in urls],
            )

    def close(self) -> None:
        self._db.close()
