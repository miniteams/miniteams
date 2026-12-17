"""`miniteams web`: one local page listing conversations newest-activity-first (spec 002).

One process, one port: `websockets.serve` answers `GET /` with the bundled page and upgrades
`/ws`, over which the server pushes the whole row list (small: `--limit` rows) on connect and
on every change. No REST layer: the page verbs ride the same socket.

Routes: `/` the board page, `/chat/<thread>` a chat page, `/media/<thread>/<file>` and `/emoji/<id>`
archived and custom-emoji images (`/media/<thread>/<id>?host=` or `?giphy=` fetches an image not archived
yet), `/gif?url=` a pasted GIF fetched from its public https address, `/ws` the socket (`/ws?chat` for a chat
page).

Bind is `127.0.0.X:PORT` with X and PORT drawn once and persisted (`web.json`) so the URL
survives restarts; a persisted bind that is taken fails the start rather than move. The whole 127/8 is
loopback on Linux, no interface setup needed. Pages are static shells; every route carrying data needs
the `mt` cookie, the persisted `web-secret`. A browser gets it by loading `http://<bind>/#<token>`: the
page trades the single-use token at `/auth`; `web.json` (0600) holds the current one. The secret never
goes through argv, the terminal or the history.
"""

import asyncio
import base64
import contextlib
import copy
import errno
import functools
import hashlib
import hmac
import ipaddress
import itertools
import json
import os
import random
import re
import secrets
import sqlite3
import stat
import sys
import time
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from http import HTTPStatus
from importlib.resources import files
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, quote, unquote, urlsplit

import httpx
import structlog
from websockets.asyncio.server import ServerConnection, broadcast, serve
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response
from websockets.typing import Origin

from .archive_store import latest_message, read_chats
from .auth import token_source
from .card_refresh import CardRefresher, CardStore
from .chat_verbs import (
    _DEADLINES,
    ANY_VALUE,
    CARDS_MARK,
    MSG_ID_RE,
    ArchiveUnavailable,
    ChatVerbs,
    Handler,
    answer,
    archive_dir,
    chat_record,
    close_archive_pool,
    index_label,
    io,
    name_activity,
    reply,
    stuck_archive_threads,
)
from .chats import chat_kind, fetch_conversations, is_meeting, is_private, last_activity
from .config import Settings, write_private
from .directory import Directory, is_person, roster_label, sender_name
from .dump import fetch_history
from .emojis import EmojiCache, TeamsArt
from .group_chat import (
    add_members,
    clean_topic,
    create_group_chat,
    fetch_thread_roster,
    filter_roster,
    parse_history,
    parse_thread_ref,
    remove_member,
    rename_chat,
    require_group_chat,
    search_people,
    validate_person_mris,
)
from .http import failure
from .images import MAX_IMAGE_BYTES
from .messages import (
    is_activity,
    is_deleted,
    is_edited,
    is_me,
    mention_kind,
    message_ms,
    reaction_emoji,
    snippet,
    thread_of,
)
from .names_store import now_ms
from .presence import FORCE, Presence, dm_ids, dm_peer, open_cache, person
from .receipts import EVENT as RECEIPT_EVENT
from .receipts import Receipts
from .sections import Sections
from .send import mark_read, set_alerts
from .stream import LinkState, run_forever

log = structlog.get_logger()

_YOU = "You"  # own messages, as Teams' chat list shows them
# Ad-hoc calls name who started them; scheduled meetings carry an empty list.
_CALL_STARTER_RE = re.compile(
    r'<partlist[^>]*\btype\s*=\s*"started"[^>]*>.*?<part\s+identity="([^"]+)"', re.S
)
_LABEL_CONCURRENCY = 8
_HISTORY_PAGE = 20  # history fetched per row at bootstrap: stub resolution + mention scan
_COUNT_RE = re.compile(r" · \d+p$")  # a label's member count, as roster_label writes it
_MENTION_SCAN = 50  # newest rows whose history is scanned for mentions at bootstrap
_FIRST_CHUNK = 50  # rows the background fill paints before walking the rest of the listing
_SEED_REREAD = 30.0  # seconds before the archive index is worth re-reading for a name
# Default table depth: seeded rows cost no API call, a fetched one costs two.
_LIMIT_SEEDED = 400
_LIMIT_BARE = 250
# Snippets that mean "the listing did not say": the archive may know better.
_STUB_SNIPPETS = ("🗑 deleted", "📎 attachment")
_PAGE_POLL = 2.0  # seconds between widget.html mtime checks (dev reload)
_TYPING_TTL = 10.0  # seconds; Teams does not always send ClearTyping
_SCRIPT_RE = re.compile(r"<script>(.*?)</script>", re.DOTALL)
# Thread activity that changes the label (topic, member count): drop the cached thread info.
# Someone reading a chat is not activity: bumping the row on it would defeat "seen".
_DELETE_MEMBER = "ThreadActivity/DeleteMember"
_SILENT_TYPES = {RECEIPT_EVENT}
_FALLBACK_EXCLUDE = frozenset({_DELETE_MEMBER, RECEIPT_EVENT})
_RELABEL_TYPES = {"ThreadActivity/TopicUpdate", "ThreadActivity/AddMember", _DELETE_MEMBER}
_ACTIVITY_KEYS = ("last_activity", "last_id", "sender", "text")
_PREF_DEFAULTS: dict[str, bool] = {"ignore_member_removed": False}
MAX_FRAME = MAX_IMAGE_BYTES + (1 << 20)  # one pasted image per binary frame, plus room for a long JSON verb
_BIND_ATTEMPTS = 3  # redraws when a first run's drawn port turns out taken
_CLOSE_GRACE = 12.0  # seconds pages get to close at exit: above websockets' close_timeout (10)
_RELAY_QUEUE = 256  # live events waiting for their followers; past it one is dropped, the stream never waits
_RELAY_MAX = 10.0  # seconds one relay may take (name lookups included) before the next one goes
_MEDIA_BACKOFF = 30.0  # seconds relayed records skip the media folder after a read outlived its deadline
_CARD_STORE_IO = 2  # cards.db reads and writes (and card row rebuilds) on the archive pool at once
_COOKIE_FILE = "web-secret"
_SECRET_RE = re.compile(r"[\w-]{32,}", re.ASCII)
_COOKIE = "mt"
_COOKIE_AGE = 365 * 24 * 3600
_TOKEN_HEADER = "X-Miniteams-Token"
_PRESENCE_PEERS = 50  # 1:1 rows whose peer's presence is followed, newest first (spec 015)
_PRESENCE_AUTHORS = 50  # authors one chat page may ask presence for
_PRESENCE_MAX = 100  # people followed in all, in one post: upstream chunks at 100, the spike tested 50

type OpenTarget = Literal["app", "web", "chat", "split"]


def read_up_to(props: dict[str, Any] | None) -> str:
    """Id of the newest message Teams considers read (`consumptionhorizon` = "<id>;<ts>;<x>")."""
    horizon = str((props or {}).get("consumptionhorizon") or "")
    return horizon.split(";", 1)[0]


def is_unread(last_id: str, read_id: str) -> bool:
    """Message ids are ms-epoch strings: newer than the horizon ⇒ unread (on every device)."""
    if not last_id or not read_id:
        return False  # nothing known: do not shout
    if last_id.isdigit() and read_id.isdigit():
        return int(last_id) > int(read_id)
    return last_id > read_id


def read_at_ms(props: dict[str, Any] | None) -> int:
    """Time Teams last considered the chat read (2nd `consumptionhorizon` field, ms epoch).

    Compared against a mention's *time* rather than its message id: an edit that adds a mention
    keeps the original id, so an id comparison would call a late-added mention already read."""
    horizon = str((props or {}).get("consumptionhorizon") or "")
    parts = horizon.split(";")
    return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0


def is_muted(props: dict[str, Any] | None) -> bool:
    """Teams' own mute: `alerts` is the string "false"; absent or "true" is not muted."""
    return str((props or {}).get("alerts", "true")).lower() == "false"


def _ms(iso: str | None) -> int:
    """ISO-8601 Z timestamp → ms epoch; 0 when missing or unparsable (never raises)."""
    if not iso:
        return 0
    try:
        return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def mention_time(resource: dict[str, Any]) -> tuple[str, bool]:
    """(ISO time the mention became visible, edited?): `edittime` (ms) when edited, else compose."""
    edit = str((resource.get("properties") or {}).get("edittime") or "")
    if edit.isdigit():
        return _iso(int(edit)), True
    return str(resource.get("composetime") or resource.get("originalarrivaltime") or ""), False


def deep_link(thread_id: str, msg_id: str, scheme: str = "https") -> str:
    """Teams link opening the chat at a message; `msteams` targets the desktop client.

    The client (teams-for-linux) falls back to a full navigation to the link's host, which a
    redirecting host aborts silently — so the msteams form uses the host the client itself loads.
    """
    host = "teams.cloud.microsoft" if scheme == "msteams" else "teams.microsoft.com"
    ctx = quote('{"contextType":"chat"}', safe="")
    thread = quote(thread_id, safe="")
    if not msg_id:  # no message to land on (activity known only from the thread version)
        return f"{scheme}://{host}/l/chat/{thread}/conversations?context={ctx}"
    return f"{scheme}://{host}/l/message/{thread}/{msg_id}?context={ctx}"


def in_scope(thread_id: str) -> bool:
    """V1 widget scope = private 1:1/group + meeting chats."""
    return is_private(thread_id) or is_meeting(thread_id)


def _seed_label(chat: dict[str, Any], me: str) -> str:
    """The name the widget would have fetched: topic, else the roster without me.

    The archive stores every participant, me included; `Directory.label` leaves me out, so reusing
    the stored label verbatim would name every 1:1 after its two members.
    """
    members = [m for m in chat["participants"] if isinstance(m, dict)]
    return roster_label(str(chat["topic"] or ""), members, me)


_NO_INDEX: tuple[int, ...] = (0, 0, 0, 0, 0)


def _index_stamp(data_dir: Path) -> tuple[int, ...]:
    """Identity of the index's content; `_NO_INDEX` when there is none to read."""
    try:
        st = (data_dir / "index.db").stat()
    except OSError:
        return _NO_INDEX
    try:
        # WAL mode: a live archiver's commits land in the -wal file, index.db only moves at checkpoints.
        wal = (data_dir / "index.db-wal").stat()
    except OSError:
        return (st.st_ino, st.st_mtime_ns, st.st_size, 0, 0)
    # A reader opening the index creates an empty -wal: that is no new content.
    return (st.st_ino, st.st_mtime_ns, st.st_size, wal.st_mtime_ns if wal.st_size else 0, wal.st_size)


def _reseed(
    data_dir: Path, me: str, known: tuple[int, ...] | None
) -> tuple[tuple[int, ...], dict[str, dict[str, Any]] | None]:
    """(index stamp, its seed), the seed None when the index is still the `known` one. Blocking."""
    stamp = _index_stamp(data_dir)  # before the read: a rewrite in between is caught by the next one
    return stamp, None if stamp == known else seed_from_archive(data_dir, me)


def seed_from_archive(data_dir: Path, me: str = "") -> dict[str, dict[str, Any]]:
    """Per-thread row material from `index.db`: what the per-row API fetches would have bought.

    An unusable archive is not an error — the caller falls back to fetching everything.
    """
    seeded: dict[str, dict[str, Any]] = {}
    try:
        # Inside the try: `read_chats` streams, so a missing or unreadable index raises on the
        # first row, not on the call.
        for chat in read_chats(data_dir):
            thread_id = str(chat["id"])
            if not in_scope(thread_id):
                continue
            conv = chat["raw"] if isinstance(chat["raw"], dict) else {}
            last = conv.get("lastMessage") or {}
            seeded[thread_id] = {
                "label": _seed_label(chat, me),
                "text": snippet(
                    str(last.get("messagetype") or ""), str(last.get("content") or ""), last.get("properties")
                ),
                "sender": _YOU
                if is_me(str(last.get("from") or ""), me)
                else str(last.get("imdisplayname") or ""),
                "read_id": read_up_to(conv.get("properties")),
                "read_at": read_at_ms(conv.get("properties")),
                "muted": is_muted(conv.get("properties")),
                "last_activity": last_activity(conv),
                "last_id": str(last.get("id") or ""),
                "last_type": str(last.get("messagetype") or ""),
                "dir": str(chat.get("dir") or ""),
            }
    except (OSError, sqlite3.Error) as exc:
        event = "archive_index_absent" if isinstance(exc, FileNotFoundError) else "archive_index_unusable"
        log.info(event, data_dir=str(data_dir), error=str(exc))
        return {}
    log.info("archive_index_read", chats=len(seeded), data_dir=str(data_dir))
    return seeded


async def row_from_conversation(
    conv: dict[str, Any], directory: Directory, label: str = ""
) -> dict[str, Any]:
    thread_id = str(conv.get("id") or "")
    last = conv.get("lastMessage") or {}
    msgtype = str(last.get("messagetype") or "")
    sender = "" if is_activity(msgtype) else await sender_of(last, directory)
    label = label or await directory.label(thread_id)
    if label == thread_id:  # thread lookup failed (rate limit…): the listing carries the topic
        label = str((conv.get("threadProperties") or {}).get("topic") or thread_id)
    last_id = str(last.get("id") or "")
    read_id = read_up_to(conv.get("properties"))
    return {
        "id": thread_id,
        "label": label,
        "last_activity": last_activity(conv),
        "last_id": last_id,
        "read_id": read_id,
        "read_at": read_at_ms(conv.get("properties")),
        "unread": is_unread(last_id, read_id),
        "muted": is_muted(conv.get("properties")),
        "mention": None,
        "sender": sender,
        "text": snippet(msgtype, str(last.get("content") or ""), last.get("properties")),
        "seen_at": None,
        "typing": [],
    }


def _from(resource: dict[str, Any]) -> str:
    return str(resource.get("from") or "").rsplit("/", 1)[-1]


async def sender_of(resource: dict[str, Any], directory: Directory | None) -> str:
    if str(resource.get("messagetype") or "") == "Event/Call":
        # `from` is the meeting organizer, not who joined or hung up: only an ad-hoc call's
        # "started" part names a person; a scheduled meeting's event has nobody to credit.
        started = _CALL_STARTER_RE.search(str(resource.get("content") or ""))
        if not started:
            return ""
        mri = started.group(1)
        if directory is None:
            return mri
        return _YOU if is_me(mri, directory.me) else await directory.display(mri)
    mri = str(resource.get("from") or "")
    name = resource.get("imdisplayname")
    if directory is None:
        return str(name or mri)
    # A typing event is current, and may carry no time of its own.
    seen = message_ms(resource) or (now_ms() if resource.get("messagetype") == "Control/Typing" else 0)
    directory.note_declared(mri, name, seen)
    if is_me(mri, directory.me):
        return _YOU
    return sender_name(mri, name, directory.known_name) or (await directory.display(mri) if mri else "")


