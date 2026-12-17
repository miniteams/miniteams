"""MCP server (spec 008): the protocol over text streams, find_chats and read_messages on a fixture."""

import asyncio
import base64
import io
import json
import logging
import os
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog
from structlog.testing import capture_logs

from miniteams import archive as AR
from miniteams import card_refresh as CR
from miniteams import compose, render
from miniteams import drafts as D
from miniteams import mcp as M
from miniteams import mcp_api as API
from miniteams.archive_store import ChatStore, Index, chat_dir_name
from miniteams.auth import AuthExpired, AuthUnavailable
from miniteams.config import Settings
from miniteams.dump import epoch_seconds

_REAL_CLIENT = httpx.Client

PRIVATE = "19:a_b@unq.gbl.spaces"
GROUP = "19:room@thread.v2"
MEETING = "19:meeting_abc@thread.v2"
ME = "8:orgid:me"
OTHER = "8:orgid:other"


def _member(mri: str, name: str) -> dict[str, str]:
    return {"mri": mri, "name": name, "role": "User"}


def _conv(when: str) -> dict[str, Any]:
    return {"lastMessage": {"composetime": when, "content": "x"}}


def _msg(
    mid: str, when: str, content: str = "<p>hi <b>there</b> &amp; you</p>", **extra: Any
) -> dict[str, Any]:
    return {
        "id": mid,
        "composetime": when,
        "content": content,
        "messagetype": "RichText/Html",
        "imdisplayname": "Somebody",
        "from": f"https://h/v1/users/ME/contacts/{OTHER}",
        "properties": {},
        **extra,
    }


@pytest.fixture
def data(tmp_path: Path) -> Path:
    """Three chats through the archive's own writers, so the schema cannot drift from the reader."""
    root = tmp_path / "data"
    index = Index(root)
    index.upsert_chat(
        PRIVATE,
        label="Élodie BERNARD",
        participants=[_member(ME, "Me"), _member(OTHER, "Élodie BERNARD")],
        raw=_conv("2026-07-03T09:00:00Z"),
    )
    index.upsert_chat(
        GROUP,
        label="Paris office · 3p",
        topic="Paris office",
        participants=[_member(ME, "Me"), _member(OTHER, "Élodie BERNARD"), _member("8:orgid:x", "X")],
        raw=_conv("2026-07-01T09:00:00Z"),
    )
    index.upsert_chat(MEETING, label="Weekly · 2p", topic="Weekly", raw=_conv("2026-07-02T09:00:00Z"))
    index.mark_backfill_done(PRIVATE)
    index.touch(PRIVATE, "2026-07-04T00:00:00Z")
    index.set_meta("archiver_seen", "2026-07-04T00:00:30Z")
    index.set_meta("archiver_state", "following")
    index.set_meta("sync_started_at", "2026-07-04T00:00:00Z")
    index.close()
    store = ChatStore(root, PRIVATE)
    store.insert_page(
        [
            _msg("1", "2026-07-01T09:00:00.1000000Z"),
            _msg("2", "2026-07-02T09:00:00.1000000Z", properties={"edittime": "1"}),
            _msg("3", "2026-07-02T09:00:00.1000000Z", content="", properties={"deletetime": "1"}),
            _msg(
                "4",
                "2026-07-03T09:00:00.1000000Z",
                amsreferences=["o1"],
                properties={"files": '[{"fileName": "a.pdf"}]'},
            ),
        ]
    )
    store.close()
    return root


def _server(settings: Settings, data: Path, **kw: Any) -> M.Server:
    return M.Server(settings, data, stdout=io.StringIO(), **kw)


def _rpc(
    server: M.Server, method: str, params: dict[str, Any] | None = None, req_id: Any = 1
) -> dict[str, Any]:
    request: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        request["params"] = params
    response = server.handle(json.dumps(request))
    assert response is not None
    return response


def _call(server: M.Server, name: str, **args: Any) -> dict[str, Any]:
    result = _rpc(server, "tools/call", {"name": name, "arguments": args})["result"]
    return (
        {"error": result.get("isError", False), **json.loads(result["content"][0]["text"])}
        if not result.get("isError")
        else {"error": True, "text": result["content"][0]["text"]}
    )


# --- protocol ---


@pytest.mark.parametrize(
    ("asked", "answered"), [("2025-06-18", "2025-06-18"), ("2024-11-05", "2024-11-05"), ("1.0", "2025-06-18")]
)
def test_initialize_negotiates_the_version(settings: Settings, data: Path, asked: str, answered: str) -> None:
    result = _rpc(_server(settings, data), "initialize", {"protocolVersion": asked, "capabilities": {}})[
        "result"
    ]
    assert result["protocolVersion"] == answered
    assert "tools" in result["capabilities"] and result["serverInfo"]["name"] == "miniteams"
    assert result["instructions"]


def test_tools_list_and_read_only(settings: Settings, data: Path) -> None:
    tools = _rpc(_server(settings, data), "tools/list")["result"]["tools"]
    reads = [
        "find_chats",
        "read_messages",
        "search_messages",
        "read_transcript",
        "search_transcripts",
        "search_people",
        "login",
    ]
    writes = [
        "send_message",
        "list_scheduled",
        "cancel_scheduled",
        "update_scheduled",
        "update_message",
        "react",
        "create_chat",
        "add_chat_members",
        "remove_chat_member",
        "rename_chat",
    ]
    assert [t["name"] for t in tools] == reads[:-1] + writes + reads[-1:]
    assert all(t["inputSchema"]["type"] == "object" for t in tools)
    assert [t["name"] for t in tools if not t["annotations"]["readOnlyHint"]] == writes
    destructive = ["cancel_scheduled", "update_scheduled", "update_message", "react", "remove_chat_member"]
    assert [t["name"] for t in tools if t["annotations"]["destructiveHint"]] == destructive
    listed = _rpc(_server(settings, data, read_only=True), "tools/list")["result"]["tools"]
    assert [t["name"] for t in listed] == reads


def test_notifications_get_no_answer_and_unknown_methods_do(settings: Settings, data: Path) -> None:
    server = _server(settings, data)
    assert server.handle(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})) is None
    assert server.handle(json.dumps({"jsonrpc": "2.0", "method": "nothing/here"})) is None  # a notification
    assert _rpc(server, "nothing/here")["error"]["code"] == -32601
    assert _rpc(server, "ping")["result"] == {}


def test_bad_lines_answer_and_the_server_keeps_reading(settings: Settings, data: Path) -> None:
    out = io.StringIO()
    lines = ["{not json", json.dumps([1, 2]), json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"})]
    server = M.Server(settings, data, stdin=io.StringIO("\n".join(lines) + "\n\n"), stdout=out)
    assert server.serve() == 0  # EOF exits 0
    answers = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [a.get("error", {}).get("code") for a in answers[:2]] == [-32700, -32600]
    assert answers[2] == {"jsonrpc": "2.0", "id": 9, "result": {}}
    assert all(line.count("\n") == 0 for line in out.getvalue().splitlines())


@pytest.mark.parametrize(
    ("name", "args", "reason"),
    [
        ("no_such_tool", {}, "unknown tool"),
        ("read_messages", {}, "missing argument: thread_id"),
        ("read_messages", {"thread_id": 5}, "thread_id must be string"),
        ("read_messages", {"thread_id": "x", "limit": True}, "limit must be integer"),
        ("read_messages", {"thread_id": "x", "limit": 0}, "limit must be >= 1"),
        ("find_chats", {"kind": "dm"}, "kind must be one of"),
        ("find_chats", {"colour": "blue"}, "unknown argument: colour"),
        ("find_chats", 3, "arguments must be an object"),
    ],
)
def test_bad_tool_calls_answer_invalid_params(
    settings: Settings, data: Path, name: str, args: Any, reason: str
) -> None:
    response = _rpc(_server(settings, data), "tools/call", {"name": name, "arguments": args})
    assert response["error"]["code"] == -32602 and reason in response["error"]["message"]


def test_a_failing_tool_is_an_error_result_not_a_crash(settings: Settings, data: Path) -> None:
    server = _server(settings, data)
    result = _call(server, "read_messages", thread_id="19:nobody@thread.v2")
    assert result["error"] and "unknown chat" in result["text"]
    assert _rpc(server, "ping")["result"] == {}


def test_heartbeat_says_a_media_sweep_runs(settings: Settings, data: Path) -> None:
    index = Index(data)
    index.set_meta("media_sweep", "running")
    index.close()
    out = _call(_server(settings, data), "find_chats")
    assert out["media_sweep"] == "running" and out["archiver_state"] == "following"
    index = Index(data)
    index.set_meta("media_sweep", "")  # ended: the key leaves the heartbeat
    index.close()
    assert "media_sweep" not in _call(_server(settings, data), "find_chats")


# --- find_chats ---


def test_find_chats_matches_label_topic_and_names_newest_first(settings: Settings, data: Path) -> None:
    out = _call(_server(settings, data), "find_chats")
    assert out["source"] == "archive" and out["archiver_state"] == "following"
    assert [c["id"] for c in out["chats"]] == [PRIVATE, MEETING, GROUP]
    assert [c["kind"] for c in out["chats"]] == ["private", "meeting", "group"]
    private = out["chats"][0]
    assert (
        private["backfill_done"]
        and not private["history_denied"]
        and private["synced_at"] == "2026-07-04T00:00:00Z"
    )
    assert private["participants"] == [{"name": "Me", "mri": ME}, {"name": "Élodie BERNARD", "mri": OTHER}]

    assert [c["id"] for c in _call(_server(settings, data), "find_chats", query="paris")["chats"]] == [GROUP]
    assert [c["id"] for c in _call(_server(settings, data), "find_chats", query="bernard")["chats"]] == [
        PRIVATE,
        GROUP,
    ]
    assert [c["id"] for c in _call(_server(settings, data), "find_chats", query="WEEKLY")["chats"]] == [
        MEETING
    ]


def test_find_chats_participant_is_membership_case_and_accents_ignored(
    settings: Settings, data: Path
) -> None:
    server = _server(settings, data)
    assert [c["id"] for c in _call(server, "find_chats", participant="elodie")["chats"]] == [PRIVATE, GROUP]
    assert [c["id"] for c in _call(server, "find_chats", participant="ÉLODIE", kind="private")["chats"]] == [
        PRIVATE
    ]
    assert [c["id"] for c in _call(server, "find_chats", participant=OTHER)["chats"]] == [PRIVATE, GROUP]
    assert [
        c["id"] for c in _call(server, "find_chats", participant="paris")["chats"]
    ] == []  # a topic, not a member
    assert [c["id"] for c in _call(server, "find_chats", participant="bernard", query="paris")["chats"]] == [
        GROUP
    ]


def test_find_chats_since_kind_and_limit(settings: Settings, data: Path) -> None:
    server = _server(settings, data)
    assert [c["id"] for c in _call(server, "find_chats", since="2026-07-02")["chats"]] == [PRIVATE, MEETING]
    assert [c["id"] for c in _call(server, "find_chats", kind="group")["chats"]] == [GROUP]
    assert [c["id"] for c in _call(server, "find_chats", limit=1)["chats"]] == [PRIVATE]
    bad = _call(server, "find_chats", since="yesterday")
    assert bad["error"] and "invalid ISO" in bad["text"]


# --- read_messages ---


def test_read_messages_plain_text_oldest_first_with_flags(settings: Settings, data: Path) -> None:
    out = _call(_server(settings, data), "read_messages", thread_id=PRIVATE)
    assert out["source"] == "archive" and out["archiver_seen"] == "2026-07-04T00:00:30Z"
    ids = [m["id"] for m in out["messages"]]
    assert ids == ["1", "2", "3", "4"] and "next_since" not in out
    first, edited, deleted, files = out["messages"]
    assert first["text"] == "hi there & you" and first["sender"] == "Somebody" and first["from"] == OTHER
    assert edited["edited"] and not edited["deleted"]
    assert deleted["deleted"] and deleted["text"] == ""
    assert files["attachments"] == 2


def test_message_record_reads_edits_and_files_like_the_other_views() -> None:
    """M9 + L8: `edited` is messages.is_edited (the live echo's skypeeditedid too); files go through
    json_list whatever their shape."""
    assert M.message_record({"skypeeditedid": "1"})["edited"] is True
    assert M.message_record({"properties": {"edittime": ""}})["edited"] is False
    for files, count in (('[{"a": 1}, {"b": 2}]', 2), ([{"a": 1}], 1), ("not json", 0), (7, 0), (None, 0)):
        assert M.message_record({"properties": {"files": files}})["attachments"] == count, files


def test_read_messages_window_is_since_inclusive_until_exclusive(settings: Settings, data: Path) -> None:
    server = _server(settings, data)
    assert [
        m["id"] for m in _call(server, "read_messages", thread_id=PRIVATE, since="2026-07-02")["messages"]
    ] == ["2", "3", "4"]
    window = _call(server, "read_messages", thread_id=PRIVATE, since="2026-07-02", until="2026-07-02")
    assert [m["id"] for m in window["messages"]] == ["2", "3"]  # a date covers its whole day
    assert [
        m["id"]
        for m in _call(server, "read_messages", thread_id=PRIVATE, until="2026-07-02T09:00:00Z")["messages"]
    ] == ["1"]


def test_read_messages_cursor_resumes_with_no_gap_and_no_repeat(settings: Settings, data: Path) -> None:
    server = _server(settings, data)
    seen: list[str] = []
    since = ""
    for _ in range(10):
        page = (
            _call(server, "read_messages", thread_id=PRIVATE, since=since, limit=2)
            if since
            else _call(server, "read_messages", thread_id=PRIVATE, limit=2)
        )
        seen += [m["id"] for m in page["messages"]]
        if "next_since" not in page:
            break
        since = page["next_since"]
    # Messages 2 and 3 share a time: the page that reaches them takes both, so the cursor can
    # never land between them.
    assert seen == ["1", "2", "3", "4"]


def test_read_messages_refuses_an_unknown_id_without_building_a_path(
    settings: Settings, data: Path, monkeypatch
) -> None:
    server = _server(settings, data)
    touched: list[Path] = []
    real_is_file = Path.is_file

    def spy(self: Path) -> bool:
        touched.append(self)
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", spy)
    out = _call(server, "read_messages", thread_id="../../etc/passwd")
    assert out["error"] and "unknown chat" in out["text"]
    assert all("etc" not in str(p) for p in touched)


def test_an_indexed_chat_without_a_store_is_empty_not_an_error(settings: Settings, data: Path) -> None:
    out = _call(_server(settings, data), "read_messages", thread_id=MEETING)
    assert out["messages"] == [] and not out["error"]


def test_no_archive_creates_nothing_and_transcripts_name_the_path(
    settings: Settings, tmp_path: Path, monkeypatch
) -> None:
    absent = tmp_path / "nowhere"
    server = _server(settings, absent)
    _dead_session(server, monkeypatch)
    out = _call(server, "read_transcript", thread_id=PRIVATE)
    assert out["error"] and "unavailable" in out["text"] and str(absent) in out["text"]
    refused = _call(server, "find_chats")  # falls back to the API, which needs a sign-in
    assert refused["error"] and "not signed in" in refused["text"]
    assert not absent.exists()


def test_stdout_lines_are_single_json_objects_even_with_newlines_in_text(
    settings: Settings, data: Path
) -> None:
    root = data
    store = ChatStore(root, PRIVATE)
    store.insert_page([_msg("5", "2026-07-05T09:00:00Z", content="line one<br>line two\nline three")])
    store.close()
    out = io.StringIO()
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "read_messages", "arguments": {"thread_id": PRIVATE}},
    }
    M.Server(settings, root, stdin=io.StringIO(json.dumps(request) + "\n"), stdout=out).serve()
    lines = out.getvalue().splitlines()
    assert len(lines) == 1
    text = json.loads(json.loads(lines[0])["result"]["content"][0]["text"])["messages"][-1]["text"]
    assert text == "line one line two line three"


def test_the_cursor_keeps_sub_second_order(settings: Settings, data: Path) -> None:
    store = ChatStore(data, GROUP)
    times = [f"2026-07-06T10:00:00.{n:07d}Z" for n in (500000, 1000000, 1500000, 2000000, 2500000)]
    store.insert_page([_msg(f"g{n}", t) for n, t in enumerate(times)])
    store.close()
    server = _server(settings, data)
    seen: list[str] = []
    page = _call(server, "read_messages", thread_id=GROUP, limit=2)
    for _ in range(4):  # a cursor that does not advance must fail, not loop
        seen += [m["id"] for m in page["messages"]]
        if "next_since" not in page:
            break
        page = _call(server, "read_messages", thread_id=GROUP, since=page["next_since"], limit=2)
    assert seen == ["g0", "g1", "g2", "g3", "g4"]


def test_text_is_cut_at_one_thousand_characters(settings: Settings, data: Path) -> None:
    store = ChatStore(data, GROUP)
    store.insert_page([_msg("long", "2026-07-07T10:00:00Z", content="x" * 1500)])
    store.close()
    out = _call(_server(settings, data), "read_messages", thread_id=GROUP)
    assert len(out["messages"][0]["text"]) == 1000


