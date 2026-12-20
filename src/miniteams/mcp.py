"""MCP server over stdio (spec 008): newline-delimited JSON-RPC 2.0 exposing the archive to agents.

stdout carries protocol lines only; logs go to stderr (see `logging`). One request at a time.
"""

import asyncio
import contextlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import chain
from pathlib import Path
from typing import IO, Any, BinaryIO

import httpx
import structlog

from . import __version__
from . import images as _images
from .archive import RefreshingToken
from .archive_store import chat_dir_name, find_chat_dir, open_untouched, read_chats, read_meta, search_chat
from .auth import AuthExpired, AuthUnavailable, TokenSource, self_mri, token_source
from .card_refresh import _BUSY_TIMEOUT, CardRefresher, Cards, CardStore
from .chats import chat_kind, is_system, last_activity, parse_when
from .compose import holds_mention, render_outgoing
from .config import Settings
from .directory import Directory, member_label, sender_name, unknown
from .drafts import (
    SCHEDULE_MAX_AHEAD,
    SCHEDULE_MIN_AHEAD,
    DraftsStore,
    draft_payload,
    draft_state,
    new_draft_message,
    notes_thread_id,
    unused_client_id,
)
from .files import check_files, onedrive, open_regular, read_image, send_files
from .follow import is_call_id, lock_held, lock_path, transcript_files
from .group_chat import (
    add_members,
    clean_topic,
    collect_members,
    create_group_chat,
    fetch_thread_roster,
    parse_history,
    parse_thread_ref,
    remove_member,
    rename_chat,
    require_group_chat,
    resolve_member_target,
    search_people,
)
from .http import failure
from .mcp_api import ApiReader
from .messages import (
    SNIPPET_LEN,
    fold,
    is_deleted,
    is_edited,
    json_list,
    message_text,
    plain_text,
    quote_names,
)
from .presence import same_chat
from .render import card_entries, cards_text
from .send import (
    NOTES_THREAD,
    before_images,
    edit_message,
    images_body,
    react,
    send_images,
    send_message,
    too_long,
    valid_reaction_key,
)
from .watch import note_sent

log = structlog.get_logger()

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
_PARSE_ERROR, _INVALID_REQUEST, _METHOD_NOT_FOUND, _INVALID_PARAMS = -32700, -32600, -32601, -32602
_SEARCH_DAYS = 7  # default window of search_messages, and of read_messages on the API
_PROBE_DEADLINE = 3.0  # seconds an archive gets to answer before the API takes over
_PROBE_HOLD = 60.0  # seconds the archive counts as unavailable after a failed probe
_CARDS_BUDGET = 5.0  # seconds of card refreshes per read_messages call, tokens in; a running save outlasts it
_CARDS_GRACE = 0.5  # seconds of that budget left after the last request for its save
_LOGIN_HINT = "An archiver that stopped on the expired credential has to be started again after signing in."
_INSTRUCTIONS = (
    "miniteams: your own Microsoft Teams chats, read from a local archive. Results carry `source` and, "
    "from the archive, the archiver's heartbeat (`archiver_seen`, `archiver_state`, `sync_started_at`, "
    "`media_sweep` while a media sweep runs): an old heartbeat means the archive stopped moving. "
    "Chat ids come from find_chats; never guess one."
)


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class ToolError(Exception):
    """A tool that ran and failed: reported as `isError`, the server stays up."""


Handler = Callable[["Server", dict[str, Any]], Any]


@dataclass
class Tool:
    name: str
    description: str
    schema: dict[str, Any]
    handler: Handler
    read_only: bool = True
    destructive: bool = False
    required: tuple[str, ...] = ()
    annotations: dict[str, Any] = field(init=False)

    def __post_init__(self) -> None:
        self.annotations = {"readOnlyHint": self.read_only, "destructiveHint": self.destructive}

    def spec(self) -> dict[str, Any]:
        schema = {"type": "object", "properties": self.schema, "additionalProperties": False}
        if self.required:
            schema["required"] = list(self.required)
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": schema,
            "annotations": self.annotations,
        }


def _validate(tool: Tool, args: Any) -> dict[str, Any]:
    """The subset of JSON Schema the tool table uses: type, enum, minimum, maximum, required."""
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise RpcError(_INVALID_PARAMS, "arguments must be an object")
    for name in tool.required:
        if name not in args:
            raise RpcError(_INVALID_PARAMS, f"missing argument: {name}")
    types = {"string": str, "integer": int, "boolean": bool, "array": list}
    for name, value in args.items():
        prop = tool.schema.get(name)
        if prop is None:
            raise RpcError(_INVALID_PARAMS, f"unknown argument: {name}")
        kind = types[prop["type"]]
        # bool is an int in Python: an integer argument must not take true/false.
        if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
            raise RpcError(_INVALID_PARAMS, f"{name} must be {prop['type']}")
        if isinstance(value, list) and "items" in prop:
            item_spec = prop["items"]
            item_kind = types[item_spec["type"]]
            for item in value:
                if not isinstance(item, item_kind) or (item_kind is int and isinstance(item, bool)):
                    raise RpcError(_INVALID_PARAMS, f"{name} items must be {item_spec['type']}")
        if "enum" in prop and value not in prop["enum"]:
            raise RpcError(_INVALID_PARAMS, f"{name} must be one of {', '.join(prop['enum'])}")
        if "minimum" in prop and value < prop["minimum"]:
            raise RpcError(_INVALID_PARAMS, f"{name} must be >= {prop['minimum']}")
        if "maximum" in prop and value > prop["maximum"]:
            raise RpcError(_INVALID_PARAMS, f"{name} must be <= {prop['maximum']}")
    return args


# --- archive reads ---


_COMPOSETIME_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+Z$")


def _utc(value: str, *, end: bool = False) -> str:
    """ISO date/datetime → UTC text comparable with message times.

    A message time handed back (`next_since`) keeps its fraction: rounded to the second it would
    resume before rows already returned."""
    if _COMPOSETIME_RE.match(value):
        return value
    try:
        return parse_when(value, end=end).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError as exc:
        raise ToolError(f"invalid ISO date/datetime: {value!r}") from exc


def _props(message: dict[str, Any]) -> dict[str, Any]:
    props = message.get("properties")
    return props if isinstance(props, dict) else {}


def _shows_cards(message: dict[str, Any]) -> bool:
    """The chat page shows the message's cards: not deleted, a card message or one with app cards."""
    props = _props(message)
    return not is_deleted(props) and (
        message.get("messagetype") == "RichText/Media_Card" or bool(props.get("cards"))
    )


