"""Filter out ThreadActivity/DeleteMember from chat list activity (spec 047, phase 1)."""

import asyncio
import contextlib
import json
import socket
import stat
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import structlog.testing
from conftest import board_socket, wait

from miniteams import archive_store as AS
from miniteams import web as W
from miniteams.config import Settings
from miniteams.directory import Directory

ME = "8:orgid:me"
ALICE = "8:orgid:alice"
CHAT = "19:group-a@thread.v2"
OFFBOARD = "19:group-off@thread.v2"
DEL = "ThreadActivity/DeleteMember"


async def _recv_msg(ws: Any) -> dict[str, Any]:
    for _ in range(5):
        frame = json.loads(await asyncio.wait_for(ws.recv(), 2))
        if "msg" in frame:
            return dict(frame)
    raise AssertionError("no relayed msg frame received")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.asynccontextmanager
async def _serve(board: W.Board, settings: Settings) -> AsyncIterator[str]:
    host = f"127.0.0.1:{_free_port()}"
    task = asyncio.create_task(W.serve_board(board, settings, host))
    try:
        await wait(lambda: board.publish is not None, "board bound")
        yield host
    finally:
        board.close()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@pytest.fixture
def quiet_directory(directory: Directory, monkeypatch: pytest.MonkeyPatch) -> Directory:
    async def fake_label(self: Directory, thread_id: str) -> str:
        return f"label:{thread_id}"

    async def fake_display(self: Directory, mri: str) -> str:
        return f"name:{mri}"

    async def no_roster(self: Directory, thread_id: str) -> dict[str, Any] | None:
        return None

    monkeypatch.setattr(Directory, "label", fake_label)
    monkeypatch.setattr(Directory, "display", fake_display)
    monkeypatch.setattr(Directory, "_fetch_thread", no_roster)
    return directory


def _msg_event(
    thread_id: str,
    when: str,
    msgtype: str = "RichText/Html",
    *,
    msg_id: str = "200",
    content: str = "<p>hello</p>",
    sender: str = ALICE,
    display: str = "Alice",
) -> dict[str, Any]:
    return {
        "resourceType": "NewMessage",
        "resource": {
            "id": msg_id,
            "conversationLink": f"https://chat/conversations/{thread_id}",
            "composetime": when,
            "messagetype": msgtype,
            "content": content,
            "from": f"https://chat/contacts/{sender}",
            "imdisplayname": display,
        },
    }


def _conv(
    thread_id: str,
    when: str,
    *,
    msgtype: str = DEL,
    msg_id: str = "2000",
    content: str = "<deletemember><target>8:orgid:bob</target></deletemember>",
    read_id: str = "1000",
) -> dict[str, Any]:
    return {
        "id": thread_id,
        "properties": {"consumptionhorizon": f"{read_id};{read_id};0"} if read_id else {},
        "lastMessage": {
            "id": msg_id,
            "composetime": when,
            "messagetype": msgtype,
            "content": content,
        },
    }


def _make_archive(
    data_dir: Path, thread_id: str, messages: list[dict[str, Any]], *, raw: dict[str, Any]
) -> Path:
    idx = AS.Index(data_dir)
    idx.upsert_chat(thread_id, label="Group A", topic="Group A", raw=raw)
    idx.close()
    store = AS.ChatStore(data_dir, thread_id)
    store.insert_page(messages)
    store.close()
    return store.dir


# --- archive_store.latest_message ---


def test_latest_message_skips_excluded_control_and_corrupt_rows(tmp_path: Path) -> None:
    """047-AC6: archive_store.latest_message returns newest eligible message without WAL sidecars."""
    store = AS.ChatStore(tmp_path, CHAT)
    chat_dir = store.dir
    store.insert_page(
        [
            {
                "id": "10",
                "composetime": "2026-06-01T10:00:00Z",
                "messagetype": "RichText/Html",
                "content": "<p>real</p>",
            },
            {
                "id": "20",
                "composetime": "2026-12-16T16:00:00Z",
                "messagetype": "Control/Typing",
                "content": "",
            },
            {"id": "30", "composetime": "2026-12-16T16:10:00Z", "messagetype": DEL, "content": ""},
            {"id": "40", "composetime": "2026-12-16T16:11:00Z", "messagetype": DEL, "content": ""},
        ]
    )
    store._db.execute(
        "INSERT INTO messages (id, composetime, raw) VALUES ('50', '2026-12-16T16:12:00Z', '{bad')"
    )
    store._db.commit()
    store.close()

    found = AS.latest_message(chat_dir, exclude_types=frozenset({DEL}))
    assert found is not None and found["id"] == "10"
    assert not (chat_dir / "messages.db-wal").exists()
    assert AS.latest_message(tmp_path / "missing", exclude_types=frozenset({DEL})) is None


def test_latest_message_returns_none_when_only_excluded_exist(tmp_path: Path) -> None:
    """047-AC7: returns None when every message is excluded."""
    store = AS.ChatStore(tmp_path, CHAT)
    chat_dir = store.dir
    store.insert_page(
        [{"id": "30", "composetime": "2026-12-16T16:10:00Z", "messagetype": DEL, "content": ""}]
    )
    store.close()
    assert AS.latest_message(chat_dir, exclude_types=frozenset({DEL})) is None


# --- AC1, AC2, AC3: defaults, persistence, validation, corrupt file ---