def test_a_crashing_handler_answers_internal_error_and_the_server_goes_on(
    settings: Settings, data: Path, monkeypatch
) -> None:
    def boom(server: M.Server, args: dict[str, Any]) -> None:
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(M.TOOLS[0], "handler", boom)
    server = _server(settings, data)
    response = _rpc(server, "tools/call", {"name": "find_chats", "arguments": {}})
    assert response["error"]["code"] == -32603 and "disk on fire" in response["error"]["message"]
    assert _rpc(server, "ping")["result"] == {}


# --- search_messages ---


@pytest.fixture
def searchable(data: Path) -> Path:
    """Messages in three chats plus a feed copy, so pruning and the `48:` rule are visible."""
    index = Index(data)
    index.upsert_chat("48:mentions", label="Mentions", raw=_conv("2026-07-03T10:00:00Z"))
    index.upsert_chat("48:notes", label="Notes to self", raw=_conv("2026-07-03T10:00:00Z"))
    index.close()
    for thread, when, text in (
        (GROUP, "2026-07-01T10:00:00Z", "the <b>Budget</b> review is Friday"),
        (MEETING, "2026-07-02T10:00:00Z", "budgét approved"),
        ("48:mentions", "2026-07-03T10:00:00Z", "the Budget review is Friday"),  # a feed copy
        ("48:notes", "2026-07-03T11:00:00Z", "remember the budget"),
        (PRIVATE, "2026-06-01T10:00:00Z", "old budget talk"),
    ):
        store = ChatStore(data, thread)
        store.insert_page([_msg(f"{thread}-s", when, content=text)])
        store.close()
    return data


def test_search_is_case_and_accent_insensitive_newest_first_and_skips_feeds(
    settings: Settings, searchable: Path
) -> None:
    out = _call(_server(settings, searchable), "search_messages", query="BUDGET", since="2026-06-01")
    assert out["source"] == "archive" and out["since"] == "2026-06-01T00:00:00"
    assert [(m["thread_id"], m["chat"]) for m in out["messages"]] == [
        ("48:notes", "Notes to self"),
        (MEETING, "Weekly · 2p"),
        (GROUP, "Paris office · 3p"),
        (PRIVATE, "Élodie BERNARD"),
    ]
    assert out["messages"][2]["text"] == "the Budget review is Friday" and not out["more"]


def test_search_prunes_by_last_activity_and_takes_one_chat(settings: Settings, searchable: Path) -> None:
    server = _server(settings, searchable)
    window = _call(server, "search_messages", query="budget", since="2026-07-02")
    assert [m["thread_id"] for m in window["messages"]] == ["48:notes", MEETING]
    assert window["chats_scanned"] == 3  # PRIVATE (last activity in July) is opened, GROUP is not
    one = _call(server, "search_messages", query="budget", since="2026-01-01", thread_id="48:mentions")
    assert [m["thread_id"] for m in one["messages"]] == ["48:mentions"]  # asked for by id: read
    assert one["chats_scanned"] == 1


def test_search_matches_stripped_text_not_markup(settings: Settings, searchable: Path) -> None:
    store = ChatStore(searchable, GROUP)
    store.insert_page(
        [_msg("markup", "2026-07-01T11:00:00Z", content='<a href="https://x/secretword">link</a>')]
    )
    store.close()
    out = _call(_server(settings, searchable), "search_messages", query="secretword", since="2026-01-01")
    assert out["messages"] == []


def test_search_default_window_is_seven_days_and_limit_reports_more(
    settings: Settings, searchable: Path, monkeypatch
) -> None:
    class _Now(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # noqa: ANN401
            return datetime(2026, 7, 5, 12, 0, tzinfo=tz)

    monkeypatch.setattr(M, "datetime", _Now)
    server = _server(settings, searchable)
    out = _call(server, "search_messages", query="budget")
    assert out["since"] == "2026-06-28T12:00:00"
    assert [m["thread_id"] for m in out["messages"]] == ["48:notes", MEETING, GROUP]
    cut = _call(server, "search_messages", query="budget", limit=1)
    assert [m["thread_id"] for m in cut["messages"]] == ["48:notes"] and cut["more"]


# --- read_transcript ---


@pytest.fixture
def recorded(data: Path) -> Path:
    media = data / MEETING / "media"
    media.mkdir(parents=True)
    (media / "sp-abc.transcript.json").write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "id": "g/1",
                        "text": "hello",
                        "speakerDisplayName": "Anna",
                        "speakerId": "a@t",
                        "startOffset": "00:00:01",
                    },
                    {
                        "id": "g/2",
                        "text": "hi",
                        "speakerDisplayName": "",
                        "speakerId": "b@t",
                        "startOffset": "00:00:03",
                    },
                    {
                        "id": "g/3",
                        "text": "bye",
                        "speakerDisplayName": "Anna",
                        "speakerId": "a@t",
                        "startOffset": "00:00:09",
                    },
                ]
            }
        )
    )
    (media / "recordings.json").write_text(
        json.dumps(
            [
                {
                    "title": "Weekly",
                    "duration": "0:10:00",
                    "videos": ["Weekly.mp4"],
                    "transcripts": ["sp-abc.transcript.json", "sp-abc.transcript.vtt"],
                    "message_id": "r1",
                    "composetime": "2026-07-02T11:00:00Z",
                },
                {
                    "title": "Weekly again",
                    "duration": "0:05:00",
                    "videos": [],
                    "transcripts": ["x.transcript.vtt"],
                    "message_id": "r2",
                    "composetime": "2026-07-09T11:00:00Z",
                },
            ]
        )
    )
    return data


def test_transcript_lists_recordings_then_pages_turns(settings: Settings, recorded: Path) -> None:
    server = _server(settings, recorded)
    listing = _call(server, "read_transcript", thread_id=MEETING)
    assert listing["recordings"] == [
        {
            "message_id": "r1",
            "time": "2026-07-02T11:00:00Z",
            "title": "Weekly",
            "duration": "0:10:00",
            "has_transcript": True,
            "videos": 1,
        },
        {
            "message_id": "r2",
            "time": "2026-07-09T11:00:00Z",
            "title": "Weekly again",
            "duration": "0:05:00",
            "has_transcript": False,
            "videos": 0,
        },
    ]
    page = _call(server, "read_transcript", thread_id=MEETING, message_id="r1", limit=2)
    assert page["total"] == 3 and page["next_offset"] == 2 and page["title"] == "Weekly"
    assert page["turns"] == [
        {"speaker": "Anna", "start": "00:00:01", "text": "hello"},
        {"speaker": "b@t", "start": "00:00:03", "text": "hi"},  # no display name: the id, never dropped
    ]
    rest = _call(server, "read_transcript", thread_id=MEETING, message_id="r1", offset=2, limit=2)
    assert [t["text"] for t in rest["turns"]] == ["bye"] and "next_offset" not in rest


def test_transcript_errors(settings: Settings, recorded: Path) -> None:
    server = _server(settings, recorded)
    assert _call(server, "read_transcript", thread_id=GROUP)["recordings"] == []  # no manifest: no recordings
    vtt_only = _call(server, "read_transcript", thread_id=MEETING, message_id="r2")
    assert vtt_only["error"] and "no transcript on disk" in vtt_only["text"]
    unknown = _call(server, "read_transcript", thread_id=MEETING, message_id="nope")
    assert unknown["error"] and "no recording" in unknown["text"]


def test_transcript_name_cannot_leave_the_media_folder(settings: Settings, recorded: Path) -> None:
    manifest = recorded / MEETING / "media" / "recordings.json"
    entries = json.loads(manifest.read_text())
    entries[0]["transcripts"] = ["../../../../etc/passwd.transcript.json"]
    manifest.write_text(json.dumps(entries))
    out = _call(_server(settings, recorded), "read_transcript", thread_id=MEETING, message_id="r1")
    assert out["error"] and "outside the media folder" in out["text"]


# --- read_transcript: followed calls (spec 044) ---

CALL = "11111111-2222-4333-8444-555555555555"
CALL_FAILED = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
CALL_ELSEWHERE = "99999999-8888-4777-8666-555555555555"


def _utterance(n: int, speaker: str = "Speaker A") -> dict[str, Any]:
    return {
        "t": f"2026-07-02T11:00:{n:02d}.000Z",
        "end": f"2026-07-02T11:00:{n:02d}.900Z",
        "speaker": speaker,
        "mri": "8:orgid:a",
        "text": f"line {n}",
        "engine": "parakeet",
    }


def _followed(data: Path, call: str, started: str, thread: str, lines: int, **header: Any) -> Path:
    """A transcript as the follower writes it: header, then one object per line."""
    month = data / "follow" / "2026-07"
    month.mkdir(parents=True, exist_ok=True)
    path = month / f"{started}-{call}.ndjson"
    iso = f"{started[:4]}-{started[4:6]}-{started[6:11]}:{started[11:13]}:{started[13:15]}.000Z"
    head = {"call": call, "thread": thread, "kind": "meeting", "started": iso, "engine": "parakeet"}
    rows = [{**head, **header}] + [_utterance(n) for n in range(lines)]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


@pytest.fixture
def followed(recorded: Path) -> Path:
    _followed(recorded, CALL, "20260702T110000Z", MEETING, 3, join="ok")
    _followed(recorded, CALL, "20260702T113000Z", MEETING, 2, join="ok")  # a rejoin: same call, new file
    _followed(recorded, CALL_FAILED, "20260702T120000Z", MEETING, 0, join="failed", error="lobby timeout")
    _followed(recorded, CALL_ELSEWHERE, "20260702T100000Z", GROUP, 1, join="ok")
    return recorded


def test_044_ac9_follows_listed_next_to_recordings(settings: Settings, followed: Path) -> None:
    listing = _call(_server(settings, followed), "read_transcript", thread_id=MEETING)
    assert [r["message_id"] for r in listing["recordings"]] == ["r1", "r2"]  # recordings unchanged
    assert listing["follows"] == [
        {
            "call": CALL,
            "kind": "meeting",
            "started": "2026-07-02T11:00:00.000Z",
            "join": "ok",
            "lines": 3,
            "live": False,
        },
        {
            "call": CALL,
            "kind": "meeting",
            "started": "2026-07-02T11:30:00.000Z",
            "join": "ok",
            "lines": 2,
            "live": False,
        },
        {  # 044-AC14: a failed join lists with its cause
            "call": CALL_FAILED,
            "kind": "meeting",
            "started": "2026-07-02T12:00:00.000Z",
            "join": "failed",
            "lines": 0,
            "live": False,
            "error": "lobby timeout",
        },
    ]
    other = _call(_server(settings, followed), "read_transcript", thread_id=GROUP)
    assert other["recordings"] == [] and [f["call"] for f in other["follows"]] == [CALL_ELSEWHERE]


def test_044_ac9_no_follows(settings: Settings, recorded: Path) -> None:
    assert _call(_server(settings, recorded), "read_transcript", thread_id=MEETING)["follows"] == []
    (recorded / "follow" / "2026-07").mkdir(parents=True)  # the dir exists, holds nothing of this chat
    _followed(recorded, CALL_ELSEWHERE, "20260702T100000Z", GROUP, 1, join="ok")
    assert _call(_server(settings, recorded), "read_transcript", thread_id=MEETING)["follows"] == []


def test_044_ac9_call_lines_paged_across_joins(settings: Settings, followed: Path) -> None:
    server = _server(settings, followed)
    page = _call(server, "read_transcript", thread_id=MEETING, call=CALL, limit=4)
    assert page["call"] == CALL and page["thread"] == MEETING and page["kind"] == "meeting"
    assert page["engine"] == "parakeet" and not page["live"]
    assert page["joins"] == [
        {"started": "2026-07-02T11:00:00.000Z", "join": "ok"},
        {"started": "2026-07-02T11:30:00.000Z", "join": "ok"},
    ]
    assert page["total"] == 5 and page["next_offset"] == 4
    assert [line["text"] for line in page["lines"]] == ["line 0", "line 1", "line 2", "line 0"]
    assert page["lines"][0] == _utterance(0)  # as written
    rest = _call(server, "read_transcript", thread_id=MEETING, call=CALL, offset=4, limit=4)
    assert [line["text"] for line in rest["lines"]] == ["line 1"] and "next_offset" not in rest
    failed = _call(server, "read_transcript", thread_id=MEETING, call=CALL_FAILED)
    failed_join = {"started": "2026-07-02T12:00:00.000Z", "join": "failed", "error": "lobby timeout"}
    assert failed["joins"] == [failed_join]
    assert failed["lines"] == [] and failed["total"] == 0


def test_044_ac9_a_file_still_being_written(settings: Settings, recorded: Path) -> None:
    from miniteams import follow as F

    path = _followed(recorded, CALL, "20260702T110000Z", MEETING, 2, join="ok")
    with path.open("ab") as f:
        f.write(json.dumps(_utterance(2)).encode()[:25])  # a line caught half written
    server = _server(settings, recorded)
    fd = F.take_lock(F.lock_path(settings, CALL))  # the follower is running
    assert fd is not None
    try:
        listing = _call(server, "read_transcript", thread_id=MEETING)
        assert listing["follows"][0]["lines"] == 2 and listing["follows"][0]["live"]
        page = _call(server, "read_transcript", thread_id=MEETING, call=CALL)
        assert page["live"] and page["total"] == 2
        assert [r["text"] for r in page["lines"]] == ["line 0", "line 1"]
        with path.open("ab") as f:
            f.write(json.dumps(_utterance(2)).encode()[25:])  # whole object, newline not yet there
        assert _call(server, "read_transcript", thread_id=MEETING, call=CALL)["total"] == 2
        assert _call(server, "read_transcript", thread_id=MEETING)["follows"][0]["lines"] == 2
        with path.open("ab") as f:
            f.write(b"\n")  # the line lands
        assert _call(server, "read_transcript", thread_id=MEETING, call=CALL)["total"] == 3
    finally:
        os.close(fd)
    assert not _call(server, "read_transcript", thread_id=MEETING)["follows"][0]["live"]  # follower gone


def test_044_ac9_only_the_newest_file_of_a_call_is_live(settings: Settings, followed: Path) -> None:
    from miniteams import follow as F

    fd = F.take_lock(F.lock_path(settings, CALL))
    assert fd is not None
    try:
        follows = _call(_server(settings, followed), "read_transcript", thread_id=MEETING)["follows"]
    finally:
        os.close(fd)
    assert [(f["started"], f["live"]) for f in follows if f["call"] == CALL] == [
        ("2026-07-02T11:00:00.000Z", False),
        ("2026-07-02T11:30:00.000Z", True),
    ]


def test_044_ac9_a_header_still_being_written_is_skipped(settings: Settings, recorded: Path) -> None:
    month = recorded / "follow" / "2026-07"
    month.mkdir(parents=True)
    path = month / f"20260702T110000Z-{CALL}.ndjson"
    whole = json.dumps({"call": CALL, "thread": MEETING, "kind": "meeting", "started": "x", "engine": "e"})
    server = _server(settings, recorded)
    for partial in (whole[:12], whole):  # cut inside, then before its newline
        path.write_text(partial)
        assert _call(server, "read_transcript", thread_id=MEETING)["follows"] == []
        out = _call(server, "read_transcript", thread_id=MEETING, call=CALL)
        assert out["error"] and "no followed call" in out["text"]


def test_044_ac9_stray_garbled_and_unreadable_files(settings: Settings, followed: Path) -> None:
    month = followed / "follow" / "2026-07"
    (month / "notes-about-it.ndjson").write_text("{}\n")  # not named after a call: never listed
    path = next(month.glob(f"20260702T110000Z-{CALL}.ndjson"))
    path.write_text(path.read_text().replace(json.dumps(_utterance(1)), "{garbled"))  # a damaged line
    server = _server(settings, followed)
    page = _call(server, "read_transcript", thread_id=MEETING, call=CALL)
    assert page["total"] == 4 and "line 1" not in [r["text"] for r in page["lines"][:2]]
    listed = _call(server, "read_transcript", thread_id=MEETING)["follows"]
    assert sum(f["lines"] for f in listed if f["call"] == CALL) == page["total"]  # parseable lines only
    (month / f"20260702T130000Z-{CALL_ELSEWHERE}.ndjson").mkdir()  # unreadable as a file
    listing = _call(server, "read_transcript", thread_id=GROUP)
    assert [f["call"] for f in listing["follows"]] == [CALL_ELSEWHERE]  # the readable one still listed
    out = _call(server, "read_transcript", thread_id=GROUP, call=CALL_ELSEWHERE)
    assert out["error"] and "unreadable transcript" in out["text"]


@pytest.mark.parametrize("written", ["sorted", "unsorted"])
def test_044_ac9_a_1to1_follow_is_listed_under_its_chat(
    settings: Settings, recorded: Path, written: str
) -> None:
    """Teams does not always sort a 1:1's member ids: a header and the archive may spell it apart."""
    a, b = "00000000-0000-4000-8000-0000000000a0", "00000000-0000-4000-8000-0000000000b0"
    spelled = {"sorted": f"19:{a}_{b}@unq.gbl.spaces", "unsorted": f"19:{b}_{a}@unq.gbl.spaces"}
    header_id, chat_id = spelled[written], spelled["unsorted" if written == "sorted" else "sorted"]
    index = Index(recorded)
    index.upsert_chat(chat_id, label="dm", raw={})
    index.close()
    _followed(recorded, CALL, "20260702T110000Z", header_id, 2, join="ok", kind="1:1")
    server = _server(settings, recorded)
    listing = _call(server, "read_transcript", thread_id=chat_id)
    assert [(f["call"], f["kind"], f["lines"]) for f in listing["follows"]] == [(CALL, "1:1", 2)]
    page = _call(server, "read_transcript", thread_id=chat_id, call=CALL)
    assert not page["error"] and page["thread"] == header_id and page["total"] == 2


