"""Browser tests for New chat dialog and in-chat group management (spec 048, AC9 & AC10).

Run: `PLAYWRIGHT_BROWSERS_PATH=$HOME/.cache/ms-playwright uv run --with playwright==1.65.0 \
      pytest -p no:cacheprovider tests/test_browser_group_chat.py`.
"""

import threading
from typing import Any
from unittest.mock import patch

import browser_helpers
import httpx
import pytest
import test_web_chat
from browser_helpers import Pages, until

from miniteams import web as W
from miniteams.config import Settings
from miniteams.directory import Directory

pytestmark = pytest.mark.browser
pages = browser_helpers.pages
quiet_directory = test_web_chat.quiet_directory
BOTH = pytest.mark.parametrize("pages", ["chromium", "firefox"], indirect=True)

GROUP_ID = "19:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa@thread.v2"
NEW_ID = "19:dddddddddddddddddddddddddddddddd@thread.v2"
DM_ID = "19:00000000-0000-0000-0000-000000000001_00000000-0000-0000-0000-000000000002@unq.gbl.spaces"
MEETING_ID = "19:meeting_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb@thread.v2"

ME_MRI = "8:orgid:00000000-0000-0000-0000-000000000001"
ALICE_MRI = "8:orgid:00000000-0000-0000-0000-000000000002"
BOB_MRI = "8:orgid:00000000-0000-0000-0000-000000000003"
CLARA_MRI = "8:orgid:00000000-0000-0000-0000-000000000004"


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