async def test_default_off_keeps_existing_delete_member_behaviour(
    quiet_directory: Directory, tmp_path: Path
) -> None:
    """047-AC1: with no prefs.json, ignore_member_removed defaults to False and DeleteMember bumps."""
    row = {
        "id": CHAT,
        "label": "Group A",
        "last_activity": "2026-06-01T10:00:00Z",
        "last_id": "100",
        "read_id": "100",
        "unread": False,
        "sender": "Alice",
        "text": "real msg",
    }
    board = W.Board({CHAT: row}, quiet_directory, prefs_path=tmp_path / "prefs.json")
    assert board.prefs == {"ignore_member_removed": False}
    assert json.loads(board.payload())["prefs"] == {"ignore_member_removed": False}

    await board.on_event(_msg_event(CHAT, "2026-12-16T16:14:00Z", DEL, msg_id="200"))
    assert board.rows[CHAT]["last_activity"] == "2026-12-16T16:14:00Z"
    assert board.rows[CHAT]["text"] == "👥 member removed"
    assert board.rows[CHAT]["unread"] is True

    await board.on_event(_msg_event(OFFBOARD, "2026-12-16T16:15:00Z", DEL, msg_id="201"))
    assert OFFBOARD in board.rows


async def test_pref_verb_persists_0600_broadcasts_and_rejects_invalid(
    settings: Settings, quiet_directory: Directory, tmp_path: Path
) -> None:
    """047-AC2: valid pref verb persists 0600, survives restart, broadcasts; invalid rejected."""
    prefs_path = tmp_path / "prefs.json"
    board = W.Board({}, quiet_directory, prefs_path=prefs_path)

    async with _serve(board, settings) as host:
        async with board_socket(host, board.secret) as ws1:
            async with board_socket(host, board.secret) as ws2:
                for ws in (ws1, ws2):
                    snap = json.loads(await ws.recv())
                    assert snap["prefs"] == {"ignore_member_removed": False}

                await ws1.send(json.dumps({"pref": "ignore_member_removed", "value": True}))
                got1 = [json.loads(await ws1.recv()), json.loads(await ws1.recv())]
                reply_msg = next(m for m in got1 if "pref" in m)
                board_msg1 = next(m for m in got1 if "rows" in m)
                board_msg2 = json.loads(await ws2.recv())
                assert reply_msg == {"pref": "ignore_member_removed", "value": True, "ok": True}
                assert board_msg1["prefs"] == {"ignore_member_removed": True}
                assert board_msg2["prefs"] == {"ignore_member_removed": True}

                assert prefs_path.is_file()
                assert stat.S_IMODE(prefs_path.stat().st_mode) == 0o600
                assert json.loads(prefs_path.read_text()) == {"ignore_member_removed": True}

                for bad in (
                    {"pref": "unknown_key", "value": True},
                    {"pref": "ignore_member_removed", "value": 1},
                    {"pref": "ignore_member_removed", "value": 0},
                    {"pref": "ignore_member_removed", "value": "true"},
                    {"pref": "ignore_member_removed", "value": None},
                ):
                    await ws1.send(json.dumps(bad))
                    err = json.loads(await ws1.recv())
                    assert err["ok"] is False
                    assert "error" in err
                assert json.loads(prefs_path.read_text()) == {"ignore_member_removed": True}

    restarted = W.Board({}, quiet_directory, prefs_path=prefs_path)
    assert restarted.prefs == {"ignore_member_removed": True}


def test_corrupt_or_unreadable_prefs_warns_and_falls_back(tmp_path: Path) -> None:
    """047-AC3: corrupt or non-object prefs.json logs warning and defaults to False."""
    for content in ("{not json", "[]", '"str"'):
        path = tmp_path / "prefs.json"
        path.write_text(content)
        with structlog.testing.capture_logs() as logs:
            board = W.Board({}, prefs_path=path)
        assert board.prefs == {"ignore_member_removed": False}
        assert any(entry.get("event") == "prefs_unreadable" for entry in logs)

    as_dir = tmp_path / "prefs-dir"
    as_dir.mkdir()
    with structlog.testing.capture_logs() as logs:
        board = W.Board({}, prefs_path=as_dir)
    assert board.prefs == {"ignore_member_removed": False}
    assert any(entry.get("event") == "prefs_unreadable" for entry in logs)

    mixed = tmp_path / "mixed.json"
    mixed.write_text(json.dumps({"extra": 1, "ignore_member_removed": "yes"}))
    assert W.Board({}, prefs_path=mixed).prefs == {"ignore_member_removed": False}


# --- AC4 & AC5: live filtering ---