def test_044_ac9_a_call_of_another_chat_is_refused(settings: Settings, followed: Path) -> None:
    out = _call(_server(settings, followed), "read_transcript", thread_id=GROUP, call=CALL)
    assert out["error"] and out["text"] == f"call {CALL} belongs to another chat"
    assert MEETING not in out["text"]
    blank = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"
    _followed(followed, blank, "20260702T140000Z", "", 1, join="ok")  # a header naming no chat
    refused = _call(_server(settings, followed), "read_transcript", thread_id=GROUP, call=blank)
    assert refused["error"] and "belongs to another chat" in refused["text"]
    read = _call(_server(settings, followed), "read_transcript", thread_id="", call=blank)  # a guest's 1:1
    assert not read["error"] and read["total"] == 1


def test_044_ac9_an_unreadable_lock_costs_only_live(settings: Settings, followed: Path) -> None:
    from miniteams import follow as F

    lock = F.lock_path(settings, CALL)
    lock.parent.mkdir(parents=True)
    lock.write_text("1\n")
    lock.chmod(0o400)  # EACCES on the probe's O_RDWR open
    try:
        server = _server(settings, followed)
        with capture_logs() as logs:
            listing = _call(server, "read_transcript", thread_id=MEETING)
            page = _call(server, "read_transcript", thread_id=MEETING, call=CALL)
    finally:
        lock.chmod(0o600)
    assert [r["message_id"] for r in listing["recordings"]] == ["r1", "r2"]
    assert [f["live"] for f in listing["follows"]] == [False, False, False]
    assert not page["error"] and page["total"] == 5 and page["live"] is False
    assert {e["event"] for e in logs} >= {"follow_live_check_failed"}


@pytest.mark.parametrize("bad", ["../../index", "*", f"{CALL}/..", CALL[:-1], f"{CALL}.ndjson"])
def test_044_ac9_a_bad_call_id_reads_nothing(
    settings: Settings, followed: Path, bad: str, monkeypatch
) -> None:
    globbed: list[str] = []
    real_glob = Path.glob

    def spy(self: Path, pattern: str, **kw: Any) -> Any:
        globbed.append(pattern)
        return real_glob(self, pattern, **kw)

    monkeypatch.setattr(Path, "glob", spy)
    out = _call(_server(settings, followed), "read_transcript", thread_id=MEETING, call=bad)
    assert out["error"] and "not a call id" in out["text"] and globbed == []


def test_044_ac9_unknown_call_and_exclusive_arguments(settings: Settings, followed: Path) -> None:
    server = _server(settings, followed)
    unknown = _call(server, "read_transcript", thread_id=MEETING, call="00000000-0000-4000-8000-000000000000")
    assert unknown["error"] and "no followed call" in unknown["text"]
    both = _call(server, "read_transcript", thread_id=MEETING, call=CALL, message_id="r1")
    assert both["error"] and "not both" in both["text"]


# --- search_transcripts (spec 045) ---

SINCE = "2026-07-01"  # before every fixture line: the 7-day default would leave them all out