def _setup_board(
    settings: Settings, directory: Directory, monkeypatch: pytest.MonkeyPatch
) -> tuple[W.Board, dict[str, dict[str, Any]]]:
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
        MEETING_ID: {
            "topic": "Weekly Sync",
            "members": [
                {"mri": ME_MRI, "name": "Me User", "role": "User"},
                {"mri": BOB_MRI, "name": "Bob Chen", "role": "User"},
                {"mri": CLARA_MRI, "name": "Clara Diaz", "role": "User"},
            ],
            "picture": None,
            "created_at": None,
        },
        DM_ID: {
            "topic": None,
            "members": [
                {"mri": ME_MRI, "name": "Me User", "role": "User"},
                {"mri": ALICE_MRI, "name": "Alice Martin", "role": "User"},
            ],
            "picture": None,
            "created_at": None,
        },
        NEW_ID: {
            "topic": "Project Launch",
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
    monkeypatch.setattr("miniteams.chat_verbs.fetch_history", lambda *a, **k: [])

    rows = {
        GROUP_ID: {
            "id": GROUP_ID,
            "label": "Team Alpha · 2p",
            "last_activity": "2026-12-17T10:00:00Z",
            "last_id": "10",
            "read_id": "10",
            "sender": "Alice Martin",
            "text": "hello",
            "unread": False,
        },
        MEETING_ID: {
            "id": MEETING_ID,
            "label": "Weekly Sync · 3p",
            "last_activity": "2026-12-17T09:00:00Z",
            "last_id": "9",
            "read_id": "9",
            "sender": "Bob Chen",
            "text": "notes",
            "unread": False,
        },
        DM_ID: {
            "id": DM_ID,
            "label": "Alice Martin",
            "last_activity": "2026-12-17T08:00:00Z",
            "last_id": "8",
            "read_id": "8",
            "sender": "Alice Martin",
            "text": "dm",
            "unread": False,
        },
    }
    board = W.Board(rows, directory, me=ME_MRI, substrate_token=lambda: None)
    board.link = "up"
    return board, state


@BOTH
async def test_new_chat_dialog_from_widget_and_split_chat_with_import(
    pages: Pages, settings: Settings, directory: Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """048-AC9: + opens New group chat in widget & split chat with search, import, chip removal, create."""
    board, _state = _setup_board(settings, directory, monkeypatch)
    created_bodies: list[dict[str, Any]] = []

    def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        created_bodies.append(kwargs["json"])
        if url.endswith("/v1/threads"):
            return _resp("POST", url, 201, headers={"Location": f"https://h/v1/threads/{NEW_ID}"})
        return _resp("POST", url, 201, {})

    async with test_web_chat._served(board, settings) as host:
        pages.serve(host, board)

        # 1. Widget page has + button and opens New group chat dialog.
        wpage = await pages.open("/?nav=chat", viewport={"width": 600, "height": 700})
        await wpage.wait_for_selector("#newchat")
        await wpage.click("#newchat")
        await wpage.wait_for_selector("#newchat-dlg[open]")
        assert await wpage.locator("#newchat-dlg button[type=submit]").is_disabled()
        await wpage.click("#newchat-dlg .ncfoot button.ncsub")
        await until(wpage, "!document.getElementById('newchat-dlg').open")

        # 2. Split chat: import Weekly Sync members, drop Clara chip, create chat -> switches to it.
        page = await pages.open(f"/chat/{GROUP_ID}?chatnav=split", viewport={"width": 1100, "height": 700})
        await page.wait_for_selector("#side #newchat")
        await until(page, "document.querySelectorAll('#rows > li').length >= 3")
        await page.click("#side #newchat")
        await page.wait_for_selector("#newchat-dlg[open]")
        await page.fill("#nc-topic", "Project Launch")
        await page.click("#newchat-dlg button:has-text('Import from chat')")
        await page.wait_for_selector("#newchat-dlg .ncimp-list button:has-text('Weekly Sync')")
        await page.click("#newchat-dlg .ncimp-list button:has-text('Weekly Sync')")
        await until(page, "document.querySelectorAll('#newchat-dlg .ncchip').length === 2")
        # Drop Clara Diaz chip before creating.
        await page.click("#newchat-dlg .ncchip button[aria-label='Remove Clara Diaz']")
        await until(page, "document.querySelectorAll('#newchat-dlg .ncchip').length === 1")
        await page.fill("#nc-msg", "Kickoff!")

        with patch("miniteams.group_chat._CLIENT.post", side_effect=fake_post):
            await page.click("#newchat-dlg button[type=submit]")
            await until(page, "!document.getElementById('newchat-dlg').open")
            await until(page, "document.getElementById('label').textContent === 'Project Launch'")

        assert created_bodies[0]["properties"]["topic"] == "Project Launch"
        assert [m["id"] for m in created_bodies[0]["members"]] == [ME_MRI, BOB_MRI]
        assert created_bodies[1]["content"] == "Kickoff!"
        await pages.close()


@BOTH
async def test_group_chat_rename_add_remove_and_hidden_on_non_groups(
    pages: Pages, settings: Settings, directory: Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """048-AC10: group chat rename, add (history selector), remove (confirm); hidden on DM/meeting."""
    board, state = _setup_board(settings, directory, monkeypatch)
    add_payloads: list[dict[str, Any]] = []

    def fake_add(url: str, **kwargs: Any) -> httpx.Response:
        add_payloads.append(kwargs["json"])
        return _resp("POST", url, 201)

    roster_json = {
        "members": [
            {"userLink": f"https://h/{ME_MRI}", "friendlyName": "Me User"},
            {"userLink": f"https://h/{ALICE_MRI}", "friendlyName": "Alice Martin"},
        ]
    }

    async with test_web_chat._served(board, settings) as host:
        pages.serve(host, board)
        page = await pages.open(f"/chat/{GROUP_ID}?chatnav=split", viewport={"width": 1100, "height": 700})
        await until(page, "document.getElementById('label').textContent === 'Team Alpha'")
        await page.wait_for_selector("#rename-btn:not([hidden])")

        # 1. Inline rename updates header and board row live.
        state[GROUP_ID]["topic"] = "Team Renamed"
        with patch("miniteams.group_chat._CLIENT.put", return_value=_resp("PUT", "https://h", 200, {})):
            await page.click("#rename-btn")
            await page.fill("#rename-input", "Team Renamed")
            await page.press("#rename-input", "Enter")
            await until(page, "document.getElementById('label').textContent === 'Team Renamed'")

        # 2. Members popover: Add Clara via search with default All history (0).
        await page.click("#members")
        await page.wait_for_selector("#mpop:not([hidden])")
        await page.click("#mpop button:has-text('+ Add people')")
        await page.fill("#mpop .ncpick input[type=search]", "Clara")
        await page.wait_for_selector("#mpop .ncres button.ncitem")
        await page.click("#mpop .ncres button.ncitem")
        await until(page, "document.querySelectorAll('#mpop .ncchip').length === 1")
        assert await page.locator("#mpop .mhist select").input_value() == "all"

        state[GROUP_ID]["members"].append({"mri": CLARA_MRI, "name": "Clara Diaz", "role": "User"})
        with (
            patch(
                "miniteams.group_chat._CLIENT.get", return_value=_resp("GET", "https://h", 200, roster_json)
            ),
            patch("miniteams.group_chat._CLIENT.post", side_effect=fake_add),
        ):
            await page.click("#mpop .madd-foot button.ncgo")
            await until(page, "document.getElementById('members').textContent === '3 members'")
        assert add_payloads[0]["members"][0]["shareHistoryTime"] == 0

        # 3. Remove Clara with inline confirmation and history note.
        await page.click("#mpop button[aria-label='Remove Clara Diaz']")
        await page.wait_for_selector("#mpop .mconf")
        assert "Past shared history stays readable" in await page.locator("#mpop .mconf").inner_text()
        state[GROUP_ID]["members"] = [m for m in state[GROUP_ID]["members"] if m["mri"] != CLARA_MRI]
        with patch("miniteams.group_chat._CLIENT.delete", return_value=_resp("DELETE", "https://h", 200)):
            await page.click("#mpop .mconf button.mdanger")
            await until(page, "document.getElementById('members').textContent === '2 members'")

        # 4. Switch to DM and Meeting: rename & member management controls must be hidden.
        await page.click(f"#rows li[data-id='{DM_ID}'] .name")
        await until(page, "document.getElementById('label').textContent === 'Alice Martin'")
        assert await page.locator("#rename-btn").is_hidden()

        await page.click(f"#rows li[data-id='{MEETING_ID}'] .name")
        await until(page, "document.getElementById('label').textContent === 'Weekly Sync'")
        assert await page.locator("#rename-btn").is_hidden()
        await page.click("#members")
        await page.wait_for_selector("#mpop:not([hidden])")
        assert await page.locator("#mpop .mrm").count() == 0
        assert await page.locator("#mpop button:has-text('+ Add people')").count() == 0

        await pages.close()


@BOTH
async def test_group_chat_list_mode_import_history_modes_and_switch_reset(
    pages: Pages, settings: Settings, directory: Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regressions: List mode import (H1), mBusy reset (H2), widget browser open (H4), history/leave (L4)."""
    board, state = _setup_board(settings, directory, monkeypatch)
    # Add a second group chat for H2 switch-mid-flight and unnamed-group on-demand roster check (C1).
    GROUP2_ID = "19:cccccccccccccccccccccccccccccccc@thread.v2"
    state[GROUP2_ID] = {
        "topic": None,
        "members": [
            {"mri": ME_MRI, "name": "Me User", "role": "Admin"},
            {"mri": ALICE_MRI, "name": "Alice Martin", "role": "User"},
        ],
        "picture": None,
        "created_at": None,
    }
    board.rows[GROUP2_ID] = {
        "id": GROUP2_ID,
        "label": "Alice Martin, Me User",  # no " · Np" suffix -> tests C1 on-demand roster fetch
        "last_activity": "2026-12-17T07:00:00Z",
        "last_id": "7",
        "read_id": "7",
        "sender": "Alice Martin",
        "text": "unnamed",
        "unread": False,
        "typing": [],
    }

    opened: list[tuple[str, str]] = []
    board.browser = ["fake-browser"]

    async def fake_open(
        self: W.Board,
        thread_id: str,
        target: Any = "app",
        ws: Any = None,
        msg_id: str = "",
    ) -> bool:
        opened.append((thread_id, str(target)))
        return True

    monkeypatch.setattr(W.Board, "open_row", fake_open)

    add_payloads: list[dict[str, Any]] = []
    add_gate = threading.Event()
    add_gate.set()

    def fake_add(url: str, **kwargs: Any) -> httpx.Response:
        add_gate.wait(timeout=5)
        add_payloads.append(kwargs["json"])
        return _resp("POST", url, 201)

    roster_json = {
        "members": [
            {"userLink": f"https://h/{ME_MRI}", "friendlyName": "Me User"},
            {"userLink": f"https://h/{ALICE_MRI}", "friendlyName": "Alice Martin"},
        ]
    }

    async with test_web_chat._served(board, settings) as host:
        pages.serve(host, board)

        # H4: Creating a chat from widget `/` when --browser is configured uses the `open` verb.
        wpage = await pages.open("/", viewport={"width": 600, "height": 700})
        await wpage.wait_for_selector("#newchat")
        await wpage.click("#newchat")
        await wpage.wait_for_selector("#newchat-dlg[open]")
        await wpage.fill("#nc-topic", "Browser Chat")
        await wpage.fill("#newchat-dlg .ncpick input[type=search]", "Bob")
        await wpage.wait_for_selector("#newchat-dlg .ncres button.ncitem")
        await wpage.click("#newchat-dlg .ncres button.ncitem")
        with patch(
            "miniteams.group_chat._CLIENT.post",
            return_value=_resp(
                "POST", "https://h/v1/threads", 201, headers={"Location": f"https://h/v1/threads/{NEW_ID}"}
            ),
        ):
            await wpage.click("#newchat-dlg button[type=submit]")
            await until(wpage, "!document.getElementById('newchat-dlg').open")
        assert opened == [(NEW_ID, "chat")]

        # H1 + L4: List mode (/chat/<GROUP_ID>, no ?chatnav=split) loads board on demand for Import from chat,
        # supports Last N days & No history, and supports self Leave.
        lpage = await pages.open(f"/chat/{GROUP_ID}", viewport={"width": 900, "height": 700})
        await until(lpage, "document.getElementById('label').textContent === 'Team Alpha'")
        await lpage.click("#members")
        await lpage.wait_for_selector("#mpop:not([hidden])")
        await lpage.click("#mpop button:has-text('+ Add people')")
        await lpage.click("#mpop button:has-text('Import from chat')")
        await lpage.wait_for_selector("#mpop .ncimp-list button:has-text('Weekly Sync')")
        await lpage.click("#mpop .ncimp-list button:has-text('Weekly Sync')")
        await until(lpage, "document.querySelectorAll('#mpop .ncchip').length === 2")
        # Select "Last N days" -> 5 days -> positive epoch ms shareHistoryTime
        await lpage.select_option("#mpop .mhist select", "days")
        await lpage.fill("#mpop .mhist input[type=number]", "5")
        state[GROUP_ID]["members"].extend(
            [
                {"mri": BOB_MRI, "name": "Bob Chen", "role": "User"},
                {"mri": CLARA_MRI, "name": "Clara Diaz", "role": "User"},
            ]
        )
        with (
            patch(
                "miniteams.group_chat._CLIENT.get", return_value=_resp("GET", "https://h", 200, roster_json)
            ),
            patch("miniteams.group_chat._CLIENT.post", side_effect=fake_add),
        ):
            await lpage.click("#mpop .madd-foot button.ncgo")
            await until(lpage, "document.getElementById('members').textContent === '4 members'")
        assert add_payloads[0]["members"][0]["shareHistoryTime"] > 0

        # Self leave confirmation shows "Leave" and removes self
        await lpage.click("#mpop button[aria-label='Leave group chat']")
        await lpage.wait_for_selector("#mpop .mconf button.mdanger:has-text('Leave')")
        with patch("miniteams.group_chat._CLIENT.delete", return_value=_resp("DELETE", "https://h", 200)):
            await lpage.click("#mpop .mconf button.mdanger")
            await until(lpage, "document.getElementById('mpop').hidden")

        # C1 + H2: Open unnamed GROUP2_ID (loads roster on demand), start an Add with No history (-1)
        # while blocked in flight, switch to NEW_ID (GROUP_ID was left above), verify mBusy was reset.
        upage = await pages.open(f"/chat/{GROUP2_ID}?chatnav=split", viewport={"width": 1100, "height": 700})
        await until(upage, "document.getElementById('members').hidden === false")
        await upage.click("#members")
        await upage.wait_for_selector("#mpop ul li")
        await upage.click("#mpop button:has-text('+ Add people')")
        await upage.fill("#mpop .ncpick input[type=search]", "Clara")
        await upage.wait_for_selector("#mpop .ncres button.ncitem")
        await upage.click("#mpop .ncres button.ncitem")
        await upage.select_option("#mpop .mhist select", "none")
        add_gate.clear()
        with (
            patch(
                "miniteams.group_chat._CLIENT.get", return_value=_resp("GET", "https://h", 200, roster_json)
            ),
            patch("miniteams.group_chat._CLIENT.post", side_effect=fake_add),
        ):
            # Trigger Add while blocked (mBusy becomes true), then immediately switch away to NEW_ID
            await upage.click("#mpop .madd-foot button.ncgo")
            await until(
                upage, "document.querySelector('#mpop .madd-foot button.ncgo')?.textContent === 'Adding…'"
            )
            await upage.click(f"#rows li[data-id='{NEW_ID}'] .name")
            await until(upage, "document.getElementById('label').textContent === 'Project Launch'")
            # Unblock old in-flight add and verify NEW_ID's Add button is NOT stuck disabled
            add_gate.set()
            await upage.click("#members")
            await upage.wait_for_selector("#mpop button:has-text('+ Add people')")
            await upage.click("#mpop button:has-text('+ Add people')")
            await upage.fill("#mpop .ncpick input[type=search]", "Clara")
            await upage.wait_for_selector("#mpop .ncres button.ncitem")
            await upage.click("#mpop .ncres button.ncitem")
            assert not await upage.locator("#mpop .madd-foot button.ncgo").is_disabled()
            # Ensure the unblocked add thread finishes before exiting patch context
            for _ in range(50):
                if len(add_payloads) >= 2:
                    break
                await upage.wait_for_timeout(20)
        assert add_payloads[-1]["members"][0]["shareHistoryTime"] == -1

        await pages.close()
