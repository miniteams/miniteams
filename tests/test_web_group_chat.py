"""WebSocket verb tests for group chat management on Board (spec 048)."""

import asyncio
import json
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import test_web_chat
from conftest import board_socket

from miniteams import web as W
from miniteams.config import Settings
from miniteams.directory import Directory

GROUP_ID = "19:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa@thread.v2"
NEW_GROUP_ID = "19:dddddddddddddddddddddddddddddddd@thread.v2"
SOURCE_ID = "19:meeting_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb@thread.v2"
ONE_TO_ONE_ID = "19:00000000-0000-0000-0000-000000000001_00000000-0000-0000-0000-000000000002@unq.gbl.spaces"

ME_MRI = "8:orgid:00000000-0000-0000-0000-000000000001"
ALICE_MRI = "8:orgid:00000000-0000-0000-0000-000000000002"
BOB_MRI = "8:orgid:00000000-0000-0000-0000-000000000003"
CLARA_MRI = "8:orgid:00000000-0000-0000-0000-000000000004"
BOT_MRI = "28:00000000-0000-0000-0000-000000000099"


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


async def _recv_matching(ws: Any, predicate: Any, limit: int = 12) -> dict[str, Any]:
    for _ in range(limit):
        frame = json.loads(await asyncio.wait_for(ws.recv(), 3))
        if predicate(frame):
            return dict(frame)
    raise AssertionError("matching frame not received")