def _spoken(data: Path, call: str, started: str, thread: str, lines: list[tuple[str, str, str]]) -> Path:
    """A followed call: header, then (t, speaker, text) lines."""
    month = data / "follow" / "2026-07"
    month.mkdir(parents=True, exist_ok=True)
    path = month / f"{started}-{call}.ndjson"
    rows = [
        {"call": call, "thread": thread, "kind": "meeting", "started": started, "engine": "e", "join": "ok"}
    ]
    rows += [
        {"t": t, "end": t, "speaker": s, "mri": "8:orgid:s", "text": x, "engine": "e"} for t, s, x in lines
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def _recording(
    data: Path,
    chat: str,
    message_id: str,
    when: str,
    turns: list[tuple[str, str, str]],
    duration: str = "1:00:00",
    started: str | None = None,
) -> Path:
    """A recording of `chat` posted at `when`, its end: (startOffset, speaker, text) turns, added to its
    manifest; with `started`, its message too, carrying that `RecordingContent@timestamp`."""
    if started is not None:
        content = f'<URIObject><RecordingContent timestamp="{started}" duration="{duration}"/></URIObject>'
        store = ChatStore(data, chat)
        store.insert_page(
            [_msg(message_id, when, content=content, messagetype="RichText/Media_CallRecording")]
        )
        store.close()
    media = data / chat_dir_name(chat) / "media"
    media.mkdir(parents=True, exist_ok=True)
    path = media / f"{message_id}.transcript.json"
    entries = [
        {"text": x, "speakerDisplayName": s, "speakerId": f"{message_id}-{n}@t", "startOffset": o}
        for n, (o, s, x) in enumerate(turns)
    ]
    path.write_text(json.dumps({"entries": entries}))
    manifest = media / "recordings.json"
    listed = json.loads(manifest.read_text()) if manifest.exists() else []
    listed.append(
        {
            "title": "t",
            "duration": duration,
            "videos": [],
            "transcripts": [path.name, f"{message_id}.transcript.vtt"],
            "message_id": message_id,
            "composetime": when,
        }
    )
    manifest.write_text(json.dumps(listed))
    return path


def _search(server: M.Server, query: str, **args: Any) -> dict[str, Any]:
    return _call(server, "search_transcripts", query=query, **{"since": SINCE, **args})


@pytest.fixture
def spoken(data: Path) -> Path:
    _spoken(
        data,
        CALL,
        "20260702T110000Z",
        MEETING,
        [
            ("2026-07-02T11:00:01.000Z", "Ana", "Bonjour à tous"),
            ("2026-07-02T11:00:05.000Z", "Ben", "Le BUDGET est validé"),
            ("2026-07-02T11:00:09.000Z", "Ana", "Parfait, merci"),
        ],
    )
    _spoken(
        data, CALL_ELSEWHERE, "20260702T120000Z", GROUP, [("2026-07-02T12:00:00.000Z", "Cy", "budgét revu")]
    )
    _recording(
        data,
        MEETING,
        "r1",
        "2026-07-02T11:00:00.0000000Z",  # posted at the end of its hour: it started at 10:00
        [("00:00:01", "Dee", "On commence"), ("00:30:00.5000000", "", "Un budget élevé")],
    )
    return data


def test_045_ac1_folding_newest_first_across_sources(settings: Settings, spoken: Path) -> None:
    server = _server(settings, spoken)
    out = _search(server, "Budget")
    assert not out["error"] and out["source"] == "archive" and out["since"] == "2026-07-01T00:00:00"
    assert [(h["source"], h["time"]) for h in out["hits"]] == [
        ("follow", "2026-07-02T12:00:00.000Z"),
        ("follow", "2026-07-02T11:00:05.000Z"),
        ("recording", "2026-07-02T10:30:00.500Z"),
    ]
    assert [h["text"] for h in _search(server, "ELEVE")["hits"]] == ["Un budget élevé"]
    assert len(_search(server, "BUDGÉT")["hits"]) == 3  # the query folds too
    assert _search(server, "absent")["hits"] == []


def test_045_ac2_window_on_the_line_time(settings: Settings, spoken: Path) -> None:
    server = _server(settings, spoken)
    # The recording started at 10:00; its turn, 30 min in, is inside a window opening at 10:15.
    late = _search(server, "budget", since="2026-07-02T10:15:00Z", until="2026-07-02T11:00:05Z")
    assert [h["time"] for h in late["hits"]] == ["2026-07-02T10:30:00.500Z"]  # until is exclusive
    early = _search(server, "budget", until="2026-07-02T10:30:00Z")
    assert _search(server, "commence", until="2026-07-02T10:00:00Z")["hits"] == []  # starts at the bound
    assert early["hits"] == []
    day = _search(server, "budget", since="2026-07-02", until="2026-07-02")  # a date covers its day
    assert len(day["hits"]) == 3
    _recording(
        spoken, MEETING, "r0", "2026-07-02T08:00:00Z", [("00:05:00", "Dee", "budget ancien")], "0:10:00"
    )
    after = _search(server, "budget", since="2026-07-02T09:00:00Z")
    assert "budget ancien" not in [h["text"] for h in after["hits"]]  # ended before the window


def test_045_ac2_since_defaults_to_seven_days(settings: Settings, data: Path) -> None:
    now = datetime.now(UTC)
    recent, old = ((now - timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%S.000Z") for d in (1, 8))
    for at in (old, recent):
        name = datetime.fromisoformat(at).strftime("%Y%m%dT%H%M%SZ")
        _spoken(data, CALL, name, MEETING, [(at, "Ana", "budget")])
    out = _call(_server(settings, data), "search_transcripts", query="budget")
    assert [h["time"] for h in out["hits"]] == [recent] and out["since"] < recent


def test_045_ac3_one_chat(settings: Settings, spoken: Path) -> None:
    out = _search(_server(settings, spoken), "budget", thread_id=MEETING)
    assert [(h["source"], h["thread_id"]) for h in out["hits"]] == [
        ("follow", MEETING),
        ("recording", MEETING),
    ]
    assert _search(_server(settings, spoken), "budget", thread_id=PRIVATE)["hits"] == []


@pytest.mark.parametrize("asked", ["sorted", "unsorted"])
def test_045_ac3_a_1to1_in_either_spelling(settings: Settings, data: Path, asked: str) -> None:
    a, b = "00000000-0000-4000-8000-0000000000a0", "00000000-0000-4000-8000-0000000000b0"
    sorted_id, unsorted_id = f"19:{a}_{b}@unq.gbl.spaces", f"19:{b}_{a}@unq.gbl.spaces"
    index = Index(data)
    index.upsert_chat(sorted_id, label="dm", raw={})
    index.close()
    _spoken(data, CALL, "20260702T110000Z", unsorted_id, [("2026-07-02T11:00:00.000Z", "Ana", "budget")])
    _recording(data, sorted_id, "r9", "2026-07-02T10:00:00Z", [("00:00:01", "Ana", "budget")])
    thread = sorted_id if asked == "sorted" else unsorted_id
    hits = _search(_server(settings, data), "budget", thread_id=thread)["hits"]
    assert [(h["source"], h["thread_id"], h["chat"]) for h in hits] == [
        ("follow", unsorted_id, "dm"),  # the archive's label, found across spellings
        ("recording", sorted_id, "dm"),
    ]


def test_045_ac4_fields_and_context(settings: Settings, spoken: Path) -> None:
    server = _server(settings, spoken)
    first, middle, last = (
        {"speaker": s, "time": f"2026-07-02T11:00:0{n}.000Z", "text": x}
        for n, s, x in (
            (1, "Ana", "Bonjour à tous"),
            (5, "Ben", "Le BUDGET est validé"),
            (9, "Ana", "Parfait, merci"),
        )
    )
    hit = _search(server, "budget est")["hits"][0]
    assert hit == {
        "source": "follow",
        "thread_id": MEETING,
        "chat": "Weekly · 2p",
        "call": CALL,
        **middle,
        "context": [first, last],
    }
    assert _search(server, "bonjour")["hits"][0]["context"] == [middle]  # first line: nothing before
    assert _search(server, "parfait")["hits"][0]["context"] == [middle]  # last line: nothing after
    assert _search(server, "budget est", context=2)["hits"][0]["context"] == [first, last]  # cut at the start
    assert _search(server, "parfait", context=0)["hits"][0]["context"] == []
    assert _search(server, "parfait", context=5)["hits"][0]["context"] == [first, middle]
    recorded = _search(server, "eleve")["hits"][0]
    assert recorded == {
        "source": "recording",
        "thread_id": MEETING,
        "chat": "Weekly · 2p",
        "message_id": "r1",
        "speaker": "r1-1@t",  # no display name: the id
        "time": "2026-07-02T10:30:00.500Z",
        "text": "Un budget élevé",
        "context": [{"speaker": "Dee", "time": "2026-07-02T10:00:01.000Z", "text": "On commence"}],
    }
    for bad in (-1, 6):
        args = {"query": "x", "context": bad}
        assert _rpc(server, "tools/call", {"name": "search_transcripts", "arguments": args})["error"]


def test_045_ac5_limit_and_more(settings: Settings, spoken: Path) -> None:
    server = _server(settings, spoken)
    cut = _search(server, "budget", limit=2)
    assert [h["time"][11:19] for h in cut["hits"]] == ["12:00:00", "11:00:05"] and cut["more"]
    whole = _search(server, "budget", limit=3)
    assert len(whole["hits"]) == 3 and not whole["more"]
    args = {"query": "budget", "limit": 201}
    assert _rpc(server, "tools/call", {"name": "search_transcripts", "arguments": args})["error"]


def test_045_ac6_a_line_still_being_written(settings: Settings, data: Path) -> None:
    path = _spoken(data, CALL, "20260702T110000Z", MEETING, [("2026-07-02T11:00:00.000Z", "Ana", "un")])
    line = json.dumps({"t": "2026-07-02T11:00:01.000Z", "speaker": "Ana", "text": "budget"})
    server = _server(settings, data)
    with path.open("a") as f:
        f.write(line)  # whole object, newline not yet written
    assert _search(server, "budget")["hits"] == []
    with path.open("a") as f:
        f.write("\n")
    assert [h["text"] for h in _search(server, "budget")["hits"]] == ["budget"]


def test_045_ac6_malformed_files_are_skipped_and_logged(settings: Settings, spoken: Path) -> None:
    month = spoken / "follow" / "2026-07"
    (month / f"20260702T130000Z-{CALL_FAILED}.ndjson").write_text(
        "{garbled\n" + '{"t": "x", "text": "budget"}\n'
    )
    (month / f"20260702T130500Z-{CALL_FAILED}.ndjson").write_text("")  # header not written yet: silent
    (month / f"20260702T131000Z-{CALL_FAILED}.ndjson").mkdir()  # unreadable as a file
    follow_path = next(month.glob(f"*-{CALL}.ndjson"))
    with follow_path.open("a") as f:
        f.write('{"t": 1, "text": "budget sans heure"}\n{cut budget\n')  # damaged lines only
    _recording(spoken, MEETING, "r2", "2026-07-02T10:00:00Z", [("00:00:02", "Dee", "budget deux")])
    (spoken / MEETING / "media" / "r2.transcript.json").write_text("{not json")
    _recording(spoken, MEETING, "r3", "not a time", [("00:00:03", "Dee", "budget trois")])
    _recording(spoken, MEETING, "r4", "2026-07-02T10:00:00Z", [("soon", "Dee", "budget quatre")])
    _recording(spoken, MEETING, "r5", "2026-07-02T10:00:00Z", [])
    (spoken / MEETING / "media" / "r5.transcript.json").write_text('{"entries": 5}')
    (spoken / GROUP / "media").mkdir(parents=True)
    (spoken / GROUP / "media" / "recordings.json").write_text("[{")
    with capture_logs() as logs:
        out = _search(_server(settings, spoken), "budget", since="2026-07-02")
    assert not out["error"]
    assert sorted(h["text"] for h in out["hits"]) == [
        "Le BUDGET est validé",
        "Un budget élevé",
        "budgét revu",
    ]
    dropped = [(Path(e["path"]).name, e["turns"]) for e in logs if e["event"] == "transcript_turns_dropped"]
    assert dropped == [("r4.transcript.json", 1)]  # its one turn has no usable offset
    skipped = [e for e in logs if e["event"] == "transcript_search_skipped"]
    assert {Path(e["path"]).name for e in skipped} == {
        f"20260702T130000Z-{CALL_FAILED}.ndjson",
        f"20260702T131000Z-{CALL_FAILED}.ndjson",
        "r2.transcript.json",
        "r5.transcript.json",
        "media",  # r3's bad time
        "recordings.json",
    }


def test_045_ac2_recording_time_is_its_start_plus_the_offset(settings: Settings, data: Path) -> None:
    """A recording message is posted when it ends: the turn time counts from `composetime - duration`."""
    _recording(data, MEETING, "r1", "2026-07-03T12:00:00Z", [("1.00:00:02", "Dee", "budget")], "1.02:00:00")
    _recording(data, MEETING, "r2", "2026-07-02T09:00:00Z", [("00:00:03", "Dee", "budget")], "soon")
    hits = _search(_server(settings, data), "budget")["hits"]
    assert [(h["message_id"], h["time"]) for h in hits] == [
        ("r1", "2026-07-03T10:00:02.000Z"),  # started 2026-07-02T10:00, a day and 2 s in
        ("r2", "2026-07-02T09:00:03.000Z"),  # no usable duration: counted from composetime
    ]


def test_045_ac2_recording_start_is_its_message_timestamp(settings: Settings, data: Path) -> None:
    """The message carrying the transcript lands minutes after the end: its timestamp, not
    `composetime - duration`, is the start; a year-1 or missing timestamp falls back."""
    _recording(
        data,
        MEETING,
        "r1",
        "2026-07-02T12:06:30Z",
        [("00:00:10", "Dee", "budget")],
        "1:00:00",
        started="2026-07-02T11:00:00.2541155Z",
    )
    _recording(
        data,
        MEETING,
        "r2",
        "2026-07-02T10:00:00Z",
        [("00:00:10", "Dee", "budget")],
        "1:00:00",
        started="0001-01-01T00:00:00Z",
    )
    _recording(data, MEETING, "r3", "2026-07-02T08:00:00Z", [("00:00:10", "Dee", "budget")], "1:00:00")
    hits = _search(_server(settings, data), "budget")["hits"]
    assert [(h["message_id"], h["time"]) for h in hits] == [
        ("r1", "2026-07-02T11:00:10.254Z"),
        ("r2", "2026-07-02T09:00:10.000Z"),
        ("r3", "2026-07-02T07:00:10.000Z"),  # no message row
    ]


@pytest.mark.parametrize(
    "started",
    [
        "2026-07-02T12:30:00Z",  # after the post
        "2026-07-02T11:59:00Z",  # after composetime - duration: turns would run past the post
        "garbage",
        "0001-01-01T00:30:00+01:00",  # below year 1 in UTC
        "2026-06-30T11:00:00Z",  # over a day before composetime - duration
    ],
)
def test_045_ac2_an_implausible_recording_start_falls_back(
    settings: Settings, data: Path, started: str
) -> None:
    _recording(
        data,
        MEETING,
        "r1",
        "2026-07-02T12:00:00Z",
        [("00:00:10", "Dee", "budget")],
        "1:00:00",
        started=started,
    )
    assert [h["time"] for h in _search(_server(settings, data), "budget")["hits"]] == [
        "2026-07-02T11:00:10.000Z"
    ]


def test_045_ac2_a_recording_without_duration_is_read_past_its_post(settings: Settings, data: Path) -> None:
    """Without a duration its start is its post time, and its turns run after it: no lower bound."""
    _recording(data, MEETING, "r1", "2026-07-01T23:59:00Z", [("00:02:00", "Dee", "budget")], "soon")
    hits = _search(_server(settings, data), "budget", since="2026-07-02")["hits"]
    assert [h["time"] for h in hits] == ["2026-07-02T00:01:00.000Z"]


def test_045_ac2_the_since_bound_holds_with_a_message_start(settings: Settings, data: Path) -> None:
    """A recording ending before `since` is not read, its start taken from its message or not."""
    path = _recording(
        data,
        MEETING,
        "r1",
        "2026-07-02T12:00:00Z",
        [("00:59:50", "Dee", "budget")],
        "1:00:00",
        started="2026-07-02T10:58:00Z",
    )
    hits = _search(_server(settings, data), "budget", since="2026-07-02T11:57:00")["hits"]
    assert [h["time"] for h in hits] == ["2026-07-02T11:57:50.000Z"]
    path.write_text("{")  # read, it would be logged as skipped
    with capture_logs() as logs:
        assert _search(_server(settings, data), "budget", since="2026-07-02T12:00:01")["hits"] == []
    assert not [e for e in logs if e["event"] == "transcript_search_skipped"]


def test_045_ac2_the_until_bound_uses_the_message_start(settings: Settings, data: Path) -> None:
    """Started before `until`, ended after it: its early turns are found."""
    _recording(
        data,
        MEETING,
        "r1",
        "2026-07-02T12:00:00Z",
        [("00:00:10", "Dee", "budget")],
        "1:00:00",
        started="2026-07-02T10:00:00Z",
    )
    hits = _search(_server(settings, data), "budget", until="2026-07-02T10:30:00")["hits"]
    assert [h["time"] for h in hits] == ["2026-07-02T10:00:10.000Z"]


def test_045_ac6_reading_starts_leaves_no_sidecar(settings: Settings, data: Path) -> None:
    _recording(
        data,
        MEETING,
        "r1",
        "2026-07-02T12:00:00Z",
        [("00:00:10", "Dee", "budget")],
        started="2026-07-02T11:00:00Z",
    )
    chat = data / chat_dir_name(MEETING)
    before = sorted(p.name for p in chat.iterdir())
    assert _search(_server(settings, data), "budget")["hits"]
    assert sorted(p.name for p in chat.iterdir()) == before


@pytest.mark.parametrize(
    ("posted", "duration"),
    [
        ("0001-01-01T00:30:00+01:00", "soon"),  # the post itself is below year 1 in UTC
        ("0001-01-01T01:30:00+01:00", "1:00:00"),  # only its start is
    ],
)
def test_045_ac6_a_composetime_below_year_one_is_skipped(
    settings: Settings, data: Path, posted: str, duration: str
) -> None:
    _recording(data, MEETING, "r1", posted, [("00:00:10", "Dee", "budget a")], duration)
    _recording(data, MEETING, "r2", "2026-07-02T12:00:00Z", [("00:00:10", "Dee", "budget b")])
    with capture_logs() as logs:
        out = _search(_server(settings, data), "budget", until="2026-07-03")
    assert not out["error"] and [h["text"] for h in out["hits"]] == ["budget b"]
    assert [e["event"] for e in logs if e["event"] == "transcript_search_skipped"] == [
        "transcript_search_skipped"
    ]


def test_045_ac6_a_malformed_recording_message_falls_back(settings: Settings, data: Path) -> None:
    _recording(data, MEETING, "r1", "2026-07-02T12:00:00Z", [("00:00:10", "Dee", "budget")], started="x")
    db = sqlite3.connect(data / chat_dir_name(MEETING) / "messages.db")
    db.execute("UPDATE messages SET raw = '[1' WHERE id = 'r1'")
    db.commit()
    db.close()
    hits = _search(_server(settings, data), "budget")["hits"]
    assert [h["time"] for h in hits] == ["2026-07-02T11:00:10.000Z"]


def test_045_ac6_an_unreadable_message_store_falls_back(settings: Settings, data: Path) -> None:
    _recording(data, MEETING, "r1", "2026-07-02T12:00:00Z", [("00:00:10", "Dee", "budget")], "1:00:00")
    (data / chat_dir_name(MEETING) / "messages.db").write_bytes(b"not a database" * 100)
    with capture_logs() as logs:
        hits = _search(_server(settings, data), "budget")["hits"]
    assert [h["time"] for h in hits] == ["2026-07-02T11:00:10.000Z"]
    assert [e["event"] for e in logs if e["event"] == "recording_starts_unreadable"] == [
        "recording_starts_unreadable"
    ]


def test_045_ac2_out_of_window_files_are_not_read(settings: Settings, spoken: Path) -> None:
    """Recordings, chats and call files outside the window are skipped before opening: made unreadable
    here, any read would log."""
    for mid, when, length in (
        ("r6", "2026-07-02T08:00:00Z", "0:10:00"),
        ("r7", "2026-07-02T14:00:00Z", "1:00:00"),
    ):
        _recording(spoken, MEETING, mid, when, [("00:00:01", "Dee", "budget")], length).write_text("{")
    group_media = spoken / chat_dir_name(GROUP) / "media"  # GROUP's last activity: 2026-07-01T09:00
    group_media.mkdir(parents=True)
    (group_media / "recordings.json").write_text("[{")
    month = spoken / "follow" / "2026-07"
    stale = month / f"20260630T100000Z-{CALL_FAILED}.ndjson"
    stale.mkdir()
    last_written = datetime(2026, 7, 1, 9, tzinfo=UTC).timestamp()  # over a day before `since`
    os.utime(stale, (last_written, last_written))
    (month / f"20260702T130000Z-{CALL_FAILED}.ndjson").mkdir()  # joined at `until`
    _spoken(
        spoken, CALL_FAILED, "manual", GROUP, [("2026-07-02T10:45:00.000Z", "Cy", "budget")]
    )  # no start: read
    with capture_logs() as logs:
        out = _search(
            _server(settings, spoken), "budget", since="2026-07-02T10:00:00Z", until="2026-07-02T13:00:00Z"
        )
    assert [h["time"] for h in out["hits"]] == [
        "2026-07-02T12:00:00.000Z",
        "2026-07-02T11:00:05.000Z",
        "2026-07-02T10:45:00.000Z",
        "2026-07-02T10:30:00.500Z",
    ]
    assert [e for e in logs if e["event"] == "transcript_search_skipped"] == []


def test_045_ac3_another_chats_call_is_read_no_further_than_its_header(
    settings: Settings, spoken: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed: list[bytes] = []
    real = M._ndjson

    def spy(line: bytes) -> dict[str, Any] | None:
        parsed.append(line)
        return real(line)

    monkeypatch.setattr(M, "_ndjson", spy)
    hits = _search(_server(settings, spoken), "budget", thread_id=GROUP)["hits"]
    assert [h["call"] for h in hits] == [CALL_ELSEWHERE]
    assert len(parsed) == 3  # MEETING's header; GROUP's header and line


def test_045_ac3_an_offset_in_the_window_is_honoured(settings: Settings, spoken: Path) -> None:
    out = _search(_server(settings, spoken), "budget", since="2026-07-02T12:30:00+02:00")
    assert out["since"] == "2026-07-02T10:30:00"
    assert [h["time"] for h in out["hits"]] == [
        "2026-07-02T12:00:00.000Z",
        "2026-07-02T11:00:05.000Z",
        "2026-07-02T10:30:00.500Z",
    ]


def test_045_ac4_context_follows_spoken_order(settings: Settings, data: Path) -> None:
    """Parallel engines finish out of order: lines are written out of time order, context is by time."""
    lines = [
        ("2026-07-02T11:00:05.000Z", "Ben", "deux"),
        ("2026-07-02T11:00:01.000Z", "Ana", "un"),
        ("2026-07-02T11:00:09.000Z", "Ana", "trois"),
    ]
    _spoken(data, CALL, "20260702T110000Z", MEETING, lines)
    hit = _search(_server(settings, data), "deux")["hits"][0]
    assert [c["text"] for c in hit["context"]] == ["un", "trois"]


def test_045_ac6_turns_without_an_offset_are_counted(settings: Settings, data: Path) -> None:
    turns = [("x", "Dee", "budget a"), ("00:00:01", "Dee", "budget b"), ("1:2:3", "Dee", "budget c")]
    _recording(data, MEETING, "r1", "2026-07-02T11:00:00Z", turns)
    with capture_logs() as logs:
        hits = _search(_server(settings, data), "budget")["hits"]
    assert [h["text"] for h in hits] == ["budget b"]
    dropped = [e for e in logs if e["event"].startswith("transcript_")]
    assert [(e["event"], Path(e["path"]).name, e["turns"]) for e in dropped] == [
        ("transcript_turns_dropped", "r1.transcript.json", 2)
    ]
    assert all("budget" not in str(v) for e in dropped for v in e.values())  # a count, never text


def test_045_ac6_absurd_durations_and_offsets_are_dropped(settings: Settings, data: Path) -> None:
    """Values the offset format accepts but the calendar cannot hold never fail the search."""
    _recording(
        data, MEETING, "r1", "2026-07-02T11:00:00Z", [("00:00:01", "Dee", "budget a")], "10000000.00:00:00"
    )
    turns = [("99999999999:00:00", "Dee", "budget b"), ("00:00:02", "Dee", "budget c")]
    _recording(data, MEETING, "r2", "2026-07-02T11:00:00Z", turns)
    with capture_logs() as logs:
        out = _search(_server(settings, data), "budget")
    assert not out["error"] and [h["text"] for h in out["hits"]] == ["budget c"]
    events = [(e["event"], Path(e["path"]).name) for e in logs if e["event"].startswith("transcript_")]
    assert events == [
        ("transcript_search_skipped", "media"),
        ("transcript_turns_dropped", "r2.transcript.json"),
    ]


def test_045_ac2_a_join_outliving_its_files_day(settings: Settings, data: Path) -> None:
    """A file is named after its join; a re-attach appends to it, past the day of its name."""
    _spoken(data, CALL, "20260702T110000Z", MEETING, [("2026-07-04T09:00:00.000Z", "Ana", "budget")])
    hits = _search(_server(settings, data), "budget", since="2026-07-04")["hits"]
    assert [h["time"] for h in hits] == ["2026-07-04T09:00:00.000Z"]


def test_045_ac6_followed_calls_without_an_archive(settings: Settings, tmp_path: Path) -> None:
    data = tmp_path / "followonly"
    _spoken(data, CALL, "20260702T110000Z", MEETING, [("2026-07-02T11:00:00.000Z", "Ana", "budget")])
    out = _search(_server(settings, data), "budget")
    assert out["source"] == "follow" and [(h["call"], h["chat"]) for h in out["hits"]] == [(CALL, "")]
    assert sorted(p.name for p in data.iterdir()) == ["follow"]  # nothing created


def test_045_ac6_an_unavailable_archive_is_an_error(settings: Settings, spoken: Path) -> None:
    server = _server(settings, spoken)

    def broken() -> None:
        raise OSError("stale file handle")

    server.archive._probe = broken
    out = _search(server, "budget")
    assert out["error"] and "unavailable" in out["text"]


# --- sign-in ---


class _Source:
    """A TokenSource double: `state` is live, dead or down; the device flow ends on `done`."""

    def __init__(self, state: str = "live") -> None:
        self.state = state
        self.flows: list[dict[str, Any]] = []
        self.done = threading.Event()
        self.outcome: dict[str, Any] = {"access_token": "a", "id_token": "b"}

    def refresh(self) -> dict[str, Any]:
        if self.state == "dead":
            raise AuthExpired("dead")
        if self.state == "down":
            raise AuthUnavailable("throttled")
        return {"access_token": "a", "id_token": "b", "id_token_claims": {"preferred_username": "me@example"}}

    def display_name(self) -> str:
        return ""

    def start_device_flow(self) -> dict[str, Any]:
        flow = {
            "user_code": f"CODE{len(self.flows)}",
            "verification_uri": "https://login.microsoftonline.com/x",
            "expires_at": time.time() + 900,
            "device_code": "secret-device-code",
        }
        self.flows.append(flow)
        return flow

    def finish_device_flow(self, flow: dict[str, Any]) -> dict[str, Any]:
        self.done.wait(5)
        if "access_token" in self.outcome:
            self.state = "live"
        return dict(self.outcome)

    def sharepoint_token(self, host: str) -> None:
        return None

    def ic3_token(self) -> str | None:
        return "ic3" if self.state == "live" else None


def _dead_session(server: M.Server, monkeypatch, state: str = "dead") -> _Source:
    source = _Source(state)
    monkeypatch.setattr(M, "token_source", lambda settings: source)
    monkeypatch.setattr(
        AR,
        "exchange_skype_token",
        lambda settings, token: {"skype_token": "sk", "expires_in": 3600, "region": "emea"},
    )
    return source


def test_login_with_a_live_credential_starts_no_flow(settings: Settings, data: Path, monkeypatch) -> None:
    server = _server(settings, data)
    source = _dead_session(server, monkeypatch, state="live")
    assert _call(server, "login") == {"error": False, "state": "signed_in", "account": "me@example"}
    assert source.flows == []


def test_a_dead_credential_offers_one_device_flow_until_it_completes(
    settings: Settings, data: Path, monkeypatch
) -> None:
    server = _server(settings, data)
    source = _dead_session(server, monkeypatch)
    server.archive._down_until = float("inf")  # archive gone: reads need the API
    refused = _call(server, "find_chats")
    assert refused["error"] and "CODE0" in refused["text"] and "login.microsoftonline.com" in refused["text"]
    assert "secret-device-code" not in refused["text"]
    pending = _call(server, "login")
    assert pending["state"] == "pending" and pending["code"] == "CODE0" and 0 < pending["expires_in"] <= 900
    assert pending["url"] == "https://login.microsoftonline.com/x"
    assert "Open https://login.microsoftonline.com/x and enter code CODE0" in refused["text"]
    assert len(source.flows) == 1  # one flow for the error and the login alike
    assert _call(server, "read_transcript", thread_id=PRIVATE)["error"]  # meanwhile: answered at once
    source.done.set()
    for _ in range(50):
        if source.state == "live":
            break
        time.sleep(0.02)
    assert _call(server, "login")["state"] == "signed_in"
    monkeypatch.setattr(
        M.ApiReader, "find_chats", lambda self, *a: {"chats": [], "labels_resolved": 0, "more": False}
    )
    assert _call(server, "find_chats")["source"] == "api"  # the refused tool now runs, no restart


def test_a_refused_sign_in_is_reported_and_the_next_call_starts_over(
    settings: Settings, data: Path, monkeypatch
) -> None:
    server = _server(settings, data)
    source = _dead_session(server, monkeypatch)
    source.outcome = {"error": "access_denied", "error_description": "user said no"}
    assert _call(server, "login")["state"] == "pending"
    source.done.set()
    for _ in range(50):
        if server.session._flow_result is not None:
            break
        time.sleep(0.02)
    refused = _call(server, "login")
    assert refused["error"] and "access_denied" in refused["text"] and "user said no" in refused["text"]
    assert _call(server, "login")["code"] == "CODE1"  # a new flow, a new code


def test_an_expired_flow_is_dropped_for_a_new_one(settings: Settings, data: Path, monkeypatch) -> None:
    server = _server(settings, data)
    source = _dead_session(server, monkeypatch)
    assert _call(server, "login")["code"] == "CODE0"
    source.flows[0]["expires_at"] = time.time() - 1
    assert _call(server, "login")["code"] == "CODE1"


def test_a_throttled_microsoft_starts_no_flow(settings: Settings, data: Path, monkeypatch) -> None:
    server = _server(settings, data)
    source = _dead_session(server, monkeypatch, state="down")
    out = _call(server, "login")
    assert out["error"] and "retry" in out["text"] and source.flows == []


def test_tools_stay_listed_whatever_the_state(settings: Settings, data: Path, monkeypatch) -> None:
    server = _server(settings, data)
    _dead_session(server, monkeypatch)
    before = [t["name"] for t in _rpc(server, "tools/list")["result"]["tools"]]
    _call(server, "login")
    assert [t["name"] for t in _rpc(server, "tools/list")["result"]["tools"]] == before
    assert "notifications/tools/list_changed" not in server._out.getvalue()  # type: ignore[attr-defined]


# --- availability probe ---


def test_a_hung_archive_falls_back_within_the_deadline_and_holds(
    settings: Settings, data: Path, monkeypatch
) -> None:
    monkeypatch.setattr(M, "_PROBE_DEADLINE", 0.2)
    monkeypatch.setattr(M, "_PROBE_HOLD", 0.5)
    server = _server(settings, data)
    probes = []

    def hang() -> None:
        probes.append(time.monotonic())
        time.sleep(2)

    server.archive._probe = hang
    started = time.monotonic()
    assert server.archive.available() is False
    assert time.monotonic() - started < 1.0
    assert server.archive.available() is False and len(probes) == 1  # held: no second probe
    time.sleep(0.6)
    server.archive._probe = server.archive._open_index
    assert server.archive.available() is True and len(probes) == 1  # back after the hold


def test_a_readable_archive_that_lacks_the_chat_stays_the_source(
    settings: Settings, data: Path, monkeypatch
) -> None:
    server = _server(settings, data)
    monkeypatch.setattr(M.Server, "api", lambda self: (_ for _ in ()).throw(AssertionError("API called")))
    out = _call(server, "read_messages", thread_id="19:unknown@thread.v2")
    assert out["error"] and "unknown chat" in out["text"]


# --- API fallback ---


def _api(
    monkeypatch, conversations: list[dict[str, Any]], history: dict[str, list[dict[str, Any]]]
) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(API, "fetch_conversations", lambda settings, token: iter([conversations]))

    def pages(settings, token, thread_id, page_size, max_pages, end_before=None):  # noqa: ANN001
        calls.append(thread_id)
        msgs = sorted(history.get(thread_id, []), key=lambda m: m["composetime"], reverse=True)
        if end_before is not None:
            msgs = [m for m in msgs if epoch_seconds(m["composetime"]) <= end_before]
        for i in range(0, len(msgs), page_size):
            yield msgs[i : i + page_size]

    monkeypatch.setattr(API, "iter_history_pages", pages)

    async def label(self: Any, thread_id: str) -> str:
        return {PRIVATE: "Élodie BERNARD", GROUP: "Paris office · 3p"}.get(thread_id, thread_id)

    monkeypatch.setattr(API.Directory, "label", label)
    return calls


def _gone(settings: Settings, tmp_path: Path, monkeypatch) -> M.Server:
    server = _server(settings, tmp_path / "nowhere")
    _dead_session(server, monkeypatch, state="live")
    return server


def test_api_find_chats_matches_label_and_topic_only(settings: Settings, tmp_path: Path, monkeypatch) -> None:
    convs = [
        {"id": PRIVATE, "lastMessage": {"composetime": "2026-07-03T09:00:00Z"}},
        {
            "id": GROUP,
            "threadProperties": {"topic": "Paris office"},
            "lastMessage": {"composetime": "2026-07-01T09:00:00Z"},
        },
        {"id": "19:ch@thread.tacv2", "lastMessage": {"composetime": "2026-06-01T09:00:00Z"}},
    ]
    _api(monkeypatch, convs, {})
    server = _gone(settings, tmp_path, monkeypatch)
    out = _call(server, "find_chats")
    assert out["source"] == "api" and "archiver_seen" not in out
    assert [(c["id"], c["label"], c["kind"]) for c in out["chats"]] == [
        (PRIVATE, "Élodie BERNARD", "private"),
        (GROUP, "Paris office · 3p", "group"),
        ("19:ch@thread.tacv2", "19:ch@thread.tacv2", "channel"),
    ]
    assert "participants" in out["chats"][0] and "backfill_done" not in out["chats"][0]
    assert [c["id"] for c in _call(server, "find_chats", query="paris")["chats"]] == [GROUP]
    assert [c["id"] for c in _call(server, "find_chats", participant="bernard")["chats"]] == [PRIVATE]
    assert [c["id"] for c in _call(server, "find_chats", since="2026-07-02")["chats"]] == [PRIVATE]


def test_api_read_messages_defaults_to_seven_days_and_says_so(
    settings: Settings, tmp_path: Path, monkeypatch
) -> None:
    class _Now(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # noqa: ANN401
            return datetime(2026, 7, 10, 12, 0, tzinfo=tz)

    monkeypatch.setattr(M, "datetime", _Now)
    history = {
        PRIVATE: [
            _msg("old", "2026-06-01T09:00:00Z"),
            _msg("a", "2026-07-05T09:00:00Z"),
            _msg("b", "2026-07-06T09:00:00Z"),
        ]
    }
    calls = _api(monkeypatch, [], history)
    server = _gone(settings, tmp_path, monkeypatch)
    out = _call(server, "read_messages", thread_id=PRIVATE)
    assert out["source"] == "api" and out["since"] == "2026-07-03T12:00:00"
    assert [m["id"] for m in out["messages"]] == ["a", "b"] and calls == [PRIVATE]
    cut = _call(server, "read_messages", thread_id=PRIVATE, since="2026-01-01", limit=2)
    assert [m["id"] for m in cut["messages"]] == ["old", "a"] and cut["next_since"] == "2026-07-06T09:00:00Z"


def test_api_search_reads_active_chats_and_reports_the_rest(
    settings: Settings, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(API, "_MAX_CHATS", 1)
    convs = [
        {"id": PRIVATE, "lastMessage": {"composetime": "2026-07-03T09:00:00Z"}},
        {"id": "48:mentions", "lastMessage": {"composetime": "2026-07-03T09:00:00Z"}},  # a feed: skipped
        {"id": GROUP, "lastMessage": {"composetime": "2026-07-01T09:00:00Z"}},
    ]
    history = {
        PRIVATE: [_msg("p", "2026-07-02T09:00:00Z", content="the <b>budget</b>")],
        GROUP: [_msg("g", "2026-07-01T08:00:00Z", content="budget")],
    }
    calls = _api(monkeypatch, convs, history)
    server = _gone(settings, tmp_path, monkeypatch)
    out = _call(server, "search_messages", query="BUDGET", since="2026-06-30")
    assert out["source"] == "api"
    assert [m["id"] for m in out["messages"]] == ["p"] and calls == [PRIVATE]
    assert out["chats_scanned"] == 1 and out["chats_left_out"] == 1 and out["more"]


# --- write tools ---


def _writes(monkeypatch) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []

    def fake_send(settings, token, thread, text, name, *, is_html=False, properties=None):  # noqa: ANN001
        calls.append(("send", thread, text, name, is_html, properties))
        return {"clientmessageid": "cm1", "status": 201}

    def fake_edit(settings, token, thread, mid, text, *, is_html=False, properties=None):  # noqa: ANN001
        calls.append(("edit", thread, mid, text, is_html, properties))
        return {"status": 200}

    def fake_react(settings, token, thread, mid, key, *, remove=False):  # noqa: ANN001
        calls.append(("react", thread, mid, key, remove))
        return {"status": 200}

    monkeypatch.setattr(M, "send_message", fake_send)
    monkeypatch.setattr(M, "edit_message", fake_edit)
    monkeypatch.setattr(M, "react", fake_react)
    return calls


def test_send_and_update_go_out_once_with_the_exact_text(settings: Settings, data: Path, monkeypatch) -> None:
    server = _server(settings, data)
    _dead_session(server, monkeypatch, state="live")
    calls = _writes(monkeypatch)
    out = _call(server, "send_message", thread_id=PRIVATE, text="héllo <there>\nline")
    assert out == {"error": False, "thread_id": PRIVATE, "clientmessageid": "cm1", "status": 201}
    out = _call(server, "update_message", thread_id="48:notes", message_id="m9", text="fixed")
    assert out == {"error": False, "thread_id": "48:notes", "message_id": "m9", "status": 200}
    assert calls == [
        ("send", PRIVATE, "héllo &lt;there&gt;<br>line", "", True, None),
        ("edit", "48:notes", "m9", "fixed", True, None),
    ]


def test_react_adds_and_removes_the_exact_key(settings: Settings, data: Path, monkeypatch) -> None:
    server = _server(settings, data)
    _dead_session(server, monkeypatch, state="live")
    calls = _writes(monkeypatch)
    out = _call(server, "react", thread_id=PRIVATE, message_id="m9", key="1f525_fire")
    assert out == {
        "error": False,
        "thread_id": PRIVATE,
        "message_id": "m9",
        "key": "1f525_fire",
        "removed": False,
    }
    out = _call(server, "react", thread_id=PRIVATE, message_id="m9", key="Like", remove=True)
    assert out["removed"] is True
    assert calls == [("react", PRIVATE, "m9", "1f525_fire", False), ("react", PRIVATE, "m9", "Like", True)]


@pytest.mark.parametrize("key", ["", "thumbs up", "like\n", "\tlike"])
def test_react_refuses_a_blank_or_spaced_key_before_any_call(
    settings: Settings, data: Path, monkeypatch, key: str
) -> None:
    server = _server(settings, data)
    _dead_session(server, monkeypatch, state="live")
    calls = _writes(monkeypatch)
    out = _call(server, "react", thread_id=PRIVATE, message_id="m9", key=key)
    assert out["error"] and "without spaces" in out["text"]
    assert calls == []


def test_react_refuses_an_unknown_chat_before_any_token_is_minted(
    settings: Settings, data: Path, monkeypatch
) -> None:
    server = _server(settings, data)
    source = _dead_session(server, monkeypatch)  # a refresh here would start a device flow
    calls = _writes(monkeypatch)
    out = _call(server, "react", thread_id="19:invented@thread.v2", message_id="m9", key="like")
    assert out["error"] and "unknown chat" in out["text"]
    assert source.flows == [] and calls == []


@pytest.mark.parametrize(("remove", "action"), [(False, "react failed"), (True, "unreact failed")])
def test_react_teams_errors_become_tool_errors_without_the_token(
    settings: Settings, data: Path, monkeypatch, remove: bool, action: str
) -> None:
    import httpx

    server = _server(settings, data)
    _dead_session(server, monkeypatch, state="live")

    def refused(*a, **k):  # noqa: ANN002, ANN003
        req = httpx.Request("PUT", "https://msg.example/x")
        raise httpx.HTTPStatusError("403", request=req, response=httpx.Response(403, request=req))

    monkeypatch.setattr(M, "react", refused)
    out = _call(server, "react", thread_id=PRIVATE, message_id="m9", key="like", remove=remove)
    assert out["error"] and out["text"].startswith(action) and "403" in out["text"]
    assert "sk" not in out["text"].split()


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        ({"thread_id": PRIVATE, "text": "   "}, "non-empty"),
        ({"thread_id": PRIVATE, "text": "<" * 30000}, "too long"),
        ({"thread_id": PRIVATE, "text": "<" * 7200}, "28 KB once rendered"),  # 029-AC12: the HTML counts
        ({"thread_id": PRIVATE, "text": "https://x.test/" + "a" * 14400}, "28 KB once rendered"),
        ({"thread_id": "19:invented@thread.v2", "text": "hi"}, "unknown chat"),
    ],
)
def test_a_refused_send_makes_no_call(
    settings: Settings, data: Path, monkeypatch, args: dict[str, Any], reason: str
) -> None:
    server = _server(settings, data)
    _dead_session(server, monkeypatch, state="live")
    calls = _writes(monkeypatch)
    out = _call(server, "send_message", **args)
    assert out["error"] and reason in out["text"] and calls == []


def test_a_non_string_text_is_invalid_params(settings: Settings, data: Path, monkeypatch) -> None:
    calls = _writes(monkeypatch)
    response = _rpc(
        _server(settings, data),
        "tools/call",
        {"name": "send_message", "arguments": {"thread_id": PRIVATE, "text": 5}},
    )
    assert response["error"]["code"] == -32602 and calls == []


def test_a_dead_credential_sends_nothing_and_offers_the_login(
    settings: Settings, data: Path, monkeypatch
) -> None:
    server = _server(settings, data)
    _dead_session(server, monkeypatch)
    calls = _writes(monkeypatch)
    out = _call(server, "send_message", thread_id=PRIVATE, text="hi")
    assert out["error"] and "not signed in" in out["text"] and "CODE0" in out["text"] and calls == []


def test_with_the_archive_gone_the_thread_is_checked_on_the_api(
    settings: Settings, tmp_path: Path, monkeypatch
) -> None:
    server = _gone(settings, tmp_path, monkeypatch)
    calls = _writes(monkeypatch)
    known = {PRIVATE: {"topic": None, "members": []}}

    async def thread(self: Any, thread_id: str) -> dict[str, Any] | None:
        return known.get(thread_id)

    monkeypatch.setattr(API.Directory, "thread", thread)
    assert not _call(server, "send_message", thread_id=PRIVATE, text="hi")["error"]
    refused = _call(server, "send_message", thread_id="19:invented@thread.v2", text="hi")
    assert refused["error"] and "unknown chat" in refused["text"]
    assert [c[1] for c in calls] == [PRIVATE]


def test_teams_errors_become_tool_errors_without_the_token(
    settings: Settings, data: Path, monkeypatch
) -> None:
    import httpx

    server = _server(settings, data)
    _dead_session(server, monkeypatch, state="live")

    def refused(settings, token, thread, text, name, **kw):  # noqa: ANN001, ANN003
        req = httpx.Request("POST", "https://msg.example/x")
        raise httpx.HTTPStatusError("403", request=req, response=httpx.Response(403, request=req))

    monkeypatch.setattr(M, "send_message", refused)
    out = _call(server, "send_message", thread_id="48:notes", text="hi")
    assert out["error"] and "403" in out["text"] and "sk" not in out["text"].split()
    monkeypatch.setattr(M, "send_message", lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("down")))
    assert "network" in _call(server, "send_message", thread_id="48:notes", text="hi")["text"]


def test_read_only_refuses_the_write_tools_before_any_call(
    settings: Settings, data: Path, monkeypatch
) -> None:
    server = _server(settings, data, read_only=True)
    _dead_session(server, monkeypatch, state="live")
    calls = _writes(monkeypatch)
    for name, args in (
        ("send_message", {"thread_id": "48:notes", "text": "hi"}),
        ("update_message", {"thread_id": "48:notes", "message_id": "1", "text": "x"}),
        ("react", {"thread_id": "48:notes", "message_id": "1", "key": "like"}),
    ):
        response = _rpc(server, "tools/call", {"name": name, "arguments": args})
        assert response["error"]["code"] == -32602
    assert calls == []


def test_an_unknown_thread_is_refused_before_any_token_is_minted(
    settings: Settings, data: Path, monkeypatch
) -> None:
    server = _server(settings, data)
    source = _dead_session(server, monkeypatch)  # a refresh here would start a device flow
    calls = _writes(monkeypatch)
    out = _call(server, "send_message", thread_id="19:invented@thread.v2", text="hi")
    assert out["error"] and "unknown chat" in out["text"]
    assert source.flows == [] and calls == []


# --- scheduling ---

NOTES_THREAD_ID = "19:teamsstream_notes_x@thread.v2"


class _Drafts:
    """The drafts store behind the proxy host: rows in memory, requests recorded."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str]] = []
        self.fail: int | None = None

    def add(
        self, draft_id: str, thread: str, send_at_ms: int, content: str = "<p>hi</p>", **extra: Any
    ) -> None:
        self.rows[draft_id] = {
            "id": draft_id,
            "clientmessageid": f"cm-{draft_id}",
            "innerThreadId": thread,
            "draftType": "ScheduledDraft",
            "draftDetails": {"sendAt": str(send_at_ms)},
            "content": content,
            "properties": {"draftId": f"cm-{draft_id}"},
            **extra,
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert (
            request.url.host == "teams.cloud.microsoft" and request.headers["Authorization"] == "Bearer ic3"
        )
        assert request.url.path.startswith("/api/chatsvc/emea/v1/users/ME/drafts")
        self.requests.append((request.method, request.url.path.rsplit("/", 1)[-1]))
        if self.fail:
            return httpx.Response(self.fail, json={"errorCode": self.fail, "message": "nope"})
        draft_id = request.url.path.rsplit("/", 1)[-1]
        if request.method == "GET" and draft_id == "drafts":
            return httpx.Response(200, json={"drafts": list(self.rows.values())})
        if request.method == "GET":
            row = self.rows.get(draft_id)
            return httpx.Response(200, json=row) if row else httpx.Response(403, json={"errorCode": 209})
        if request.method == "POST":
            body = json.loads(request.content)
            new_id = str(1_800_000_000_000 + len(self.rows))
            self.rows[new_id] = {
                **body["message"],
                "id": new_id,
                "innerThreadId": body["innerThreadId"],
                "draftType": body["draftType"],
                "draftDetails": body["draftDetails"],
            }
            return httpx.Response(201, json={"OriginalArrivalTime": int(new_id)})
        if request.method == "PUT":
            body = json.loads(request.content)
            self.rows[draft_id] = {
                **self.rows[draft_id],
                **body["message"],
                "draftDetails": body["draftDetails"],
            }
            return httpx.Response(200, text="")
        if request.method == "DELETE":
            row = self.rows[draft_id]
            row["content"] = ""
            row["properties"] = {"deletetime": "1"}
            return httpx.Response(200, text="null")
        raise AssertionError(request.method)

    def install(self, monkeypatch) -> _Drafts:
        transport = httpx.MockTransport(self.handler)
        monkeypatch.setattr(D.httpx, "Client", lambda **kw: _REAL_CLIENT(transport=transport, **kw))
        monkeypatch.setattr(M, "notes_thread_id", lambda settings, token: NOTES_THREAD_ID)
        monkeypatch.setattr(M, "self_mri", lambda bearer: "8:orgid:me")
        return self


def _scheduling(
    settings: Settings, data: Path, monkeypatch
) -> tuple[M.Server, _Drafts, list[tuple[Any, ...]]]:
    server = _server(settings, data)
    _dead_session(server, monkeypatch, state="live")
    calls = _writes(monkeypatch)
    return server, _Drafts().install(monkeypatch), calls


def _in(**delta: Any) -> str:
    return (datetime.now(UTC) + timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_send_at_schedules_instead_of_sending(settings: Settings, data: Path, monkeypatch) -> None:
    server, drafts, calls = _scheduling(settings, data, monkeypatch)
    out = _call(server, "send_message", thread_id=PRIVATE, text="later <b>", send_at=_in(days=2))
    assert not out["error"] and out["scheduled_id"] and out["send_at"].endswith("Z")
    assert calls == []  # nothing sent now
    (row,) = drafts.rows.values()
    assert row["innerThreadId"] == PRIVATE and row["content"] == "later &lt;b&gt;"
    assert row["properties"]["draftId"] == row["clientmessageid"] and row["from"] == "8:orgid:me"
    assert [r[0] for r in drafts.requests] == ["GET", "POST"]  # the listing, for a free client id


def test_notes_alias_is_resolved_for_scheduling(settings: Settings, data: Path, monkeypatch) -> None:
    server, drafts, _ = _scheduling(settings, data, monkeypatch)
    _call(server, "send_message", thread_id="48:notes", text="note", send_at=_in(days=1))
    (row,) = drafts.rows.values()
    assert row["innerThreadId"] == NOTES_THREAD_ID


@pytest.mark.parametrize(
    ("send_at", "reason"),
    [
        ("tomorrow", "ISO 8601"),
        ("2030-01-01T10:00:00", "offset"),
        (_in(seconds=2), "5 seconds"),
        (_in(days=-1), "5 seconds"),
        (_in(days=126), "125 days"),
    ],
)
def test_bad_send_at_is_refused_before_any_call(
    settings: Settings, data: Path, monkeypatch, send_at: str, reason: str
) -> None:
    server, drafts, calls = _scheduling(settings, data, monkeypatch)
    out = _call(server, "send_message", thread_id=PRIVATE, text="x", send_at=send_at)
    assert out["error"] and reason in out["text"]
    assert drafts.requests == [] and calls == []


def test_send_at_inside_the_bounds_goes_to_teams(settings: Settings, data: Path, monkeypatch) -> None:
    server, drafts, _ = _scheduling(settings, data, monkeypatch)
    for send_at in (_in(seconds=8), _in(days=124, hours=23), _in(days=122)):
        assert not _call(server, "send_message", thread_id=PRIVATE, text="x", send_at=send_at)["error"]
    assert len(drafts.rows) == 3


def test_a_teams_refusal_of_send_at_is_passed_on(settings: Settings, data: Path, monkeypatch) -> None:
    server, drafts, _ = _scheduling(settings, data, monkeypatch)
    drafts.fail = 400
    out = _call(server, "send_message", thread_id=PRIVATE, text="x", send_at=_in(days=1))
    assert out["error"] and "400" in out["text"] and "ic3" not in out["text"]


def test_a_new_draft_never_reuses_a_worn_client_id(settings: Settings, data: Path, monkeypatch) -> None:
    server, drafts, _ = _scheduling(settings, data, monkeypatch)
    fixed = 1_700_000_000_000
    monkeypatch.setattr(M.time, "time", lambda: fixed / 1000)
    drafts.add("old", PRIVATE, fixed + 10, content="", skypeeditedid=str(fixed))  # cancelled, id worn
    _call(server, "send_message", thread_id=PRIVATE, text="x", send_at=_in(days=1))
    new = [r for k, r in drafts.rows.items() if k != "old"][0]
    assert new["clientmessageid"] != str(fixed) and new["clientmessageid"].startswith(str(fixed))


def test_list_scheduled_keeps_pending_only(settings: Settings, data: Path, monkeypatch) -> None:
    server, drafts, _ = _scheduling(settings, data, monkeypatch)
    now_ms = int(time.time() * 1000)
    drafts.add("p1", PRIVATE, now_ms + 7_200_000, content="<p>see you</p>")
    drafts.add("p2", GROUP, now_ms + 3_600_000)
    drafts.add("sent", PRIVATE, now_ms - 60_000)
    drafts.add("gone", PRIVATE, now_ms + 60_000, content="")
    out = _call(server, "list_scheduled")
    assert [(d["id"], d["chat"], d["text"]) for d in out["scheduled"]] == [
        ("p2", "Paris office · 3p", "hi"),
        ("p1", "Élodie BERNARD", "see you"),
    ]
    assert [d["id"] for d in _call(server, "list_scheduled", thread_id=PRIVATE)["scheduled"]] == ["p1"]
    drafts.rows.clear()
    assert _call(server, "list_scheduled")["scheduled"] == []


def test_cancel_reads_the_state_first(settings: Settings, data: Path, monkeypatch) -> None:
    server, drafts, _ = _scheduling(settings, data, monkeypatch)
    now_ms = int(time.time() * 1000)
    drafts.add("p1", PRIVATE, now_ms + 3_600_000)
    wrong = _call(server, "cancel_scheduled", thread_id=GROUP, message_id="p1")
    assert wrong["error"] and "not aimed at" in wrong["text"]
    assert _call(server, "cancel_scheduled", thread_id=PRIVATE, message_id="p1")["cancelled"]
    assert drafts.rows["p1"]["content"] == ""
    again = _call(server, "cancel_scheduled", thread_id=PRIVATE, message_id="p1")
    assert again["error"] and "not pending: cancelled" in again["text"]
    assert [r for r in drafts.requests if r[0] == "DELETE"] == [("DELETE", "p1")]  # once
    unknown = _call(server, "cancel_scheduled", thread_id=PRIVATE, message_id="nope")
    assert unknown["error"] and "no scheduled message" in unknown["text"]


def test_update_moves_or_rewrites_and_keeps_the_pairing(settings: Settings, data: Path, monkeypatch) -> None:
    server, drafts, _ = _scheduling(settings, data, monkeypatch)
    now_ms = int(time.time() * 1000)
    drafts.add("p1", PRIVATE, now_ms + 3_600_000)
    drafts.rows["p1"]["properties"]["draftId"] = "knocked-apart"
    nothing = _call(server, "update_scheduled", thread_id=PRIVATE, message_id="p1")
    assert nothing["error"] and "nothing to change" in nothing["text"]
    moved = _call(server, "update_scheduled", thread_id=PRIVATE, message_id="p1", send_at=_in(days=3))
    assert not moved["error"] and drafts.rows["p1"]["content"] == "<p>hi</p>"
    assert int(drafts.rows["p1"]["draftDetails"]["sendAt"]) > now_ms + 2 * 86_400_000
    both = _call(
        server, "update_scheduled", thread_id=PRIVATE, message_id="p1", send_at=_in(days=4), text="new & text"
    )
    assert not both["error"] and drafts.rows["p1"]["content"] == "new &amp; text"
    assert drafts.rows["p1"]["properties"]["draftId"] == "cm-p1"
    assert [r[0] for r in drafts.requests if r[0] == "PUT"] == ["PUT", "PUT"]
    bad = _call(server, "update_scheduled", thread_id=PRIVATE, message_id="p1", send_at=_in(days=200))
    assert bad["error"] and "125 days" in bad["text"]


def test_scheduling_tools_leave_the_list_under_read_only(settings: Settings, data: Path) -> None:
    listed = [
        t["name"] for t in _rpc(_server(settings, data, read_only=True), "tools/list")["result"]["tools"]
    ]
    assert not {
        "send_message",
        "list_scheduled",
        "cancel_scheduled",
        "update_scheduled",
        "update_message",
        "react",
    } & set(listed)


# --- mentions and rendering (spec 029) ---

ANN, BOB = "8:orgid:ann", "8:orgid:bob"
ROSTER = [_member(ME, "Me"), _member(ANN, "Ann Lee"), _member(BOB, "Bob Roe"), _member("28:bot", "Bot")]


def _span(n: int, label: str) -> str:
    return f'<span itemtype="http://schema.skype.com/Mention" itemscope="" itemid="{n}">{label}</span>'


def _roster(monkeypatch, members: list[dict[str, str]] | None = ROSTER) -> list[str]:
    """The chat service's roster (None: unavailable); returns the threads asked for."""
    asked: list[str] = []

    async def thread(self: Any, thread_id: str, max_age: float | None = None) -> dict[str, Any] | None:
        asked.append(thread_id)
        return None if members is None else {"topic": None, "members": members}

    monkeypatch.setattr(API.Directory, "thread", thread)
    monkeypatch.setattr(M, "self_mri", lambda bearer: ME)
    return asked


def _entries(props: dict[str, Any] | None) -> list[tuple[Any, ...]]:
    assert props is not None
    return [
        (e["itemid"], e["mri"], e["mentionType"], e["displayName"]) for e in json.loads(props["mentions"])
    ]


def test_send_mentions_members_by_full_or_first_name(settings: Settings, data: Path, monkeypatch) -> None:
    """029-AC1, AC2: `@Ann Lee` and `@bob` → two spans in text order, labels as the roster spells them."""
    server, _, calls = _scheduling(settings, data, monkeypatch)
    asked = _roster(monkeypatch)
    assert not _call(server, "send_message", thread_id=GROUP, text="@Ann Lee and @bob: hi")["error"]
    ((verb, thread, content, _, is_html, props),) = calls
    assert (verb, thread, is_html, asked) == ("send", GROUP, True, [GROUP])
    assert content == f"{_span(0, 'Ann Lee')} and {_span(1, 'Bob')}: hi"
    assert _entries(props) == [(0, ANN, "person", "Ann Lee"), (1, BOB, "person", "Bob")]


def test_everyone_mentions_the_group(settings: Settings, data: Path, monkeypatch) -> None:
    """029-AC5: `@everyone` on a group → mentionType everyone, MRI = thread id, label Everyone."""
    server, _, calls = _scheduling(settings, data, monkeypatch)
    _roster(monkeypatch)
    _call(server, "send_message", thread_id=GROUP, text="@everyone now")
    assert calls[0][2] == f"{_span(0, 'Everyone')} now"
    assert _entries(calls[0][5]) == [(0, GROUP, "everyone", "Everyone")]


@pytest.mark.parametrize(
    ("thread", "text", "members", "error"),
    [
        (
            GROUP,
            "@Ann hi",
            [*ROSTER, _member("8:orgid:moore", "Ann Moore")],
            "ambiguous mention @Ann: Ann Lee, Ann Moore (\\@ for a literal @)",
        ),
        (GROUP, "@Nobody hi", ROSTER, "unknown mention @Nobody (\\@ for a literal @)"),
        (GROUP, "@Me hi", ROSTER, "unknown mention @Me (\\@ for a literal @)"),
        (PRIVATE, "@everyone hi", ROSTER, "@everyone is not available in this chat"),
        (GROUP, "@Ann hi", None, "chat members unavailable"),
        (GROUP, "<" * 7200, ROSTER, "message too long: over Teams' limit of 28 KB once rendered"),
    ],
)
@pytest.mark.parametrize("tool", ["send_message", "send_at", "update_message", "update_scheduled"])
def test_a_refused_mention_writes_nothing(
    settings: Settings,
    data: Path,
    monkeypatch,
    thread: str,
    text: str,
    members: list[dict[str, str]] | None,
    error: str,
    tool: str,
) -> None:
    """029-AC3, 029-AC4, 029-AC5, 029-AC7, 029-AC12: every refusal answers its reason and nothing is
    sent, edited or scheduled, on each write tool."""
    server, drafts, calls = _scheduling(settings, data, monkeypatch)
    _roster(monkeypatch, members)
    drafts.add("p1", thread, int(time.time() * 1000) + 3_600_000)
    args: dict[str, Any] = {"thread_id": thread, "text": text}
    if tool == "send_at":
        tool, args["send_at"] = "send_message", _in(days=1)
    elif tool != "send_message":
        args["message_id"] = "p1"
    out = _call(server, tool, **args)
    assert out == {"error": True, "text": error}
    assert calls == [] and [r for r in drafts.requests if r[0] not in ("GET",)] == []
    assert drafts.rows["p1"]["content"] == "<p>hi</p>"


@pytest.mark.parametrize(
    ("text", "content"),
    [
        ("plain", "plain"),
        ("mail a@b.com", "mail a@b.com"),
        ("`@Ann` x", "<code>@Ann</code> x"),
        (r"\@Ann Lee", "@Ann Lee"),
    ],
)
def test_no_candidate_mention_asks_no_roster(
    settings: Settings, data: Path, monkeypatch, text: str, content: str
) -> None:
    """029-AC6: an email, code or `\\@` is no mention: no roster call, no properties, `\\@` a literal `@`."""
    server, _, calls = _scheduling(settings, data, monkeypatch)
    asked = _roster(monkeypatch)
    assert not _call(server, "send_message", thread_id=GROUP, text=text)["error"]
    assert asked == [] and calls == [("send", GROUP, content, "", True, None)]


def test_a_scheduled_draft_carries_mentions_and_an_update_replaces_them(
    settings: Settings, data: Path, monkeypatch
) -> None:
    """029-AC8: the draft holds the span and `properties.mentions`; new text replaces both."""
    server, drafts, calls = _scheduling(settings, data, monkeypatch)
    _roster(monkeypatch)
    draft_id = _call(server, "send_message", thread_id=GROUP, text="@Ann Lee later", send_at=_in(days=1))[
        "scheduled_id"
    ]
    row = drafts.rows[str(draft_id)]
    assert row["content"] == f"{_span(0, 'Ann Lee')} later" and calls == []
    assert _entries(row["properties"]) == [(0, ANN, "person", "Ann Lee")]
    assert row["properties"]["draftId"] == row["clientmessageid"] and row["properties"]["files"] == "[]"
    _call(server, "update_scheduled", thread_id=GROUP, message_id=str(draft_id), text="@Bob instead")
    row = drafts.rows[str(draft_id)]
    assert row["content"] == f"{_span(0, 'Bob')} instead"
    assert _entries(row["properties"]) == [(0, BOB, "person", "Bob")]
    _call(server, "update_scheduled", thread_id=GROUP, message_id=str(draft_id), text="nobody")
    row = drafts.rows[str(draft_id)]
    assert row["content"] == "nobody" and row["properties"]["mentions"] == "[]"
    assert row["properties"]["draftId"] == row["clientmessageid"]


def test_update_message_edits_in_the_mention(settings: Settings, data: Path, monkeypatch) -> None:
    """029-AC9: the edit carries the span and the properties."""
    server, _, calls = _scheduling(settings, data, monkeypatch)
    _roster(monkeypatch)
    assert not _call(server, "update_message", thread_id=GROUP, message_id="m1", text="@Ann Lee fixed")[
        "error"
    ]
    ((verb, thread, mid, content, is_html, props),) = calls
    assert (verb, thread, mid, content, is_html) == (
        "edit",
        GROUP,
        "m1",
        f"{_span(0, 'Ann Lee')} fixed",
        True,
    )
    assert _entries(props) == [(0, ANN, "person", "Ann Lee")]


def test_send_renders_like_the_chat_page_composer(settings: Settings, data: Path, monkeypatch) -> None:
    """029-AC11: bold, a shortcode, a bare URL and a `- ` list, as the composer's full mode."""
    server, _, calls = _scheduling(settings, data, monkeypatch)
    _roster(monkeypatch)
    _call(server, "send_message", thread_id=GROUP, text="**bold** :fire: https://x.test\n- item")
    assert calls[0][2] == '<b>bold</b> 🔥 <a href="https://x.test">https://x.test</a><ul><li>item</li></ul>'


@pytest.mark.parametrize("text", ["@ann " * 51, "@Ann Lee @Bob " * 26])
def test_more_than_max_mentions_send_nothing(settings: Settings, data: Path, monkeypatch, text: str) -> None:
    """029 refusals: 51 mentions, of one name or two, refuse with no write."""
    server, _, calls = _scheduling(settings, data, monkeypatch)
    _roster(monkeypatch)
    out = _call(server, "send_message", thread_id=GROUP, text=text)
    assert out["error"] and "too many mentions" in out["text"] and calls == []


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("@x hi", "unknown mention @x (\\@ for a literal @)"),
        ("@everyone hi", "@everyone is not available in this chat"),
    ],
)
@pytest.mark.parametrize("send_at", [False, True])
def test_notes_has_nobody_to_mention_and_asks_no_roster(
    settings: Settings, data: Path, monkeypatch, text: str, error: str, send_at: bool
) -> None:
    """029-AC4, AC5: Notes to self has no roster to fetch; a mention there is refused, nothing written."""
    server, drafts, calls = _scheduling(settings, data, monkeypatch)
    asked = _roster(monkeypatch)
    args: dict[str, Any] = {"thread_id": "48:notes", "text": text} | (
        {"send_at": _in(days=1)} if send_at else {}
    )
    assert _call(server, "send_message", **args) == {"error": True, "text": error}
    assert asked == [] and calls == [] and drafts.requests == []


@pytest.mark.parametrize(
    ("tool", "extra"),
    [("send_message", {}), ("send_message", {"send_at": "days=1"}), ("update_message", {"message_id": "m1"})],
)
def test_with_the_archive_gone_one_send_fetches_the_roster_once(
    settings: Settings, tmp_path: Path, monkeypatch, tool: str, extra: dict[str, str]
) -> None:
    """029-AC1: the thread check's lookup is the roster the mentions resolve on."""
    server = _gone(settings, tmp_path, monkeypatch)
    calls, drafts = _writes(monkeypatch), _Drafts().install(monkeypatch)
    asked = _roster(monkeypatch)
    extra = {k: _in(days=1) if k == "send_at" else v for k, v in extra.items()}
    assert not _call(server, tool, thread_id=GROUP, text="@Ann Lee hi", **extra)["error"]
    assert asked == [GROUP] and len(calls) + len(drafts.rows) == 1


def test_a_refused_long_mention_answers_a_bounded_error(settings: Settings, data: Path, monkeypatch) -> None:
    """029-AC4: a 20 000-character `@word` is refused naming 200 characters of it, nothing sent."""
    server, _, calls = _scheduling(settings, data, monkeypatch)
    _roster(monkeypatch)
    out = _call(server, "send_message", thread_id=GROUP, text="@" + "z" * 20_000)
    assert (
        out == {"error": True, "text": "unknown mention @" + "z" * 200 + " (\\@ for a literal @)"}
        and calls == []
    )


# --- name forms and free labels (spec 033) ---

LEE2 = "8:orgid:boblee"


@pytest.mark.parametrize(
    ("text", "label"), [("@Lee", "Lee"), ("@ann", "Ann"), ("@Ann Lee", "Ann Lee"), ("@lee", "Lee")]
)
def test_send_mentions_by_first_last_or_full_name(
    settings: Settings, data: Path, monkeypatch, text: str, label: str
) -> None:
    """033-AC1: one Lee in the chat: each form mentions Ann Lee with the roster spelling of that form."""
    server, _, calls = _scheduling(settings, data, monkeypatch)
    _roster(monkeypatch)
    assert not _call(server, "send_message", thread_id=GROUP, text=f"{text} hi")["error"]
    assert calls[0][2] == f"{_span(0, label)} hi"
    assert _entries(calls[0][5]) == [(0, ANN, "person", label)]


@pytest.mark.parametrize("tool", ["send_message", "send_at", "update_message", "update_scheduled"])
def test_a_shared_last_name_is_refused_on_every_write_tool(
    settings: Settings, data: Path, monkeypatch, tool: str
) -> None:
    """033-AC2: two Lees: `@Lee` refuses with both full names, nothing written."""
    server, drafts, calls = _scheduling(settings, data, monkeypatch)
    _roster(monkeypatch, [*ROSTER, _member(LEE2, "Bob Lee")])
    drafts.add("p1", GROUP, int(time.time() * 1000) + 3_600_000)
    args: dict[str, Any] = {"thread_id": GROUP, "text": "@Lee hi"}
    if tool == "send_at":
        tool, args["send_at"] = "send_message", _in(days=1)
    elif tool != "send_message":
        args["message_id"] = "p1"
    assert _call(server, tool, **args) == {
        "error": True,
        "text": "ambiguous mention @Lee: Ann Lee, Bob Lee (\\@ for a literal @)",
    }
    assert calls == [] and [r for r in drafts.requests if r[0] != "GET"] == []


@pytest.mark.parametrize(
    ("text", "members", "entry"),
    [
        ("@{Ann Lee|Lee} hi", [_member(LEE2, "Bob Lee")], (0, ANN, "person", "Lee")),
        ("@{Ann Lee|the boss} hi", [], (0, ANN, "person", "the boss")),
        ("@{Lee|} hi", [], (0, ANN, "person", "Ann Lee")),
        (
            "@{John Doe | Sales|boss} hi",
            [_member("8:orgid:john", "John Doe | Sales")],
            (0, "8:orgid:john", "person", "boss"),
        ),
    ],
)
def test_a_free_label_sends_the_label_with_the_members_mri(
    settings: Settings,
    data: Path,
    monkeypatch,
    text: str,
    members: list[dict[str, str]],
    entry: tuple[Any, ...],
) -> None:
    """033-AC2, AC3: `@{Who|label}` → a span showing the label, the entry with Who's MRI and the label as
    displayName; the last `|` splits."""
    server, _, calls = _scheduling(settings, data, monkeypatch)
    _roster(monkeypatch, [*ROSTER, *members])
    assert not _call(server, "send_message", thread_id=GROUP, text=text)["error"]
    assert calls[0][2] == f"{_span(0, entry[3])} hi"
    assert _entries(calls[0][5]) == [entry]


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("@{Ann Lee} hi", "mention @{Ann Lee} has no label: write @{Who|label} (\\@ for a literal @)"),
        (
            "@{Ann Lee|\t } hi",
            f"mention label refused @{{Ann Lee|\t }}: {compose._LABEL_RULE} (\\@ for a literal @)",
        ),
        ("@{Ann Lee|a|b} hi", "unknown mention @{Ann Lee|a|b} (\\@ for a literal @)"),
        (
            "@{Ann Lee|a\tb} hi",
            f"mention label refused @{{Ann Lee|a\tb}}: {compose._LABEL_RULE} (\\@ for a literal @)",
        ),
        (
            "@{Ann Lee|a\nb}",
            f"unclosed mention @{{Ann Lee|a: write @{{Who|label}}, {compose._LABEL_RULE}"
            " (\\@ for a literal @)",
        ),
        ("@{Ann Lee|" + "x" * 201 + "}", "mention label too long (> 200 characters) (\\@ for a literal @)"),
    ],
)
def test_a_malformed_free_label_writes_nothing(
    settings: Settings, data: Path, monkeypatch, text: str, error: str
) -> None:
    """033-AC3: an empty label, one with `|`, `}` or a line break, or over MAX_NAME: refused, no write."""
    server, _, calls = _scheduling(settings, data, monkeypatch)
    _roster(monkeypatch)
    assert _call(server, "send_message", thread_id=GROUP, text=text) == {"error": True, "text": error}
    assert calls == []