async def test_live_delete_member_on_board_keeps_activity_relabels_and_relays(
    settings: Settings, quiet_directory: Directory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """047-AC4: live DeleteMember on existing row does not bump, still relabels and relays."""
    prefs_path = tmp_path / "prefs.json"
    prefs_path.write_text(json.dumps({"ignore_member_removed": True}))
    labels = iter(["Group A · 3p", "Group A · 3p"])
    forgotten: list[str] = []
    monkeypatch.setattr(Directory, "forget", lambda self, tid: forgotten.append(tid))

    async def fake_label(self: Directory, tid: str) -> str:
        return next(labels)

    monkeypatch.setattr(Directory, "label", fake_label)

    row = {
        "id": CHAT,
        "label": "Group A · 4p",
        "last_activity": "2026-06-01T10:00:00Z",
        "last_id": "100",
        "read_id": "100",
        "unread": False,
        "sender": "Alice",
        "text": "last real",
    }
    board = W.Board({CHAT: row}, quiet_directory, prefs_path=prefs_path)
    broadcasts = 0
    orig_broadcast = board.broadcast

    def count_broadcast() -> None:
        nonlocal broadcasts
        broadcasts += 1
        orig_broadcast()

    monkeypatch.setattr(board, "broadcast", count_broadcast)

    async with _serve(board, settings) as host:
        async with board_socket(host, board.secret, chat=True) as chat_ws:
            await chat_ws.send(json.dumps({"follow": CHAT}))
            follow_ack = json.loads(await chat_ws.recv())
            assert follow_ack["ok"] is True

            # First removal changes label 4p -> 3p: relabels, broadcasts once, relays to follower.
            await board.on_event(_msg_event(CHAT, "2026-12-16T16:14:00Z", DEL, msg_id="200"))
            assert board.rows[CHAT]["last_activity"] == "2026-06-01T10:00:00Z"
            assert board.rows[CHAT]["last_id"] == "100"
            assert board.rows[CHAT]["sender"] == "Alice"
            assert board.rows[CHAT]["text"] == "last real"
            assert board.rows[CHAT]["unread"] is False
            assert board.rows[CHAT]["label"] == "Group A · 3p"
            assert forgotten == [CHAT]
            assert broadcasts == 1

            relayed = await _recv_msg(chat_ws)
            assert relayed["thread"] == CHAT
            assert relayed["msg"]["id"] == "200"

            # Second removal with unchanged label: no board broadcast, still relayed.
            await board.on_event(_msg_event(CHAT, "2026-12-16T16:15:00Z", DEL, msg_id="201"))
            assert broadcasts == 1
            relayed2 = await _recv_msg(chat_ws)
            assert relayed2["msg"]["id"] == "201"


async def test_live_delete_member_off_board_creates_no_row_but_relays(
    settings: Settings, quiet_directory: Directory, tmp_path: Path
) -> None:
    """047-AC5: live DeleteMember on off-board thread creates no board row, still relays to follower."""
    prefs_path = tmp_path / "prefs.json"
    prefs_path.write_text(json.dumps({"ignore_member_removed": True}))
    data_dir = tmp_path / "data"
    _make_archive(data_dir, OFFBOARD, [], raw={"id": OFFBOARD})
    board = W.Board({}, quiet_directory, data_dir=data_dir, prefs_path=prefs_path)

    async with _serve(board, settings) as host:
        async with board_socket(host, board.secret, chat=True) as chat_ws:
            await chat_ws.send(json.dumps({"follow": OFFBOARD}))
            assert json.loads(await chat_ws.recv())["ok"] is True

            await board.on_event(_msg_event(OFFBOARD, "2026-12-16T16:14:00Z", DEL, msg_id="300"))
            assert OFFBOARD not in board.rows
            relayed = await _recv_msg(chat_ws)
            assert relayed["thread"] == OFFBOARD
            assert relayed["msg"]["id"] == "300"


# --- AC6 & AC7: bootstrap resolution and replace edge cases ---


async def test_bootstrap_resolves_consecutive_delete_members_from_archive_and_clears_false_unread(
    quiet_directory: Directory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """047-AC6: bootstrap resolves consecutive DeleteMember via messages.db and clears false unread."""
    data_dir = tmp_path / "data"
    conv = _conv(CHAT, "2026-12-16T16:14:00Z", msg_id="2000", read_id="1000")
    _make_archive(
        data_dir,
        CHAT,
        [
            {
                "id": "1000",
                "composetime": "2026-06-02T16:28:23Z",
                "messagetype": "RichText/Html",
                "content": "<p>real last</p>",
                "from": f"https://chat/contacts/{ALICE}",
                "imdisplayname": "Alice",
            },
            {"id": "1500", "composetime": "2026-07-14T23:07:19Z", "messagetype": DEL, "content": ""},
            {"id": "2000", "composetime": "2026-12-16T16:14:00Z", "messagetype": DEL, "content": ""},
        ],
        raw=conv,
    )
    only_del = [{"id": "2000", "composetime": "2026-12-16T16:14:00Z", "messagetype": DEL, "content": ""}]
    monkeypatch.setattr(W, "fetch_history", lambda *a, **kw: only_del)
    seed = W.seed_from_archive(data_dir, ME)
    dm_raw: dict[str, dict[str, str]] = {}
    dm_fb: dict[str, dict[str, str]] = {}
    rows = await W.bootstrap(
        [[conv]],
        quiet_directory,
        limit=0,
        me=ME,
        seed=seed,
        ignore_member_removed=True,
        data_dir=data_dir,
        delete_member_raw=dm_raw,
        delete_member_fallback=dm_fb,
    )
    row = rows[CHAT]
    assert row["last_activity"] == "2026-06-02T16:28:23Z"
    assert row["last_id"] == "1000"
    assert row["sender"] == "Alice"
    assert row["text"] == "real last"
    assert row["unread"] is False
    assert dm_raw[CHAT]["last_id"] == "2000"
    assert dm_fb[CHAT]["last_id"] == "1000"


async def test_bootstrap_resolves_from_recent_without_archive(
    quiet_directory: Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """047-AC6: bootstrap falls back to Teams history when no archive is available."""
    conv = _conv(CHAT, "2026-12-16T16:14:00Z", msg_id="2000", read_id="900")
    monkeypatch.setattr(
        W,
        "fetch_history",
        lambda *a, **kw: [
            {
                "id": "1000",
                "composetime": "2026-09-01T08:00:00Z",
                "messagetype": "Text",
                "content": "ping",
                "from": f"https://chat/contacts/{ALICE}",
                "imdisplayname": "Alice",
            },
            {"id": "2000", "composetime": "2026-12-16T16:14:00Z", "messagetype": DEL, "content": ""},
        ],
    )
    rows = await W.bootstrap([[conv]], quiet_directory, limit=0, me=ME, ignore_member_removed=True)
    row = rows[CHAT]
    assert row["last_activity"] == "2026-09-01T08:00:00Z"
    assert row["last_id"] == "1000"
    assert row["text"] == "ping"
    assert row["unread"] is True  # read_id 900 < real message 1000


async def test_bootstrap_keeps_delete_member_when_no_earlier_message_and_replace_handles_seed_vs_live(
    quiet_directory: Directory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """047-AC7: keeps DeleteMember without fallback; replace updates seeded DeleteMember, keeps live."""
    conv = _conv(CHAT, "2026-12-16T16:14:00Z", msg_id="2000", read_id="1000")
    only_del = [{"id": "2000", "composetime": "2026-12-16T16:14:00Z", "messagetype": DEL, "content": ""}]
    monkeypatch.setattr(W, "fetch_history", lambda *a, **kw: only_del)
    rows = await W.bootstrap([[conv]], quiet_directory, limit=0, me=ME, ignore_member_removed=True)
    assert rows[CHAT]["last_activity"] == "2026-12-16T16:14:00Z"
    assert rows[CHAT]["text"] == "👥 member removed"

    prefs_path = tmp_path / "prefs.json"
    prefs_path.write_text(json.dumps({"ignore_member_removed": True}))
    seed = {
        CHAT: {
            "label": "Group A",
            "text": "👥 member removed",
            "sender": "",
            "read_id": "1000",
            "read_at": 1000,
            "muted": False,
            "last_activity": "2026-12-16T16:14:00Z",
            "last_id": "2000",
            "last_type": DEL,
            "dir": "",
        },
        OFFBOARD: {
            "label": "Group B",
            "text": "👥 member removed",
            "sender": "",
            "read_id": "1000",
            "read_at": 1000,
            "muted": False,
            "last_activity": "2026-12-16T16:14:00Z",
            "last_id": "2001",
            "last_type": DEL,
            "dir": "",
        },
    }
    board = W.Board(W.seeded_rows(seed, 0), quiet_directory, seed=seed, prefs_path=prefs_path, busy=True)

    await board.on_event(_msg_event(OFFBOARD, "2026-12-16T18:00:00Z", "Text", msg_id="3000", content="fresh"))

    resolved_chat = {
        "id": CHAT,
        "label": "Group A",
        "last_activity": "2026-06-02T16:28:23Z",
        "last_id": "1000",
        "read_id": "1000",
        "read_at": 1000,
        "unread": False,
        "muted": False,
        "mention": None,
        "sender": "Alice",
        "text": "real last",
        "seen_at": None,
        "typing": [],
    }
    older_offboard = {
        **resolved_chat,
        "id": OFFBOARD,
        "label": "Group B",
        "last_activity": "2026-06-02T16:00:00Z",
    }
    raw_snap = {
        "last_activity": "2026-12-16T16:14:00Z",
        "last_id": "2000",
        "sender": "",
        "text": "👥 member removed",
    }
    fb_snap = {
        "last_activity": "2026-06-02T16:28:23Z",
        "last_id": "1000",
        "sender": "Alice",
        "text": "real last",
    }
    board.replace(
        {CHAT: resolved_chat, OFFBOARD: older_offboard},
        busy=False,
        delete_member_raw={CHAT: raw_snap},
        delete_member_fallback={CHAT: fb_snap},
    )
    assert board.rows[CHAT]["last_activity"] == "2026-06-02T16:28:23Z"
    assert board.rows[CHAT]["unread"] is False
    assert board.rows[OFFBOARD]["last_activity"] == "2026-12-16T18:00:00Z"
    assert board.rows[OFFBOARD]["text"] == "fresh"


# --- AC8: runtime toggle ---


async def test_runtime_toggle_resolves_and_restores_rows_immediately(
    quiet_directory: Directory, tmp_path: Path
) -> None:
    """047-AC8: toggling False -> True resolves DeleteMember rows immediately; True -> False restores them."""
    data_dir = tmp_path / "data"
    conv = _conv(CHAT, "2026-12-16T16:14:00Z", msg_id="2000", read_id="1000")
    _make_archive(
        data_dir,
        CHAT,
        [
            {
                "id": "1000",
                "composetime": "2026-06-02T16:28:23Z",
                "messagetype": "RichText/Html",
                "content": "<p>real last</p>",
                "from": f"https://chat/contacts/{ALICE}",
                "imdisplayname": "Alice",
            },
            {"id": "2000", "composetime": "2026-12-16T16:14:00Z", "messagetype": DEL, "content": ""},
        ],
        raw=conv,
    )
    seed = W.seed_from_archive(data_dir, ME)
    prefs_path = tmp_path / "prefs.json"
    board = W.Board(
        W.seeded_rows(seed, 0),
        quiet_directory,
        me=ME,
        seed=seed,
        data_dir=data_dir,
        prefs_path=prefs_path,
    )
    assert board.rows[CHAT]["last_activity"] == "2026-12-16T16:14:00Z"
    assert board.rows[CHAT]["text"] == "👥 member removed"
    assert board.rows[CHAT]["unread"] is True

    res_on = await board.set_pref("ignore_member_removed", True)
    assert res_on == {"pref": "ignore_member_removed", "value": True, "ok": True}
    assert board.rows[CHAT]["last_activity"] == "2026-06-02T16:28:23Z"
    assert board.rows[CHAT]["text"] == "real last"
    assert board.rows[CHAT]["unread"] is False
    assert board.busy is False

    res_off = await board.set_pref("ignore_member_removed", False)
    assert res_off == {"pref": "ignore_member_removed", "value": False, "ok": True}
    assert board.rows[CHAT]["last_activity"] == "2026-12-16T16:14:00Z"
    assert board.rows[CHAT]["text"] == "👥 member removed"
    assert board.rows[CHAT]["unread"] is True


# --- Review regression guards (H1, H2, M1, L1) ---


async def test_toggle_on_mid_bootstrap_resolves_chunk_rows(
    settings: Settings, quiet_directory: Directory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """047-AC8/H1: toggling ignore_member_removed True mid-bootstrap still resolves that chunk's rows."""
    data_dir = tmp_path / "data"
    conv = _conv(CHAT, "2026-12-16T16:14:00Z", msg_id="2000", read_id="1000")
    _make_archive(
        data_dir,
        CHAT,
        [
            {
                "id": "1000",
                "composetime": "2026-06-02T16:28:23Z",
                "messagetype": "RichText/Html",
                "content": "<p>real last</p>",
                "from": f"https://chat/contacts/{ALICE}",
                "imdisplayname": "Alice",
            },
            {"id": "2000", "composetime": "2026-12-16T16:14:00Z", "messagetype": DEL, "content": ""},
        ],
        raw=conv,
    )
    # Start unseeded (the newly listed DeleteMember row is not in board.rows yet when set_pref runs).
    board = W.Board(
        {},
        quiet_directory,
        me=ME,
        seed={},
        data_dir=data_dir,
        prefs_path=tmp_path / "prefs.json",
        busy=True,
    )
    monkeypatch.setattr(W, "_listed", lambda *a, **kw: [conv])
    only_del = [{"id": "2000", "composetime": "2026-12-16T16:14:00Z", "messagetype": DEL, "content": ""}]
    monkeypatch.setattr(W, "fetch_history", lambda *a, **kw: only_del)
    orig_bootstrap = W.bootstrap
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_bootstrap(*args: Any, **kwargs: Any) -> dict[str, dict[str, Any]]:
        entered.set()
        await release.wait()
        return await orig_bootstrap(*args, **kwargs)

    monkeypatch.setattr(W, "bootstrap", slow_bootstrap)
    fill = asyncio.create_task(W.fill_from_listing(board, settings, "sk", quiet_directory, 10, ME, {}, {}))
    await entered.wait()
    await board.set_pref("ignore_member_removed", True)
    release.set()
    await fill

    assert board.prefs["ignore_member_removed"] is True
    assert board.busy is False
    assert board.rows[CHAT]["last_activity"] == "2026-06-02T16:28:23Z"
    assert board.rows[CHAT]["last_id"] == "1000"
    assert board.rows[CHAT]["text"] == "real last"
    assert board.rows[CHAT]["unread"] is False


async def test_apply_ignore_does_not_overwrite_newer_live_fallback(
    quiet_directory: Directory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """047-AC4/H2: slow archive resolve must not clobber a newer live message + DeleteMember fallback."""
    seed = {
        CHAT: {
            "label": "Group A",
            "text": "👥 member removed",
            "sender": "",
            "read_id": "1000",
            "read_at": 1000,
            "muted": False,
            "last_activity": "2026-12-16T16:14:00Z",
            "last_id": "2000",
            "last_type": DEL,
            "dir": "",
        }
    }
    board = W.Board(
        W.seeded_rows(seed, 0),
        quiet_directory,
        me=ME,
        seed=seed,
        prefs_path=tmp_path / "prefs.json",
    )
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_resolve(*args: Any, **kwargs: Any) -> dict[str, str]:
        entered.set()
        await release.wait()
        return {
            "last_activity": "2026-06-01T10:00:00Z",
            "last_id": "1000",
            "sender": "Alice",
            "text": "stale archive msg",
        }

    monkeypatch.setattr(W, "_resolve_delete_member", slow_resolve)
    toggle = asyncio.create_task(board.set_pref("ignore_member_removed", True))
    await entered.wait()

    # While archive resolve is suspended, a real live message arrives followed by a new DeleteMember.
    await board.on_event(_msg_event(CHAT, "2026-12-16T17:00:00Z", "Text", msg_id="3000", content="brand new"))
    await board.on_event(_msg_event(CHAT, "2026-12-16T17:01:00Z", DEL, msg_id="4000"))
    release.set()
    await toggle

    assert board.rows[CHAT]["last_id"] == "3000"
    assert board.rows[CHAT]["last_activity"] == "2026-12-16T17:00:00Z"
    assert board.rows[CHAT]["text"] == "brand new"


async def test_failed_fill_checks_pref_under_lock(
    settings: Settings, quiet_directory: Directory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """047-AC7/M1: failed fill_from_listing does not re-apply fallback if pref turned False under lock."""
    data_dir = tmp_path / "data"
    conv = _conv(CHAT, "2026-12-16T16:14:00Z", msg_id="2000", read_id="1000")
    _make_archive(
        data_dir,
        CHAT,
        [
            {
                "id": "1000",
                "composetime": "2026-06-02T16:28:23Z",
                "messagetype": "RichText/Html",
                "content": "<p>old real</p>",
                "from": f"https://chat/contacts/{ALICE}",
                "imdisplayname": "Alice",
            },
            {"id": "2000", "composetime": "2026-12-16T16:14:00Z", "messagetype": DEL, "content": ""},
        ],
        raw=conv,
    )
    seed = W.seed_from_archive(data_dir, ME)
    prefs_path = tmp_path / "prefs.json"
    prefs_path.write_text(json.dumps({"ignore_member_removed": True}))
    board = W.Board(
        W.seeded_rows(seed, 0),
        quiet_directory,
        me=ME,
        seed=seed,
        data_dir=data_dir,
        prefs_path=prefs_path,
        busy=True,
    )
    board._delete_member_fallback[CHAT] = {
        "last_activity": "2026-06-02T16:28:23Z",
        "last_id": "1000",
        "sender": "Alice",
        "text": "old real",
    }

    def boom(*a: Any, **kw: Any) -> list[dict[str, Any]]:
        raise RuntimeError("network down")

    monkeypatch.setattr(W, "_listed", boom)
    async with board._pref_lock:
        fill = asyncio.create_task(
            W.fill_from_listing(board, settings, "sk", quiet_directory, 10, ME, {}, seed)
        )
        await asyncio.sleep(0.05)
        board.prefs["ignore_member_removed"] = False
    await fill

    assert board.prefs["ignore_member_removed"] is False
    assert board.rows[CHAT]["last_id"] == "2000"
    assert board.rows[CHAT]["text"] == "👥 member removed"


async def test_message_snap_masks_deleted_message_content(quiet_directory: Directory) -> None:
    """047-AC6/L1: fallback snapshot shows deleted marker when properties.deletetime is set."""
    msg = {
        "id": "1000",
        "composetime": "2026-06-02T16:28:23Z",
        "messagetype": "RichText/Html",
        "content": "<p>secret draft that was deleted</p>",
        "properties": {"deletetime": "1700000000000"},
        "from": f"https://chat/contacts/{ALICE}",
        "imdisplayname": "Alice",
    }
    snap = await W._message_snap(msg, quiet_directory, ME)
    assert snap["text"] == "🗑 deleted"


async def test_apply_ignore_keeps_fallback_after_consecutive_live_delete_member(
    quiet_directory: Directory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """047-AC8: consecutive live DeleteMember during toggle resolve does not discard the valid fallback."""
    seed = {
        CHAT: {
            "label": "Group A",
            "text": "👥 member removed",
            "sender": "",
            "read_id": "1000",
            "read_at": 1000,
            "muted": False,
            "last_activity": "2026-12-16T16:14:00Z",
            "last_id": "2000",
            "last_type": DEL,
            "dir": "",
        }
    }
    board = W.Board(
        W.seeded_rows(seed, 0),
        quiet_directory,
        me=ME,
        seed=seed,
        prefs_path=tmp_path / "prefs.json",
    )
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_resolve(*args: Any, **kwargs: Any) -> dict[str, str]:
        entered.set()
        await release.wait()
        return {
            "last_activity": "2026-06-02T16:28:23Z",
            "last_id": "1000",
            "sender": "Alice",
            "text": "real last",
        }

    monkeypatch.setattr(W, "_resolve_delete_member", slow_resolve)
    toggle = asyncio.create_task(board.set_pref("ignore_member_removed", True))
    await entered.wait()

    # Another removal lands while archive lookup is still running.
    await board.on_event(_msg_event(CHAT, "2026-12-16T16:15:00Z", DEL, msg_id="2001"))
    release.set()
    await toggle

    assert board.rows[CHAT]["last_id"] == "1000"
    assert board.rows[CHAT]["text"] == "real last"
    assert board.rows[CHAT]["unread"] is False


# --- Empty lastMessage (meeting chats whose version bumped on DeleteMember) ---


async def test_bootstrap_resolves_empty_last_message_meeting_bumped_by_delete_member(
    quiet_directory: Directory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """047-AC6/AC8: empty lastMessage meeting bumped by DeleteMember resolves and toggles."""
    meeting = "19:meeting_empty@thread.v2"
    data_dir = tmp_path / "data"
    conv = {
        "id": meeting,
        "version": 1797436594292,  # 2026-12-16T15:56:34Z
        "properties": {"consumptionhorizon": "1000;1000;0"},
        "lastMessage": {},
    }
    _make_archive(
        data_dir,
        meeting,
        [
            {
                "id": "1000",
                "composetime": "2024-03-04T14:32:30Z",
                "messagetype": "Event/Call",
                "content": "",
            },
            {
                "id": "1797436593862",
                "composetime": "2026-12-16T15:56:33Z",
                "messagetype": DEL,
                "content": "",
            },
        ],
        raw=conv,
    )
    history = [
        {
            "id": "1000",
            "composetime": "2024-03-04T14:32:30Z",
            "messagetype": "Event/Call",
            "content": "",
        },
        {
            "id": "1797436593862",
            "composetime": "2026-12-16T15:56:33Z",
            "messagetype": DEL,
            "content": "",
        },
    ]
    monkeypatch.setattr(W, "fetch_history", lambda *a, **kw: history)
    seed = W.seed_from_archive(data_dir, ME)

    # Shape 1: bootstrap with ignore_member_removed=True resolves empty lastMessage back to 2024.
    dm_raw: dict[str, dict[str, str]] = {}
    dm_fb: dict[str, dict[str, str]] = {}
    rows_on = await W.bootstrap(
        [[conv]],
        quiet_directory,
        limit=0,
        me=ME,
        seed=seed,
        ignore_member_removed=True,
        data_dir=data_dir,
        delete_member_raw=dm_raw,
        delete_member_fallback=dm_fb,
    )
    assert rows_on[meeting]["last_activity"] == "2024-03-04T14:32:30Z"
    assert rows_on[meeting]["last_id"] == "1000"
    assert rows_on[meeting]["text"] == "📞 call started"
    assert rows_on[meeting]["unread"] is False
    assert dm_raw[meeting]["last_activity"] == "2026-12-16T15:56:33Z"
    assert dm_raw[meeting]["text"] == "👥 member removed"
    assert dm_fb[meeting]["last_activity"] == "2024-03-04T14:32:30Z"

    # Shape 2: seeded empty-lastMessage row (2026-12-16 version) is replaced by older resolved row.
    prefs_path = tmp_path / "prefs.json"
    prefs_path.write_text(json.dumps({"ignore_member_removed": True}))
    board_on = W.Board(
        W.seeded_rows(seed, 0), quiet_directory, me=ME, seed=seed, data_dir=data_dir, prefs_path=prefs_path
    )
    assert board_on.rows[meeting]["last_activity"] == "2026-12-16T15:56:34Z"
    board_on.replace(rows_on, busy=False, delete_member_raw=dm_raw, delete_member_fallback=dm_fb)
    assert board_on.rows[meeting]["last_activity"] == "2024-03-04T14:32:30Z"

    # Shape 3: bootstrap with ignore_member_removed=False dates row from real DeleteMember (not `version`),
    # and runtime toggle ON/OFF switches between earlier real message and real DeleteMember.
    dm_raw_off: dict[str, dict[str, str]] = {}
    dm_fb_off: dict[str, dict[str, str]] = {}
    rows_off = await W.bootstrap(
        [[conv]],
        quiet_directory,
        limit=0,
        me=ME,
        seed=seed,
        ignore_member_removed=False,
        data_dir=data_dir,
        delete_member_raw=dm_raw_off,
        delete_member_fallback=dm_fb_off,
    )
    board_off = W.Board(
        {}, quiet_directory, me=ME, seed=seed, data_dir=data_dir, prefs_path=tmp_path / "prefs-off.json"
    )
    board_off.replace(rows_off, busy=False, delete_member_raw=dm_raw_off, delete_member_fallback=dm_fb_off)
    assert board_off.rows[meeting]["last_activity"] == "2026-12-16T15:56:33Z"
    assert board_off.rows[meeting]["text"] == "👥 member removed"
    assert board_off.rows[meeting]["unread"] is False

    await board_off.set_pref("ignore_member_removed", True)
    assert board_off.rows[meeting]["last_activity"] == "2024-03-04T14:32:30Z"
    assert board_off.rows[meeting]["text"] == "📞 call started"
    assert board_off.rows[meeting]["unread"] is False

    await board_off.set_pref("ignore_member_removed", False)
    assert board_off.rows[meeting]["last_activity"] == "2026-12-16T15:56:33Z"
    assert board_off.rows[meeting]["text"] == "👥 member removed"
    assert board_off.rows[meeting]["unread"] is False


async def test_bootstrap_resolves_empty_last_message_from_archive_when_history_empty(
    quiet_directory: Directory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """047-AC6: empty lastMessage falls back to archive top when Teams history returns empty."""
    meeting = "19:meeting_nohist@thread.v2"
    data_dir = tmp_path / "data"
    conv = {"id": meeting, "version": 1797436594292, "properties": {}, "lastMessage": {}}
    _make_archive(
        data_dir,
        meeting,
        [
            {"id": "1000", "composetime": "2024-03-04T14:32:30Z", "messagetype": "Event/Call", "content": ""},
            {"id": "2000", "composetime": "2026-12-16T15:56:33Z", "messagetype": DEL, "content": ""},
        ],
        raw=conv,
    )
    monkeypatch.setattr(W, "fetch_history", lambda *a, **kw: [])
    seed = W.seed_from_archive(data_dir, ME)
    rows = await W.bootstrap(
        [[conv]],
        quiet_directory,
        limit=0,
        me=ME,
        seed=seed,
        ignore_member_removed=True,
        data_dir=data_dir,
    )
    assert rows[meeting]["last_activity"] == "2024-03-04T14:32:30Z"
    assert rows[meeting]["last_id"] == "1000"


async def test_bootstrap_empty_last_message_skips_trailing_receipt_and_control(
    quiet_directory: Directory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """047-AC6/L1: empty lastMessage ignores trailing read receipts / Control/* when checking head type."""
    meeting = "19:meeting_receipt@thread.v2"
    conv = {"id": meeting, "version": 1797436594292, "properties": {}, "lastMessage": {}}
    history = [
        {"id": "1000", "composetime": "2024-03-04T14:32:30Z", "messagetype": "Event/Call", "content": ""},
        {"id": "2000", "composetime": "2026-12-16T15:56:33Z", "messagetype": DEL, "content": ""},
        {
            "id": "2001",
            "composetime": "2026-12-16T15:56:34Z",
            "messagetype": "ThreadActivity/MemberConsumptionHorizonUpdate",
            "content": "",
        },
        {"id": "2002", "composetime": "2026-12-16T15:56:35Z", "messagetype": "Control/Typing", "content": ""},
    ]
    monkeypatch.setattr(W, "fetch_history", lambda *a, **kw: history)
    rows = await W.bootstrap([[conv]], quiet_directory, limit=0, me=ME, ignore_member_removed=True)
    assert rows[meeting]["last_activity"] == "2024-03-04T14:32:30Z"
    assert rows[meeting]["last_id"] == "1000"


async def test_bootstrap_empty_last_message_uses_real_message_timestamp_even_with_pref_off(
    quiet_directory: Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Empty lastMessage (e.g. version bumped by marked_read) dates from real message, not version."""
    meeting = "19:meeting_read_bump@thread.v2"
    conv = {
        "id": meeting,
        "version": 1797507806392,  # 2026-12-17T11:43:26Z (bumped by marked_read)
        "properties": {"consumptionhorizon": "900;900;0"},
        "lastMessage": {},
    }
    monkeypatch.setattr(
        W,
        "fetch_history",
        lambda *a, **kw: [
            {
                "id": "1000",
                "composetime": "2024-04-30T16:25:33Z",
                "messagetype": "RichText/Html",
                "content": "<p>notes</p>",
                "from": f"https://chat/contacts/{ALICE}",
                "imdisplayname": "Alice",
            }
        ],
    )
    rows = await W.bootstrap([[conv]], quiet_directory, limit=0, me=ME, ignore_member_removed=False)
    row = rows[meeting]
    assert row["last_activity"] == "2024-04-30T16:25:33Z"
    assert row["last_id"] == "1000"
    assert row["sender"] == "Alice"
    assert row["text"] == "notes"
    assert row["unread"] is False


async def test_bootstrap_truly_empty_meeting_keeps_version_timestamp(
    quiet_directory: Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Brand-new scheduled meeting with no messages keeps its version timestamp and empty last_id."""
    meeting = "19:meeting_fresh@thread.v2"
    conv = {"id": meeting, "version": 1797507806392, "properties": {}, "lastMessage": {}}
    monkeypatch.setattr(W, "fetch_history", lambda *a, **kw: [])
    rows = await W.bootstrap([[conv]], quiet_directory, limit=0, me=ME, ignore_member_removed=False)
    row = rows[meeting]
    assert row["last_activity"] == "2026-12-17T11:43:26Z"
    assert row["last_id"] == ""
    assert row["unread"] is False


async def test_mark_read_skips_teams_put_when_already_read_and_no_mention(
    quiet_directory: Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Board.mark_read is idempotent when read_id already covers last_id (and no uncleared mention)."""
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(W, "mark_read", lambda s, tok, tid, mid: calls.append((tid, mid)))
    rows = {
        CHAT: {
            "id": CHAT,
            "label": "Read chat",
            "last_activity": "2024-04-30T16:25:33Z",
            "last_id": "1000",
            "read_id": "1000",
            "unread": False,
            "mention": None,
        },
        OFFBOARD: {
            "id": OFFBOARD,
            "label": "Mentioned chat",
            "last_activity": "2024-04-30T16:25:33Z",
            "last_id": "1000",
            "read_id": "1000",
            "unread": False,
            "mention": {
                "kind": "me",
                "by": "Alice",
                "text": "@you",
                "at": "2026-12-17T10:00:00Z",
                "msg_id": "900",
            },
        },
    }
    board = W.Board(rows, quiet_directory)
    # Already read with no mention: no Teams PUT.
    assert await board.mark_read(CHAT) is True
    assert calls == []
    # Already read up to last_id, but has an edit-added mention: must still PUT to clear mention.
    assert await board.mark_read(OFFBOARD) is True
    assert calls == [(OFFBOARD, "1000")]
    # Unread chat (read_id < last_id): must PUT.
    board.rows[CHAT]["last_id"] = "2000"
    assert await board.mark_read(CHAT) is True
    assert calls == [(OFFBOARD, "1000"), (CHAT, "2000")]
    # Unknown read_id (""): must still PUT.
    board.rows[CHAT]["read_id"] = ""
    assert await board.mark_read(CHAT) is True
    assert calls == [(OFFBOARD, "1000"), (CHAT, "2000"), (CHAT, "2000")]


async def test_runtime_toggle_on_empty_last_message_preserves_unread_false(
    quiet_directory: Directory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """H1: toggling ignore_member_removed True at runtime keeps unread=False on empty-lastMessage meetings."""
    meeting = "19:meeting_toggle_unread@thread.v2"
    conv = {
        "id": meeting,
        "version": 1797507806392,
        "properties": {"consumptionhorizon": "900;900;0"},  # older than fallback message id 1000
        "lastMessage": {},
    }
    history = [
        {"id": "1000", "composetime": "2024-03-04T14:32:30Z", "messagetype": "Event/Call", "content": ""},
        {"id": "2000", "composetime": "2026-12-16T15:56:33Z", "messagetype": DEL, "content": ""},
    ]
    monkeypatch.setattr(W, "fetch_history", lambda *a, **kw: history)
    dm_raw: dict[str, dict[str, str]] = {}
    dm_fb: dict[str, dict[str, str]] = {}
    rows = await W.bootstrap(
        [[conv]],
        quiet_directory,
        limit=0,
        me=ME,
        ignore_member_removed=False,
        delete_member_raw=dm_raw,
        delete_member_fallback=dm_fb,
    )
    board = W.Board({}, quiet_directory, me=ME, prefs_path=tmp_path / "prefs.json")
    board.replace(rows, busy=False, delete_member_raw=dm_raw, delete_member_fallback=dm_fb)
    assert board.rows[meeting]["unread"] is False

    await board.set_pref("ignore_member_removed", True)
    assert board.rows[meeting]["last_activity"] == "2024-03-04T14:32:30Z"
    assert board.rows[meeting]["unread"] is False


async def test_prune_preserves_live_touched_row_with_older_timestamp(quiet_directory: Directory) -> None:
    """L2: Board.prune keeps threads touched live during fill even if their timestamp predates `started`."""
    board = W.Board({}, quiet_directory, me=ME)
    await board.on_event(_msg_event(CHAT, "2026-06-01T10:00:00Z", "Text", msg_id="100", content="late event"))
    dropped = board.prune(keep=set(), newer_than="2026-12-17T12:00:00Z")
    assert dropped == 0
    assert CHAT in board.rows