async def test_ws_people_search_roster_create_add_remove_rename(
    settings: Settings, directory: Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """048-AC9/AC10: WS verbs search people, import roster, create/rename/add/remove and push updates."""
    directory.note_name(ME_MRI, "Me User")
    directory.note_name(ALICE_MRI, "Alice Martin")
    directory.note_name(BOB_MRI, "Bob Chen")
    directory.note_name(CLARA_MRI, "Clara Diaz")

    state: dict[str, dict[str, Any]] = {
        GROUP_ID: {
            "topic": "Team Alpha",
            "members": [
                {"mri": ME_MRI, "name": "Me User", "role": "Admin"},
                {"mri": ALICE_MRI, "name": "Alice Martin", "role": "User"},
            ],
            "picture": None,
            "created_at": None,
        },
        SOURCE_ID: {
            "topic": "Weekly Sync",
            "members": [
                {"mri": ME_MRI, "name": "Me User", "role": "User"},
                {"mri": BOB_MRI, "name": "Bob Chen", "role": "User"},
                {"mri": BOT_MRI, "name": "Helper Bot", "role": "User"},
            ],
            "picture": None,
            "created_at": None,
        },
        NEW_GROUP_ID: {
            "topic": "Launch",
            "members": [
                {"mri": ME_MRI, "name": "Me User", "role": "Admin"},
                {"mri": BOB_MRI, "name": "Bob Chen", "role": "Admin"},
            ],
            "picture": None,
            "created_at": None,
        },
    }

    async def fake_fetch(self: Directory, tid: str) -> dict[str, Any] | None:
        info = state.get(tid)
        return None if info is None else {**info, "members": [dict(m) for m in info["members"]]}

    monkeypatch.setattr(Directory, "_fetch_thread", fake_fetch)

    rows = {
        GROUP_ID: {
            "id": GROUP_ID,
            "label": "Team Alpha · 2p",
            "last_activity": "2026-12-17T10:00:00Z",
            "last_id": "10",
            "read_id": "10",
            "sender": "Alice Martin",
            "text": "hi",
            "unread": False,
        }
    }
    board = W.Board(rows, directory, me=ME_MRI, substrate_token=lambda: None)
    board.link = "up"

    async with test_web_chat._served(board, settings) as host:
        async with board_socket(host, board.secret, chat=True) as ws:
            # 1. follow returns kind="group"
            await ws.send(json.dumps({"follow": GROUP_ID}))
            followed = await _recv_matching(ws, lambda f: f.get("follow") == GROUP_ID)
            assert followed["ok"] is True
            assert followed["kind"] == "group"

            # 2. people_search falls back to names.db when substrate_token is None
            await ws.send(json.dumps({"people_search": "Clara"}))
            searched = await _recv_matching(ws, lambda f: f.get("people_search") == "Clara")
            assert [p["mri"] for p in searched["items"]] == [CLARA_MRI]

            # 3. chat_roster returns human members only (excludes BOT_MRI)
            await ws.send(json.dumps({"chat_roster": SOURCE_ID}))
            imported = await _recv_matching(ws, lambda f: f.get("chat_roster") == SOURCE_ID)
            assert [m["mri"] for m in imported["members"]] == [ME_MRI, BOB_MRI]
            assert imported["members"][0]["me"] is True

            # 4. chat_create creates thread and registers board row immediately
            with patch(
                "miniteams.group_chat._CLIENT.post",
                return_value=_resp(
                    "POST",
                    "https://h/v1/threads",
                    201,
                    headers={"Location": f"https://h/v1/threads/{NEW_GROUP_ID}"},
                ),
            ):
                await ws.send(json.dumps({"chat_create": {"topic": "Launch", "members": [BOB_MRI]}}))
                created = await _recv_matching(ws, lambda f: "chat_create" in f)
            assert created["ok"] is True
            assert created["thread_id"] == NEW_GROUP_ID
            assert NEW_GROUP_ID in board.rows

            # 5. chat_rename updates topic, board row, and pushes chat_label to followers
            state[GROUP_ID]["topic"] = "Team Beta"
            with patch("miniteams.group_chat._CLIENT.put", return_value=_resp("PUT", "https://h", 200, {})):
                await ws.send(json.dumps({"chat_rename": GROUP_ID, "topic": "Team Beta"}))
                renamed = await _recv_matching(ws, lambda f: f.get("chat_rename") == GROUP_ID)
            assert renamed["ok"] is True
            assert board.rows[GROUP_ID]["label"] == "Team Beta · 2p"

            # 6. chat_add_members adds Clara and skips Alice
            roster_json = {
                "members": [
                    {"userLink": f"https://h/{ME_MRI}", "friendlyName": "Me User"},
                    {"userLink": f"https://h/{ALICE_MRI}", "friendlyName": "Alice Martin"},
                ]
            }
            state[GROUP_ID]["members"].append({"mri": CLARA_MRI, "name": "Clara Diaz", "role": "User"})
            with (
                patch(
                    "miniteams.group_chat._CLIENT.get",
                    return_value=_resp("GET", "https://h", 200, roster_json),
                ),
                patch("miniteams.group_chat._CLIENT.post", return_value=_resp("POST", "https://h", 201)),
            ):
                await ws.send(
                    json.dumps(
                        {
                            "chat_add_members": GROUP_ID,
                            "members": [ALICE_MRI, CLARA_MRI],
                            "history": "all",
                        }
                    )
                )
                added = await _recv_matching(ws, lambda f: f.get("chat_add_members") == GROUP_ID)
            assert added["ok"] is True
            assert added["added"] == [CLARA_MRI]
            assert added["skipped"] == [ALICE_MRI]

            # 7. chat_remove_member removes Clara
            state[GROUP_ID]["members"] = [m for m in state[GROUP_ID]["members"] if m["mri"] != CLARA_MRI]
            with patch("miniteams.group_chat._CLIENT.delete", return_value=_resp("DELETE", "https://h", 200)):
                await ws.send(json.dumps({"chat_remove_member": GROUP_ID, "mri": CLARA_MRI}))
                removed = await _recv_matching(ws, lambda f: f.get("chat_remove_member") == GROUP_ID)
            assert removed["ok"] is True
            assert removed["mri"] == CLARA_MRI

            # 8. Non-group target is refused cleanly
            await ws.send(json.dumps({"chat_rename": ONE_TO_ONE_ID, "topic": "Bad"}))
            refused = await _recv_matching(ws, lambda f: f.get("chat_rename") == ONE_TO_ONE_ID)
            assert refused["ok"] is False
            assert "only private group chats" in refused["error"]


async def test_ws_regression_fixes_h3_m1_m3_m4(
    settings: Settings, directory: Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regressions: refresh failure (H3), Board.replace typing (M1), self flag (M3), MRI check (M4)."""
    directory.note_name(ME_MRI, "Me User")
    directory.note_name(BOB_MRI, "Bob Chen")

    async def fail_fetch(self: Directory, tid: str) -> dict[str, Any] | None:
        return None

    monkeypatch.setattr(Directory, "_fetch_thread", fail_fetch)

    rows = {
        GROUP_ID: {
            "id": GROUP_ID,
            "label": "Team Alpha · 2p",
            "last_activity": "2026-12-17T10:00:00Z",
            "last_id": "10",
            "read_id": "10",
            "sender": "Bob Chen",
            "text": "hi",
            "unread": False,
        }
    }
    board = W.Board(rows, directory, me=ME_MRI, substrate_token=lambda: None)
    board.link = "up"

    async with test_web_chat._served(board, settings) as host:
        async with board_socket(host, board.secret, chat=True) as ws:
            # M3: people_search marks self with me=True
            await ws.send(json.dumps({"people_search": "Me User"}))
            found = await _recv_matching(ws, lambda f: f.get("people_search") == "Me User")
            assert found["items"][0]["mri"] == ME_MRI
            assert found["items"][0]["me"] is True

            # M4: chat_add_members rejects malformed MRIs cleanly before filter_roster
            await ws.send(
                json.dumps({"chat_add_members": GROUP_ID, "members": ["8:bad space"], "history": "all"})
            )
            bad = await _recv_matching(ws, lambda f: f.get("chat_add_members") == GROUP_ID)
            assert bad["ok"] is False
            assert "invalid" in bad["error"].lower()

            # H3: transient _fetch_thread failure during rename keeps the new topic (and preserves " · Np")
            with patch("miniteams.group_chat._CLIENT.put", return_value=_resp("PUT", "https://h", 200, {})):
                await ws.send(json.dumps({"chat_rename": GROUP_ID, "topic": "Fallback Topic"}))
                renamed = await _recv_matching(ws, lambda f: f.get("chat_rename") == GROUP_ID)
            assert renamed["ok"] is True
            assert renamed["label"] == "Fallback Topic · 2p"
            assert board.rows[GROUP_ID]["label"] == "Fallback Topic · 2p"

            # M1: chat_create registers a complete row with typing=[], surviving Board.replace()
            with patch(
                "miniteams.group_chat._CLIENT.post",
                return_value=_resp(
                    "POST",
                    "https://h/v1/threads",
                    201,
                    headers={"Location": f"https://h/v1/threads/{NEW_GROUP_ID}"},
                ),
            ):
                await ws.send(json.dumps({"chat_create": {"topic": "Fresh", "members": [BOB_MRI]}}))
                created = await _recv_matching(ws, lambda f: "chat_create" in f)
            assert created["ok"] is True
            assert board.rows[NEW_GROUP_ID]["typing"] == []
            # Board.replace() must not KeyError on a newly created row
            board.replace(dict(rows))
            assert GROUP_ID in board.rows