def test_an_escaped_free_label_stays_literal_and_asks_no_roster(
    settings: Settings, data: Path, monkeypatch
) -> None:
    """033-AC3: `\\@{Ann Lee|x}` is sent as typed, no `\\`, no roster call, no properties."""
    server, _, calls = _scheduling(settings, data, monkeypatch)
    asked = _roster(monkeypatch)
    assert not _call(server, "send_message", thread_id=GROUP, text=r"\@{Ann Lee|x}")["error"]
    assert asked == [] and calls == [("send", GROUP, "@{Ann Lee|x}", "", True, None)]


# --- app cards (spec 037) ---


CARD_APP = "aaaaaaaa-0000-4000-8000-000000000001"
CARD_BOT = "bbbbbbbb-0000-4000-8000-000000000002"
CARD_SKYPE = "skype-secret-token"
CARD_BEARER = "x." + base64.urlsafe_b64encode(json.dumps({"oid": "me"}).encode()).decode().rstrip("=") + ".y"
_REFRESH = {"action": {"type": "Action.Execute", "verb": "refreshCard", "data": {"ticket": "T-1"}}}


def _ticket(status: str) -> dict[str, Any]:
    return {
        "type": "AdaptiveCard",
        "refresh": _REFRESH,
        "body": [
            {"type": "TextBlock", "text": "[T-1: Fix the build](https://tracker.example.test/T-1)"},
            {"type": "TextBlock", "text": "Priority: **High**"},
            {
                "type": "ColumnSet",
                "columns": [
                    {
                        "type": "Column",
                        "items": [
                            {
                                "type": "FactSet",
                                "facts": [
                                    {"title": "Status", "value": status},
                                    {"title": "Assignee", "value": "_Unassigned_"},
                                ],
                            }
                        ],
                    }
                ],
            },
            {
                "type": "ActionSet",
                "actions": [{"type": "Action.OpenUrl", "title": "Open", "url": "https://x.test"}],
            },
        ],
    }