def message_record(
    message: dict[str, Any],
    known_name: Callable[[str], str] | None = None,
    cards: Mapping[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """`cards`: refreshed app cards by cardClientId (spec 037), shown instead of the posted ones."""
    props = _props(message)
    ams = message.get("amsreferences") or []
    mri = str(message.get("from") or "").rsplit("/", 1)[-1]
    record = {
        "id": str(message.get("id") or ""),
        "time": str(message.get("composetime") or ""),
        "sender": sender_name(mri, message.get("imdisplayname"), known_name) or unknown(mri),
        "from": mri,
        "text": message_text(message, known_name),
        "edited": is_edited(message),
        "deleted": is_deleted(props),
        "attachments": len(json_list(props.get("files"))) + len(ams),
        "cards": cards_text(message, cards) if _shows_cards(message) else [],
    }
    return record


class Archive:
    """Read-only view of `--data-dir`: every archive database is opened `mode=ro`, none is created. Only
    `cards.db`, the app card cache beside them (spec 037), is written."""

    def __init__(self, data_dir: Path, settings: Settings | None = None) -> None:
        self.data_dir = data_dir
        self.settings = settings  # its config_dir holds names.db, the names every miniteams process learned
        # One per process: its bot ids and holds outlive a call.
        self.cards = CardRefresher(settings, CardStore(data_dir / "cards.db")) if settings else None

        self._down_until = 0.0
        self.index_missing = False  # the last probe found no index.db (not a hung or broken one)
        self._probe: Callable[[], None] = self._open_index
        self._directory: Directory | None = None

    def directory(self) -> Directory | None:
        """The process's names, over names.db; made on first use."""
        if self._directory is None and self.settings:
            self._directory = Directory(self.settings)
        return self._directory

    def _known_name(self) -> Callable[[str], str] | None:
        # One store open per process, refreshed per call: other processes improve names meanwhile.
        directory = self.directory()
        if directory is None:
            return None
        directory.refresh()
        return directory.known_name

    def _unavailable(self, exc: Exception) -> ToolError:
        return ToolError(f"archive unavailable at {self.data_dir}: {exc}")

    def _open_index(self) -> None:
        path = self.data_dir / "index.db"
        if not path.is_file():
            raise FileNotFoundError(path)
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            db.execute("SELECT 1 FROM chats LIMIT 1").fetchall()
        finally:
            db.close()

    def available(self) -> bool:
        """Can the archive answer? Probed in a thread with a deadline: storage that is gone can
        hang a read instead of failing it, and a stuck thread cannot be killed, so a failed probe
        holds the verdict for a while instead of piling threads up."""
        if time.monotonic() < self._down_until:
            return False
        outcome: dict[str, Exception] = {}

        def _run() -> None:
            try:
                self._probe()
            except Exception as exc:  # noqa: BLE001 — any failure means unavailable
                outcome["error"] = exc

        worker = threading.Thread(target=_run, daemon=True)
        worker.start()
        worker.join(_PROBE_DEADLINE)
        self.index_missing = not worker.is_alive() and isinstance(outcome.get("error"), FileNotFoundError)
        if worker.is_alive() or "error" in outcome:
            reason = str(outcome.get("error") or f"no answer within {_PROBE_DEADLINE:.0f} s")
            log.warning("archive_unavailable", data_dir=str(self.data_dir), error=reason)
            self._down_until = time.monotonic() + _PROBE_HOLD
            return False
        return True

    def meta(self) -> dict[str, Any]:
        try:
            rows = read_meta(self.data_dir)
        except (OSError, sqlite3.Error) as exc:
            raise self._unavailable(exc) from exc
        keys = ("archiver_seen", "archiver_state", "sync_started_at", "media_sweep")
        return {"source": "archive", **{k: rows[k] for k in keys if rows.get(k)}}

    def chats(self) -> Iterator[dict[str, Any]]:
        try:
            yield from read_chats(self.data_dir)
        except (OSError, sqlite3.Error) as exc:
            raise self._unavailable(exc) from exc

    def chat_dir(self, thread_id: str) -> Path:
        """The folder of an indexed chat; a thread id the index does not know never becomes a path."""
        try:
            found = find_chat_dir(self.data_dir, thread_id)
        except (OSError, sqlite3.Error) as exc:
            raise self._unavailable(exc) from exc
        if found is None:
            raise ToolError(f"unknown chat: {thread_id}")
        return found

    def find_chats(
        self, query: str, participant: str, kind: str, since: str, limit: int
    ) -> list[dict[str, Any]]:
        q, who = fold(query), fold(participant)
        found: list[dict[str, Any]] = []
        for chat in self.chats():
            thread_id = str(chat["id"])
            members = [m for m in chat["participants"] if isinstance(m, dict)]
            names = [str(m.get("name") or "") for m in members]
            if kind and chat_kind(thread_id) != kind:
                continue
            if q and q not in fold(" ".join([chat["label"], chat["topic"], *names])):
                continue
            roster = list(zip(names, members, strict=True))
            if who and not any(who in fold(n) or participant == m.get("mri") for n, m in roster):
                continue
            activity = last_activity(chat["raw"])
            if since and activity < since:
                continue
            found.append(
                {
                    "id": thread_id,
                    "label": chat["label"],
                    "kind": chat_kind(thread_id),
                    "last_activity": activity,
                    "participants": [
                        {"name": member_label(str(m.get("mri") or ""), n), "mri": str(m.get("mri") or "")}
                        for n, m in roster
                    ],
                    "backfill_done": chat["backfill_done"],
                    "history_denied": chat["history_denied"],
                    "synced_at": chat["synced_at"],
                }
            )
        found.sort(key=lambda c: c["last_activity"], reverse=True)
        return found[:limit]

    def _cards(
        self,
        thread_id: str,
        messages: list[dict[str, Any]],
        tokens: Callable[[float], tuple[str, str] | None] | None = None,
    ) -> dict[str, Cards]:
        """message id → its refreshed app cards as stored; with `tokens` (given a timeout), the stale eligible
        ones are asked of their bots first, tokens and all within `_CARDS_BUDGET` (037-AC9): past it, as
        stored."""
        carded = {str(m.get("id") or ""): m for m in messages if _shows_cards(m) and card_entries(m)}
        carded.pop("", None)
        if self.cards is None or not carded:
            return {}
        refresher = self.cards
        end = time.monotonic() + _CARDS_BUDGET
        deadline = end - _CARDS_GRACE
        rows = refresher.store.load_many(thread_id, list(carded))
        out = {mid: refresher.stored(thread_id, m, rows.get(mid, {})) for mid, m in carded.items()}
        # Tokens only for a card some user would refresh now: `me` comes with them.
        if tokens is None or not any(
            refresher.due(thread_id, m, None, rows.get(mid, {})) for mid, m in carded.items()
        ):
            return out
        pair = tokens(deadline - time.monotonic())
        if pair is None:
            return out
        skype_token, bearer = pair
        me = self_mri(bearer)
        due = {mid: m for mid, m in carded.items() if refresher.due(thread_id, m, me, rows.get(mid, {}))}
        if not due:
            return out

        async def refresh_all() -> None:
            tasks = {
                mid: asyncio.ensure_future(
                    refresher.refresh(
                        thread_id,
                        m,
                        me=me,
                        skype_token=skype_token,
                        bearer=bearer,
                        rows=rows.get(mid, {}),
                        deadline=deadline,
                    )
                )
                for mid, m in due.items()
            }
            await asyncio.wait(tasks.values(), timeout=max(0.0, end - time.monotonic()))
            late = 0
            for mid, task in tasks.items():
                if not task.done():  # asyncio.run cancels it on return, closing its clients
                    late += 1
                elif task.exception() is not None:
                    log.warning("mcp_card_refresh_failed", error_type=type(task.exception()).__name__)
                else:
                    out[mid] = task.result()
            if late:
                log.info("mcp_card_budget_spent", late=late, due=len(tasks))

        asyncio.run(refresh_all())
        return out

    def read_messages(
        self,
        thread_id: str,
        since: str,
        until: str,
        limit: int,
        tokens: Callable[[float], tuple[str, str] | None] | None = None,
    ) -> dict[str, Any]:
        """`tokens`: (skype token, bearer) within its timeout, or None, given to refresh the app cards."""
        path = self.chat_dir(thread_id) / "messages.db"
        if not path.is_file():
            return {"thread_id": thread_id, "messages": []}
        try:
            db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.Error as exc:
            raise self._unavailable(exc) from exc
        try:
            rows = db.execute(
                "SELECT composetime, raw FROM messages WHERE composetime >= ? AND composetime < ?"
                " ORDER BY composetime, id LIMIT ?",
                (since, until or "￿", limit + 1),
            ).fetchall()
        except sqlite3.Error as exc:
            raise self._unavailable(exc) from exc
        finally:
            db.close()
        result: dict[str, Any] = {"thread_id": thread_id}
        if len(rows) > limit:
            # Resume at the first time not returned. Rows sharing that time stay together on the
            # next page, so the cursor never repeats one and never skips one.
            cut = rows[limit][0]
            rows = [r for r in rows[:limit] if r[0] < cut]
            result["next_since"] = cut
        known_name = self._known_name()
        messages = [json.loads(raw) for _, raw in rows]
        cards = self._cards(thread_id, messages, tokens)
        result["messages"] = [
            message_record(m, known_name, cards.get(str(m.get("id") or ""))) for m in messages
        ]
        return result

    def search_messages(
        self, query: str, since: str, until: str, thread_id: str, limit: int
    ) -> dict[str, Any]:
        """Case- and accent-insensitive substring match on plain text, newest first."""
        if thread_id:
            targets = [(thread_id, "", self.chat_dir(thread_id))]
        else:
            # Feeds other than Notes hold copies of messages that live in other chats (spec 007).
            # The folder comes with the row: one index read, not one per chat.
            targets = [
                (str(c["id"]), str(c["label"]), self.data_dir / (c["dir"] or chat_dir_name(str(c["id"]))))
                for c in self.chats()
                if (not is_system(str(c["id"])) or str(c["id"]) == NOTES_THREAD)
                and last_activity(c["raw"]) >= since
            ]
        hits: list[dict[str, Any]] = []
        more = False
        known_name = self._known_name()
        for chat_id, label, folder in targets:
            try:
                found, extra = search_chat(folder, query, limit, since=since, until=until)
            except sqlite3.Error as exc:
                raise self._unavailable(exc) from exc
            more = more or extra
            cards = self._cards(chat_id, found)
            hits += [
                {
                    **message_record(m, known_name, cards.get(str(m.get("id") or ""))),
                    "thread_id": chat_id,
                    "chat": label,
                }
                for m in found
            ]
        hits.sort(key=lambda h: h["time"], reverse=True)
        more = more or len(hits) > limit
        return {"chats_scanned": len(targets), "more": more, "messages": hits[:limit]}

    def recordings(self, thread_id: str) -> list[dict[str, Any]]:
        try:
            return _manifest(self.chat_dir(thread_id) / "media")
        except (OSError, ValueError) as exc:
            raise ToolError(f"unreadable recordings manifest for {thread_id}: {exc}") from exc

    def transcript(self, thread_id: str, message_id: str, offset: int, limit: int) -> dict[str, Any]:
        entry = next((e for e in self.recordings(thread_id) if str(e.get("message_id")) == message_id), None)
        if entry is None:
            raise ToolError(f"no recording with message id {message_id} in {thread_id}")
        try:
            path = _transcript_json(self.chat_dir(thread_id) / "media", entry)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        if path is None:
            raise ToolError(f"no transcript on disk for recording {message_id} in {thread_id}")
        try:
            turns = json.loads(path.read_text()).get("entries") or []
        except (OSError, ValueError, AttributeError) as exc:
            raise ToolError(f"unreadable transcript {path.name}: {exc}") from exc
        page = [
            {
                "speaker": str(t.get("speakerDisplayName") or t.get("speakerId") or ""),
                "start": str(t.get("startOffset") or ""),
                "text": str(t.get("text") or ""),
            }
            for t in turns[offset : offset + limit]
            if isinstance(t, dict)
        ]
        result = {
            "message_id": message_id,
            "title": str(entry.get("title") or ""),
            "total": len(turns),
            "offset": offset,
            "turns": page,
        }
        if offset + limit < len(turns):
            result["next_offset"] = offset + limit
        return result

    def follows(self, thread_id: str) -> list[dict[str, Any]]:
        """One entry per transcript file whose header names `thread_id`; `live` while its follower holds
        the call's lock (only the call's newest file can still grow)."""
        # ponytail: reads every header per listing; an index if the follow dir grows to thousands of files
        files = transcript_files(self.data_dir)
        newest = dict(files)
        found: list[dict[str, Any]] = []
        for call, path in files:
            try:
                with path.open("rb") as f:
                    first = f.readline()
                    header = _ndjson(first) if first.endswith(b"\n") else None
                    if header is None or not same_chat(str(header.get("thread")), thread_id):
                        continue
                    lines = sum(1 for line in f if line.endswith(b"\n") and _ndjson(line) is not None)
            except OSError as exc:
                log.warning("follow_transcript_unreadable", path=str(path), error=str(exc))
                continue
            entry = {
                "call": call,
                "kind": str(header.get("kind") or ""),
                "started": str(header.get("started") or ""),
                "join": str(header.get("join") or ""),
                "lines": lines,
                "live": newest[call] == path and self._live(call),
            }
            if header.get("error"):
                entry["error"] = str(header["error"])
            found.append(entry)
        return found

    def _live(self, call: str) -> bool:
        if self.settings is None:  # the locks live in the config dir
            return False
        try:
            return lock_held(lock_path(self.settings, call))
        except OSError as exc:  # a lock this reader cannot open must not cost the listing
            log.warning("follow_live_check_failed", call=call, error=str(exc))
            return False

    def follow(self, thread_id: str, call: str, offset: int, limit: int) -> dict[str, Any]:
        """A followed call's lines across its transcript files, paged; header fields per join."""
        if not is_call_id(call):  # it names files, as the follower wrote them
            raise ToolError(f"not a call id: {call!r}")
        header: dict[str, Any] = {}
        joins: list[dict[str, Any]] = []
        lines: list[dict[str, Any]] = []
        for _, path in transcript_files(self.data_dir, call):
            try:
                # The last line may still be half written: only newline-terminated lines are whole.
                raw = path.read_bytes().split(b"\n")[:-1]
            except OSError as exc:
                raise ToolError(f"unreadable transcript of call {call}: {exc}") from exc
            head = _ndjson(raw[0]) if raw else None
            if head is None:
                continue
            header = header or head
            joins.append({k: head[k] for k in ("started", "join", "error") if k in head})
            lines += [line for line in map(_ndjson, raw[1:]) if line is not None]
        if not joins:
            raise ToolError(f"no followed call {call}")
        if not same_chat(str(header.get("thread")), thread_id):  # the other chat's id stays out
            raise ToolError(f"call {call} belongs to another chat")
        result = {
            "call": call,
            **{k: header.get(k, "") for k in ("thread", "kind", "engine")},
            "joins": joins,
            "live": self._live(call),
            "total": len(lines),
            "offset": offset,
            "lines": lines[offset : offset + limit],
        }
        if offset + limit < len(lines):
            result["next_offset"] = offset + limit
        return result

    def search_transcripts(
        self,
        query: str,
        since: str,
        until: str,
        thread_id: str,
        context: int,
        limit: int,
        *,
        recordings: bool = True,
    ) -> dict[str, Any]:
        """Spoken lines holding `query` (folded as in search_messages), newest first: followed calls, and
        with `recordings` the recording transcripts of the indexed chats. A file that cannot be read is
        skipped, logged."""
        needle = fold(query)
        chats = list(self.chats()) if recordings else []
        labels = {str(c["id"]): str(c["label"]) for c in chats}
        # ponytail: a day of slack before `since`, for index lag (a recording's composetime can be newer than
        # its chat's indexed last activity) and clock skew on a call file's mtime; a longer lag is missed.
        floor_at = parse_when(since) - timedelta(days=1)
        floor = floor_at.strftime("%Y-%m-%dT%H:%M:%S")
        found: list[tuple[dict[str, str], list[dict[str, str]], int]] = []
        for head, lines in chain(
            self._followed(labels, thread_id, floor_at.timestamp(), until),
            self._recorded(chats, thread_id, since, until, floor),
        ):
            found += [
                (head, lines, i)
                for i, line in enumerate(lines)
                if since <= line["time"]
                and (not until or line["time"] < until)
                and needle in fold(line["text"])
            ]
        found.sort(key=lambda f: f[1][f[2]]["time"], reverse=True)
        hits = [
            {**head, **lines[i], "context": lines[max(0, i - context) : i] + lines[i + 1 : i + 1 + context]}
            for head, lines, i in found[:limit]
        ]
        return {"more": len(found) > limit, "hits": hits}

    def _followed(
        self, labels: dict[str, str], thread_id: str, floor: float, until: str
    ) -> list[tuple[dict[str, str], list[dict[str, str]]]]:
        """(hit head, spoken lines in time order) per followed call of `thread_id` (any when empty), its
        files joined; complete lines only. A file last written before `floor` (epoch seconds) or started
        at/after `until` is not read."""
        calls: dict[str, tuple[dict[str, str], list[dict[str, str]]]] = {}
        for call, path in transcript_files(self.data_dir):
            started = _file_start(path)
            if started and until and started >= until:
                continue
            try:
                # Append-only: its mtime is at or after its last line's `t`; a join outlives its name's day.
                if path.stat().st_mtime < floor:
                    continue
                with path.open("rb") as f:
                    first = f.readline()
                    header = _ndjson(first) if first.endswith(b"\n") else {}
                    if header and thread_id and not same_chat(str(header.get("thread") or ""), thread_id):
                        continue
                    raw = f.read().split(b"\n")[:-1] if header else []
            except OSError as exc:
                log.warning("transcript_search_skipped", path=str(path), error=str(exc))
                continue
            if header is None:
                log.warning("transcript_search_skipped", path=str(path), error="malformed header")
                continue
            if not header:  # the header is still being written
                continue
            thread = str(header.get("thread") or "")
            head = {"source": "follow", "thread_id": thread, "chat": _label(labels, thread), "call": call}
            lines = calls.setdefault(call, (head, []))[1]
            for line in map(_ndjson, raw):
                if line is not None and isinstance(line.get("t"), str):
                    lines.append(
                        {
                            "speaker": str(line.get("speaker") or ""),
                            "time": line["t"],
                            "text": str(line.get("text") or ""),
                        }
                    )
        for _, lines in calls.values():
            # Engines finish out of order: a line lands after a later-spoken one.
            lines.sort(key=lambda line: line["time"])
        return list(calls.values())

    def _recorded(
        self, chats: list[dict[str, Any]], thread_id: str, since: str, until: str, floor: str
    ) -> Iterator[tuple[dict[str, str], list[dict[str, str]]]]:
        """(hit head, spoken lines) per recording transcript that may hold a line inside [since, until).
        A turn counts from the recording's start: its message's `RecordingContent@timestamp`, else
        `composetime - duration` (the message carrying the transcript is posted minutes after the end)."""
        for chat in chats:
            chat_id = str(chat["id"])
            if thread_id:
                if not same_chat(chat_id, thread_id):
                    continue
            elif last_activity(chat["raw"]) < floor:
                continue
            media = self.data_dir / (chat["dir"] or chat_dir_name(chat_id)) / "media"
            try:
                entries = _manifest(media)
            except (OSError, ValueError) as exc:
                log.warning("transcript_search_skipped", path=str(media / "recordings.json"), error=str(exc))
                continue
            found = []
            for entry in entries:
                try:
                    end = parse_when(str(entry.get("composetime")))
                    path = _transcript_json(media, entry)
                    span = _offset(entry.get("duration"))
                    fallback = end - span if span is not None else end
                    last = _iso_z(end)
                    _iso_z(fallback)
                # A duration can parse and still leave the calendar: OverflowError.
                except (ValueError, OverflowError) as exc:
                    log.warning("transcript_search_skipped", path=str(media), error=str(exc))
                    continue
                # A start is never after `fallback`, so turns end by `end`; without a duration they may
                # run past it: no lower bound.
                if path is not None and (span is None or last >= since):
                    found.append((entry, path, fallback))
            starts = self._recording_starts(media.parent, [str(f[0].get("message_id")) for f in found])
            for entry, path, fallback in found:
                start = _recording_start(starts.get(str(entry.get("message_id"))), fallback)
                if until and _iso_z(start) >= until:
                    continue
                try:
                    turns = json.loads(path.read_text()).get("entries") or []
                    if not isinstance(turns, list):
                        raise ValueError("entries is not a list")
                except (OSError, ValueError, AttributeError) as exc:
                    log.warning("transcript_search_skipped", path=str(path), error=str(exc))
                    continue
                head = {
                    "source": "recording",
                    "thread_id": chat_id,
                    "chat": str(chat["label"]),
                    "message_id": str(entry.get("message_id") or ""),
                }
                lines = []
                for turn in turns:
                    at = _turn_time(start, turn.get("startOffset")) if isinstance(turn, dict) else None
                    if at is not None:
                        lines.append(
                            {
                                "speaker": str(turn.get("speakerDisplayName") or turn.get("speakerId") or ""),
                                "time": at,
                                "text": str(turn.get("text") or ""),
                            }
                        )
                if len(lines) < len(turns):
                    log.warning("transcript_turns_dropped", path=str(path), turns=len(turns) - len(lines))
                yield head, lines

    @staticmethod
    def _recording_starts(chat_dir: Path, message_ids: list[str]) -> dict[str, str]:
        """message id -> its `RecordingContent@timestamp` in the chat's messages; {} when unreadable."""
        path = chat_dir / "messages.db"
        if not message_ids or not path.is_file():
            return {}
        try:
            db = open_untouched(path)
            try:
                rows = db.execute(
                    f"SELECT id, raw FROM messages WHERE id IN ({','.join('?' * len(message_ids))})",
                    message_ids,
                ).fetchall()
            finally:
                db.close()
        except sqlite3.Error as exc:
            log.warning("recording_starts_unreadable", path=str(path), error=str(exc))
            return {}
        starts = {}
        for mid, raw in rows:
            try:
                found = _STARTED_RE.search(str(json.loads(raw).get("content") or ""))
            except ValueError, AttributeError:
                continue
            if found:
                starts[mid] = found.group(1)
        return starts


def _ndjson(line: bytes) -> dict[str, Any] | None:
    try:
        value = json.loads(line)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _manifest(media: Path) -> list[dict[str, Any]]:
    """A chat's recordings.json entries; [] without one. Raises OSError, ValueError."""
    path = media / "recordings.json"
    if not path.is_file():
        return []
    entries = json.loads(path.read_text())
    return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []


def _transcript_json(media: Path, entry: dict[str, Any]) -> Path | None:
    """A recording's JSON rendition, None when it has none; ValueError for a name leaving `media`."""
    # Only the JSON rendition names its speakers (docs/agent-archive.md); the VTT is not read.
    names = [n for n in entry.get("transcripts") or [] if str(n).endswith(".transcript.json")]
    if not names:
        return None
    media = media.resolve()
    path = (media / str(names[0])).resolve()
    if path.parent != media:  # the manifest is archive-written, but a name is still a name
        raise ValueError(f"transcript name outside the media folder: {names[0]}")
    return path


_OFFSET_RE = re.compile(r"(?:(\d+)\.)?(\d+):(\d\d):(\d\d(?:\.\d+)?)")  # .NET TimeSpan: [d.]hh:mm:ss[.f]


def _offset(value: Any) -> timedelta | None:
    """A Teams offset or duration ("00:01:02.3400000", "0:10:00", "1.02:00:00"); None when it is not one."""
    found = _OFFSET_RE.fullmatch(str(value))
    if found is None:
        return None
    days, hours, minutes, seconds = found.groups()
    return timedelta(days=int(days or 0), hours=int(hours), minutes=int(minutes), seconds=float(seconds))


_STARTED_RE = re.compile(r'<RecordingContent\b[^>]*?\btimestamp="([^"]+)"')


def _recording_start(started: str | None, fallback: datetime) -> datetime:
    """`started` when it falls in the day up to `fallback` (`composetime - duration`, which the posting
    delay only makes later; some messages carry year 1), else `fallback`."""
    try:
        at = parse_when(started) if started else None
        # astimezone raises here, not in a later `_iso_z(start)`, for an aware time below year 1.
        if at is not None and fallback - timedelta(days=1) <= at.astimezone(UTC) <= fallback:
            return at
    except ValueError, OverflowError:
        pass
    return fallback


def _turn_time(start: datetime, offset: Any) -> str | None:
    """`start` + a turn's startOffset as a line time; None when the offset is missing, malformed or absurd."""
    try:
        at = _offset(offset)
        return None if at is None else _iso_z(start + at)
    except OverflowError:
        return None


def _file_start(path: Path) -> str:
    """The join time a follower encodes in a transcript's name, as ISO text; "" when it encodes none."""
    try:
        return datetime.strptime(path.name.split("-", 1)[0], "%Y%m%dT%H%M%SZ").strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return ""


def _iso_z(at: datetime) -> str:
    """UTC, to the millisecond, as the follower writes a line's `t`: the two sources sort together."""
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _label(labels: dict[str, str], thread: str) -> str:
    """The chat's label; a 1:1 the archive spells the other way finds it too."""
    return labels.get(thread) or next((v for k, v in labels.items() if same_chat(thread, k)), "")


class Session:
    """Credentials for the API paths: silent refresh, and a device-code sign-in when that is dead.

    While the archive answers, only `quiet_tokens` touches it, for a page with app cards (spec 037);
    other reads never refresh the token under `web` or `archive --live`."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._source: TokenSource | None = None
        self._provider: RefreshingToken | None = None
        self._flow: dict[str, Any] | None = None
        self._flow_result: dict[str, Any] | None = None
        self._lock = threading.Lock()
        self._quiet: tuple[threading.Thread, dict[str, Any]] | None = None  # the fetch of `quiet_tokens`
        self._quiet_hold = 0.0  # monotonic end of a failed fetch's hold

    @property
    def source(self) -> TokenSource:
        if self._source is None:
            self._source = token_source(self.settings)
        return self._source

    @property
    def provider(self) -> RefreshingToken:
        if self._provider is None:
            self._provider = RefreshingToken(self.settings, self.source)
        return self._provider

    def tokens(self) -> tuple[str, str]:
        """(skype token, bearer), or a ToolError carrying what to do."""
        try:
            return self.provider.token(), self.provider.bearer()
        except AuthExpired:
            raise self._login_error() from None
        except AuthUnavailable as exc:
            raise ToolError(f"Microsoft did not answer the token refresh ({exc}); retry later") from exc

    def quiet_tokens(self, timeout: float) -> tuple[str, str] | None:
        """(skype token, bearer) for an optional call within `timeout` s, else None; no sign-in starts.

        Fetched in a thread, as `Archive.available` probes: a slow fetch carries on for the next call, one at
        a time, and a failure holds for `_PROBE_HOLD`."""
        if time.monotonic() < self._quiet_hold:
            return None
        worker, outcome = self._quiet or (None, {})
        if worker is None or not worker.is_alive() and "error" not in outcome:
            outcome = {}
            worker = threading.Thread(target=self._fetch_quiet, args=(outcome,), daemon=True)
            worker.start()
            self._quiet = (worker, outcome)
        worker.join(max(0.0, timeout))
        if "error" in outcome:
            log.info("mcp_tokens_unavailable", error_type=outcome["error"])
            self._quiet, self._quiet_hold = None, time.monotonic() + _PROBE_HOLD
            return None
        pair: tuple[str, str] | None = outcome.get("pair")
        return pair

    def _fetch_quiet(self, outcome: dict[str, Any]) -> None:
        try:
            outcome["pair"] = (self.provider.token(), self.provider.bearer())
        except Exception as exc:  # noqa: BLE001 — the caller does without; the type only, never the text
            outcome["error"] = type(exc).__name__

    def _login_error(self) -> ToolError:
        pending = self.login()
        if pending.get("state") == "pending":
            return ToolError(
                f"not signed in. Open {pending['url']} and enter code {pending['code']} "
                f"({pending['expires_in']} s left), then call again. {_LOGIN_HINT}"
            )
        return ToolError(f"not signed in: {pending.get('reason') or 'sign-in failed'}")

    def login(self) -> dict[str, Any]:
        with self._lock:
            result = self._flow_result
            if result is not None:
                self._flow = self._flow_result = None  # consumed; a success sits in the cache now
                code = str(result.get("error") or "")
                if "access_token" not in result and code != "expired_token":
                    return {"state": "signed_out", "reason": f"{code}: {result.get('error_description')}"}
            if self._flow is not None and time.time() < float(self._flow.get("expires_at") or 0):
                return self._pending()
            self._flow = None
        try:
            result = self.source.refresh()
        except AuthExpired:
            with self._lock:
                self._flow = self.source.start_device_flow()
                threading.Thread(target=self._finish, args=(self._flow,), daemon=True).start()
                return self._pending()
        except AuthUnavailable as exc:
            raise ToolError(f"Microsoft did not answer the token refresh ({exc}); retry later") from exc
        claims = result.get("id_token_claims") or {}
        account = str(claims.get("preferred_username") or claims.get("name") or "")
        return {"state": "signed_in", "account": account}

    def proxy(self) -> tuple[str, str]:
        """(ic3 bearer, region) for the drafts store; the region comes with the skype token."""
        self.tokens()
        ic3 = self.source.ic3_token()
        if not ic3:
            raise self._login_error()
        return ic3, self.provider.region

    def mri(self) -> str:
        return self_mri(self.provider.bearer())

    def display_name(self) -> str:
        """Name stamped on outgoing messages, read from the token cache."""
        return self.source.display_name()

    def substrate_token(self) -> str | None:
        """Silent Substrate people-search token; None when signed out or unavailable."""
        try:
            return self.source.substrate_token()
        except Exception:  # noqa: BLE001 — degrade gracefully to local names.db
            return None

    def _pending(self) -> dict[str, Any]:
        assert self._flow is not None
        return {
            "state": "pending",
            "url": self._flow["verification_uri"],
            "code": self._flow["user_code"],
            "expires_in": max(0, int(float(self._flow.get("expires_at") or 0) - time.time())),
            "hint": _LOGIN_HINT,
        }

    def _finish(self, flow: dict[str, Any]) -> None:
        try:
            result = self.source.finish_device_flow(flow)
        except Exception as exc:  # noqa: BLE001 — reported through login(), never raised here
            result = {"error": type(exc).__name__, "error_description": str(exc)}
        with self._lock:
            if self._flow is flow:
                self._flow_result = result
        log.info("mcp_login_finished", ok="access_token" in result, error=result.get("error"))


# --- tools ---


def _default_since() -> str:
    return (datetime.now(UTC) - timedelta(days=_SEARCH_DAYS)).strftime("%Y-%m-%dT%H:%M:%S")


def _find_chats(server: Server, args: dict[str, Any]) -> dict[str, Any]:
    since = _utc(args["since"]) if args.get("since") else ""
    query, who = args.get("query", ""), args.get("participant", "")
    kind, limit = args.get("kind", ""), args.get("limit", 20)
    if server.archive.available():
        archive = server.archive
        return {**archive.meta(), "chats": archive.find_chats(query, who, kind, since, limit)}
    return {"source": "api", **server.api().find_chats(query, who, kind, since, limit)}


def _read_messages(server: Server, args: dict[str, Any]) -> dict[str, Any]:
    since = _utc(args["since"]) if args.get("since") else ""
    until = _utc(args["until"], end=True) if args.get("until") else ""
    thread_id, limit = args["thread_id"], args.get("limit", 100)
    if server.archive.available():
        archive = server.archive
        return {
            **archive.meta(),
            **archive.read_messages(thread_id, since, until, limit, server.session.quiet_tokens),
        }
    page = server.api().read_messages(thread_id, since or _default_since(), until, limit)
    return {"source": "api", **page}


def _search_messages(server: Server, args: dict[str, Any]) -> dict[str, Any]:
    since = _utc(args["since"]) if args.get("since") else _default_since()
    until = _utc(args["until"], end=True) if args.get("until") else ""
    query, thread_id, limit = args["query"], args.get("thread_id", ""), args.get("limit", 50)
    if server.archive.available():
        archive = server.archive
        found = archive.search_messages(query, since, until, thread_id, limit)
        return {**archive.meta(), "since": since, **found}
    found = server.api().search_messages(query, since, until, thread_id, limit)
    return {"source": "api", "since": since, **found}


def _transcript_source(archive: Archive, *, allow_follow_only: bool) -> dict[str, Any]:
    """The archive's meta; `{"source": "follow"}` for a follow-only data dir (`miniteams follow` without an
    archiver: no recordings, follows still read) when `allow_follow_only`."""
    if archive.available():
        return archive.meta()
    if allow_follow_only and archive.index_missing and (archive.data_dir / "follow").is_dir():
        return {"source": "follow"}
    raise ToolError(f"transcripts need the archive, which is unavailable at {archive.data_dir}")


def _search_transcripts(server: Server, args: dict[str, Any]) -> dict[str, Any]:
    since = _utc(args["since"]) if args.get("since") else _default_since()
    until = _utc(args["until"], end=True) if args.get("until") else ""
    archive = server.archive
    meta = _transcript_source(archive, allow_follow_only=True)
    found = archive.search_transcripts(
        args["query"],
        since,
        until,
        args.get("thread_id", ""),
        args.get("context", 1),
        args.get("limit", 50),
        recordings=meta["source"] == "archive",
    )
    return {**meta, "since": since, **found}


def _read_transcript(server: Server, args: dict[str, Any]) -> dict[str, Any]:
    archive = server.archive
    thread_id = args["thread_id"]
    meta = _transcript_source(archive, allow_follow_only=not args.get("message_id"))
    offset, limit = args.get("offset", 0), args.get("limit", 200)
    if args.get("call"):
        if args.get("message_id"):
            raise ToolError("give message_id (a recording) or call (a followed call), not both")
        return {**meta, "thread_id": thread_id, **archive.follow(thread_id, args["call"], offset, limit)}
    if not args.get("message_id"):
        recordings = [
            {
                "message_id": str(e.get("message_id") or ""),
                "time": str(e.get("composetime") or ""),
                "title": str(e.get("title") or ""),
                "duration": str(e.get("duration") or ""),
                "has_transcript": any(
                    str(n).endswith(".transcript.json") for n in e.get("transcripts") or []
                ),
                "videos": len(e.get("videos") or []),
            }
            for e in (archive.recordings(thread_id) if meta["source"] == "archive" else [])
        ]
        follows = archive.follows(thread_id)
        return {**meta, "thread_id": thread_id, "recordings": recordings, "follows": follows}
    page = archive.transcript(thread_id, args["message_id"], offset, limit)
    return {**meta, "thread_id": thread_id, **page}


def _outgoing_text(args: dict[str, Any]) -> str:
    text = args.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ToolError("text must be a non-empty string")
    return text


def _compose(
    server: Server, thread_id: str, text: str, info: dict[str, Any] | None = None
) -> tuple[str, dict[str, Any] | None]:
    """render_outgoing on the chat's roster: `info`'s when given, else fetched."""

    def members() -> list[dict[str, Any]] | None:
        found = info or asyncio.run(server.api().directory.thread(thread_id))
        return None if found is None else list(found["members"])

    try:
        return render_outgoing(text, thread_id, members, server.session.mri)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def _known_thread(server: Server, thread_id: str) -> dict[str, Any] | None:
    """Refuse an id nothing vouches for: the index while the archive answers, a thread lookup on
    the API otherwise, whose info is returned (None when not looked up). Notes to self is always yours."""
    if thread_id == NOTES_THREAD:
        return None
    if server.archive.available():
        server.archive.chat_dir(thread_id)  # raises "unknown chat"
        return None
    if (info := asyncio.run(server.api().directory.thread(thread_id))) is None:
        raise ToolError(f"unknown chat: {thread_id}")
    return info


def _write[T](call: Callable[[], T], action: str) -> T:
    try:
        return call()
    except (httpx.HTTPStatusError, httpx.TransportError) as exc:
        raise ToolError(f"{action} failed: {failure(exc)}") from exc  # failure(): never a URL
    except OSError as exc:  # MSAL requests.RequestException (strerror=None) or local disk I/O error
        raise ToolError(f"{action} failed: {exc.strerror or 'network error'}") from exc
    except (RuntimeError, ValueError) as exc:  # send._check error envelope or local/upload validation
        raise ToolError(str(exc)) from exc


def _send_at_ms(value: str) -> int:
    """`send_at` as epoch ms, inside the service's bounds; a time without an offset is refused
    because UTC and the user's zone differ by hours."""
    try:
        when = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ToolError(f"send_at is not an ISO 8601 datetime: {value!r}") from exc
    if when.tzinfo is None:
        raise ToolError("send_at needs a UTC offset or a trailing Z")
    ahead = when - datetime.now(UTC)
    if ahead < SCHEDULE_MIN_AHEAD:
        raise ToolError(f"send_at must be at least {SCHEDULE_MIN_AHEAD.total_seconds():.0f} seconds ahead")
    if ahead > SCHEDULE_MAX_AHEAD:
        raise ToolError(
            f"send_at must be at most {SCHEDULE_MAX_AHEAD.days} days ahead, the most Teams accepts"
        )
    return int(when.timestamp() * 1000)


def _iso_ms(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _inner_thread(server: Server, thread_id: str, skype_token: str) -> str:
    """The drafts store refuses the `48:notes` alias and takes the thread behind it."""
    return notes_thread_id(server.settings, skype_token) if thread_id == NOTES_THREAD else thread_id


def _schedule(
    server: Server, thread_id: str, text: str, send_at_ms: int, info: dict[str, Any] | None
) -> dict[str, Any]:
    content, props = _compose(server, thread_id, text, info)
    skype_token, _ = server.session.tokens()
    store = server.drafts()
    inner = _inner_thread(server, thread_id, skype_token)
    client_id = unused_client_id(_write(store.list, "list"), str(int(time.time() * 1000)))
    name = server.session.display_name()
    message = new_draft_message(content, server.session.mri(), name, client_id, props)
    draft_id = _write(lambda: store.create(draft_payload(inner, message, send_at_ms)), "schedule")
    note_sent(server.settings, client_id)  # Teams will send it with this client id: a watch on me skips it
    return {"thread_id": thread_id, "scheduled_id": draft_id, "send_at": _iso_ms(send_at_ms)}


def _holds_mention(text: str) -> bool:
    """compose.holds_mention; False on malformed text so _compose reports why before auth."""
    try:
        return holds_mention(text)
    except ValueError:
        return False


def _inode(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _validate_media_path(raw: str, config_dir: Path, dotenv: Path) -> tuple[str, Path]:
    if not raw:
        raise ToolError("media path must be non-empty")
    if "\x00" in raw:
        raise ToolError("media path must not contain NUL bytes")
    path = Path(raw)
    if not path.is_absolute():
        raise ToolError(f"media path must be absolute: {raw!r}")
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ToolError(f"{path.name or raw}: {exc}") from exc
    if resolved.is_relative_to(config_dir) or resolved == dotenv:
        raise ToolError(f"path is not allowed: {path.name or raw}")
    return path.name, resolved


def _check_with_images_length(content: str, widest: str) -> None:
    if widest and too_long(before_images(content) + widest, is_html=True):
        raise ToolError("message too long for Teams once the images are added")


def _send_message(server: Server, args: dict[str, Any]) -> dict[str, Any]:
    raw_images: list[str] = list(args.get("images") or [])
    raw_attachments: list[str] = list(args.get("attachments") or [])
    has_media = bool(raw_images or raw_attachments)
    if args.get("send_at") and has_media:
        raise ToolError("scheduled messages do not support images or attachments")
    if not has_media:
        text = _outgoing_text(args)
    else:
        raw_text = args.get("text")
        text = raw_text if isinstance(raw_text, str) and raw_text.strip() else ""
    send_at_ms = _send_at_ms(args["send_at"]) if args.get("send_at") else None
    thread_id = args["thread_id"]

    image_entries: list[tuple[str, Path]] = []
    attach_entries: list[tuple[str, Path]] = []
    deny_dirs: frozenset[tuple[int, int]] = frozenset()
    deny_files: frozenset[tuple[int, int]] = frozenset()
    if has_media:
        config_dir = server.settings.config_dir.resolve()
        dotenv = (Path.cwd() / ".env").resolve()
        image_entries = [_validate_media_path(raw, config_dir, dotenv) for raw in raw_images]
        attach_entries = [_validate_media_path(raw, config_dir, dotenv) for raw in raw_attachments]
        if (cfg_id := _inode(config_dir)) is not None:
            deny_dirs = frozenset({cfg_id})
        if (env_id := _inode(dotenv)) is not None:
            deny_files = frozenset({env_id})

    with contextlib.ExitStack() as opened:
        images: list[tuple[str, bytes]] = []
        sniffed: list[_images.Image] = []
        attached: list[tuple[str, BinaryIO, int]] = []
        try:
            if image_entries:
                if len(image_entries) > _images.MAX_IMAGES:
                    raise ValueError(f"at most {_images.MAX_IMAGES} images per message")
                images = [
                    (
                        name,
                        read_image(
                            resolved,
                            _images.MAX_IMAGE_BYTES,
                            nofollow=True,
                            deny_dirs=deny_dirs,
                            deny_files=deny_files,
                        ),
                    )
                    for name, resolved in image_entries
                ]
                sniffed = _images.check_batch([data for _, data in images])
            if attach_entries:
                check_files([(name, 0) for name, _ in attach_entries])
                for name, resolved in attach_entries:
                    fh = opened.enter_context(
                        open_regular(resolved, nofollow=True, deny_dirs=deny_dirs, deny_files=deny_files)
                    )
                    attached.append((name, fh, os.fstat(fh.fileno()).st_size))
                check_files([(name, size) for name, _, size in attached])
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

        widest = (
            _images.images_html(
                server.settings.asyncgw_host, [("0" * _images.MAX_OBJECT_ID, img) for img in sniffed]
            )
            if sniffed
            else ""
        )
        rendered: tuple[str, dict[str, Any] | None] | None = None
        if not text:
            rendered = ("", None)
        elif not _holds_mention(text):
            rendered = _compose(server, thread_id, text, None)
        if rendered is not None:
            _check_with_images_length(rendered[0], widest)

        info = _known_thread(server, thread_id)
        if send_at_ms is not None:
            return _schedule(server, thread_id, text, send_at_ms, info)

        if rendered is None:
            rendered = _compose(server, thread_id, text, info)
            _check_with_images_length(rendered[0], widest)
        content, props = rendered

        skype_token, bearer = server.session.tokens()
        name = server.session.display_name()
        if attached:
            # Resolve OneDrive first so a missing SharePoint token aborts before AMS image uploads.
            drive = _write(
                lambda: onedrive(server.settings, bearer, server.session.source.sharepoint_token),
                "onedrive",
            )
            body = (
                _write(
                    lambda: images_body(
                        server.settings, skype_token, thread_id, before_images(content), images, is_html=True
                    ),
                    "image upload",
                )
                if images
                else content
            )
            sent = _write(
                lambda: send_files(
                    server.settings,
                    skype_token,
                    drive,
                    self_mri(bearer),
                    thread_id,
                    body,
                    attached,
                    name,
                    is_html=True,
                    properties=props,
                ),
                "send",
            )
        elif images:
            sent = _write(
                lambda: send_images(
                    server.settings,
                    skype_token,
                    thread_id,
                    before_images(content),
                    images,
                    name,
                    is_html=True,
                    properties=props,
                ),
                "send",
            )
        else:
            sent = _write(
                lambda: send_message(
                    server.settings, skype_token, thread_id, content, name, is_html=True, properties=props
                ),
                "send",
            )

    note_sent(server.settings, str(sent.get("clientmessageid") or ""))  # so a watch on me skips it
    result: dict[str, Any] = {
        "thread_id": thread_id,
        "clientmessageid": sent.get("clientmessageid", ""),
        "status": sent.get("status"),
    }
    if images:
        result["images"] = len(images)
    if attached:
        result["attachments"] = len(attached)
    return result


def _scheduled_record(
    draft: dict[str, Any], labels: dict[str, str], known_name: Callable[[str], str] | None
) -> dict[str, Any]:
    thread_id = str(draft.get("innerThreadId") or "").split(";messageid=")[0]
    return {
        "id": str(draft.get("id") or ""),
        "thread_id": thread_id,
        "chat": labels.get(thread_id, ""),
        "send_at": _iso_ms(int((draft.get("draftDetails") or {}).get("sendAt") or 0)),
        "text": plain_text(quote_names(str(draft.get("content") or ""), known_name))[:SNIPPET_LEN],
    }


def _labels(server: Server) -> dict[str, str]:
    if not server.archive.available():
        return {}
    return {str(c["id"]): str(c["label"]) for c in server.archive.chats()}


def _list_scheduled(server: Server, args: dict[str, Any]) -> dict[str, Any]:
    skype_token, _ = server.session.tokens()
    store = server.drafts()
    wanted = _inner_thread(server, args["thread_id"], skype_token) if args.get("thread_id") else ""
    now_ms = int(time.time() * 1000)
    labels, known_name = _labels(server), server.archive._known_name()
    pending = [
        _scheduled_record(d, labels, known_name)
        for d in _write(store.list, "list")
        if draft_state(d, now_ms) == "pending"
        and (not wanted or str(d.get("innerThreadId") or "").split(";messageid=")[0] == wanted)
    ]
    pending.sort(key=lambda d: d["send_at"])
    return {"scheduled": pending}


def _pending_draft(server: Server, thread_id: str, message_id: str) -> tuple[DraftsStore, dict[str, Any]]:
    """The draft, once it is known, pending and aimed at the chat named. Read before any write:
    Teams answers 200 to a second cancel, so the answer alone does not tell the state."""
    skype_token, _ = server.session.tokens()
    store = server.drafts()
    draft = _write(lambda: store.get(message_id) or {}, "read")
    if not draft:
        raise ToolError(f"no scheduled message with id {message_id}")
    state = draft_state(draft, int(time.time() * 1000))
    if state != "pending":
        raise ToolError(f"scheduled message {message_id} is not pending: {state}")
    inner = str(draft.get("innerThreadId") or "").split(";messageid=")[0]
    if inner != _inner_thread(server, thread_id, skype_token):
        raise ToolError(f"scheduled message {message_id} is not aimed at {thread_id}")
    return store, draft


def _cancel_scheduled(server: Server, args: dict[str, Any]) -> dict[str, Any]:
    store, _ = _pending_draft(server, args["thread_id"], args["message_id"])
    _write(lambda: store.cancel(args["message_id"]), "cancel")
    return {"thread_id": args["thread_id"], "message_id": args["message_id"], "cancelled": True}


def _update_scheduled(server: Server, args: dict[str, Any]) -> dict[str, Any]:
    if not args.get("send_at") and not args.get("text"):
        raise ToolError("nothing to change: give send_at, text or both")
    text = _outgoing_text(args) if args.get("text") else None
    send_at_ms = _send_at_ms(args["send_at"]) if args.get("send_at") else None
    store, draft = _pending_draft(server, args["thread_id"], args["message_id"])
    if send_at_ms is None:
        send_at_ms = int((draft.get("draftDetails") or {}).get("sendAt") or 0)
    props = draft.get("properties") or {}
    content = draft.get("content")
    if text is not None:
        content, fresh = _compose(server, args["thread_id"], text)
        props = {**props, "mentions": "[]", **(fresh or {})}  # the old text's mentions go with it
    message = {
        **draft,
        "content": content,
        # Editing knocks `draftId` off the client id, and the clients then draw the row as sent.
        "properties": {**props, "draftId": draft.get("clientmessageid")},
    }
    payload = draft_payload(str(draft.get("innerThreadId") or ""), message, send_at_ms, args["message_id"])
    _write(lambda: store.update(args["message_id"], payload), "update")
    return {"thread_id": args["thread_id"], "message_id": args["message_id"], "send_at": _iso_ms(send_at_ms)}


def _update_message(server: Server, args: dict[str, Any]) -> dict[str, Any]:
    text = _outgoing_text(args)
    thread_id, message_id = args["thread_id"], args["message_id"]
    info = _known_thread(server, thread_id)
    content, props = _compose(server, thread_id, text, info)
    skype_token, _ = server.session.tokens()
    done = _write(
        lambda: edit_message(
            server.settings, skype_token, thread_id, message_id, content, is_html=True, properties=props
        ),
        "edit",
    )
    return {"thread_id": thread_id, "message_id": message_id, "status": done.get("status")}


def _react(server: Server, args: dict[str, Any]) -> dict[str, Any]:
    thread_id, message_id, key = args["thread_id"], args["message_id"], args["key"]
    if not valid_reaction_key(key):
        raise ToolError("key must be a Teams reaction key, without spaces")
    remove = args.get("remove", False)
    _known_thread(server, thread_id)
    skype_token, _ = server.session.tokens()
    _write(
        lambda: react(server.settings, skype_token, thread_id, message_id, key, remove=remove),
        "unreact" if remove else "react",
    )
    return {"thread_id": thread_id, "message_id": message_id, "key": key, "removed": remove}


def _search_people(server: Server, args: dict[str, Any]) -> dict[str, Any]:
    query = args["query"].strip()
    if not query:
        raise ToolError("query must be a non-empty string")
    limit = args.get("limit", 10)
    directory = server.archive.directory()
    hits = search_people(
        server.settings,
        query,
        substrate_token=server.session.substrate_token(),
        directory=directory,
        limit=limit,
    )
    return {"people": hits}


def _create_chat(server: Server, args: dict[str, Any]) -> dict[str, Any]:
    members = list(args.get("members") or [])
    from_chat = args.get("from_chat")
    exclude = list(args.get("exclude") or [])
    if not members and not from_chat:
        raise ToolError("give at least one entry in members or from_chat")
    try:
        topic = clean_topic(args.get("topic"), required=False)
        from_chats = [parse_thread_ref(from_chat)] if from_chat else []
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    message = args.get("message")
    if isinstance(message, str) and message.strip() and too_long(message):
        raise ToolError("message too long for Teams")

    skype_token, _ = server.session.tokens()
    me = server.session.mri()
    if not me:
        raise ToolError("cannot determine own MRI from token")
    directory = server.archive.directory()
    sub_tok = server.session.substrate_token()
    try:
        kept, _skipped, excluded = collect_members(
            server.settings,
            skype_token,
            people=members,
            from_chats=from_chats,
            exclude=exclude,
            skip_mris={me},
            substrate_token=sub_tok,
            directory=directory,
        )
    except (ValueError, RuntimeError) as exc:
        raise ToolError(str(exc)) from exc
    except (httpx.HTTPStatusError, httpx.TransportError) as exc:
        raise ToolError(f"import roster failed: {failure(exc)}") from exc
    if not kept:
        raise ToolError("no other members left after exclusions")

    display_name = server.session.display_name()
    tid = _write(
        lambda: create_group_chat(
            server.settings,
            skype_token,
            me,
            [m["mri"] for m in kept],
            topic=topic,
            message=message,
            display_name=display_name,
            on_message_sent=lambda cid: note_sent(server.settings, cid),
        ),
        "create chat",
    )
    if directory is not None:
        directory.forget(tid)
    return {"thread_id": tid, "topic": topic, "members": kept, "excluded": excluded}


def _add_chat_members(server: Server, args: dict[str, Any]) -> dict[str, Any]:
    members = list(args.get("members") or [])
    from_chat = args.get("from_chat")
    exclude = list(args.get("exclude") or [])
    if not members and not from_chat:
        raise ToolError("give at least one entry in members or from_chat")
    try:
        tid = require_group_chat(args["thread_id"])
        from_chats = [parse_thread_ref(from_chat)] if from_chat else []
        share_ms, history_label = parse_history(args.get("history", "all"), days=args.get("history_days"))
    except ValueError as exc:
        raise ToolError(str(exc)) from exc

    skype_token, _ = server.session.tokens()
    directory = server.archive.directory()
    sub_tok = server.session.substrate_token()
    try:
        existing = fetch_thread_roster(server.settings, skype_token, tid, directory=directory)
        existing_mris = {m["mri"] for m in existing}
        kept, skipped, excluded = collect_members(
            server.settings,
            skype_token,
            people=members,
            from_chats=from_chats,
            exclude=exclude,
            skip_mris=existing_mris,
            substrate_token=sub_tok,
            directory=directory,
        )
    except (ValueError, RuntimeError) as exc:
        raise ToolError(str(exc)) from exc
    except (httpx.HTTPStatusError, httpx.TransportError) as exc:
        raise ToolError(f"fetch roster failed: {failure(exc)}") from exc

    if kept:
        _write(
            lambda: add_members(
                server.settings,
                skype_token,
                tid,
                [m["mri"] for m in kept],
                share_history_time=share_ms,
            ),
            "add members",
        )
        if directory is not None:
            directory.forget(tid)
    return {
        "thread_id": tid,
        "added": kept,
        "skipped_existing": skipped,
        "excluded": excluded,
        "history": history_label,
    }


def _remove_chat_member(server: Server, args: dict[str, Any]) -> dict[str, Any]:
    member = args["member"].strip()
    if not member:
        raise ToolError("member query is required")
    try:
        tid = require_group_chat(args["thread_id"])
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    skype_token, _ = server.session.tokens()
    directory = server.archive.directory()
    try:
        target = resolve_member_target(
            server.settings,
            skype_token,
            tid,
            member,
            creator_mri=server.session.mri(),
            substrate_token=server.session.substrate_token(),
            directory=directory,
        )
    except (ValueError, RuntimeError) as exc:
        raise ToolError(str(exc)) from exc
    except (httpx.HTTPStatusError, httpx.TransportError) as exc:
        raise ToolError(f"fetch roster failed: {failure(exc)}") from exc

    _write(lambda: remove_member(server.settings, skype_token, tid, target["mri"]), "remove member")
    if directory is not None:
        directory.forget(tid)
    return {"thread_id": tid, "removed": target}


def _rename_chat(server: Server, args: dict[str, Any]) -> dict[str, Any]:
    try:
        tid = require_group_chat(args["thread_id"])
        cleaned = clean_topic(args["topic"], required=True)
        assert cleaned is not None
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    skype_token, _ = server.session.tokens()
    _write(lambda: rename_chat(server.settings, skype_token, tid, cleaned), "rename chat")
    if directory := server.archive.directory():
        directory.forget(tid)
    return {"thread_id": tid, "topic": cleaned}


def _login(server: Server, args: dict[str, Any]) -> dict[str, Any]:
    state = server.session.login()
    if state.get("state") == "signed_out":
        raise ToolError(f"sign-in failed: {state.get('reason')}")
    return state


TOOLS: tuple[Tool, ...] = (
    Tool(
        "find_chats",
        "Find chats by label, topic, participant or kind, newest activity first. Returns ids to use with "
        "the other tools.",
        {
            "query": {"type": "string", "description": "matched against label, topic and participant names"},
            "participant": {"type": "string", "description": "a member's name (part of it) or MRI"},
            "kind": {"type": "string", "enum": ["private", "group", "meeting", "channel", "system"]},
            "since": {"type": "string", "description": "ISO date/datetime: only chats active at/after"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        },
        _find_chats,
    ),
    Tool(
        "read_messages",
        "Messages of one chat as plain text, oldest first, inside [since, until). A cut page carries "
        "`next_since` to resume from. `cards`: one text line per app or bot card ([] when none); from the "
        f"archive, a stale card is first asked again of its app: requests stop at {_CARDS_BUDGET:.0f} s per "
        f"call, saving to a busy cards.db can take up to {2 * _BUSY_TIMEOUT:.0f} s more.",
        {
            "thread_id": {"type": "string"},
            "since": {"type": "string", "description": "ISO date/datetime (UTC unless an offset is given)"},
            "until": {"type": "string", "description": "ISO date/datetime; a date covers its whole day"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 500},
        },
        _read_messages,
        required=("thread_id",),
    ),
    Tool(
        "search_messages",
        "Find messages whose text contains a word or phrase (case and accents ignored), newest first, across "
        "the chats active in the window or inside one chat. `since` defaults to 7 days back. `cards`: as "
        "read_messages, never asked again.",
        {
            "query": {"type": "string"},
            "since": {"type": "string", "description": "ISO date/datetime; default: 7 days ago"},
            "until": {"type": "string", "description": "ISO date/datetime; a date covers its whole day"},
            "thread_id": {"type": "string", "description": "search this chat only"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        },
        _search_messages,
        required=("query",),
    ),
    Tool(
        "read_transcript",
        "Meeting transcripts of a chat, of two kinds. Without `message_id` or `call`: `recordings` (Teams "
        "recordings, whether each has a transcript) and `follows` (calls miniteams followed and transcribed "
        "live: call, kind, started, join outcome and error, lines, `live` while still being written). With "
        "`message_id`: a recording's turns (speaker, start offset, text). With `call`: a followed call's "
        "lines (t, end, speaker, mri, text, engine) and its joins; readable during the call. Both page by "
        "offset.",
        {
            "thread_id": {"type": "string"},
            "message_id": {"type": "string", "description": "a recording, from `recordings`"},
            "call": {"type": "string", "description": "a followed call id, from `follows`"},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
        },
        _read_transcript,
        required=("thread_id",),
    ),
    Tool(
        "search_transcripts",
        "Find spoken lines whose text contains a word or phrase (case and accents ignored), newest first, "
        "in calls miniteams followed and in Teams recording transcripts, across chats or inside one. "
        "`since` / `until` filter on the line's time; `since` defaults to 7 days back. Each hit: source "
        "(follow or recording), thread_id, chat, call or message_id (for read_transcript), speaker, time, "
        "text, and `context`: the lines around it.",
        {
            "query": {"type": "string"},
            "since": {"type": "string", "description": "ISO date/datetime; default: 7 days ago"},
            "until": {"type": "string", "description": "ISO date/datetime; a date covers its whole day"},
            "thread_id": {"type": "string", "description": "search this chat only"},
            "context": {"type": "integer", "minimum": 0, "maximum": 5, "description": "lines each side; 1"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        },
        _search_transcripts,
        required=("query",),
    ),
    Tool(
        "search_people",
        "Search people in the Teams directory (native Substrate suggestions) and local names.db by name or "
        "email. Returns MRI, display name, email, job title, and source.",
        {
            "query": {"type": "string", "description": "name or email fragment"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        },
        _search_people,
        required=("query",),
    ),
    Tool(
        "send_message",
        "Post a message to a chat as you, now or at `send_at` (Teams holds it until then). Get "
        "the chat id from find_chats; `48:notes` is your own Notes. `text` is required unless "
        "`images` or `attachments` is non-empty. Markdown and :shortcode: render as in "
        "the chat page; `@Full Name`, `@First`, `@Last` or a name's first words (`@First Middle`, up to "
        "four) mentions a member (`@everyone` the chat), "
        "`@{Who|label}` mentions the member Who names (any of those forms) shown as `label`, read raw up "
        "to its `}` (the label: one line, no `|` or `}`, no tab or other blank but the space, no control, "
        "format, private-use or unassigned character; empty: the full name), `\\@` is a literal @. "
        "A name matching no member, or several (listed), is refused: nothing is sent. "
        "`images` sends inline pictures (PNG, JPEG, GIF, WebP; up to 8 images, 10 MiB each, 40 MiB total) "
        "and `attachments` uploads files to OneDrive and shares them with chat members (up to 10 files, "
        "100 MiB each); both take absolute local paths only (miniteams config dir and `.env` are refused) "
        "and cannot be combined with `send_at`.",
        {
            "thread_id": {"type": "string"},
            "text": {
                "type": "string",
                "description": "message text; required unless images or attachments is non-empty",
            },
            "images": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "absolute local paths of inline images (PNG, JPEG, GIF, WebP; up to 8, 10 MiB each, "
                    "40 MiB total; not allowed with send_at)"
                ),
            },
            "attachments": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "absolute local paths of files to upload to OneDrive and share with chat members "
                    "(up to 10, 100 MiB each; not allowed with send_at)"
                ),
            },
            "send_at": {
                "type": "string",
                "description": (
                    "ISO 8601 datetime with an offset or Z (not supported with images or attachments)"
                ),
            },
        },
        _send_message,
        read_only=False,
        required=("thread_id",),
    ),
    Tool(
        "list_scheduled",
        "Messages Teams is holding for later: id, chat, send time, text. Sent and cancelled ones are "
        "left out.",
        {"thread_id": {"type": "string", "description": "only this chat"}},
        _list_scheduled,
        read_only=False,
    ),
    Tool(
        "cancel_scheduled",
        "Drop a pending scheduled message so it is never sent.",
        {"thread_id": {"type": "string"}, "message_id": {"type": "string"}},
        _cancel_scheduled,
        read_only=False,
        destructive=True,
        required=("thread_id", "message_id"),
    ),
    Tool(
        "update_scheduled",
        "Move a pending scheduled message to another time, rewrite its text, or both.",
        {
            "thread_id": {"type": "string"},
            "message_id": {"type": "string"},
            "send_at": {"type": "string", "description": "ISO 8601 datetime with an offset or Z"},
            "text": {"type": "string"},
        },
        _update_scheduled,
        read_only=False,
        destructive=True,
        required=("thread_id", "message_id"),
    ),
    Tool(
        "update_message",
        "Replace the text of a message you sent, by chat id and message id.",
        {"thread_id": {"type": "string"}, "message_id": {"type": "string"}, "text": {"type": "string"}},
        _update_message,
        read_only=False,
        destructive=True,
        required=("thread_id", "message_id", "text"),
    ),
    Tool(
        "react",
        "Add or remove your reaction on a message, by chat id and message id. `key` is case-sensitive: "
        "like, heart, laugh, surprised, sad, angry, 1f525_fire, yes-tone1, or an organisation emoji's key.",
        {
            "thread_id": {"type": "string"},
            "message_id": {"type": "string"},
            "key": {"type": "string"},
            "remove": {"type": "boolean", "description": "remove your reaction instead"},
        },
        _react,
        read_only=False,
        destructive=True,
        required=("thread_id", "message_id", "key"),
    ),
    Tool(
        "create_chat",
        "Create a named private group chat with the specified members and/or human members imported from "
        "another conversation (excluding bots/apps and any `exclude` entries). Creator is always included.",
        {
            "members": {
                "type": "array",
                "items": {"type": "string"},
                "description": "person names, emails, or raw 8: MRIs",
            },
            "topic": {"type": "string", "description": "group chat title"},
            "from_chat": {
                "type": "string",
                "description": (
                    "source conversation id or Teams /l/chat/... link whose human members are imported"
                ),
            },
            "exclude": {
                "type": "array",
                "items": {"type": "string"},
                "description": "name fragments or MRIs to drop from the roster",
            },
            "message": {"type": "string", "description": "optional first message to send"},
        },
        _create_chat,
        read_only=False,
    ),
    Tool(
        "add_chat_members",
        "Add members (and/or human members imported from another chat) to an existing private group chat, "
        "skipping people already present. Shares all history by default (`all`); use `none` or `days` "
        "(with `history_days`) to restrict.",
        {
            "thread_id": {
                "type": "string",
                "description": "target private group chat id or /l/chat/... link",
            },
            "members": {
                "type": "array",
                "items": {"type": "string"},
                "description": "person names, emails, or raw 8: MRIs",
            },
            "from_chat": {
                "type": "string",
                "description": "source conversation id or /l/chat/... link whose human members are imported",
            },
            "exclude": {
                "type": "array",
                "items": {"type": "string"},
                "description": "name fragments or MRIs to drop",
            },
            "history": {"type": "string", "enum": ["all", "none", "days"]},
            "history_days": {"type": "integer", "minimum": 1},
        },
        _add_chat_members,
        read_only=False,
        required=("thread_id",),
    ),
    Tool(
        "remove_chat_member",
        "Remove a member (or 'me' to leave) from an existing private group chat. Removing someone does not "
        "un-share history they could already read.",
        {
            "thread_id": {
                "type": "string",
                "description": "target private group chat id or /l/chat/... link",
            },
            "member": {"type": "string", "description": "member name, email, raw 8: MRI, or 'me'"},
        },
        _remove_chat_member,
        read_only=False,
        destructive=True,
        required=("thread_id", "member"),
    ),
    Tool(
        "rename_chat",
        "Set or change the topic (display name) of an existing private group chat.",
        {
            "thread_id": {
                "type": "string",
                "description": "target private group chat id or /l/chat/... link",
            },
            "topic": {"type": "string", "description": "new group chat title"},
        },
        _rename_chat,
        read_only=False,
        required=("thread_id", "topic"),
    ),
    Tool(
        "login",
        "Sign the server in when its cached credential is dead or absent: returns `signed_in`, or "
        "`pending` with a URL for the user to open and a code to enter there. "
        "Reads on a reachable archive never need it.",
        {},
        _login,
    ),
)


# --- protocol ---


class Server:
    def __init__(
        self,
        settings: Settings,
        data_dir: Path,
        *,
        read_only: bool = False,
        stdin: IO[str] | None = None,
        stdout: IO[str] | None = None,
    ) -> None:
        self.settings = settings
        self.archive = Archive(data_dir.resolve(), settings)
        self.session = Session(settings)
        self.read_only = read_only
        self._in = stdin or sys.stdin
        self._out = stdout or sys.stdout
        self._out_lock = threading.Lock()  # notifications may come from another thread later

    def api(self) -> ApiReader:
        """A reader on the chat service with fresh tokens; raises the login ToolError when signed out."""
        skype_token, bearer = self.session.tokens()
        directory = self.archive.directory()
        assert directory is not None  # a Server always has settings
        directory.refresh()
        directory.set_token(skype_token, bearer)
        return ApiReader(self.settings, skype_token, directory, record=message_record)

    def drafts(self) -> DraftsStore:
        ic3, region = self.session.proxy()
        return DraftsStore(ic3, region)

    def tools(self) -> list[Tool]:
        return [t for t in TOOLS if t.read_only or not self.read_only]

    def serve(self) -> int:
        """Read requests until EOF. Every line written is one JSON-RPC message."""
        if directory := self.archive.directory():
            directory.start_roster_import(self.archive.data_dir)
        for line in self._in:
            if not line.strip():
                continue
            response = self.handle(line)
            if response is not None:
                self.write(response)
        return 0

    def write(self, message: dict[str, Any]) -> None:
        with self._out_lock:
            self._out.write(json.dumps(message, ensure_ascii=False, default=str) + "\n")
            self._out.flush()

    def handle(self, line: str) -> dict[str, Any] | None:
        """One request line → its response, or None for a notification."""
        try:
            request = json.loads(line)
        except ValueError:
            return _error(None, _PARSE_ERROR, "parse error")
        if not isinstance(request, dict) or not isinstance(request.get("method"), str):
            req_id = request.get("id") if isinstance(request, dict) else None
            return _error(req_id, _INVALID_REQUEST, "invalid request")
        method, params, req_id = request["method"], request.get("params") or {}, request.get("id")
        notification = "id" not in request
        try:
            result = self._dispatch(method, params if isinstance(params, dict) else {})
        except RpcError as exc:
            return None if notification else _error(req_id, exc.code, str(exc))
        except Exception as exc:  # noqa: BLE001 — a failing handler must not take the server down
            log.error("mcp_request_failed", method=method, error=str(exc), error_type=type(exc).__name__)
            return None if notification else _error(req_id, -32603, f"internal error: {exc}")
        return None if notification else {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _dispatch(self, method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            asked = str(params.get("protocolVersion") or "")
            return {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "miniteams", "version": __version__},
                "instructions": _INSTRUCTIONS,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [t.spec() for t in self.tools()]}
        if method == "tools/call":
            return self._call(params)
        if method.startswith("notifications/"):
            return None
        raise RpcError(_METHOD_NOT_FOUND, f"method not found: {method}")

    def _call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = str(params.get("name") or "")
        tool = next((t for t in self.tools() if t.name == name), None)
        if tool is None:
            raise RpcError(_INVALID_PARAMS, f"unknown tool: {name}")
        args = _validate(tool, params.get("arguments"))
        try:
            result = tool.handler(self, args)
        except ToolError as exc:
            return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, default=str)}]}


def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}