def seeded_rows(seed: dict[str, dict[str, Any]], limit: int) -> dict[str, dict[str, Any]]:
    """The newest `limit` archived chats as display rows — the first paint, before any API call.

    The listing has not been walked yet, so this ordering is the archive's: a chat that moved while
    the widget was down sorts late until the real listing lands and the table is replaced.
    """
    newest = sorted(
        ((tid, row) for tid, row in seed.items() if row["last_activity"]),
        key=lambda kv: str(kv[1]["last_activity"]),
        reverse=True,
    )
    return {
        thread_id: {
            "id": thread_id,
            "label": row["label"] or thread_id,
            "last_activity": row["last_activity"],
            "last_id": row["last_id"],
            "read_id": row["read_id"],
            "read_at": row["read_at"],
            "unread": is_unread(row["last_id"], row["read_id"]),
            "muted": bool(row.get("muted")),
            "mention": None,
            "sender": row["sender"],
            "text": row["text"],
            "seen_at": None,
            "typing": [],
        }
        for thread_id, row in (newest[:limit] if limit else newest)
    }


def _activity_snap(row: dict[str, Any]) -> dict[str, str]:
    return {key: str(row.get(key) or "") for key in _ACTIVITY_KEYS}


def _apply_activity(row: dict[str, Any], snap: dict[str, str]) -> None:
    row.update({key: snap[key] for key in _ACTIVITY_KEYS})
    unread_id = "" if snap.get("synthetic_last_id") else row["last_id"]
    row["unread"] = is_unread(unread_id, str(row.get("read_id") or ""))


def _latest_eligible(
    messages: list[dict[str, Any]], *, exclude: frozenset[str] = _FALLBACK_EXCLUDE
) -> dict[str, Any] | None:
    """Newest board-eligible message in chronological `messages`, skipping `exclude` and Control."""
    for message in reversed(messages):
        msgtype = str(message.get("messagetype") or "")
        if not msgtype.startswith("Control/") and msgtype not in exclude:
            return message
    return None


async def _message_snap(message: dict[str, Any], directory: Directory | None, me: str = "") -> dict[str, str]:
    msgtype = str(message.get("messagetype") or "")
    when = str(message.get("composetime") or message.get("originalarrivaltime") or "")
    if is_activity(msgtype):
        sender = ""
    elif directory is not None:
        sender = await sender_of(message, directory)
    else:
        if me and is_me(str(message.get("from") or ""), me):
            sender = _YOU
        else:
            sender = str(message.get("imdisplayname") or "")
    props = message.get("properties") or {}
    text = "🗑 deleted" if is_deleted(props) else snippet(msgtype, str(message.get("content") or ""), props)
    return {
        "last_activity": when,
        "last_id": str(message.get("id") or ""),
        "sender": sender,
        "text": text,
    }


def _safe_seeded_dir(data_dir: Path, seeded_dir: str) -> Path | None:
    if not seeded_dir or "/" in seeded_dir or "\\" in seeded_dir or seeded_dir in (".", ".."):
        return None
    return data_dir / seeded_dir


async def _archived_chat_dir(data_dir: Path, thread_id: str, seeded_dir: str) -> Path | None:
    chat_dir = _safe_seeded_dir(data_dir, seeded_dir)
    if chat_dir is not None:
        return chat_dir
    with contextlib.suppress(ArchiveUnavailable):
        return await io("dir", archive_dir, data_dir, thread_id)
    return None


async def _resolve_delete_member(
    thread_id: str,
    directory: Directory | None,
    *,
    recent: list[dict[str, Any]] | None = None,
    recent_fetched: bool = False,
    data_dir: Path | None = None,
    seeded_dir: str = "",
    me: str = "",
) -> dict[str, str] | None:
    """Fallback activity snapshot for a chat headed by `ThreadActivity/DeleteMember`, else None."""
    msg = _latest_eligible(recent) if recent else None
    if msg is None and data_dir is not None:
        chat_dir = await _archived_chat_dir(data_dir, thread_id, seeded_dir)
        if chat_dir is not None:
            with contextlib.suppress(ArchiveUnavailable):
                msg = await io("history", latest_message, chat_dir, exclude_types=_FALLBACK_EXCLUDE)
    if msg is None and not recent_fetched and directory is not None:
        fetched = await _recent(thread_id, directory)
        msg = _latest_eligible(fetched)
    if msg is None:
        return None
    snap = await _message_snap(msg, directory, me)
    return snap if snap["last_activity"] else None


async def bootstrap(
    pages: Iterable[list[dict[str, Any]]],
    directory: Directory,
    limit: int,
    me: str = "",
    seen: dict[str, str] | None = None,
    seed: dict[str, dict[str, Any]] | None = None,
    rank_offset: int = 0,
    *,
    ignore_member_removed: bool = False,
    data_dir: Path | None = None,
    delete_member_raw: dict[str, dict[str, str]] | None = None,
    delete_member_fallback: dict[str, dict[str, str]] | None = None,
) -> dict[str, dict[str, Any]]:
    """In-scope conversations from the newest-first listing, capped at `limit` (0 = walk all).

    `seed` carries what the archive already knows (see `seed_from_archive`): the listing wins on
    every field it provides, the seed only spares the per-row fetches that would fill the gaps.
    """
    picked: list[dict[str, Any]] = []
    for page in pages:
        for conv in page:
            thread_id = str(conv.get("id") or "")
            if thread_id and in_scope(thread_id) and last_activity(conv):
                picked.append(conv)
            if limit and len(picked) >= limit:
                break
        if limit and len(picked) >= limit:
            break
    # Labels cost one thread fetch each; sequential that is ~80s for 50 rows. Bounded fan-out
    # keeps it a few seconds without hammering the chat service.
    gate = asyncio.Semaphore(_LABEL_CONCURRENCY)

    async def build(conv: dict[str, Any], rank: int) -> dict[str, Any]:
        async with gate:
            seeded = (seed or {}).get(str(conv.get("id") or "")) or {}
            row = await row_from_conversation(conv, directory, label=str(seeded.get("label") or ""))
            row["seen_at"] = (seen or {}).get(row["id"])
            # A listing message without `imdisplayname` costs a directory lookup; the archived copy
            # of the same message usually carries the name.
            row["sender"] = row["sender"] or str(seeded.get("sender") or "")
            if not row["read_id"] and seeded.get("read_id"):
                # The listing dropped the horizon (it happens on quiet chats); the archive kept it.
                row["read_id"] = str(seeded["read_id"])
                row["read_at"] = max(int(row["read_at"] or 0), int(seeded.get("read_at") or 0))
                row["unread"] = is_unread(row["last_id"], row["read_id"])
            stub = row["text"] in _STUB_SNIPPETS
            if stub and seeded.get("text") and seeded["text"] not in _STUB_SNIPPETS:
                # The listing's lastMessage has no `properties`, so a file or card post reads as a
                # deleted one; the archived copy has them. Trust it and skip the history page.
                row["text"] = str(seeded["text"])
                stub = False
            # Mentions need history, and history is the expensive part: scan the head of the list
            # only — an older chat surfaces its mention when it next moves.
            scan = bool(me) and rank < _MENTION_SCAN
            need_recent = stub or scan or not row["last_id"]
            recent = await _recent(row["id"], directory) if need_recent else []
            if stub:
                await _resolve_stub(row, recent, directory)
            raw_last = conv.get("lastMessage") or {}
            empty_last = not (raw_last.get("originalarrivaltime") or raw_last.get("composetime"))
            silent = frozenset(_SILENT_TYPES)
            top: dict[str, Any] | None = None
            if empty_last:
                # Meeting chats often omit `lastMessage` and bump `version` on read/member updates:
                # date the row from its newest real message so opening or removing a member never
                # promotes a dormant meeting to the top of the list.
                if recent:
                    top = _latest_eligible(recent, exclude=silent)
                if top is None and data_dir is not None:
                    chat_dir = await _archived_chat_dir(data_dir, row["id"], str(seeded.get("dir") or ""))
                    if chat_dir is not None:
                        with contextlib.suppress(ArchiveUnavailable):
                            top = await io("history", latest_message, chat_dir, exclude_types=silent)
                if top is not None:
                    snap = await _message_snap(top, directory, me)
                    if snap["last_activity"]:
                        snap["synthetic_last_id"] = "1"
                        _apply_activity(row, snap)
                    elif not row["last_id"] and snap["last_id"]:
                        row["last_id"] = snap["last_id"]
            elif not row["last_id"] and recent:
                if (top_msg := _latest_eligible(recent, exclude=silent)) is not None:
                    row["last_id"] = str(top_msg.get("id") or "")
            if scan:
                await _scan_mentions(row, recent, directory, me)
            last_type = str(raw_last.get("messagetype") or (top.get("messagetype") if top else "") or "")
            if last_type == _DELETE_MEMBER:
                if delete_member_raw is not None:
                    snap = _activity_snap(row)
                    if empty_last or not str(raw_last.get("id") or ""):
                        snap["synthetic_last_id"] = "1"
                    delete_member_raw[row["id"]] = snap
                if ignore_member_removed:
                    fallback = await _resolve_delete_member(
                        row["id"],
                        directory,
                        recent=recent,
                        recent_fetched=need_recent,
                        data_dir=data_dir,
                        seeded_dir=str(seeded.get("dir") or ""),
                        me=me,
                    )
                    if fallback is not None:
                        if empty_last:
                            fallback["synthetic_last_id"] = "1"
                        if delete_member_fallback is not None:
                            delete_member_fallback[row["id"]] = fallback
                        _apply_activity(row, fallback)
            return row

    rows = await asyncio.gather(*(build(conv, rank) for rank, conv in enumerate(picked, rank_offset)))
    return {row["id"]: row for row in rows}


async def _recent(thread_id: str, directory: Directory) -> list[dict[str, Any]]:
    """Last history page of a thread, chronological; [] on failure (bootstrap must survive)."""
    try:
        # pageSize=1 skips the newest message (window artefact); ask for a page and pick by id.
        return await asyncio.to_thread(
            fetch_history, directory.settings, directory.skype_token, thread_id, _HISTORY_PAGE, 1
        )
    except Exception as exc:  # noqa: BLE001 — cosmetic enrichment: keep the row as listed
        log.debug("history_fetch_failed", thread=thread_id, error=failure(exc))
        return []


def _mention_cleared(row: dict[str, Any], at: str) -> bool:
    """Seen after the mention, or read in Teams after it: nothing left to highlight."""
    at_ms = _ms(at)
    return _ms(row.get("seen_at")) >= at_ms or int(row.get("read_at") or 0) >= at_ms


def _mention_outranked(current: dict[str, Any] | None, kind: str) -> bool:
    """An uncleared direct mention is kept over a newer @everyone."""
    return current is not None and current.get("kind") == "me" and kind == "all"


async def _mention_of(resource: dict[str, Any], kind: str, directory: Directory | None) -> dict[str, Any]:
    at, edited = mention_time(resource)
    msgtype = str(resource.get("messagetype") or "")
    return {
        "kind": kind,
        "by": await sender_of(resource, directory),
        "text": snippet(msgtype, str(resource.get("content") or ""), resource.get("properties")),
        "at": at,
        "edited": edited,
        "msg_id": str(resource.get("id") or ""),
    }


async def _scan_mentions(
    row: dict[str, Any], recent: list[dict[str, Any]], directory: Directory, me: str
) -> None:
    """Newest still-visible mention in the page (a direct one over @everyone), else None."""
    best: dict[str, Any] | None = None
    for message in recent:
        kind = mention_kind(message, me)
        if kind is None:
            continue
        at, _ = mention_time(message)
        if _mention_cleared(row, at) or _mention_outranked(best, kind):
            continue
        # History is in compose order, but a mention added by edit is dated by its edit: compare
        # by `at`, and let a direct mention replace an @everyone whatever its date.
        if best is None or best["kind"] != kind or _ms(at) >= _ms(best["at"]):
            best = await _mention_of(message, kind, directory)
    row["mention"] = best


async def _resolve_stub(row: dict[str, Any], recent: list[dict[str, Any]], directory: Directory) -> None:
    """The listing's lastMessage drops `properties`, so a file/card post looks exactly like a
    deleted message. The history page tells them apart."""
    message = next((m for m in recent if str(m.get("id") or "") == row["last_id"]), None)
    if message is None:
        return
    msgtype = str(message.get("messagetype") or "")
    row["text"] = snippet(msgtype, str(message.get("content") or ""), message.get("properties"))
    if not is_activity(msgtype):
        row["sender"] = await sender_of(message, directory)


# --- bind address ---


def parse_bind(value: str) -> tuple[str, int]:
    host, _, port = value.rpartition(":")
    host = host.removeprefix("[").removesuffix("]")  # [::1]:PORT, the URL form
    if not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"expected ADDR:PORT, got {value!r}")
    address = ipaddress.ip_address(host)
    # The cookie travels in clear over plain HTTP: anything but loopback would hand it to the network.
    if not address.is_loopback:
        raise ValueError(f"refusing non-loopback bind {host!r}")
    # Canonical: the Host and Origin checks compare text, and a browser sends the compressed form.
    return str(address), int(port)


def netloc(host: str, port: int) -> str:
    """`host:port` as a URL and a Host header carry it: an IPv6 address goes in brackets."""
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def load_secret(settings: Settings) -> str:
    """The pages' cookie value, from `web-secret`; drawn and written owner-only when missing, or when
    the file could have been read or swapped by someone else (a symlink, group/other bits)."""
    path = settings.config_dir / _COOKIE_FILE
    try:
        secret = (_read_owner_only(path) or "").strip()
    except OSError as exc:
        raise RuntimeError(
            f"cannot read {path}: {exc.strerror or exc}; fix its permissions or delete it"
        ) from None
    if _SECRET_RE.fullmatch(secret):
        return secret
    secret = secrets.token_urlsafe(32)
    try:
        write_private(path, secret)
    except OSError as exc:
        raise RuntimeError(f"cannot write {path}: {exc.strerror or exc}") from None
    return secret