def _carded(
    mid: str, when: str, status: str = "OPEN", users: list[str] | None = None, **props: Any
) -> dict[str, Any]:
    entry = {"appId": CARD_APP, "cardClientId": "card-1", "content": _ticket(status)}
    if users is not None:
        entry["content"]["refresh"] = {**_REFRESH, "userIds": users}
    return _msg(mid, when, properties={"cards": json.dumps([entry]), **props})


def _line(status: str) -> str:
    return f"T-1: Fix the build · Priority: High · Status: {status} · Assignee: Unassigned"


class _Bot:
    """Fake batchedDefinitions + invoke: answers `status`, after `delay` seconds."""

    def __init__(self, status: str = "DONE", delay: float = 0.0, lookup_delay: float = 0.0) -> None:
        self.status, self.delay, self.lookup_delay = status, delay, lookup_delay
        self.invokes = self.lookups = 0
        self.cancelled = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("batchedDefinitions"):
            self.lookups += 1
            await asyncio.sleep(self.lookup_delay)
            return httpx.Response(200, json=[{"id": CARD_APP, "bots": [{"id": CARD_BOT}]}])
        self.invokes += 1
        try:
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        card = _ticket(self.status)
        return httpx.Response(200, json={"statusCode": 200, "type": CR._ADAPTIVE, "value": card})


