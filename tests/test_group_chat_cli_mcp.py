"""CLI and MCP tests for group chat creation, roster management, and people search (spec 048)."""

import base64
import io
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from miniteams import cli
from miniteams import mcp as M
from miniteams.config import Settings
from miniteams.group_chat import SHARE_ALL_HISTORY, SHARE_NO_HISTORY

GROUP_ID = "19:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa@thread.v2"
SOURCE_ID = "19:meeting_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb@thread.v2"
ONE_TO_ONE_ID = "19:00000000-0000-0000-0000-000000000001_00000000-0000-0000-0000-000000000002@unq.gbl.spaces"

ME_OID = "00000000-0000-0000-0000-000000000001"
ME_MRI = f"8:orgid:{ME_OID}"
ALICE_MRI = "8:orgid:00000000-0000-0000-0000-000000000002"
BOB_MRI = "8:orgid:00000000-0000-0000-0000-000000000003"
CLARA_MRI = "8:orgid:00000000-0000-0000-0000-000000000004"
BOT_MRI = "28:00000000-0000-0000-0000-000000000099"


def _fake_jwt(oid: str = ME_OID) -> str:
    head = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps({"oid": oid}).encode()).decode().rstrip("=")
    return f"{head}.{body}.sig"


def _resp(
    method: str,
    url: str,
    status: int = 200,
    json_body: Any = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    req = httpx.Request(method, url)
    if json_body is None:
        return httpx.Response(status, headers=headers or {}, request=req)
    return httpx.Response(status, json=json_body, headers=headers or {}, request=req)


@pytest.fixture(autouse=True)
def _quiet_cli_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "setup_logging", lambda level: None)
    from miniteams import auth

    class _NoAccount:
        def get_accounts(self) -> list[Any]:
            return []

    monkeypatch.setattr(auth, "_app", lambda *a, **k: _NoAccount())


def _call_mcp(server: M.Server, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    raw = server.handle(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            }
        )
    )
    assert raw is not None
    return raw


def _mcp_server(settings: Settings, tmp_path: Path, *, read_only: bool = False) -> M.Server:
    srv = M.Server(
        settings, tmp_path / "data", read_only=read_only, stdin=io.StringIO(), stdout=io.StringIO()
    )
    srv.session.tokens = lambda: ("sk-tok", _fake_jwt())  # type: ignore[method-assign]
    srv.session.mri = lambda: ME_MRI  # type: ignore[method-assign]
    srv.session.display_name = lambda: "Me User"  # type: ignore[method-assign]
    srv.session.substrate_token = lambda: "sub-tok"  # type: ignore[method-assign]
    return srv


# --- CLI tests (048-AC7) ---