def _read_owner_only(path: Path) -> str | None:
    """`path`'s text; None when absent, a symlink, not a regular file of ours, or open to group/other."""
    try:
        # O_NOFOLLOW: a planted symlink fails with ELOOP; O_NONBLOCK: a planted FIFO must not hang the start.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ELOOP):
            return None
        raise
    with open(fd, encoding="utf-8", errors="replace") as fh:
        st = os.fstat(fd)
        ours = stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077
        return fh.read() if ours else None


def _draw_port() -> int:
    return random.randint(32768, 60999)


def _draw_bind() -> tuple[str, int]:
    # 127.0.0.1 is what every other local daemon binds; a random sibling avoids collisions and
    # keeps the widget off the well-known address (user request).
    return f"127.0.0.{random.randint(2, 254)}", _draw_port()


def _persisted_bind(settings: Settings) -> tuple[str, int] | None:
    """web.json's bind; None only when there is no web.json. Unusable, it is an error: redrawing would
    overwrite it and move the address under every browser and launcher."""
    found = read_web_json(settings.config_dir)
    return None if found is None else found[:2]


def read_web_json(config_dir: Path) -> tuple[str, int, str] | None:
    """web.json's validated bind and its launch token ("" when absent); None when there is no web.json,
    RuntimeError naming the file when it is unusable."""
    path = config_dir / "web.json"
    try:
        data = json.loads(path.read_text())
        host, port = parse_bind(netloc(str(data["host"]), int(data["port"])))
        return host, port, str(data.get("token") or "")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        reason = (
            f'missing "{exc.args[0]}"' if isinstance(exc, KeyError) else getattr(exc, "strerror", None) or exc
        )
        raise RuntimeError(
            f"cannot use {path}: {reason}; fix it, or delete it to draw a new address"
        ) from None


def save_bind(settings: Settings, host: str, port: int, token: str) -> None:
    """`web.json`: the bind, and the launch token a browser trades for the cookie."""
    write_private(settings.config_dir / "web.json", json.dumps({"host": host, "port": port, "token": token}))


async def _reap(proc: asyncio.subprocess.Process, opener: str) -> None:
    """Wait for an opener; a failing one is logged with the end of its stderr (else it fails silently)."""
    tail = b""
    if proc.stderr is not None:
        # Drained as it comes: a browser started here may live for hours and must never block on a full pipe.
        while chunk := await proc.stderr.read(4096):
            tail = (tail + chunk)[-2000:]
    if rc := await proc.wait():
        log.warning("opener_exit", opener=opener, rc=rc, stderr=tail.decode(errors="replace").strip())


def publish(settings: Settings, host: str, port: int, guarded: bool, token: str) -> bool:
    """Write `token` into web.json; False, writing nothing, when `guarded` (a --bind run) and web.json
    names another server, whose launch token lives there."""
    if guarded:
        try:
            if _persisted_bind(settings) not in (None, (host, port)):
                return False
        except RuntimeError:  # unusable web.json: not ours to overwrite from a --bind run
            return False
    save_bind(settings, host, port, token)
    return True


# --- server ---


# Failures that would hit every chat alike: the migration stops and retries on the next start.
_STOP_MIGRATION = frozenset(
    {HTTPStatus.UNAUTHORIZED, HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.TOO_MANY_REQUESTS}
)