def _card_server(
    settings: Settings, data: Path, bot: _Bot | None, messages: list[dict[str, Any]], tokens: bool = True
) -> M.Server:
    store = ChatStore(data, PRIVATE)
    store.insert_page(messages)
    store.close()
    settings.contacts_host = "chat.example.test"
    server = _server(settings, data)
    transport = httpx.MockTransport(bot or _no_bot)
    server.archive.cards = CR.CardRefresher(settings, CR.CardStore(data / "cards.db"), transport=transport)
    if tokens:
        server.session.quiet_tokens = lambda timeout: (CARD_SKYPE, CARD_BEARER)  # type: ignore[method-assign]
    return server


def _no_bot(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"bot asked: {request.url.path}")


def _cards_of(result: dict[str, Any]) -> dict[str, list[str]]:
    return {m["id"]: m["cards"] for m in result["messages"]}


def test_records_carry_one_text_line_per_card(settings: Settings, data: Path) -> None:
    """037-AC8: `cards` is the card's text joined by " · ", markdown reduced, actions out; [] without a card,
    on a deleted message too; a Swift card's text comes along."""
    swift_card = {
        "attachments": [{"content": {"type": "AdaptiveCard", "body": [{"type": "TextBlock", "text": "Hi"}]}}]
    }
    b64 = base64.b64encode(json.dumps(swift_card).encode()).decode()
    messages = [
        _carded("10", "2026-07-05T09:00:00.1000000Z"),
        _carded("11", "2026-07-05T09:01:00.1000000Z", deletetime="1"),
        _msg(
            "12",
            "2026-07-05T09:02:00.1000000Z",
            messagetype="RichText/Media_Card",
            content=f'<Swift b64="{b64}"/>',
        ),
    ]
    server = _card_server(settings, data, None, messages, tokens=False)
    server.session.quiet_tokens = lambda timeout: None  # type: ignore[method-assign]
    got = _cards_of(_call(server, "read_messages", thread_id=PRIVATE))
    assert got == {"1": [], "2": [], "3": [], "4": [], "10": [_line("OPEN")], "11": [], "12": ["Hi"]}
    assert "cards" in M.message_record({}) and M.message_record({})["cards"] == []


def test_card_text_survives_hostile_shapes() -> None:
    """037-AC8: depth, node, size and type limits: a hostile card gives a bounded line, never a crash."""
    deep: dict[str, Any] = {"type": "TextBlock", "text": "too deep"}
    for _ in range(20):
        deep = {"type": "Container", "items": [deep]}
    body: list[Any] = [
        {"type": "TextBlock", "text": 42},
        {"type": "TextBlock", "text": ["x"]},
        {"type": "RichTextBlock", "inlines": ["bare", {"text": None}, {"text": "run"}]},
        {"type": "FactSet", "facts": [{"title": 1, "value": {"x": 1}}, {"name": "N", "value": "v"}]},
        {"type": "Table", "rows": [{"cells": [{"items": [{"type": "TextBlock", "text": "cell"}]}]}, "junk"]},
        {"type": ["odd"], "text": "odd kind"},
        deep,
        *({"type": "TextBlock", "text": "y" * 600} for _ in range(2000)),
    ]
    card = {"appId": CARD_APP, "cardClientId": "c", "content": {"type": "AdaptiveCard", "body": body}}
    message = {
        "properties": {"cards": json.dumps([card] + [{**card, "cardClientId": f"c{i}"} for i in range(30)])}
    }
    lines = render.cards_text(message)
    assert len(lines) == 20
    assert lines[0].startswith("run · N: v · cell · odd kind · yyy") and "too deep" not in lines[0]
    assert all(len(line) == 500 and line.endswith("…") for line in lines)
    assert render.cards_text({"properties": {"cards": "[1, null, {}]"}}) == []


def test_read_messages_refreshes_a_stale_card_and_keeps_it(settings: Settings, data: Path) -> None:
    """037-AC9, AC8: a stale eligible card is asked of its bot and the record shows the reply; within the
    interval the next call asks nothing; after a restart, the stored card shows before any request (AC3)."""
    bot = _Bot("DONE")
    server = _card_server(settings, data, bot, [_carded("10", "2026-07-05T09:00:00.1000000Z")])
    assert _cards_of(_call(server, "read_messages", thread_id=PRIVATE))["10"] == [_line("DONE")]
    assert _cards_of(_call(server, "read_messages", thread_id=PRIVATE))["10"] == [_line("DONE")]
    assert bot.invokes == 1
    restarted = _server(settings, data)
    restarted.session.quiet_tokens = lambda timeout: None  # type: ignore[method-assign]
    assert _cards_of(_call(restarted, "read_messages", thread_id=PRIVATE))["10"] == [_line("DONE")]
    found = _call(restarted, "search_messages", query="hi there", thread_id=PRIVATE, since="2026-07-01")
    assert {m["id"]: m["cards"] for m in found["messages"]}["10"] == [_line("DONE")]


def test_one_budget_for_the_whole_call(settings: Settings, data: Path, monkeypatch) -> None:
    """037-AC9, AC5: six cards, four requests at a time, each 0.4 s, 0.8 s for requests: the first four come
    back refreshed; the last two, cut at the deadline, fail as timeouts and wait the interval in this process
    only (cards.db keeps them due for the web); the call ends within its budget, nothing left in flight."""
    monkeypatch.setattr(M, "_CARDS_BUDGET", 1.0)
    monkeypatch.setattr(M, "_CARDS_GRACE", 0.2)
    bot = _Bot("DONE", delay=0.4)
    messages = [_carded(str(20 + i), f"2026-07-05T09:0{i}:00.1000000Z") for i in range(6)]
    server = _card_server(settings, data, bot, messages)
    refresher = server.archive.cards
    assert refresher is not None
    started = time.monotonic()
    with capture_logs() as logs:
        got = _cards_of(_call(server, "read_messages", thread_id=PRIVATE))
    assert time.monotonic() - started < 1.0
    assert [got[str(20 + i)] for i in range(6)] == [[_line("DONE")]] * 4 + [[_line("OPEN")]] * 2
    assert bot.invokes == 6 and bot.cancelled == 2
    assert [e["reason"] for e in logs if e["event"] == "card_refresh_failed"] == ["timeout"] * 2
    assert not refresher._inflight and not refresher._lookups
    assert CR.CardStore(data / "cards.db").load_many(PRIVATE, ["24", "25"]) == {}
    assert all(refresher._saved[(PRIVATE, m, "card-1")].retry > time.time() + 500 for m in ("24", "25"))
    bot.delay = 0.0  # the next call, on its own loop, asks none of them again
    got = _cards_of(_call(server, "read_messages", thread_id=PRIVATE))
    assert got["24"] == [_line("OPEN")] and bot.invokes == 6