def test_cli_people_search_json_and_text(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """048-AC7: miniteams people searches via Substrate + names.db in JSON and text modes."""
    monkeypatch.setattr(cli, "_cli_substrate_token", lambda s: "sub-tok")
    sub_body = {
        "Groups": [
            {
                "Suggestions": [
                    {
                        "MRI": ALICE_MRI,
                        "DisplayName": "Alice Martin",
                        "UserPrincipalName": "alice@example.test",
                        "JobTitle": "Staff",
                    }
                ]
            }
        ]
    }
    with patch("miniteams.group_chat._CLIENT.post", return_value=_resp("POST", "https://sub", 200, sub_body)):
        rc = cli.main(["people", "Alice", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert len(out) == 1 and out[0]["mri"] == ALICE_MRI

    with patch("miniteams.group_chat._CLIENT.post", return_value=_resp("POST", "https://sub", 200, sub_body)):
        rc = cli.main(["people", "Alice"])
    assert rc == 0
    text_out = capsys.readouterr().out
    assert "Alice Martin" in text_out and "<alice@example.test>" in text_out


def test_cli_chat_create_dry_run_and_from_chat(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """048-AC7: chat create supports --from-chat, --exclude, --topic, --message, --dry-run, --json."""
    monkeypatch.setattr(cli, "_ensure_skype_token", lambda s: ({"access_token": _fake_jwt()}, "sk-tok"))
    monkeypatch.setattr(cli, "_cli_substrate_token", lambda s: "sub-tok")

    source_roster = {
        "members": [
            {"userLink": f"https://h/{ME_MRI}", "friendlyName": "Me User"},
            {"userLink": f"https://h/{ALICE_MRI}", "friendlyName": "Alice Martin"},
            {"userLink": f"https://h/{BOB_MRI}", "friendlyName": "Bob Chen"},
            {"userLink": f"https://h/{BOT_MRI}", "friendlyName": "Helper Bot"},
        ]
    }
    with (
        patch("miniteams.group_chat._CLIENT.get", return_value=_resp("GET", "https://h", 200, source_roster)),
        patch("miniteams.group_chat._CLIENT.post") as post_mock,
    ):
        rc = cli.main(
            [
                "chat",
                "create",
                "--from-chat",
                SOURCE_ID,
                "--exclude",
                "Bob",
                "--topic",
                "Launch",
                "--dry-run",
                "--json",
            ]
        )
    assert rc == 0
    post_mock.assert_not_called()
    plan = json.loads(capsys.readouterr().out)
    assert plan["dry_run"] is True
    assert [m["mri"] for m in plan["members"]] == [ALICE_MRI]
    assert [m["mri"] for m in plan["excluded"]] == [BOB_MRI]

    # Real create with first message.
    posted: list[tuple[str, Any]] = []

    def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        posted.append((url, kwargs["json"]))
        if url.endswith("/v1/threads"):
            return _resp("POST", url, 201, headers={"Location": f"https://h/v1/threads/{GROUP_ID}"})
        return _resp("POST", url, 201, {})

    with (
        patch("miniteams.group_chat._CLIENT.get", return_value=_resp("GET", "https://h", 200, source_roster)),
        patch("miniteams.group_chat._CLIENT.post", side_effect=fake_post),
    ):
        rc = cli.main(
            [
                "chat",
                "create",
                "--from-chat",
                SOURCE_ID,
                "--exclude",
                "Bob",
                "--topic",
                "Launch",
                "--message",
                "Hello team",
                "--json",
            ]
        )
    assert rc == 0
    res = json.loads(capsys.readouterr().out)
    assert res["thread_id"] == GROUP_ID
    assert posted[0][1]["properties"]["topic"] == "Launch"
    assert posted[1][1]["content"] == "Hello team"


def test_cli_chat_add_remove_rename_and_errors(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """048-AC7: chat add/remove/rename work end-to-end and reject invalid targets/args with non-zero rc."""
    monkeypatch.setattr(cli, "_ensure_skype_token", lambda s: ({"access_token": _fake_jwt()}, "sk-tok"))
    monkeypatch.setattr(cli, "_cli_substrate_token", lambda s: "sub-tok")

    # Non-group target fails before auth.
    assert cli.main(["chat", "rename", ONE_TO_ONE_ID, "Nope"]) == 2
    assert cli.main(["chat", "add", ONE_TO_ONE_ID, ALICE_MRI]) == 2
    assert cli.main(["chat", "remove", ONE_TO_ONE_ID, ALICE_MRI]) == 2
    assert cli.main(["chat", "create"]) == 2
    assert cli.main(["chat", "add", GROUP_ID]) == 2
    assert cli.main(["chat", "add", GROUP_ID, ALICE_MRI, "--history", "bogus"]) == 2
    assert cli.main(["chat", "add", GROUP_ID, ALICE_MRI, "--history", ""]) == 2
    assert cli.main(["chat", "remove", GROUP_ID, "   "]) == 2
    assert cli.main(["chat", "create", "--from-chat", ".."]) == 2
    assert cli.main(["chat", "add", GROUP_ID, "--from-chat", ".."]) == 2
    capsys.readouterr()

    # Add --dry-run and --history 7d.
    target_roster = {"members": [{"userLink": f"https://h/{ME_MRI}", "friendlyName": "Me User"}]}
    with (
        patch("miniteams.group_chat._CLIENT.get", return_value=_resp("GET", "https://h", 200, target_roster)),
        patch("miniteams.group_chat._CLIENT.post") as dry_post,
    ):
        rc_dry = cli.main(["chat", "add", GROUP_ID, ALICE_MRI, "--history", "7d", "--dry-run", "--json"])
    assert rc_dry == 0
    dry_post.assert_not_called()
    dry_plan = json.loads(capsys.readouterr().out)
    assert dry_plan["dry_run"] is True and dry_plan["history"] == "7d"
    source_roster = {
        "members": [
            {"userLink": f"https://h/{ME_MRI}", "friendlyName": "Me User"},
            {"userLink": f"https://h/{ALICE_MRI}", "friendlyName": "Alice Martin"},
            {"userLink": f"https://h/{BOB_MRI}", "friendlyName": "Bob Chen"},
        ]
    }
    sent_add: dict[str, Any] = {}

    def fake_add_post(url: str, **kwargs: Any) -> httpx.Response:
        sent_add["json"] = kwargs["json"]
        return _resp("POST", url, 201)

    with (
        patch(
            "miniteams.group_chat._CLIENT.get",
            side_effect=[
                _resp("GET", "https://h", 200, target_roster),
                _resp("GET", "https://h", 200, source_roster),
            ],
        ),
        patch("miniteams.group_chat._CLIENT.post", side_effect=fake_add_post),
    ):
        rc = cli.main(["chat", "add", GROUP_ID, "--from-chat", SOURCE_ID, "--history", "none", "--json"])
    assert rc == 0
    added = json.loads(capsys.readouterr().out)
    assert [m["mri"] for m in added["added"]] == [ALICE_MRI, BOB_MRI]
    assert [m["mri"] for m in added["skipped_existing"]] == [ME_MRI]
    assert added["history"] == "none"
    assert sent_add["json"]["members"][0]["shareHistoryTime"] == SHARE_NO_HISTORY

    # Remove by target roster name (no Substrate call needed when unique in roster) and 'me'.
    with (
        patch("miniteams.group_chat._CLIENT.get", return_value=_resp("GET", "https://h", 200, source_roster)),
        patch("miniteams.group_chat._CLIENT.delete", return_value=_resp("DELETE", "https://h", 200)) as del_m,
    ):
        rc = cli.main(["chat", "remove", GROUP_ID, "Alice", "--json"])
        assert rc == 0
        rem = json.loads(capsys.readouterr().out)
        assert rem["removed"]["mri"] == ALICE_MRI

        rc2 = cli.main(["chat", "remove", GROUP_ID, "me", "--json"])
        assert rc2 == 0
        rem2 = json.loads(capsys.readouterr().out)
        assert rem2["removed"]["mri"] == ME_MRI
        assert del_m.call_count == 2

    # Rename.
    with patch("miniteams.group_chat._CLIENT.put", return_value=_resp("PUT", "https://h", 200, {})) as put_m:
        rc = cli.main(["chat", "rename", GROUP_ID, "Renamed Chat", "--json"])
    assert rc == 0
    put_m.assert_called_once()
    assert json.loads(capsys.readouterr().out) == {"thread_id": GROUP_ID, "topic": "Renamed Chat"}


# --- MCP tests (048-AC8) ---


def test_mcp_read_only_hides_and_refuses_group_chat_writes(settings: Settings, tmp_path: Path) -> None:
    """048-AC8: --read-only exposes search_people but hides/refuses the 4 write tools."""
    srv = _mcp_server(settings, tmp_path, read_only=True)
    listed = srv.handle(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}))
    assert listed is not None
    names = {t["name"] for t in listed["result"]["tools"]}
    assert "search_people" in names
    for write_tool in ("create_chat", "add_chat_members", "remove_chat_member", "rename_chat"):
        assert write_tool not in names
        err = _call_mcp(srv, write_tool, {})
        assert err["error"]["code"] == -32602


def test_mcp_group_chat_tools_end_to_end_and_cache_invalidation(settings: Settings, tmp_path: Path) -> None:
    """048-AC8: search_people, create_chat, add_chat_members, remove_chat_member, rename_chat + forget()."""
    srv = _mcp_server(settings, tmp_path)
    directory = srv.archive.directory()
    assert directory is not None

    # Pre-populate thread cache so we can verify invalidation.
    directory._threads[GROUP_ID] = (0.0, {"topic": "Old", "members": [], "picture": None, "created_at": None})

    sub_body = {
        "Groups": [
            {
                "Suggestions": [
                    {
                        "MRI": CLARA_MRI,
                        "DisplayName": "Clara Diaz",
                        "UserPrincipalName": "clara@example.test",
                    }
                ]
            }
        ]
    }
    with patch("miniteams.group_chat._CLIENT.post", return_value=_resp("POST", "https://sub", 200, sub_body)):
        res = _call_mcp(srv, "search_people", {"query": "Clara", "limit": 5})
    data = json.loads(res["result"]["content"][0]["text"])
    assert data["people"][0]["mri"] == CLARA_MRI

    # Array validation rejects non-string items cleanly with JSON-RPC -32602.
    bad_arr = _call_mcp(srv, "create_chat", {"members": [123]})
    assert bad_arr["error"]["code"] == -32602

    # create_chat with from_chat + exclude.
    source_roster = {
        "members": [
            {"userLink": f"https://h/{ME_MRI}", "friendlyName": "Me User"},
            {"userLink": f"https://h/{ALICE_MRI}", "friendlyName": "Alice Martin"},
            {"userLink": f"https://h/{BOB_MRI}", "friendlyName": "Bob Chen"},
        ]
    }
    with (
        patch("miniteams.group_chat._CLIENT.get", return_value=_resp("GET", "https://h", 200, source_roster)),
        patch(
            "miniteams.group_chat._CLIENT.post",
            return_value=_resp(
                "POST", "https://h", 201, headers={"Location": f"https://h/v1/threads/{GROUP_ID}"}
            ),
        ),
    ):
        created = _call_mcp(
            srv, "create_chat", {"from_chat": SOURCE_ID, "exclude": ["Bob"], "topic": "Ops Room"}
        )
    assert "isError" not in created["result"]
    created_data = json.loads(created["result"]["content"][0]["text"])
    assert created_data["thread_id"] == GROUP_ID
    assert [m["mri"] for m in created_data["members"]] == [ALICE_MRI]
    assert GROUP_ID not in directory._threads  # cache invalidated

    # add_chat_members defaults to history="all" (shareHistoryTime=0) and invalidates cache.
    directory._threads[GROUP_ID] = (
        0.0,
        {"topic": "Ops Room", "members": [], "picture": None, "created_at": None},
    )
    target_roster = {"members": [{"userLink": f"https://h/{ALICE_MRI}", "friendlyName": "Alice Martin"}]}
    add_payload: dict[str, Any] = {}

    def fake_add(url: str, **kwargs: Any) -> httpx.Response:
        if "suggestions" in url:
            return _resp("POST", url, 200, sub_body)
        add_payload["json"] = kwargs["json"]
        return _resp("POST", url, 201)

    with (
        patch("miniteams.group_chat._CLIENT.get", return_value=_resp("GET", "https://h", 200, target_roster)),
        patch("miniteams.group_chat._CLIENT.post", side_effect=fake_add),
    ):
        added = _call_mcp(srv, "add_chat_members", {"thread_id": GROUP_ID, "members": ["Clara", ALICE_MRI]})
    assert "isError" not in added["result"]
    added_data = json.loads(added["result"]["content"][0]["text"])
    assert [m["mri"] for m in added_data["added"]] == [CLARA_MRI]
    assert [m["mri"] for m in added_data["skipped_existing"]] == [ALICE_MRI]
    assert added_data["history"] == "all"
    assert add_payload["json"]["members"][0]["shareHistoryTime"] == SHARE_ALL_HISTORY
    assert GROUP_ID not in directory._threads

    # rename_chat invalidates cache and refuses non-group chats.
    directory._threads[GROUP_ID] = (
        0.0,
        {"topic": "Ops Room", "members": [], "picture": None, "created_at": None},
    )
    with patch("miniteams.group_chat._CLIENT.put", return_value=_resp("PUT", "https://h", 200, {})):
        renamed = _call_mcp(srv, "rename_chat", {"thread_id": GROUP_ID, "topic": "Ops Room v2"})
    assert json.loads(renamed["result"]["content"][0]["text"]) == {
        "thread_id": GROUP_ID,
        "topic": "Ops Room v2",
    }
    assert GROUP_ID not in directory._threads

    bad_rename = _call_mcp(srv, "rename_chat", {"thread_id": ONE_TO_ONE_ID, "topic": "Nope"})
    assert bad_rename["result"]["isError"] is True

    # remove_chat_member removes target and invalidates cache.
    directory._threads[GROUP_ID] = (
        0.0,
        {"topic": "Ops Room v2", "members": [], "picture": None, "created_at": None},
    )
    with (
        patch("miniteams.group_chat._CLIENT.get", return_value=_resp("GET", "https://h", 200, target_roster)),
        patch("miniteams.group_chat._CLIENT.delete", return_value=_resp("DELETE", "https://h", 200)),
    ):
        removed = _call_mcp(srv, "remove_chat_member", {"thread_id": GROUP_ID, "member": "Alice"})
    assert json.loads(removed["result"]["content"][0]["text"])["removed"]["mri"] == ALICE_MRI
    assert GROUP_ID not in directory._threads


def test_mcp_phase2_edge_cases_and_guards(settings: Settings, tmp_path: Path) -> None:
    """048-AC8: pre-auth validation, non-member removal refusal, note_sent, days history, error masking."""
    srv = _mcp_server(settings, tmp_path)
    called_tokens = False

    def fail_tokens() -> tuple[str, str]:
        nonlocal called_tokens
        called_tokens = True
        return ("sk-tok", _fake_jwt())

    srv.session.tokens = fail_tokens  # type: ignore[method-assign]
    assert _call_mcp(srv, "remove_chat_member", {"thread_id": GROUP_ID, "member": "   "})["result"]["isError"]
    assert _call_mcp(srv, "create_chat", {"from_chat": ".."})["result"]["isError"]
    assert _call_mcp(srv, "add_chat_members", {"thread_id": GROUP_ID, "from_chat": ".."})["result"]["isError"]
    assert called_tokens is False

    # Restore tokens for runtime checks.
    srv.session.tokens = lambda: ("sk-tok", _fake_jwt())  # type: ignore[method-assign]

    # Non-member resolved via directory is refused BEFORE DELETE.
    target_roster = {"members": [{"userLink": f"https://h/{ALICE_MRI}", "friendlyName": "Alice Martin"}]}
    clara_sub = {"Groups": [{"Suggestions": [{"MRI": CLARA_MRI, "DisplayName": "Clara Diaz"}]}]}
    with (
        patch("miniteams.group_chat._CLIENT.get", return_value=_resp("GET", "https://h", 200, target_roster)),
        patch("miniteams.group_chat._CLIENT.post", return_value=_resp("POST", "https://sub", 200, clara_sub)),
        patch("miniteams.group_chat._CLIENT.delete") as del_mock,
    ):
        not_member = _call_mcp(srv, "remove_chat_member", {"thread_id": GROUP_ID, "member": "Clara"})
    assert not_member["result"]["isError"] is True
    assert "not a member" in not_member["result"]["content"][0]["text"]
    del_mock.assert_not_called()

    # create_chat with first message records clientmessageid via note_sent.
    def fake_create_with_msg(url: str, **kwargs: Any) -> httpx.Response:
        if url.endswith("/v1/threads"):
            return _resp("POST", url, 201, headers={"Location": f"https://h/v1/threads/{GROUP_ID}"})
        return _resp("POST", url, 201, {})

    from miniteams.watch import load_sent_ids

    with patch("miniteams.group_chat._CLIENT.post", side_effect=fake_create_with_msg):
        res = _call_mcp(srv, "create_chat", {"members": [ALICE_MRI], "message": "Hi there"})
    assert "isError" not in res["result"]
    assert len(load_sent_ids(settings)) == 1

    # add_chat_members with history="days" + history_days sets positive epoch ms cutoff.
    sent_days: dict[str, Any] = {}

    def fake_add_days(url: str, **kwargs: Any) -> httpx.Response:
        sent_days["json"] = kwargs["json"]
        return _resp("POST", url, 201)

    with (
        patch("miniteams.group_chat._CLIENT.get", return_value=_resp("GET", "https://h", 200, target_roster)),
        patch("miniteams.group_chat._CLIENT.post", side_effect=fake_add_days),
    ):
        res_days = _call_mcp(
            srv,
            "add_chat_members",
            {"thread_id": GROUP_ID, "members": [BOB_MRI], "history": "days", "history_days": 5},
        )
    assert json.loads(res_days["result"]["content"][0]["text"])["history"] == "5d"
    assert sent_days["json"]["members"][0]["shareHistoryTime"] > 0

    # HTTP error from Teams masks URL via failure().
    with patch(
        "miniteams.group_chat._CLIENT.put",
        return_value=_resp("PUT", "https://secret-host.internal/v1/threads/x", 500),
    ):
        err_res = _call_mcp(srv, "rename_chat", {"thread_id": GROUP_ID, "topic": "Boom"})
    assert err_res["result"]["isError"] is True
    assert "secret-host.internal" not in err_res["result"]["content"][0]["text"]
    assert "500" in err_res["result"]["content"][0]["text"]