def _stops_migration(exc: Exception) -> bool:
    """True for a failure of the token, the network or Teams itself; False for one about this chat only."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status in _STOP_MIGRATION or status >= HTTPStatus.INTERNAL_SERVER_ERROR
    return isinstance(exc, httpx.TransportError)


class Board:
    """Row table + connected pages. Every mutation ends in a broadcast of the full sorted list."""

    def __init__(
        self,
        rows: dict[str, dict[str, Any]],
        directory: Directory | None = None,
        reactions: bool = False,
        typing_ttl: float = _TYPING_TTL,
        seen_path: Path | None = None,
        muted_path: Path | None = None,
        sections_path: Path | None = None,
        prefs_path: Path | None = None,
        opener: list[str] | None = None,
        open_scheme: str = "msteams",
        browser: list[str] | None = None,
        me: str = "",
        busy: bool = False,
        seed: dict[str, dict[str, Any]] | None = None,
        data_dir: Path | None = None,
        seed_stamp: tuple[int, ...] = _NO_INDEX,
        cards: CardRefresher | None = None,
        substrate_token: Callable[[], str | None] | None = None,
    ) -> None:
        self.rows = rows
        self.directory = directory
        self._substrate_token = substrate_token
        self.me = me  # own MRI: what a mention has to name
        self.me_name = directory.known_name(me) if directory and me else ""  # stamped on sends, highlighted
        self.reactions = reactions
        self.typing_ttl = typing_ttl
        self.seen_path = seen_path
        self.muted_path = muted_path
        self.prefs_path = prefs_path
        self.prefs: dict[str, bool] = _load_prefs(prefs_path)
        self._pref_lock = asyncio.Lock()
        self._delete_member_raw: dict[str, dict[str, str]] = {}
        self._delete_member_fallback: dict[str, dict[str, str]] = {}
        self._seeded_provisional: set[str] = set()
        self._live_threads: set[str] = set()
        self.opener = opener  # argv for the deep link (Teams app clicks, Open in Teams); None = Teams web
        self.open_scheme = open_scheme
        self.browser = browser  # argv for a list row's Teams web links and chat pages; None = own browser
        self.base_url = ""  # http://host:port, set once bound: `chat` opens point back at us
        self.secret = ""  # the `mt` cookie every route needs: serve_board loads it, routes read it here
        self.token = secrets.token_urlsafe(24)  # single use: `/auth` trades it for the cookie
        self.publish: Callable[[str], bool] | None = None  # a new token into web.json, set by serve_board
        self.clients: set[ServerConnection] = set()
        self.pages: set[ServerConnection] = set()  # every socket, board or chat: all show the Teams link
        self.link: LinkState = "down"  # the stream's Teams session (spec 036)
        self._fill_busy = busy  # the page shows a spinner until the background fill says otherwise
        self._pref_busy = False
        self.seed = seed or {}
        self.data_dir = data_dir
        self._seed_read = time.monotonic()
        self._seed_stamp = seed_stamp  # `seed`'s index stamp, read with it: a stat here would block the loop
        self._seed_lock = asyncio.Lock()
        # (thread, sender MRI) → (expiry, the name announced): a name can change while they type.
        self._typing_timers: dict[tuple[str, str], tuple[asyncio.TimerHandle, str]] = {}
        self._follows: dict[ServerConnection, tuple[str, Path | None]] = {}  # socket → (thread, media dir)
        self._relays: asyncio.Queue[tuple[str, Callable[[], Awaitable[None]]]] = asyncio.Queue(_RELAY_QUEUE)
        self._relay_task: asyncio.Task[None] | None = None  # started by the first relay, ended by close()
        self._dropped: dict[str, int] = {}  # thread → relays dropped since the queue filled (one stall)
        self._media_down_until = 0.0  # monotonic; relayed records skip the media folder until then
        self.presence: Presence | None = None  # set by run(); None = no dots
        self.receipts: Receipts | None = None  # set by run(); None = no read receipts
        self._authors: dict[ServerConnection, list[str]] = {}  # chat socket → authors it shows
        self._forcing = False  # a status pick in flight (spec 036), board-wide: no older one lands last
        self.emojis = EmojiCache(directory)
        self.teams_art = TeamsArt(directory.settings.cache_dir / "teams-emojis" if directory else None)
        self.chat = ChatVerbs(
            directory,
            self.emojis,
            self._scope,
            me,
            self.me_name,
            data_dir,
            lambda thread_id: str(self.rows.get(thread_id, {}).get("last_id") or ""),
            cards,
            self._relay_queued,
        )
        # Ids are kept while their chat is off the board: the board holds only the newest chats.
        self.sections = Sections(sections_path, lambda: self.rows)
        board_first: dict[str, Handler] = {
            "seen": self._on_seen,
            "unseen": self._on_unseen,
            "read": self._on_read,
            "mute": self._on_mute,
            "unmute": self._on_unmute,
            "pref": self._on_pref,
            "people_search": self._on_people_search,
            "chat_roster": self._on_chat_roster,
            "chat_create": self._on_chat_create,
            "chat_add_members": self._on_chat_add_members,
            "chat_remove_member": self._on_chat_remove_member,
            "chat_rename": self._on_chat_rename,
            **self._section_handlers(),
        }
        board_last: dict[str, Handler] = {
            "board": self._on_board,
            "follow": self._on_follow,
            "dm": self._on_dm,
            "open": self._on_open,
            "authors": self._on_authors,
            "setpresence": self._on_setpresence,
        }
        # Dispatch order: a verb carrying several keys is handled as the first one listed.
        self._handlers: dict[str, Handler] = {**board_first, **self.chat.handlers(), **board_last}
        # Keys whose value is not a thread id string: how each one is recognised.
        self._accepts: dict[str, Callable[[Any], bool]] = {
            "board": lambda value: value is True,
            "authors": lambda value: isinstance(value, list),
            "setpresence": lambda value: True,  # a bad value gets a refusal, not silence
            "pref": lambda value: True,  # unknown key or bad value gets a refusal, not silence
            "chat_create": lambda value: isinstance(value, dict),
        }
        self._accepts |= dict.fromkeys(ANY_VALUE, lambda value: True)
        self._seen: dict[str, str] = _load_seen(seen_path)
        # Unbounded on purpose: one entry per chat whose mute changed live, a few hundred at most.
        self._live_mute: dict[str, bool] = {}
        for row in rows.values():
            row["seen_at"] = self._seen.get(row["id"])
            row.setdefault("muted", False)
            row.setdefault("mention", None)
            seeded_entry = self.seed.get(row["id"]) or {}
            if seeded_entry.get("last_type") == _DELETE_MEMBER:
                self._seeded_provisional.add(row["id"])
                self._delete_member_raw[row["id"]] = _activity_snap(row)
            elif seeded_entry and not seeded_entry.get("last_type") and not seeded_entry.get("last_id"):
                # Empty lastMessage fell back to `version`: allow bootstrap to replace it with a real date.
                self._seeded_provisional.add(row["id"])

    async def archived_label(self, thread_id: str) -> str:
        """The name the archive has for a chat, re-reading the index when it has moved on.

        The live lookup is what names a new chat; this is the fallback when it fails (a 429, or a
        chat we were removed from), and the archive may have learned the name after we started.
        """
        name = self._seeded_label(thread_id)
        if name or self.data_dir is None:
            return name
        # One at a time: a burst of unnamed chats (a reconnect replaying what it dropped) would
        # otherwise start one 12 MiB read each, all of them reading the same file.
        async with self._seed_lock:
            if time.monotonic() - self._seed_read < _SEED_REREAD:
                return ""  # too soon: even the stat is an NFS call, and it runs per unnamed event
            self._seed_read = time.monotonic()
            try:
                stamp, seed = await io("index", _reseed, self.data_dir, self.me, self._seed_stamp)
            except ArchiveUnavailable:
                return ""
            if seed is not None:
                self.seed, self._seed_stamp = seed, stamp
        return self._seeded_label(thread_id)

    def _seeded_label(self, thread_id: str) -> str:
        return str(self.seed.get(thread_id, {}).get("label") or "")

    @property
    def busy(self) -> bool:
        return self._fill_busy or self._pref_busy

    def set_busy(self, busy: bool) -> None:
        self._fill_busy = busy
        self.broadcast()

    def replace(
        self,
        rows: dict[str, dict[str, Any]],
        busy: bool = False,
        *,
        delete_member_raw: dict[str, dict[str, str]] | None = None,
        delete_member_fallback: dict[str, dict[str, str]] | None = None,
    ) -> None:
        """Swap the table for the freshly bootstrapped one, keeping what only the live page knows.

        A message landing during the fill created or moved a row: its `typing` and anything newer
        than what the fill saw must survive, or the page would visibly go backwards.
        """
        dm_raw = delete_member_raw or {}
        dm_fb = delete_member_fallback or {}
        ignore = self.prefs["ignore_member_removed"]
        for thread_id, row in rows.items():
            # A ConversationUpdate during the fill is newer than the listing's snapshot.
            row["muted"] = self._live_mute.get(thread_id, bool(row.get("muted")))
            live = self.rows.get(thread_id)
            if (
                live
                and thread_id not in self._seeded_provisional
                and str(live.get("last_activity") or "") > str(row.get("last_activity") or "")
            ):
                live["muted"] = row["muted"]  # a new message carries no mute: the snapshot's stands
                continue  # the stream already knows better than the listing did
            self._seeded_provisional.discard(thread_id)
            row["typing"] = live.get("typing", []) if live else []
            row["seen_at"] = self._seen.get(thread_id)
            row.setdefault("mention", None)
            if thread_id in dm_raw:
                self._delete_member_raw[thread_id] = dm_raw[thread_id]
                if thread_id in dm_fb:
                    self._delete_member_fallback[thread_id] = dm_fb[thread_id]
                # Reconcile if `ignore_member_removed` toggled while this chunk was bootstrapping.
                if ignore and thread_id in self._delete_member_fallback:
                    _apply_activity(row, self._delete_member_fallback[thread_id])
                elif not ignore:
                    _apply_activity(row, dm_raw[thread_id])
            else:
                self._delete_member_raw.pop(thread_id, None)
                self._delete_member_fallback.pop(thread_id, None)
            self.rows[thread_id] = row
        self._fill_busy = busy
        self.broadcast()

    def prune(self, keep: set[str], newer_than: str) -> int:
        """Drop the seeded rows the live listing did not return; returns how many went.

        Without this the table holds both sets — the archive's newest `--limit` chats *and* the
        listing's — so a widget whose archive lags doubles its row count and its payload. A row the
        stream touched since the walk started is not the listing's to disown.
        """
        gone = [
            thread_id
            for thread_id, row in self.rows.items()
            if thread_id not in keep
            and thread_id not in self._live_threads
            and str(row.get("last_activity") or "") <= newer_than
        ]
        for thread_id in gone:
            del self.rows[thread_id]
            self._delete_member_raw.pop(thread_id, None)
            self._delete_member_fallback.pop(thread_id, None)
            self._seeded_provisional.discard(thread_id)
        return len(gone)

    # --- seen marker (page verb) ---

    def mark_seen(self, thread_id: str, at: str | None = None) -> bool:
        """Stamp `at` (the activity the page showed when clicked) as seen; hidden until newer lands.

        A message that landed between render and click keeps the row visible: the stamp never
        exceeds what the user actually looked at.
        """
        row = self.rows.get(thread_id)
        if row is None or not row.get("last_activity"):
            return False
        # `at` comes from the page: an unparsable value must not become the stamp (ms 0 sorts first).
        stamp = min([at, row["last_activity"]], key=_ms) if at and _ms(at) else row["last_activity"]
        mention = row.get("mention")
        if mention:
            # A mention added by editing an old message is newer than the last activity: the
            # stamp must reach it, else the row would never leave the mention state.
            stamp = max([stamp, mention["at"]], key=_ms)
            row["mention"] = None
        self._seen[thread_id] = row["seen_at"] = stamp
        self._save_seen()
        self.broadcast()
        return True

    async def mark_read(self, thread_id: str) -> bool:
        """Page verb `read`: tell Teams the chat is read up to the row's last message.

        Nothing is changed locally: Teams answers with a ConversationUpdate that moves the
        read marker (and clears a mention) the same way a read on any other device does."""
        row = self.rows.get(thread_id)
        if row is None or not row.get("last_id") or self.directory is None:
            return False
        read_id = str(row.get("read_id") or "")
        # Idempotent: avoid bumping Teams `version` on already-read chats (empty-lastMessage meetings).
        if read_id and not is_unread(str(row["last_id"]), read_id) and not row.get("mention"):
            return True
        try:
            await asyncio.to_thread(
                mark_read, self.directory.settings, self.directory.skype_token, thread_id, row["last_id"]
            )
        except Exception as exc:  # noqa: BLE001 — a failed read marker must not drop the socket
            log.warning("mark_read_failed", thread=thread_id, error=failure(exc))
            return False
        return True

    # --- followed chats (spec 011) ---

    def _scope(self, ws: ServerConnection | None, thread_id: str) -> bool:
        # Off the board, only a followed chat of the widget's scope: never a channel.
        return thread_id in self.rows or (in_scope(thread_id) and self._following(ws, thread_id))

    def _following(self, ws: ServerConnection | None, thread_id: str) -> bool:
        return ws is not None and self._follows.get(ws, ("", None))[0] == thread_id

    async def follow(self, ws: ServerConnection, thread_id: str) -> dict[str, Any]:
        """Page verb `follow`: this socket receives the thread's live messages from now on."""
        try:
            chat_dir = await io("dir", archive_dir, self.data_dir, thread_id)
        except ArchiveUnavailable:
            return {"follow": thread_id, "error": "archive unavailable"}
        if chat_dir is None and thread_id not in self.rows:
            return {"follow": thread_id, "error": "unknown chat"}
        self._follows[ws] = (thread_id, chat_dir / "media" if chat_dir else None)
        if self.receipts is not None:
            self.receipts.retain({tid for tid, _ in self._follows.values()})
            self.receipts.open(thread_id)
        row = self.rows.get(thread_id)
        label = str(row.get("label") or "") if row else await self.archived_label(thread_id)
        if not label and chat_dir is not None:  # a channel, or a chat the seed lacks: the index names it
            with contextlib.suppress(ArchiveUnavailable):  # the page shows the id rather than nothing
                label = await io("label", index_label, self.data_dir, thread_id)
        # `opener` tells the page whether Open in Teams goes through the server or its own new tab.
        kind = chat_kind(thread_id)
        frame: dict[str, Any] = {
            "follow": thread_id,
            "ok": True,
            "kind": kind,
            "label": label or thread_id,
            "opener": self.opener is not None,
            "page": page_version("chat.html"),  # an open tab reloads when chat.html changed
            "read_only": not in_scope(thread_id),  # `send` refuses channels: no composer for them
            # Live frames only say what changes: who already types is in the timers, board row or not.
            "typing": [
                {"name": n, "mri": mri}
                for (tid, mri), (_, n) in self._typing_timers.items()
                if tid == thread_id and n != _YOU
            ],
        }
        # Spec 022: the members popover opens on the label's count only (none on a 1:1, a channel's would
        # be its whole team); unnamed group chats fetch their roster on demand when #mpop opens (spec 048).
        if not in_scope(thread_id) or not _COUNT_RE.search(frame["label"]):
            frame["people"] = None
        elif (roster := await self.chat.roster_now(thread_id)) is not None:
            frame |= roster
        else:
            self.chat.roster_later(ws, thread_id, lambda: self._following(ws, thread_id))
        return frame

    async def dm(self, mri: str) -> dict[str, Any]:
        """Page verb `dm` (spec 023): my 1:1 with `mri`, from the board rows then the archive index; no
        Teams call."""
        ids = dm_ids(self.me, mri)
        if not ids:
            return {"dm": mri, "error": "unknown person"}
        found = next((tid for tid in ids if tid in self.rows), "")
        if not found and self.data_dir is not None:
            try:
                found = await io("dir", _indexed, self.data_dir, ids)
            except ArchiveUnavailable:
                return {"dm": mri, "error": "archive unavailable"}
        # `chat`, not `thread`: the page drops a frame whose `thread` is not the chat it shows.
        return {"dm": mri, "chat": found} if found else {"dm": mri, "error": "no private chat with them yet"}

    async def _forward(
        self, thread_id: str, resource_type: Any, resource: dict[str, Any], msgtype: str
    ) -> None:
        """Relay a followed thread's message, edit or typing to the sockets following it."""
        medias = [media for tid, media in self._follows.values() if tid == thread_id]
        if not medias:
            return
        media = medias[0]
        if resource_type == "NewMessage" and msgtype in ("Control/Typing", "Control/ClearTyping"):
            if is_me(_from(resource), self.me):
                return
            if msgtype == "Control/Typing":
                name = self._typing_arm(thread_id, _from(resource), await sender_of(resource, self.directory))
                # The MRI: the page's tooltip of an "Unknown user" (038-AC6).
                self._relay_now(thread_id, {"typing": name, "on": True, "mri": _from(resource)})
            else:
                self._typing_stop(thread_id, _from(resource), self._relay_now)
            return
        if resource_type not in ("NewMessage", "MessageUpdate"):
            return
        if msgtype.startswith("Control/") or msgtype in _SILENT_TYPES:
            return
        record = await self._record(resource, thread_id, media)
        await name_activity([record], self.directory, self.me)
        if "content" not in resource:
            del record["html"]  # a partial update (reaction): the page keeps the body it has
            record.pop(CARDS_MARK, None)  # nor can a refresh rebuild it whole
        if resource_type == "NewMessage" and not is_activity(msgtype):
            self._typing_stop(thread_id, _from(resource), self._relay_now)  # their message ends it
        self.chat.cards_shown(thread_id, [record])  # its refresh starts once this frame is out
        self._relay_now(thread_id, {"msg" if resource_type == "NewMessage" else "edit": record})

    async def _record(self, resource: dict[str, Any], thread_id: str, media: Path | None) -> dict[str, Any]:
        """The relayed record; past a media read's deadline, records skip the folder for a while."""
        custom, images = self.emojis.custom(), self.emojis.images()
        name_for = self.directory.name_for if self.directory else None
        known_name = self.directory.known_name if self.directory else None
        if media is not None and time.monotonic() >= self._media_down_until:
            build = functools.partial(
                chat_record,
                resource,
                thread_id,
                self.me,
                media,
                custom,
                name_for,
                images,
                known_name=known_name,
            )
            try:
                return await io("relay", self.chat.with_cards, thread_id, resource, media, build)
            except ArchiveUnavailable:
                self._media_down_until = time.monotonic() + _MEDIA_BACKOFF
                log.warning("follow_media_unavailable", thread=thread_id, retry_in=_MEDIA_BACKOFF)
        # Without a media folder sanitising reads no file: cheap enough for the loop. The stored cards
        # (spec 037) are not read here: its refresh reads them and pushes any this record lacks.
        build = functools.partial(
            chat_record, resource, thread_id, self.me, None, custom, name_for, images, known_name=known_name
        )
        return self.chat.with_cards(thread_id, resource, None, build, stored=False)

    def _followers(self, thread_id: str) -> list[ServerConnection]:
        return [ws for ws, (tid, _) in self._follows.items() if tid == thread_id]

    def _relay_now(self, thread_id: str, frame: dict[str, Any]) -> None:
        """Frame to the thread's followers; only the relay task calls it, so frames keep their order."""
        # Named: a page switching chats may still receive frames of the one it left.
        broadcast(self._followers(thread_id), json.dumps({**frame, "thread": thread_id}, ensure_ascii=False))

    def _relay_queued(self, thread_id: str, frame: dict[str, Any]) -> None:
        """From the board or a timer: behind the queued relays, a typing clear must not overtake them."""
        if self._followers(thread_id):
            self._enqueue_relay(thread_id, functools.partial(self._relay_async, thread_id, frame))

    def take_token(self, offered: str) -> bool:
        """The launch token is good once: a use re-mints it into web.json."""
        if not _same(offered, self.token):
            return False
        token = secrets.token_urlsafe(24)
        try:
            if self.publish is not None and not self.publish(token):
                print(f"{self.base_url}/#{token}", file=sys.stderr)  # not in web.json: its only way in
        except OSError as exc:
            log.warning("web_json_failed", error=str(exc))
            return True  # web.json still holds this one: keep it valid, never strand the user
        self.token = token
        return True

    def mark_unseen(self, thread_id: str) -> bool:
        """Undo `seen`: the row shows again until the next click."""
        row = self.rows.get(thread_id)
        if row is None or thread_id not in self._seen:
            return False
        del self._seen[thread_id]
        row["seen_at"] = None
        self._save_seen()
        self.broadcast()
        return True

    def _save_seen(self) -> None:
        _save_marks(self.seen_path, self._seen)

    # --- mute (page verb) ---

    async def set_muted(self, thread_id: str, muted: bool) -> bool:
        """Page verbs `mute` / `unmute`: Teams' own mute; the row follows once Teams accepted it."""
        row = self.rows.get(thread_id)
        if row is None or bool(row.get("muted")) == muted or self.directory is None:
            return False
        try:
            await asyncio.to_thread(
                set_alerts, self.directory.settings, self.directory.skype_token, thread_id, not muted
            )
        except Exception as exc:  # noqa: BLE001 — a refused mute must not drop the socket
            log.warning("mute_failed", thread=thread_id, muted=muted, error=failure(exc))
            return False
        self._live_mute[thread_id] = muted
        if row := self.rows.get(thread_id):  # a fill may have swapped the row during the call
            row["muted"] = muted
        self.broadcast()
        return True

    async def migrate_mutes(self) -> None:
        """Push the pre-030 local mutes (`muted.json`) to Teams once, then set the file aside."""
        path = self.muted_path
        if path is None or self.directory is None or not path.exists():
            return
        try:
            marks = json.loads(path.read_text() or "{}")
        except OSError, ValueError:
            marks = None
        if not isinstance(marks, dict):  # kept: a mute list we cannot read must not be dropped
            log.warning("mute_migration_unreadable")
            return
        settings, token = self.directory.settings, self.directory.skype_token
        pushed = skipped = 0
        for thread_id in map(str, marks):
            try:
                await asyncio.to_thread(set_alerts, settings, token, thread_id, False)
            except Exception as exc:  # noqa: BLE001 — kept for the next start, never fatal
                if _stops_migration(exc):
                    log.warning("mute_migration_failed", thread=thread_id, error=failure(exc))
                    if pushed:
                        self.broadcast()
                    return
                # Retrying a chat Teams refuses would block every entry after it on every start.
                log.warning("mute_migration_skipped", thread=thread_id, error=failure(exc))
                skipped += 1
                continue
            pushed += 1
            self._live_mute[thread_id] = True
            if row := self.rows.get(thread_id):
                row["muted"] = True
        self.broadcast()
        try:
            os.replace(path, path.with_name(path.name + ".migrated"))  # kept: undone by hand
        except OSError as exc:
            log.warning("mute_migration_failed", error=failure(exc))
            return
        log.info("mute_migration_done", pushed=pushed, skipped=skipped)

    # --- live events (stream hook) ---

    async def on_event(self, obj: dict[str, Any]) -> None:
        resource = obj.get("resource") or {}
        resource_type = obj.get("resourceType")
        # A ConversationUpdate is keyed by the thread itself (no conversationLink).
        thread_id = (
            str(resource.get("id") or "") if resource_type == "ConversationUpdate" else thread_of(resource)
        )
        msgtype = str(resource.get("messagetype") or "")
        log.debug("web_event", thread=thread_id, resource_type=resource_type, messagetype=msgtype)
        if msgtype == RECEIPT_EVENT and self.receipts is not None:
            self.receipts.on_event(thread_id, resource)
        await self._board_event(thread_id, resource_type, resource, msgtype)
        if any(tid == thread_id for tid, _ in self._follows.values()):
            if resource_type in ("NewMessage", "MessageUpdate") and not msgtype.startswith("Control/"):
                self.chat.relayed(thread_id, resource)
            # Queued, not awaited: a record globs the (NFS) media folder, the shared stream must not wait.
            forward = functools.partial(self._forward, thread_id, resource_type, resource, msgtype)
            self._enqueue_relay(thread_id, forward)

    def _enqueue_relay(self, thread_id: str, work: Callable[[], Awaitable[None]]) -> None:
        if self._relay_task is None:
            self._relay_task = asyncio.create_task(self._relay_forever())
        try:
            self._relays.put_nowait((thread_id, work))
        except asyncio.QueueFull:
            if not self._dropped:
                log.warning("follow_relay_stalled", thread=thread_id)
            if thread_id not in self._dropped:
                # Once per stall: the page knows its view has a hole (a message, a typing clear).
                self._gap(thread_id)
            self._dropped[thread_id] = self._dropped.get(thread_id, 0) + 1

    def _receipts_frame(self, thread_id: str, frame: dict[str, Any]) -> None:
        # Not queued: each frame is the full set, and a stalled relay must not hold it back.
        broadcast(self._followers(thread_id), json.dumps({**frame, "thread": thread_id}, ensure_ascii=False))

    async def on_gap(self, reason: str) -> None:
        """Trouter reconnected or dropped events: the followed chats' receipts are snapshotted again."""
        if self.receipts is not None:
            self.receipts.resync()

    def _gap(self, thread_id: str) -> None:
        broadcast(self._followers(thread_id), json.dumps({"gap": thread_id}, ensure_ascii=False))

    async def _relay_forever(self) -> None:
        """One relay at a time, in arrival order."""
        while True:
            thread_id, work = await self._relays.get()
            try:
                await asyncio.wait_for(work(), _RELAY_MAX)
            except Exception as exc:  # noqa: BLE001 — a malformed event must not end the relays
                log.warning("follow_relay_failed", thread=thread_id, error_type=type(exc).__name__)
            if self._dropped and self._relays.empty():
                dropped, threads = sum(self._dropped.values()), len(self._dropped)
                log.warning("follow_relay_resumed", dropped=dropped, threads=threads)
                # Again once drained: the first gap may have been answered while the hole still grew.
                for gapped in self._dropped:
                    self._gap(gapped)
                self._dropped.clear()

    async def _relay_async(self, thread_id: str, frame: dict[str, Any]) -> None:
        self._relay_now(thread_id, frame)

    def close(self) -> None:
        """Stop the relays and the card refreshes (run() owns the archive pool)."""
        if self._relay_task is not None:
            self._relay_task.cancel()
            self._relay_task = None
        self.chat.close()

    async def _board_event(
        self, thread_id: str, resource_type: Any, resource: dict[str, Any], msgtype: str
    ) -> None:
        if not in_scope(thread_id):
            return
        if resource_type == "ConversationUpdate":
            self._conversation_update(thread_id, resource)
        elif resource_type == "NewMessage":
            self.chat.echoed(thread_id, str(resource.get("clientmessageid") or ""))
            if msgtype in ("Control/Typing", "Control/ClearTyping"):
                await self._typing(thread_id, resource, started=msgtype == "Control/Typing")
            elif not msgtype.startswith("Control/") and msgtype not in _SILENT_TYPES:
                await self._new_message(thread_id, resource, msgtype)
        elif resource_type == "MessageUpdate":
            await self._message_update(thread_id, resource, msgtype)

    def _conversation_update(self, thread_id: str, resource: dict[str, Any]) -> None:
        """Read marker or mute moved (this or another device): Teams' own state, not our `seen`."""
        row = self.rows.get(thread_id)
        props = resource.get("properties") or {}
        updated = resource.get("propertiesUpdated")
        # A mute change arrives on its own, without `consumptionhorizon`; an unmute may drop `alerts`.
        touched = "alerts" in props or (isinstance(updated, list) and "alerts" in updated)
        if touched:  # kept off the row: a reseed or a prune would lose it before the chat's next row
            self._live_mute[thread_id] = is_muted(props)
        if row is None:
            return
        read_id = read_up_to(props)
        if not (read_id or touched):
            return
        if touched:
            row["muted"] = is_muted(props)
        if read_id:
            row["read_id"] = read_id
            row["read_at"] = max(int(row.get("read_at") or 0), read_at_ms(props))
            row["unread"] = is_unread(row.get("last_id", ""), read_id)
            mention = row.get("mention")
            if mention and _mention_cleared(row, mention["at"]):
                row["mention"] = None
        self.broadcast()

    async def _relabel(self, thread_id: str, row: dict[str, Any], msgtype: str) -> bool:
        """Refresh `row['label']` when a relabel event landed or the label is still a bare id."""
        if self.directory is None or not (msgtype in _RELABEL_TYPES or row["label"] == thread_id):
            return False
        before = row["label"]
        if msgtype in _RELABEL_TYPES:
            self.directory.forget(thread_id)
        fresh = await self.directory.label(thread_id)
        if fresh != thread_id:  # lookup failed (removed from the chat, 429): keep the old name
            row["label"] = fresh
        elif row["label"] == thread_id:
            # The seed only: an index re-read may wait on a hung mount, the stream must not.
            row["label"] = self._seeded_label(thread_id) or thread_id
        return bool(row["label"] != before)

    async def _new_message(self, thread_id: str, resource: dict[str, Any], msgtype: str) -> None:
        row = self.rows.get(thread_id)
        if msgtype == _DELETE_MEMBER and self.prefs["ignore_member_removed"]:
            if row is None:
                return
            if thread_id not in self._delete_member_fallback and thread_id not in self._delete_member_raw:
                self._delete_member_fallback[thread_id] = _activity_snap(row)
            when = str(resource.get("composetime") or resource.get("originalarrivaltime") or "")
            self._delete_member_raw[thread_id] = {
                "last_activity": when,
                "last_id": str(resource.get("id") or ""),
                "sender": "",
                "text": snippet(msgtype, str(resource.get("content") or ""), resource.get("properties")),
            }
            if await self._relabel(thread_id, row, msgtype):
                self.broadcast()
            return
        if row is None:
            label = await self.directory.label(thread_id) if self.directory else thread_id
            row = self.rows[thread_id] = {
                "id": thread_id,
                "label": label,
                "seen_at": self._seen.get(thread_id),
                "typing": [],
                "read_id": "",
                "read_at": 0,
                "mention": None,
                # Not on the board: a live change beats the archive's mute.
                "muted": self._live_mute.get(thread_id, bool(self.seed.get(thread_id, {}).get("muted"))),
            }
        if msgtype == _DELETE_MEMBER:
            if thread_id not in self._delete_member_raw and row.get("last_activity"):
                self._delete_member_fallback[thread_id] = _activity_snap(row)
        else:
            self._delete_member_raw.pop(thread_id, None)
            self._delete_member_fallback.pop(thread_id, None)
        self._seeded_provisional.discard(thread_id)
        self._live_threads.add(thread_id)
        sender = "" if is_activity(msgtype) else await sender_of(resource, self.directory)
        # A bare-id label is a failed lookup: retry it (Directory spaces transient retries 60s apart).
        await self._relabel(thread_id, row, msgtype)
        last_id = str(resource.get("id") or "")
        row.update(
            last_activity=str(resource.get("composetime") or resource.get("originalarrivaltime") or ""),
            last_id=last_id,
            # Own messages come back as unread until Teams moves the horizon (a ConversationUpdate
            # follows within a second) — honest, and it needs no notion of "me".
            unread=is_unread(last_id, row.get("read_id", "")),
            sender=sender,
            text=snippet(msgtype, str(resource.get("content") or ""), resource.get("properties")),
        )
        if msgtype == _DELETE_MEMBER:
            self._delete_member_raw[thread_id] = _activity_snap(row)
        await self._note_mention(row, resource)
        if not is_activity(msgtype):  # their message is the end of their typing
            self._typing_stop(thread_id, _from(resource), self._relay_queued)
        self.broadcast()

    async def _message_update(self, thread_id: str, resource: dict[str, Any], msgtype: str) -> None:
        row = self.rows.get(thread_id)
        props = resource.get("properties") or {}
        if props.get("emotions") is not None:
            if self.reactions and row is not None:
                await self._reaction(row, resource, props["emotions"])
            return
        if row is None:
            return
        msg_id = str(resource.get("id") or "")
        edited, deleted = is_edited(resource), is_deleted(props)
        changed = False
        if deleted:
            # The mentioning message is gone: nothing left to point at.
            if (row.get("mention") or {}).get("msg_id") == msg_id:
                row["mention"] = None
                changed = True
        elif edited:
            # Any message of the thread, not only the last: an edit can add a mention late.
            changed = await self._note_mention(row, resource)
        if row.get("last_id") == msg_id and (deleted or edited):
            row["text"] = (
                "🗑 deleted" if deleted else snippet(msgtype, str(resource.get("content") or ""), props)
            )
            fb = self._delete_member_fallback.get(thread_id)
            if fb is not None and fb.get("last_id") == msg_id:
                fb["text"] = row["text"]
            changed = True
        if changed:
            self.broadcast()

    async def _note_mention(self, row: dict[str, Any], resource: dict[str, Any]) -> bool:
        """Fold a message's mention state into the row; True when the row changed."""
        kind = mention_kind(resource, self.me)
        current = row.get("mention")
        msg_id = str(resource.get("id") or "")
        if kind is None:
            if current and current.get("msg_id") == msg_id:  # an edit removed the mention
                row["mention"] = None
                return True
            return False
        at, _ = mention_time(resource)
        if _mention_cleared(row, at) or _mention_outranked(current, kind):
            return False
        row["mention"] = await _mention_of(resource, kind, self.directory)
        return True

    async def _reaction(self, row: dict[str, Any], resource: dict[str, Any], emotions: list[Any]) -> None:
        """Newest added reaction becomes the row's last event and bumps it (opt-in, `--reactions`)."""
        msg_id = str(resource.get("id") or resource.get("clientmessageid") or "")
        latest: tuple[int, str, str] | None = None  # (time_ms, emoji, mri)
        for emotion in emotions:
            key = emotion.get("key", "?")
            users = emotion.get("users") or []
            added, _ = (
                self.directory.reaction_diff(msg_id, key, [str(u.get("mri", "")) for u in users])
                if self.directory
                else ({str(u.get("mri", "")) for u in users}, set())
            )
            for u in users:
                mri = str(u.get("mri", ""))
                if mri in added:
                    candidate = (int(u.get("time") or 0), reaction_emoji(key), mri)
                    latest = max(latest, candidate) if latest else candidate
        if latest is None:
            return
        time_ms, emoji, mri = latest
        who = await self.directory.display(mri) if self.directory else mri
        when = datetime.fromtimestamp(time_ms / 1000, tz=UTC) if time_ms else datetime.now(UTC)
        row.update(
            last_activity=when.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            sender="",
            text=f"{emoji} {who} reacted",
        )
        self.broadcast()

    async def _typing(self, thread_id: str, resource: dict[str, Any], started: bool) -> None:
        row = self.rows.get(thread_id)
        if row is None:
            return  # a thread we never listed: nothing to annotate
        if not started:
            self._typing_stop(thread_id, _from(resource), self._relay_queued)
            self.broadcast()
            return
        self._typing_arm(thread_id, _from(resource), await sender_of(resource, self.directory))
        row["typing"] = self._typers(thread_id)
        self.broadcast()

    def _typers(self, thread_id: str) -> list[str]:
        """The names typing in the chat, rebuilt from the per-MRI timers: one "Unknown user" stopping leaves
        another's name in place (038-AC6)."""
        return list(dict.fromkeys(n for (tid, _), (_, n) in self._typing_timers.items() if tid == thread_id))

    def _typing_arm(self, thread_id: str, mri: str, name: str) -> str:
        """(Re)start the expiry: Teams does not always send ClearTyping. Returns the name announced."""
        key = (thread_id, mri)
        if key in self._typing_timers:
            timer, name = self._typing_timers[key]  # the start was announced under it: the stop must match
            timer.cancel()
        loop = asyncio.get_running_loop()
        self._typing_timers[key] = (
            loop.call_later(self.typing_ttl, self._typing_expired, thread_id, mri),
            name,
        )
        return name

    def _typing_stop(self, thread_id: str, mri: str, relay: Callable[[str, dict[str, Any]], None]) -> None:
        """Clear `mri`'s typing; `relay` tells a follower's page: `_relay_now` from the relay task."""
        entry = self._typing_timers.pop((thread_id, mri), None)
        if entry is None:
            return
        timer, name = entry
        timer.cancel()
        if name != _YOU:  # my own typing on another device is not news to the page
            relay(thread_id, {"typing": name, "on": False, "mri": mri})
        row = self.rows.get(thread_id)
        if row:
            row["typing"] = self._typers(thread_id)

    def _typing_expired(self, thread_id: str, mri: str) -> None:
        self._typing_stop(thread_id, mri, self._relay_queued)
        if thread_id in self.rows:  # a followed chat off the board has nothing to repaint
            self.broadcast()

    # --- pages ---

    def payload(self) -> str:
        ordered = sorted(self.rows.values(), key=lambda r: r["last_activity"], reverse=True)
        # `page` lets an open tab notice a newer widget.html (server restart, edit) and reload.
        for row in ordered:
            row["link"] = deep_link(row["id"], row.get("last_id", ""))
            row["peer"] = dm_peer(row["id"], self.me)  # whose presence dot the row shows
        return json.dumps(
            {
                "rows": ordered,
                "page": page_version(),
                "opener": self.opener is not None,
                "browser": self.browser is not None,
                "me": self.me_name,
                "busy": self.busy,
                "sections": self.sections.items,
                "prefs": dict(self.prefs),
            },
            ensure_ascii=False,
        )

    async def open_row(
        self,
        thread_id: str,
        target: OpenTarget = "app",
        ws: ServerConnection | None = None,
        msg_id: str = "",
    ) -> bool:
        """Page verb `open`: run the opener (`app`) or the browser (`web`) on the deep link of the row
        (or of the chat `ws` follows), at `msg_id` when given, else at the row's last message; `chat`
        and `split` run the browser on our own `/chat/<thread>` page instead, `split` in split mode.

        Opening is not reading: the row keeps its seen/unread state until the user says so."""
        row = self.rows.get(thread_id)
        argv = self.opener if target == "app" else self.browser
        if (row is None and not self._following(ws, thread_id)) or argv is None:
            return False
        if target in ("chat", "split"):
            if not self.base_url:
                return False
            # argv is world-readable: only the single-use token, never the secret; split rides in the
            # URL (--browser has none of the widget's settings).
            split = "?chatnav=split" if target == "split" else ""
            url = f"{self.base_url}/chat/{quote(thread_id, safe='')}{split}#{self.token}"
        else:
            last = msg_id or str((row or {}).get("last_id") or "")
            url = deep_link(thread_id, last, "https" if target == "web" else self.open_scheme)
        try:
            # argv exec, no shell: the only variable part is a URL built from ids we already hold.
            proc = await asyncio.create_subprocess_exec(
                *argv,
                url,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            log.warning("opener_failed", opener=argv[0], error=str(exc))
            return False
        asyncio.get_running_loop().create_task(_reap(proc, argv[0]))
        log.info("opened", thread=thread_id, target=target)
        return True

    async def watch_page(self, interval: float = _PAGE_POLL) -> None:
        """Broadcast when widget.html changes so open tabs reload without waiting for an event."""
        current = page_version()
        while True:
            await asyncio.sleep(interval)
            version = page_version()
            if version != current:
                current = version
                self.broadcast()

    def broadcast(self) -> None:
        # Library helper: never awaits a slow page; a client with a full buffer just misses one
        # frame (the next push carries the full list anyway).
        broadcast(self.clients, self.payload())
        self._follow_presence()

    # --- presence (spec 015) ---

    def _follow_presence(self) -> None:
        """Me (the header dot, spec 036), peers of the newest 1:1 rows, the authors every chat page shows."""
        if self.presence is None:
            return
        newest = sorted(self.rows.values(), key=lambda r: str(r.get("last_activity") or ""), reverse=True)
        peers = (p for r in newest if (p := dm_peer(r["id"], self.me)))
        authors = (m for shown in self._authors.values() for m in shown)
        mine = [p] if (p := person(self.me)) else []
        followed = dict.fromkeys([*mine, *itertools.islice(peers, _PRESENCE_PEERS), *authors])
        self.presence.want(itertools.islice(followed, _PRESENCE_MAX))

    def presence_frame(self) -> str:
        return json.dumps(self.presence.frame() if self.presence else {"presence": {}})

    def broadcast_presence(self) -> None:
        """Every page, board or chat: the same person's dots change everywhere at once, my header dot too."""
        broadcast(self.pages, self.presence_frame())

    def _pages_changed(self) -> None:
        if self.presence is not None:
            self.presence.pages(len(self.pages))  # none left for a while: auto-Away

    def set_link(self, state: LinkState) -> None:
        if state == self.link:
            return  # every keepalive reports "up"
        log.info("teams_link", state=state)
        self.link = state
        broadcast(self.pages, json.dumps({"link": state}))

    async def handle(self, ws: ServerConnection) -> None:
        # A chat page (`/ws?chat`) only needs its own chat: the board's rows reach it only once it
        # asks (`board`, split layout).
        query = parse_qs(urlsplit(ws.request.path).query, keep_blank_values=True) if ws.request else {}
        board_page = "chat" not in query
        if board_page:
            self.clients.add(ws)
        self.pages.add(ws)
        self._pages_changed()
        try:
            await ws.send(json.dumps({"link": self.link}))
            if board_page:
                await ws.send(self.payload())
            if self.presence is not None:
                await ws.send(self.presence_frame())  # every page shows my own dot (spec 036)
            async for raw in ws:
                if isinstance(raw, bytes):
                    self.chat.frame(ws, raw)
                    continue
                try:
                    verb = json.loads(raw)
                except json.JSONDecodeError, TypeError:
                    verb = None
                key = _verb_key(self._handlers, self._accepts, verb) if isinstance(verb, dict) else None
                if key is None:
                    log.debug("ws_client_message_ignored", data=str(raw)[:100])
                    continue
                await self._dispatch(ws, key, verb)
        finally:
            self.clients.discard(ws)
            self.pages.discard(ws)
            self._pages_changed()
            self._follows.pop(ws, None)
            if self.receipts is not None:
                self.receipts.retain({tid for tid, _ in self._follows.values()})
            self.chat.forget(ws)
            if self._authors.pop(ws, None) is not None:
                self._follow_presence()

    async def _dispatch(self, ws: ServerConnection, key: str, verb: dict[str, Any]) -> None:
        try:
            await self._handlers[key](ws, verb)
        except Exception as exc:  # noqa: BLE001 — a failing verb must not close the page's socket
            # Answering verbs go through `answer`, which replies; this guards the synchronous ones.
            log.warning("verb_failed", verb=key, error_type=type(exc).__name__, exc_info=True)

    # --- board verbs: one handler per wire key ---

    async def _on_seen(self, ws: ServerConnection, verb: dict[str, Any]) -> None:
        at = verb.get("at")
        self.mark_seen(verb["seen"], at if isinstance(at, str) else None)

    async def _on_unseen(self, ws: ServerConnection, verb: dict[str, Any]) -> None:
        self.mark_unseen(verb["unseen"])

    async def _on_read(self, ws: ServerConnection, verb: dict[str, Any]) -> None:
        await self.mark_read(verb["read"])

    async def _on_mute(self, ws: ServerConnection, verb: dict[str, Any]) -> None:
        await self.set_muted(verb["mute"], True)

    async def _on_unmute(self, ws: ServerConnection, verb: dict[str, Any]) -> None:
        await self.set_muted(verb["unmute"], False)

    async def _on_pref(self, ws: ServerConnection, verb: dict[str, Any]) -> None:
        result = await self.set_pref(verb["pref"], verb.get("value"))
        await reply(ws, result)

    async def set_pref(self, key: Any, value: Any) -> dict[str, Any]:
        """Set a persisted server-side board preference, apply it to the board and broadcast."""
        if not isinstance(key, str) or key not in _PREF_DEFAULTS:
            return {"pref": key, "ok": False, "error": "unknown preference"}
        if not isinstance(value, bool):
            return {"pref": key, "ok": False, "error": "expected boolean value"}
        async with self._pref_lock:
            before = dict(self.prefs)
            candidate = {**self.prefs, key: value}
            if candidate != before:
                _save_prefs(self.prefs_path, candidate)
                self.prefs = candidate
            if key == "ignore_member_removed":
                await self._apply_ignore_member_removed(value)
        return {"pref": key, "value": value, "ok": True}

    async def _apply_ignore_member_removed(self, enabled: bool) -> None:
        if not enabled:
            for tid, raw in self._delete_member_raw.items():
                if (row := self.rows.get(tid)) is not None:
                    _apply_activity(row, raw)
            self.broadcast()
            return
        unresolved: list[str] = []
        for tid in list(self._delete_member_raw):
            if (row := self.rows.get(tid)) is None:
                continue
            if (fb := self._delete_member_fallback.get(tid)) is not None:
                _apply_activity(row, fb)
                self._seeded_provisional.discard(tid)
            else:
                unresolved.append(tid)
        if not unresolved:
            self.broadcast()
            return
        self._pref_busy = True
        self.broadcast()
        gate = asyncio.Semaphore(_LABEL_CONCURRENCY)

        async def resolve_one(tid: str) -> tuple[str, dict[str, str] | None]:
            async with gate:
                seeded_dir = str(self.seed.get(tid, {}).get("dir") or "")
                snap = await _resolve_delete_member(
                    tid,
                    self.directory,
                    data_dir=self.data_dir,
                    seeded_dir=seeded_dir,
                    me=self.me,
                )
                return tid, snap

        try:
            results = await asyncio.gather(*(resolve_one(tid) for tid in unresolved))
            if self.prefs["ignore_member_removed"]:
                for tid, snap in results:
                    if (
                        snap is None
                        or tid not in self._delete_member_raw
                        or tid in self._delete_member_fallback
                    ):
                        continue
                    if self._delete_member_raw[tid].get("synthetic_last_id"):
                        snap["synthetic_last_id"] = "1"
                    self._delete_member_fallback[tid] = snap
                    if (row := self.rows.get(tid)) is not None:
                        _apply_activity(row, snap)
                        self._seeded_provisional.discard(tid)
        finally:
            self._pref_busy = False
            self.broadcast()

    def _section_handlers(self) -> dict[str, Handler]:
        """Spec 026 verbs: each names its section (or chat) in its key; a change is saved and broadcast."""
        s = self.sections
        changes: dict[str, Callable[[dict[str, Any]], bool]] = {
            "section_new": lambda v: s.create(v["section_new"], v.get("chat")),
            "section_rename": lambda v: s.rename(v["section_rename"], v.get("name")),
            "section_order": lambda v: s.set_order(v["section_order"], v.get("order")),
            "section_move": lambda v: s.move(v["section_move"], v.get("by"), v.get("to")),
            "section_delete": lambda v: s.delete(v["section_delete"]),
            "section_file": lambda v: s.file(v["section_file"], v.get("section"), v.get("at")),
            "section_chat_move": lambda v: s.move_chat(v["section_chat_move"], v.get("by"), v.get("to")),
        }
        return {key: functools.partial(self._on_section, key, change) for key, change in changes.items()}

    async def _on_section(
        self, key: str, change: Callable[[dict[str, Any]], bool], ws: ServerConnection, verb: dict[str, Any]
    ) -> None:
        before = copy.deepcopy(self.sections.items)
        try:
            if not change(verb):
                log.debug("section_verb_refused", verb=key)
                return
            if self.sections.items == before:
                return
            self.sections.save()
        except Exception:
            # Half a change, or one not saved, must not stay shown: a retry would find nothing to do.
            self.sections.items = before
            raise
        self.broadcast()

    async def _on_board(self, ws: ServerConnection, verb: dict[str, Any]) -> None:
        # A split chat page shows the list too: from now on it gets the board's rows, exactly what
        # the widget gets.
        if ws not in self.clients:
            self.clients.add(ws)
            with contextlib.suppress(ConnectionClosed):
                await ws.send(self.payload())
                if self.presence is not None:
                    await ws.send(self.presence_frame())

    async def _on_follow(self, ws: ServerConnection, verb: dict[str, Any]) -> None:
        await answer(ws, {"follow": verb["follow"]}, self.follow(ws, verb["follow"]))

    async def _on_dm(self, ws: ServerConnection, verb: dict[str, Any]) -> None:
        await answer(ws, {"dm": verb["dm"]}, self.dm(verb["dm"]))

    async def _on_open(self, ws: ServerConnection, verb: dict[str, Any]) -> None:
        target, msg = parse_open(verb)
        await self.open_row(verb["open"], target, ws, msg)

    async def _on_authors(self, ws: ServerConnection, verb: dict[str, Any]) -> None:
        # A chat page's message authors, newest first: page data, so only org MRIs, and a bounded few.
        if self.presence is None:
            return
        shown = list(dict.fromkeys(p for m in verb["authors"] if (p := person(m))))[:_PRESENCE_AUTHORS]
        self._authors[ws] = shown
        self._follow_presence()
        with contextlib.suppress(ConnectionClosed):
            await ws.send(self.presence_frame())

    async def _on_setpresence(self, ws: ServerConnection, verb: dict[str, Any]) -> None:
        # An HTTP round trip: in the background, like a send, so the page's other verbs do not wait.
        value = verb["setpresence"]
        head = {"setpresence": value}
        if not (isinstance(value, str) and value in FORCE):
            log.info("presence_set_refused", reason="value")
            await reply(ws, {**head, "ok": False, "error": "unknown status"})
        elif self.presence is None:
            await reply(ws, {**head, "ok": False, "error": "presence unavailable"})
        elif self._forcing:
            await reply(ws, {**head, "ok": False, "error": "busy"})
        else:
            self._forcing = True
            self.chat.background(answer(ws, head, self._force(self.presence, value)))

    async def _force(self, presence: Presence, value: str) -> dict[str, Any]:
        try:
            error = await presence.force(value)
        finally:
            self._forcing = False
        return {"setpresence": value, "ok": not error, **({"error": error} if error else {})}

    def _get_substrate_token(self) -> str | None:
        if self._substrate_token is None:
            return None
        try:
            return self._substrate_token()
        except Exception:  # noqa: BLE001 — degrade gracefully to local names.db
            return None

    async def _refresh_group_chat(
        self, thread_id: str, *, removed_self: bool = False, fallback_topic: str | None = None
    ) -> str:
        """Invalidate cached thread info, update board row/label, and notify followers of `thread_id`."""
        current = str(self.rows.get(thread_id, {}).get("label") or "")
        if self.directory is None:
            return current or thread_id
        self.directory.forget(thread_id)
        if removed_self:
            self.rows.pop(thread_id, None)
            self.broadcast()
            return thread_id
        fresh = await self.directory.label(thread_id)
        if fresh == thread_id:
            # Transient fetch failure: preserve existing count/label instead of overwriting with raw id.
            if fallback_topic:
                count_match = _COUNT_RE.search(current)
                fresh = f"{fallback_topic}{count_match.group(0)}" if count_match else fallback_topic
            else:
                fresh = current
        if fresh and fresh != thread_id:
            if row := self.rows.get(thread_id):
                row["label"] = fresh
            self.broadcast()
        roster = await self.chat.roster_now(thread_id)
        followers = [ws for ws, (tid, _) in list(self._follows.items()) if tid == thread_id]
        for ws in followers:
            if fresh and fresh != thread_id:
                await reply(ws, {"chat_label": thread_id, "label": fresh})
            if roster is not None:
                await reply(ws, {"members": thread_id, **roster})
        return fresh or current or thread_id

    async def _on_people_search(self, ws: ServerConnection, verb: dict[str, Any]) -> None:
        query = verb["people_search"]
        head = {"people_search": query}
        if self.directory is None:
            await reply(ws, {**head, "items": []})
            return
        self.chat.background(answer(ws, head, self._do_people_search(query)))

    async def _do_people_search(self, query: str) -> dict[str, Any]:
        assert self.directory is not None
        sub_tok = await asyncio.to_thread(self._get_substrate_token)
        items = await asyncio.to_thread(
            search_people,
            self.directory.settings,
            query,
            substrate_token=sub_tok,
            directory=self.directory,
            limit=12,
        )
        annotated = [{**p, "me": is_me(p["mri"], self.me)} for p in items]
        return {"people_search": query, "items": annotated}

    async def _on_chat_roster(self, ws: ServerConnection, verb: dict[str, Any]) -> None:
        raw_tid = verb["chat_roster"]
        head = {"chat_roster": raw_tid}
        if self.directory is None:
            await reply(ws, {**head, "error": "directory unavailable"})
            return
        self.chat.background(answer(ws, head, self._do_chat_roster(raw_tid)))

    async def _do_chat_roster(self, raw_tid: str) -> dict[str, Any]:
        assert self.directory is not None
        try:
            tid = parse_thread_ref(raw_tid)
        except ValueError as exc:
            return {"chat_roster": raw_tid, "error": str(exc)}
        info = await self.directory.thread(tid)
        if info is not None:
            members = [
                {"mri": str(m["mri"]), "name": str(m["name"] or ""), "me": is_me(str(m["mri"]), self.me)}
                for m in info["members"]
                if is_person(str(m.get("mri") or ""))
            ]
            return {"chat_roster": raw_tid, "members": members}
        try:
            fetched = await asyncio.to_thread(
                fetch_thread_roster,
                self.directory.settings,
                self.directory.skype_token,
                tid,
                directory=self.directory,
            )
        except (ValueError, RuntimeError) as exc:
            return {"chat_roster": raw_tid, "error": str(exc)}
        except (httpx.HTTPStatusError, httpx.TransportError) as exc:
            return {"chat_roster": raw_tid, "error": failure(exc)}
        members = [{**m, "me": is_me(m["mri"], self.me)} for m in fetched]
        return {"chat_roster": raw_tid, "members": members}

    async def _on_chat_create(self, ws: ServerConnection, verb: dict[str, Any]) -> None:
        spec = verb["chat_create"]
        head: dict[str, Any] = {"chat_create": True}
        if self.directory is None or not self.me:
            await reply(ws, {**head, "ok": False, "error": "chat service unavailable"})
            return
        self.chat.background(answer(ws, head, self._do_chat_create(spec)))

    async def _do_chat_create(self, spec: dict[str, Any]) -> dict[str, Any]:
        assert self.directory is not None
        raw_members = spec.get("members")
        if not isinstance(raw_members, list) or not all(isinstance(m, str) for m in raw_members):
            return {"chat_create": True, "ok": False, "error": "members must be a list of person MRIs"}
        raw_topic = spec.get("topic")
        if raw_topic is not None and not isinstance(raw_topic, str):
            return {"chat_create": True, "ok": False, "error": "topic must be text"}
        raw_message = spec.get("message")
        if raw_message is not None and not isinstance(raw_message, str):
            return {"chat_create": True, "ok": False, "error": "message must be text"}
        try:
            topic = clean_topic(raw_topic, required=False)
            tid = await asyncio.to_thread(
                create_group_chat,
                self.directory.settings,
                self.directory.skype_token,
                self.me,
                raw_members,
                topic=topic,
                message=raw_message,
                display_name=self.me_name,
            )
        except (ValueError, RuntimeError) as exc:
            return {"chat_create": True, "ok": False, "error": str(exc)}
        except (httpx.HTTPStatusError, httpx.TransportError) as exc:
            return {"chat_create": True, "ok": False, "error": failure(exc)}

        self.directory.forget(tid)
        label = await self.directory.label(tid)
        if label == tid and topic:
            count = len({m for m in raw_members if m != self.me}) + 1
            label = f"{topic} · {count}p"
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        self.rows[tid] = {
            "id": tid,
            "label": label,
            "kind": "group",
            "last_activity": now_iso,
            "last_id": "",
            "read_id": "",
            "sender": self.me_name if raw_message and raw_message.strip() else "",
            "text": raw_message.strip()[:120] if raw_message and raw_message.strip() else "",
            "typing": [],
            "unread": False,
            "muted": False,
            "mention": None,
            "seen_at": None,
        }
        self._live_threads.add(tid)
        self.broadcast()
        return {"chat_create": True, "ok": True, "thread_id": tid, "label": label}

    async def _on_chat_add_members(self, ws: ServerConnection, verb: dict[str, Any]) -> None:
        raw_tid = verb["chat_add_members"]
        head = {"chat_add_members": raw_tid}
        if self.directory is None:
            await reply(ws, {**head, "ok": False, "error": "chat service unavailable"})
            return
        self.chat.background(answer(ws, head, self._do_chat_add_members(raw_tid, verb)))

    async def _do_chat_add_members(self, raw_tid: str, verb: dict[str, Any]) -> dict[str, Any]:
        assert self.directory is not None
        raw_members = verb.get("members")
        if (
            not isinstance(raw_members, list)
            or not raw_members
            or not all(isinstance(m, str) for m in raw_members)
        ):
            return {
                "chat_add_members": raw_tid,
                "ok": False,
                "error": "members must be a non-empty list of MRIs",
            }
        history = verb.get("history", "all")
        if not isinstance(history, str):
            return {"chat_add_members": raw_tid, "ok": False, "error": "invalid history option"}
        history_days = verb.get("history_days")
        try:
            tid = require_group_chat(raw_tid)
            share_ms, history_label = parse_history(history, days=history_days)
            clean_mris = validate_person_mris(raw_members)
            existing = await asyncio.to_thread(
                fetch_thread_roster,
                self.directory.settings,
                self.directory.skype_token,
                tid,
                directory=self.directory,
            )
            existing_mris = {m["mri"] for m in existing}
            kept, skipped, _ = filter_roster(
                [{"mri": m, "name": ""} for m in clean_mris], skip_mris=existing_mris
            )
            if kept:
                await asyncio.to_thread(
                    add_members,
                    self.directory.settings,
                    self.directory.skype_token,
                    tid,
                    [m["mri"] for m in kept],
                    share_history_time=share_ms,
                )
        except (ValueError, RuntimeError) as exc:
            return {"chat_add_members": raw_tid, "ok": False, "error": str(exc)}
        except (httpx.HTTPStatusError, httpx.TransportError) as exc:
            return {"chat_add_members": raw_tid, "ok": False, "error": failure(exc)}
        label = await self._refresh_group_chat(tid)
        return {
            "chat_add_members": raw_tid,
            "ok": True,
            "added": [m["mri"] for m in kept],
            "skipped": [m["mri"] for m in skipped],
            "history": history_label,
            "label": label,
        }

    async def _on_chat_remove_member(self, ws: ServerConnection, verb: dict[str, Any]) -> None:
        raw_tid = verb["chat_remove_member"]
        head = {"chat_remove_member": raw_tid}
        if self.directory is None:
            await reply(ws, {**head, "ok": False, "error": "chat service unavailable"})
            return
        self.chat.background(answer(ws, head, self._do_chat_remove_member(raw_tid, verb.get("mri"))))

    async def _do_chat_remove_member(self, raw_tid: str, mri: Any) -> dict[str, Any]:
        assert self.directory is not None
        if not isinstance(mri, str) or not mri.strip():
            return {"chat_remove_member": raw_tid, "ok": False, "error": "mri is required"}
        try:
            tid = require_group_chat(raw_tid)
            await asyncio.to_thread(
                remove_member,
                self.directory.settings,
                self.directory.skype_token,
                tid,
                mri,
            )
        except (ValueError, RuntimeError) as exc:
            return {"chat_remove_member": raw_tid, "ok": False, "error": str(exc)}
        except (httpx.HTTPStatusError, httpx.TransportError) as exc:
            return {"chat_remove_member": raw_tid, "ok": False, "error": failure(exc)}
        removed_self = is_me(mri, self.me)
        label = await self._refresh_group_chat(tid, removed_self=removed_self)
        return {"chat_remove_member": raw_tid, "ok": True, "mri": mri, "self": removed_self, "label": label}

    async def _on_chat_rename(self, ws: ServerConnection, verb: dict[str, Any]) -> None:
        raw_tid = verb["chat_rename"]
        head = {"chat_rename": raw_tid}
        if self.directory is None:
            await reply(ws, {**head, "ok": False, "error": "chat service unavailable"})
            return
        self.chat.background(answer(ws, head, self._do_chat_rename(raw_tid, verb.get("topic"))))

    async def _do_chat_rename(self, raw_tid: str, topic: Any) -> dict[str, Any]:
        assert self.directory is not None
        if not isinstance(topic, str):
            return {"chat_rename": raw_tid, "ok": False, "error": "topic is required"}
        try:
            tid = require_group_chat(raw_tid)
            cleaned = clean_topic(topic, required=True)
            assert cleaned is not None
            await asyncio.to_thread(
                rename_chat,
                self.directory.settings,
                self.directory.skype_token,
                tid,
                cleaned,
            )
        except (ValueError, RuntimeError) as exc:
            return {"chat_rename": raw_tid, "ok": False, "error": str(exc)}
        except (httpx.HTTPStatusError, httpx.TransportError) as exc:
            return {"chat_rename": raw_tid, "ok": False, "error": failure(exc)}
        label = await self._refresh_group_chat(tid, fallback_topic=cleaned)
        return {"chat_rename": raw_tid, "ok": True, "topic": cleaned, "label": label}


def parse_open(verb: dict[str, Any]) -> tuple[OpenTarget, str]:
    """`open` verb → (where to open, message to land on); `chat` wins over `web`."""
    if verb.get("chat") is True:
        return ("split" if verb.get("chatnav") == "split" else "chat"), ""
    msg = verb.get("msg")
    msg = msg if isinstance(msg, str) and MSG_ID_RE.fullmatch(msg) else ""
    return ("web" if verb.get("web") is True else "app"), msg


def _indexed(data_dir: Path, ids: tuple[str, ...]) -> str:
    """The first of `ids` the archive index holds, "" for none or no readable index. Blocking."""
    return next((tid for tid in ids if archive_dir(data_dir, tid) is not None), "")


def _verb_key(
    handlers: dict[str, Handler], accepts: dict[str, Callable[[Any], bool]], verb: dict[str, Any]
) -> str | None:
    """The first handled key the verb carries: with a thread id string, or a value its `accepts`
    check takes."""
    for key in handlers:
        if key in verb and accepts.get(key, _is_str)(verb[key]):
            return key
    return None


def _is_str(value: Any) -> bool:
    return isinstance(value, str)


def _save_marks(path: Path | None, marks: dict[str, str]) -> None:
    if path is not None:
        write_private(path, json.dumps(marks, ensure_ascii=False, indent=0))


def _load_seen(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text())
    except OSError, ValueError:
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def _load_prefs(path: Path | None) -> dict[str, bool]:
    prefs = dict(_PREF_DEFAULTS)
    if path is None:
        return prefs
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return prefs
    except (OSError, ValueError) as exc:
        log.warning("prefs_unreadable", path=str(path), error=str(exc))
        return prefs
    if not isinstance(data, dict):
        log.warning("prefs_unreadable", path=str(path), error="expected JSON object")
        return prefs
    for key in _PREF_DEFAULTS:
        if isinstance(data.get(key), bool):
            prefs[key] = data[key]
    return prefs


def _save_prefs(path: Path | None, prefs: dict[str, bool]) -> None:
    if path is not None:
        write_private(path, json.dumps(prefs, ensure_ascii=False, indent=0))


def _page_path(name: str = "widget.html") -> Path:
    return Path(str(files("miniteams").joinpath(name)))


_UI = ("ui.css", "ui.js")  # shared by both pages, inlined at their `/* ui.css */` and `/* ui.js */`


def _version(name: str) -> str:
    return "-".join(str(_page_path(part).stat().st_mtime_ns) for part in (name, *_UI))


def page_version(name: str = "widget.html") -> str:
    try:
        return _version(name)
    except OSError:
        return ""


@functools.lru_cache(maxsize=4)
def _assembled(name: str, version: str) -> str:
    """`name` with the shared files inlined; `version` (the mtimes) keys the cache, so an edit shows."""
    page = _page_path(name).read_text(encoding="utf-8")
    for part in _UI:
        mark = f"/* {part} */"
        if page.count(mark) != 1:
            raise ValueError(f"{name}: needs exactly one {mark}")
        page = page.replace(mark, _page_path(part).read_text(encoding="utf-8"))
    return page


def _page(name: str = "widget.html") -> str:
    return _assembled(name, _version(name))


@functools.lru_cache(maxsize=4)
def _page_csp(page: str, giphy: bool = False) -> str:
    """CSP for a served page: only its own script (by hash) runs, so an inline handler cannot.

    Server HTML reaches the pages' DOM (messages, rows): no foreign script or socket, and no foreign image
    but Giphy's (chat page), even if the sanitiser slips.
    """
    found = _SCRIPT_RE.search(page)
    digest = hashlib.sha256(found.group(1).encode() if found else b"").digest()
    # blob: the pasted images' local thumbnails (object URLs); Giphy, chat page only: a GIF neither the
    # archive nor the web could serve (spec 031), the only remote image.
    return (
        f"default-src 'none'; script-src 'sha256-{base64.b64encode(digest).decode()}'; "
        f"style-src 'unsafe-inline'; img-src 'self' blob:{' https://*.giphy.com' if giphy else ''}; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )


# Chat contents: no framing, no sniffing, no cross-origin embedding, no disk cache, and no referrer: a
# Giphy fallback or an opened link is not told which chat shows it.
_PAGE_HEADERS = {
    "Content-Type": "text/html; charset=utf-8",
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
}


def _respond(ws: ServerConnection, body: bytes, headers: dict[str, str]) -> Response:
    resp = ws.respond(HTTPStatus.OK, "")
    resp.body = body
    for name, value in {**headers, "Content-Length": str(len(body))}.items():
        _put(resp, name, value)
    return resp


def _put(resp: Response, name: str, value: str) -> None:
    if name in resp.headers:  # respond() stamps text/plain; Headers is a multidict
        del resp.headers[name]
    resp.headers[name] = value


def _same(offered: str, expected: str) -> bool:
    # websockets decodes header bytes >= 0x80 with surrogateescape: a plain encode() would raise.
    return hmac.compare_digest(offered.encode(errors="surrogateescape"), expected.encode())


def _authorized(request: Request, secret: str) -> bool:
    """The request carries the `mt` cookie (compared in constant time)."""
    for header in request.headers.get_all("Cookie"):
        for pair in header.split(";"):
            name, _, value = pair.strip().partition("=")
            if name == _COOKIE and _same(value, secret):
                return True
    return False


def _set_cookie(resp: Response, secret: str) -> None:
    _put(resp, "Set-Cookie", f"{_COOKIE}={secret}; HttpOnly; SameSite=Strict; Path=/; Max-Age={_COOKIE_AGE}")
    _put(resp, "Cache-Control", "no-store")  # the response carries the secret


_FILE_HEADERS = {
    # An archived HTML or SVG opened directly must not run as this origin (it could open /ws).
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "sandbox",
    "Cross-Origin-Resource-Policy": "same-origin",
}


async def _process_request(
    board: Board, bound: str, ws: ServerConnection, request: Request
) -> Response | None:
    url = urlsplit(request.path)
    path = url.path  # the page's view params (?theme=…) ride the query string
    if path == "/ws":
        # Any local process can forge an Origin: only a browser holding the cookie gets through.
        if not _authorized(request, board.secret):
            return ws.respond(HTTPStatus.FORBIDDEN, "forbidden\n")
        return None  # proceed with the websocket upgrade; the Origin check runs next
    # DNS rebinding: a foreign name resolving to our address must not read a page, a chat or its files.
    if request.headers.get("Host") != bound:
        return ws.respond(HTTPStatus.NOT_FOUND, "not found\n")
    if path == "/auth":
        # A header, not the URL: no history, and only a preflight could carry it cross-site — never
        # answered, websockets serves GET alone.
        offered = request.headers.get_all(_TOKEN_HEADER)
        if len(offered) != 1 or not board.take_token(offered[0]):
            return ws.respond(HTTPStatus.FORBIDDEN, "forbidden\n")
        resp = ws.respond(HTTPStatus.NO_CONTENT, "")
        _set_cookie(resp, board.secret)
        return resp
    if path == "/favicon.svg":  # fetched before /auth sets the cookie, and public anyway
        headers = {"Content-Type": "image/svg+xml", "Cache-Control": "max-age=86400"}
        return _respond(ws, _page_path("favicon.svg").read_bytes(), headers | _FILE_HEADERS)
    page_route = path == "/" or path.startswith("/chat/")
    authorized = _authorized(request, board.secret)
    if not (authorized or page_route):
        return ws.respond(HTTPStatus.FORBIDDEN, "forbidden\n")
    try:
        resp = await _route(board, ws, path, authorized, url.query)
    except ArchiveUnavailable:
        return ws.respond(HTTPStatus.SERVICE_UNAVAILABLE, "archive unavailable\n")
    if authorized and page_route and resp.status_code == HTTPStatus.OK:
        _set_cookie(resp, board.secret)  # a year from the last use, not from the launch
    return resp


async def _route(board: Board, ws: ServerConnection, path: str, authorized: bool, query: str) -> Response:
    if path == "/":
        page = _page("widget.html")
        return _respond(ws, page.encode(), _PAGE_HEADERS | {"Content-Security-Policy": _page_csp(page)})
    if path.startswith("/chat/"):
        thread_id = unquote(path.removeprefix("/chat/"))
        # Without the cookie the shell, unchecked: whether a chat exists is data.
        known = not authorized or thread_id in board.rows
        if known or await io("dir", archive_dir, board.data_dir, thread_id) is not None:
            page = _page("chat.html")
            csp = _page_csp(page, giphy=True)
            return _respond(ws, page.encode(), _PAGE_HEADERS | {"Content-Security-Policy": csp})
    if path == "/gif":
        gif = await board.chat.gif(parse_qs(query).get("url", [""])[0])
        if gif is not None:
            return _respond(
                ws, gif, {"Content-Type": "image/gif", "Cache-Control": "no-store"} | _FILE_HEADERS
            )
    if path.startswith("/media/"):
        params = parse_qs(query)
        found = await board.chat.media(
            path,
            host=params.get("host", [""])[0],
            via=params.get("giphy", [""])[0],
            view=params.get("view", [""])[0],
        )
        if found is not None:
            body, ctype = found
            headers = {"Content-Type": ctype, "Cache-Control": "private, max-age=3600"}
            return _respond(ws, body, headers | _FILE_HEADERS)
    if path.startswith("/emoji/"):
        found = await board.emojis.image(path.removeprefix("/emoji/"))
        if found is not None:
            body, ctype = found
            headers = {"Content-Type": ctype, "Cache-Control": "private, max-age=86400"}
            return _respond(ws, body, headers | _FILE_HEADERS)
    if path.startswith("/teams-emoji/"):
        art = await board.teams_art.image(path.removeprefix("/teams-emoji/"))
        if art is not None:
            headers = {"Content-Type": "image/png", "Cache-Control": "private, max-age=86400"}
            return _respond(ws, art, headers | _FILE_HEADERS)
    return ws.respond(HTTPStatus.NOT_FOUND, "not found\n")


async def serve_board(
    board: Board, settings: Settings, bind: str | None, persisted: tuple[str, int] | None = None
) -> None:
    """Serve on `bind`, else on `persisted` (web.json's, read by the caller), else on a fresh draw."""
    for name in ("widget.html", "chat.html"):
        _page(name)  # a missing ui.js / ui.css or marker fails here, not on the first page load
    board.secret = load_secret(settings)  # never logged: it is every route's only credential
    if bind:
        persisted = None
    host, port = parse_bind(bind) if bind else persisted or _draw_bind()
    for attempt in range(_BIND_ATTEMPTS):
        bound = netloc(host, port)
        board.base_url = f"http://{bound}"
        try:
            # Only the page we serve may open the socket — any other site's Origin gets 403,
            # else every open tab could read the chat list (cross-site websocket hijacking).
            server = await serve(
                board.handle,
                host,
                port,
                origins=[Origin(board.base_url)],
                max_size=MAX_FRAME,
                process_request=functools.partial(_process_request, board, bound),
            )
            break
        except OSError as exc:
            if persisted:
                # A moved address would sign every browser out and break every launcher: fail, keep web.json.
                path = settings.config_dir / "web.json"
                error = f"cannot listen on {bound} (from {path}): {exc.strerror or exc}"
                if exc.errno == errno.EADDRINUSE:
                    error += ": is another miniteams web running? stop it, or delete web.json"
                    error += " to draw a new address"
                raise RuntimeError(error) from None
            if bind or attempt == _BIND_ATTEMPTS - 1:
                raise
            log.warning("bind_failed", host=host, port=port, error=str(exc))
            port = _draw_port()
    async with server:
        # The token stays out of the log: it buys the cookie until spent.
        log.info("web_listening", url=f"{board.base_url}/", token_in=str(settings.config_dir / "web.json"))
        # Once bound: a run failing on the port keeps the live one's web.json.
        board.publish = functools.partial(publish, settings, host, port, bool(bind))
        if not board.publish(board.token):
            print(f"{board.base_url}/#{board.token}", file=sys.stderr)  # this run's only way in
        await board.watch_page()  # until cancelled


def resolve_limit(limit: int | None, seeded: bool) -> int:
    """How deep the table goes. `--limit` wins, including `0` (no limit).

    Seeded rows cost no API call, so the default goes deeper when an archive is there; without one
    every row is fetched twice over and the same depth would mean minutes of blank page.
    """
    return limit if limit is not None else (_LIMIT_SEEDED if seeded else _LIMIT_BARE)


def _listed(settings: Settings, skype_token: str, limit: int) -> list[dict[str, Any]]:
    """In-scope conversations from the live listing, newest first, capped — one blocking walk."""
    picked: list[dict[str, Any]] = []
    for page in fetch_conversations(settings, skype_token):
        for conv in page:
            thread_id = str(conv.get("id") or "")
            if thread_id and in_scope(thread_id) and last_activity(conv):
                picked.append(conv)
                if limit and len(picked) >= limit:
                    return picked
    return picked


async def fill_from_listing(
    board: Board,
    settings: Settings,
    skype_token: str,
    directory: Directory,
    limit: int,
    me: str,
    seen: dict[str, str],
    seed: dict[str, dict[str, Any]],
) -> None:
    """Replace the seeded table with the live listing, head first; the page spins until it ends.

    Two passes so a widget with no archive shows something quickly: the head carries the mention
    scan, the tail continues at its rank so nothing is scanned twice.
    """
    started = _iso(int(datetime.now(UTC).timestamp() * 1000))
    try:
        convs = await asyncio.to_thread(_listed, settings, skype_token, limit)
        head = min(_FIRST_CHUNK, limit or _FIRST_CHUNK)
        unresolved_chunk = False
        head_ignore = board.prefs["ignore_member_removed"]
        dm_raw: dict[str, dict[str, str]] = {}
        dm_fb: dict[str, dict[str, str]] = {}
        first = await bootstrap(
            [convs[:head]],
            directory,
            0,
            me,
            seen,
            seed,
            ignore_member_removed=head_ignore,
            data_dir=board.data_dir,
            delete_member_raw=dm_raw,
            delete_member_fallback=dm_fb,
        )
        board.replace(first, busy=True, delete_member_raw=dm_raw, delete_member_fallback=dm_fb)
        if not head_ignore and dm_raw:
            unresolved_chunk = True
        if len(convs) > head:
            rest_ignore = board.prefs["ignore_member_removed"]
            rest_raw: dict[str, dict[str, str]] = {}
            rest_fb: dict[str, dict[str, str]] = {}
            rest = await bootstrap(
                [convs[head:]],
                directory,
                0,
                me,
                seen,
                seed,
                rank_offset=head,
                ignore_member_removed=rest_ignore,
                data_dir=board.data_dir,
                delete_member_raw=rest_raw,
                delete_member_fallback=rest_fb,
            )
            board.replace(rest, busy=True, delete_member_raw=rest_raw, delete_member_fallback=rest_fb)
            if not rest_ignore and rest_raw:
                unresolved_chunk = True
        dropped = board.prune({str(conv.get("id") or "") for conv in convs}, started)
        if unresolved_chunk:
            async with board._pref_lock:
                if board.prefs["ignore_member_removed"]:
                    await board._apply_ignore_member_removed(True)
        log.info("web_bootstrap", rows=len(board.rows), listed=len(convs), seeded=len(seed), dropped=dropped)
    except Exception as exc:  # noqa: BLE001 — a failed fill leaves the seeded table, not a dead page
        log.error("web_bootstrap_failed", error=failure(exc), error_type=type(exc).__name__)
        async with board._pref_lock:
            if board.prefs["ignore_member_removed"]:
                await board._apply_ignore_member_removed(True)
    finally:
        board.set_busy(False)  # a spinner that never stops is worse than no spinner


def card_refresher(
    settings: Settings, data_dir: Path | None, transport: httpx.AsyncBaseTransport | None = None
) -> CardRefresher | None:
    """The web process's card refresher (spec 037); None without an archive: cards show as posted."""
    if data_dir is None:
        return None
    # A burst of card saves must not fill the archive pool's backlog the pages and relays share. One loop
    # per web process: the gate binds to it on its first wait.
    gate = asyncio.Semaphore(_CARD_STORE_IO)

    async def blocking(fn: Callable[..., Any], /, *args: Any) -> Any:
        """`cards.db` beside the archive (NFS): on the archive pool, with its deadline, few at a time;
        ArchiveUnavailable when the gate stays full past that deadline (a hung mount holds it)."""
        try:
            async with asyncio.timeout(_DEADLINES["relay"]):
                await gate.acquire()
        except TimeoutError:
            raise ArchiveUnavailable("archive unavailable (cards.db)") from None
        try:
            return await io("relay", fn, *args)
        finally:
            gate.release()

    return CardRefresher(settings, CardStore(data_dir / "cards.db"), transport=transport, blocking=blocking)


async def run(
    settings: Settings,
    skype_token: str,
    bearer: str,
    limit: int | None,
    bind: str | None,
    reactions: bool = False,
    opener: str = "xdg-open",
    open_scheme: str = "msteams",
    browser: str = "",
    me: str = "",
    me_name: str = "",
    data_dir: Path | None = None,
) -> None:
    # An unusable web.json fails the start before any seeding or presence work.
    persisted = None if bind else _persisted_bind(settings)
    # Ctrl-C while an archive read hangs on a dead mount must still exit: see `_leave_if_stuck`.
    try:
        directory = Directory(settings)
        directory.set_token(skype_token, bearer)
        directory.me = me
        if me and me_name:
            directory.note_name(me, me_name)  # what web sends stamp: the names cache may not know me yet
        if data_dir is not None:
            directory.start_roster_import(data_dir)
        seen_path = settings.config_dir / "seen.json"
        seen = _load_seen(seen_path)
        seed: dict[str, dict[str, Any]] = {}
        stamp = _NO_INDEX
        if data_dir is not None:
            try:
                stamp, read = await io("index", _reseed, data_dir, me, None)
                seed = read or {}
            except ArchiveUnavailable:
                log.warning("archive_index_timeout", data_dir=str(data_dir))  # the listing fills the table
        cap = resolve_limit(limit, seeded=bool(seed))
        board = Board(
            seeded_rows(seed, cap),
            directory,
            reactions=reactions,
            seen_path=seen_path,
            muted_path=settings.config_dir / "muted.json",
            sections_path=settings.config_dir / "sections.json",
            prefs_path=settings.config_dir / "prefs.json",
            opener=None if opener in ("", "none") else opener.split(),
            open_scheme=open_scheme,
            browser=None if browser in ("", "none") else browser.split(),
            me=me,
            busy=True,
            seed=seed,
            data_dir=data_dir,
            seed_stamp=stamp,
            cards=card_refresher(settings, data_dir),
            substrate_token=lambda: token_source(settings).substrate_token(),
        )
        log.info("web_seeded", rows=len(board.rows), seeded=len(seed), limit=cap, me=bool(me))
        cache = open_cache(settings)
        presence = board.presence = Presence(
            settings,
            # Lazy: building the MSAL app discovers its authority online.
            lambda: token_source(settings).presence_token(),
            board.broadcast_presence,
            cache,
            me=me,
        )
        receipts = board.receipts = Receipts(directory, me, board._receipts_frame, cache)
        renewals = asyncio.create_task(presence.run())
        board._follow_presence()  # the seeded rows' peers, before any event moves a row
        # The stream waits out a dead login (see run_forever) and returns only on failure: a page that
        # silently stops updating is worse than an exit, so the server goes down with it.
        server = asyncio.create_task(serve_board(board, settings, bind, persisted))
        # The page is up before the listing is walked: it fills in, it does not wait.
        fill = asyncio.create_task(
            fill_from_listing(board, settings, skype_token, directory, cap, me, seen, seed)
        )
        # Own endpoint id: sharing `stream`'s would make whichever registered last the only receiver.
        stream = asyncio.create_task(
            run_forever(
                settings,
                on_event=board.on_event,
                directory=directory,
                epid_name="endpoint_id-web",
                wait_for_login=True,  # a `miniteams login` elsewhere brings the widget back
                on_gap=board.on_gap,
                on_session=presence.on_session,
                on_presence=presence.on_presence,
                on_link=board.set_link,
            )
        )
        emojis = asyncio.create_task(board.emojis.refresh())
        migration = asyncio.create_task(board.migrate_mutes())
        try:
            done, _ = await asyncio.wait({server, stream}, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()  # re-raise a server failure (e.g. bind) instead of exiting 0
            raise RuntimeError("live stream ended — re-run")
        finally:
            stream.cancel()
            fill.cancel()  # the page is going away; a half-finished walk has nobody to tell
            emojis.cancel()
            migration.cancel()
            renewals.cancel()
            board.close()
            # Closed here, not by asyncio.run's sweep: that one cancels the socket handlers before they close
            # their sockets, and the server then waits on the peers (Ctrl-C held until a page goes away).
            server.cancel()
            await asyncio.wait({server}, timeout=_CLOSE_GRACE)  # a verb stuck in a handler: left to the sweep
            await receipts.close()  # before the presence close: that one closes the shared cache
            with contextlib.suppress(Exception):
                await asyncio.wait_for(presence.close(), 5)  # unsubscribe; a hung post must not hold the exit
    finally:
        _leave_if_stuck()


def _leave_if_stuck() -> None:
    """Close the archive pools; exit at once when archive threads outlive the run (see `stuck_exit_code`)."""
    exc = sys.exception()
    close_archive_pool()
    try:
        stuck = stuck_archive_threads()
    except KeyboardInterrupt:  # a second Ctrl-C during the grace join must not skip the exit
        stuck = stuck_archive_threads(0)
    code = stuck_exit_code(exc, stuck)
    if code is not None:
        error = failure(exc) if isinstance(exc, Exception) else None
        log.error("archive_threads_stuck", threads=stuck, exit_code=code, error=error)
        for out in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):
                out.flush()
        os._exit(code)  # the interpreter's exit joins the pool's threads: a dead mount would hold it


def stuck_exit_code(exc: BaseException | None, stuck: int) -> int | None:
    """The code to leave with at once when `stuck` archive threads outlive the run, as `main` would
    have exited after `exc`; None when there are none."""
    if not stuck:
        return None
    return 0 if exc is None or isinstance(exc, KeyboardInterrupt | asyncio.CancelledError) else 1