def test_a_lookup_cut_by_the_deadline_is_held_here_only(settings: Settings, data: Path, monkeypatch) -> None:
    """037-AC9, AC7: a definitions reply slower than the 0.3 s deadline: the app is held for the interval in
    this process (no lookup on the next call), nothing saved to cards.db for both cards sharing the lookup;
    past the interval, the reply fast, the lookup runs again and refreshes them."""
    monkeypatch.setattr(M, "_CARDS_BUDGET", 0.4)
    monkeypatch.setattr(M, "_CARDS_GRACE", 0.1)
    bot = _Bot("DONE", lookup_delay=1.0)
    messages = [_carded("10", "2026-07-05T09:00:00.1000000Z"), _carded("11", "2026-07-05T09:01:00.1000000Z")]
    server = _card_server(settings, data, bot, messages)
    now = [time.time()]
    refresher = CR.CardRefresher(
        settings, CR.CardStore(data / "cards.db"), transport=httpx.MockTransport(bot), clock=lambda: now[0]
    )
    server.archive.cards = refresher
    started = time.monotonic()
    got = _cards_of(_call(server, "read_messages", thread_id=PRIVATE))
    assert time.monotonic() - started < 0.8
    assert got["10"] == got["11"] == [_line("OPEN")] and bot.lookups == 1 and bot.invokes == 0
    _, until, failed = refresher._bots[CARD_APP]
    assert failed is not None and failed.reason == "cut" and until == now[0] + CR.REFRESH_INTERVAL
    assert not refresher._holds and not refresher._saved
    bot.lookup_delay = 0.0
    now[0] += 60
    assert _cards_of(_call(server, "read_messages", thread_id=PRIVATE))["10"] == [_line("OPEN")]
    assert bot.lookups == 1 and bot.invokes == 0
    assert CR.CardStore(data / "cards.db").load_many(PRIVATE, ["10", "11"]) == {}
    now[0] += CR.REFRESH_INTERVAL
    got = _cards_of(_call(server, "read_messages", thread_id=PRIVATE))
    assert got["10"] == got["11"] == [_line("DONE")] and bot.lookups == 2 and bot.invokes == 2


def test_a_queued_card_is_asked_on_the_next_call(settings: Settings, data: Path, monkeypatch) -> None:
    """037-AC9, AC5: a bot that never answers: the four requests running at the deadline are kept as
    timeouts by this process; the two still queued are not, and the next call asks them, and only them."""
    monkeypatch.setattr(M, "_CARDS_BUDGET", 0.3)
    monkeypatch.setattr(M, "_CARDS_GRACE", 0.1)
    bot = _Bot("DONE", delay=30.0)
    messages = [_carded(str(20 + i), f"2026-07-05T09:0{i}:00.1000000Z") for i in range(6)]
    server = _card_server(settings, data, bot, messages)
    for asked in (4, 6, 6):
        started = time.monotonic()
        got = _cards_of(_call(server, "read_messages", thread_id=PRIVATE))
        assert time.monotonic() - started < 0.8
        assert bot.invokes == asked and all(c == [_line("OPEN")] for c in got.values() if c)
    assert server.archive.cards is not None and len(server.archive.cards._saved) == 6
    assert CR.CardStore(data / "cards.db").load_many(PRIVATE, [str(20 + i) for i in range(6)]) == {}


def test_a_spent_budget_asks_nothing(settings: Settings, data: Path, monkeypatch) -> None:
    """037-AC9: the requests' deadline already passed: stored cards, nothing asked, nothing saved (no lookup
    failure cached either), the tool still answers."""
    monkeypatch.setattr(M, "_CARDS_BUDGET", 0.3)
    monkeypatch.setattr(M, "_CARDS_GRACE", 0.5)
    bot = _Bot("DONE", delay=5.0)
    server = _card_server(settings, data, bot, [_carded("10", "2026-07-05T09:00:00.1000000Z")])
    started = time.monotonic()
    got = _call(server, "read_messages", thread_id=PRIVATE)
    assert time.monotonic() - started < 1.0
    assert not got["error"] and _cards_of(got)["10"] == [_line("OPEN")] and bot.invokes == 0
    assert server.archive.cards is not None and not server.archive.cards._bots
    assert CR.CardStore(data / "cards.db").load(PRIVATE, "10") == {}


@pytest.mark.parametrize("state", ["dead", "down"])
def test_no_tokens_shows_stored_cards_and_starts_no_sign_in(
    settings: Settings, data: Path, state: str
) -> None:
    """037-AC9: a dead or unreachable credential: stored cards, no error, no device-code flow started."""
    server = _card_server(settings, data, None, [_carded("10", "2026-07-05T09:00:00.1000000Z")], tokens=False)
    source = _Source(state)
    server.session._source = source  # type: ignore[assignment]
    got = _call(server, "read_messages", thread_id=PRIVATE)
    assert not got["error"] and _cards_of(got)["10"] == [_line("OPEN")]
    assert source.flows == []


def test_search_never_asks_and_cards_logs_hold_no_secret(settings: Settings, data: Path, capsys) -> None:
    """037-AC8: search_messages shows stored cards, asking nothing; a failed refresh logs no token or text."""
    server = _card_server(settings, data, None, [_carded("10", "2026-07-05T09:00:00.1000000Z")])
    found = _call(server, "search_messages", query="hi there", thread_id=PRIVATE, since="2026-07-01")
    assert {m["id"]: m["cards"] for m in found["messages"]}["10"] == [_line("OPEN")]
    with capture_logs() as logs:
        got = _call(server, "read_messages", thread_id=PRIVATE)  # _no_bot raises: a failed refresh
    assert _cards_of(got)["10"] == [_line("OPEN")]
    assert logs and not any(s in repr(logs) for s in (CARD_SKYPE, CARD_BEARER, "Fix the", "OPEN"))


class _Provider:
    """A RefreshingToken double: counts fetches, waits on `gate`, fails when `fail`."""

    def __init__(self, fail: bool = False, gate: threading.Event | None = None) -> None:
        self.fail, self.gate, self.calls = fail, gate, 0

    def token(self) -> str:
        self.calls += 1
        if self.gate is not None:
            self.gate.wait(5)
        if self.fail:
            raise AuthUnavailable("down")
        return CARD_SKYPE

    def bearer(self) -> str:
        return CARD_BEARER


def _provided(server: M.Server, provider: _Provider) -> _Provider:
    server.session._provider = provider  # type: ignore[assignment]
    return provider


def test_no_token_for_cards_nobody_refreshes(settings: Settings, data: Path) -> None:
    """037-AC9: a card without refresh, or one refreshed within the interval: no token is fetched."""
    plain = _carded("10", "2026-07-05T09:00:00.1000000Z")
    entry = json.loads(plain["properties"]["cards"])[0]
    del entry["content"]["refresh"]
    plain["properties"]["cards"] = json.dumps([entry])
    server = _card_server(settings, data, None, [plain], tokens=False)
    provider = _provided(server, _Provider(fail=True))
    _call(server, "read_messages", thread_id=PRIVATE)
    assert provider.calls == 0
    now = time.time()
    CR.CardStore(data / "cards.db").save(PRIVATE, "10", "card-1", _ticket("DONE"), now, now + 600)
    assert _cards_of(_call(server, "read_messages", thread_id=PRIVATE))["10"] == [_line("DONE")]
    assert provider.calls == 0


def test_a_failed_token_fetch_is_held(settings: Settings, data: Path) -> None:
    """037-AC9: a failing credential is asked once for two calls in a row; both show the stored card."""
    server = _card_server(settings, data, None, [_carded("10", "2026-07-05T09:00:00.1000000Z")], tokens=False)
    provider = _provided(server, _Provider(fail=True))
    for _ in range(2):
        assert _cards_of(_call(server, "read_messages", thread_id=PRIVATE))["10"] == [_line("OPEN")]
    assert provider.calls == 1


def test_a_slow_token_fetch_stays_in_the_budget(settings: Settings, data: Path, monkeypatch) -> None:
    """037-AC9: a token fetch that hangs cannot push the call past its budget; one fetch at a time, and the
    next call uses it once it lands."""
    monkeypatch.setattr(M, "_CARDS_BUDGET", 0.3)
    monkeypatch.setattr(M, "_CARDS_GRACE", 0.1)
    bot = _Bot("DONE")
    server = _card_server(settings, data, bot, [_carded("10", "2026-07-05T09:00:00.1000000Z")], tokens=False)
    gate = threading.Event()
    provider = _provided(server, _Provider(gate=gate))
    try:
        for _ in range(2):
            started = time.monotonic()
            assert _cards_of(_call(server, "read_messages", thread_id=PRIVATE))["10"] == [_line("OPEN")]
            assert time.monotonic() - started < 0.6
        assert provider.calls == 1 and bot.invokes == 0
    finally:
        gate.set()
    monkeypatch.setattr(M, "_CARDS_BUDGET", 2.0)
    assert _cards_of(_call(server, "read_messages", thread_id=PRIVATE))["10"] == [_line("DONE")]


def test_a_refresh_that_raises_keeps_the_stored_cards(settings: Settings, data: Path) -> None:
    """037-AC9: an unexpected error out of the refresher is logged by type and the stored card is shown."""
    server = _card_server(settings, data, None, [_carded("10", "2026-07-05T09:00:00.1000000Z")])
    refresher = server.archive.cards
    assert refresher is not None

    async def broken(*args: Any, **kw: Any) -> CR.Cards:
        raise RuntimeError(CARD_SKYPE)

    refresher.refresh = broken  # type: ignore[method-assign]
    with capture_logs() as logs:
        got = _call(server, "read_messages", thread_id=PRIVATE)
    assert not got["error"] and _cards_of(got)["10"] == [_line("OPEN")]
    failed = [e for e in logs if e["event"] == "mcp_card_refresh_failed"]
    assert failed == [
        {"event": "mcp_card_refresh_failed", "error_type": "RuntimeError", "log_level": "warning"}
    ]


def test_card_text_of_legacy_snippet_and_toggled_cards() -> None:
    """037-AC8: a MessageCard's title, text, sections and facts; a code snippet's title and code; a toggled
    TextBlock left out, as the page hides it."""
    legacy = {
        "title": "Build",
        "text": "**failed** on main",
        "sections": [
            {"activityTitle": "Pipeline 7", "text": "_stage_ test", "facts": [{"name": "By", "value": "ci"}]}
        ],
    }
    snippet = {"title": "main.py", "text": "print(1)\nprint(2)"}
    toggled = {
        "type": "AdaptiveCard",
        "body": [
            {
                "type": "TextBlock",
                "text": "Show details",
                "selectAction": {"type": "Action.ToggleVisibility"},
            },
            {"type": "TextBlock", "text": "details"},
        ],
    }
    cards = [
        {"cardClientId": "a", "content": legacy},
        {
            "cardClientId": "b",
            "contentType": "application/vnd.microsoft.card.codesnippet",
            "content": snippet,
        },
        {"cardClientId": "c", "content": toggled},
    ]
    assert render.cards_text({"properties": {"cards": json.dumps(cards)}}) == [
        "Build · failed on main · Pipeline 7 · stage test · By: ci",
        "main.py · print(1) · print(2)",
        "details",
    ]


def test_card_text_stops_reading_a_long_text_at_the_line_cap(monkeypatch) -> None:
    """037-AC8: past the line cap, the rest of a many-line text is not read."""
    calls: list[str] = []
    real = render._CardText.plain

    def spy(self: Any, text: str, md: bool = True) -> str:
        calls.append(text)
        return real(self, text, md)

    monkeypatch.setattr(render._CardText, "plain", spy)
    card = {"type": "AdaptiveCard", "body": [{"type": "TextBlock", "text": "abcdefghi\n" * 1000}]}
    (line,) = render.cards_text(
        {"properties": {"cards": json.dumps([{"cardClientId": "a", "content": card}])}}
    )
    assert len(line) == 500 and len(calls) < 60


def test_a_busy_cards_db_adds_at_most_its_lock_waits(settings: Settings, data: Path, monkeypatch) -> None:
    """037-AC9: cards.db write-locked by another process: requests stop on time, the saves still running
    at the budget's end hold the call by at most the store's two lock waits; the late cards are counted."""
    monkeypatch.setattr(M, "_CARDS_BUDGET", 1.0)
    monkeypatch.setattr(M, "_CARDS_GRACE", 0.4)
    monkeypatch.setattr(CR, "_BUSY_TIMEOUT", 0.8)
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.INFO))
    bot = _Bot("DONE", delay=0.45)
    messages = [_carded(str(30 + i), f"2026-07-05T09:0{i}:00.1000000Z") for i in range(4)]
    server = _card_server(settings, data, bot, messages)
    CR.CardStore(data / "cards.db").save("19:other@thread.v2", "1", "c", None, time.time(), time.time())
    lock = sqlite3.connect(data / "cards.db", isolation_level=None)
    try:
        lock.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        with capture_logs() as logs:
            got = _call(server, "read_messages", thread_id=PRIVATE)
        took = time.monotonic() - started
    finally:
        lock.close()
    assert not got["error"] and bot.invokes == 4
    assert 1.0 <= took < 1.0 + 2 * 0.8 + 0.4
    spent = [e for e in logs if e["event"] == "mcp_card_budget_spent"]
    assert len(spent) == 1 and spent[0]["late"] >= 1 and spent[0]["due"] == 4
    assert any(e["event"] == "card_store_write_failed" for e in logs)


def test_a_cut_request_leaves_cards_db_due_for_others(settings: Settings, data: Path, monkeypatch) -> None:
    """037-AC5: a token fetch eats the budget; the invoke cut by this call's deadline is not the bot's
    failure: cards.db keeps the card due for another process, this one does not ask again in the interval."""
    monkeypatch.setattr(M, "_CARDS_BUDGET", 0.6)
    monkeypatch.setattr(M, "_CARDS_GRACE", 0.1)
    bot = _Bot("DONE", delay=0.5)
    message = _carded("10", "2026-07-05T09:00:00.1000000Z")
    server = _card_server(settings, data, bot, [message], tokens=False)

    def slow_tokens(timeout: float) -> tuple[str, str]:
        time.sleep(max(0.0, timeout - 0.15))
        return CARD_SKYPE, CARD_BEARER

    server.session.quiet_tokens = slow_tokens  # type: ignore[method-assign]
    assert _cards_of(_call(server, "read_messages", thread_id=PRIVATE))["10"] == [_line("OPEN")]
    assert bot.invokes == 1 and bot.cancelled == 1
    other = CR.CardRefresher(settings, CR.CardStore(data / "cards.db"))
    assert other.due(PRIVATE, message, ME, other.store.load(PRIVATE, "10"))
    server.session.quiet_tokens = lambda timeout: (CARD_SKYPE, CARD_BEARER)  # type: ignore[method-assign]
    _call(server, "read_messages", thread_id=PRIVATE)
    assert bot.invokes == 1


def test_a_card_for_me_is_refreshed(settings: Settings, data: Path) -> None:
    """037-AC4, AC9: `refresh.userIds` lists the session's own MRI: the card is asked and refreshed."""
    bot = _Bot("DONE")
    server = _card_server(
        settings, data, bot, [_carded("10", "2026-07-05T09:00:00.1000000Z", users=[OTHER, ME])]
    )
    assert _cards_of(_call(server, "read_messages", thread_id=PRIVATE))["10"] == [_line("DONE")]
    assert bot.invokes == 1


def test_a_card_for_someone_else_is_never_asked(settings: Settings, data: Path) -> None:
    """037-AC4, AC9: `refresh.userIds` lists only another user: the bot is never asked. The token is fetched
    (once, then cached by the provider): who I am comes with it."""
    bot = _Bot("DONE")
    server = _card_server(
        settings, data, bot, [_carded("10", "2026-07-05T09:00:00.1000000Z", users=[OTHER])], tokens=False
    )
    provider = _provided(server, _Provider())
    for _ in range(2):
        assert _cards_of(_call(server, "read_messages", thread_id=PRIVATE))["10"] == [_line("OPEN")]
    assert bot.invokes == 0 and bot.lookups == 0 and provider.calls == 2


def test_044_follows_read_from_a_data_dir_without_an_archive(settings: Settings, tmp_path: Path) -> None:
    """`miniteams follow` alone writes no index.db: its calls are still listed and read, recordings []."""
    from miniteams import follow as F

    data = tmp_path / "followonly"
    _followed(data, CALL, "20260702T110000Z", MEETING, 2, join="ok")
    server = _server(settings, data)
    listing = _call(server, "read_transcript", thread_id=MEETING)
    assert listing["source"] == "follow" and listing["recordings"] == []
    assert [(f["call"], f["lines"], f["live"]) for f in listing["follows"]] == [(CALL, 2, False)]
    fd = F.take_lock(
        F.lock_path(settings, CALL)
    )  # live: the lock in the config dir, as the follower holds it
    assert fd is not None
    try:
        page = _call(server, "read_transcript", thread_id=MEETING, call=CALL)
    finally:
        os.close(fd)
    assert page["source"] == "follow" and page["total"] == 2 and page["live"]
    recording = _call(server, "read_transcript", thread_id=MEETING, message_id="r1")
    assert recording["error"] and "unavailable" in recording["text"]  # recordings need the index
    assert sorted(p.name for p in data.iterdir()) == ["follow"]  # nothing created


def test_044_a_hung_archive_is_no_follow_only_dir(settings: Settings, followed: Path) -> None:
    """Only a missing index means a follow-only dir: a hung or broken one stays an unavailable archive."""
    server = _server(settings, followed)

    def broken() -> None:
        raise OSError("stale file handle")

    server.archive._probe = broken
    out = _call(server, "read_transcript", thread_id=MEETING)
    assert out["error"] and "unavailable" in out["text"]


def test_044_live_needs_settings_for_the_lock_dir(followed: Path) -> None:
    assert M.Archive(followed)._live(CALL) is False
