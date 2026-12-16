"""Ignore member removed switch in widget and split chat ⚙ menus (spec 047, phase 2).

Run: `uv run --with playwright pytest tests/test_browser_member_removed.py`.
"""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

import browser_helpers
import pytest
import test_web_chat
from browser_helpers import Pages, until
from test_web_chat import ME, _at, _served

from miniteams import archive_store as AS
from miniteams import web as W
from miniteams.config import Settings

pytestmark = [pytest.mark.browser, pytest.mark.parametrize("pages", ["chromium", "firefox"], indirect=True)]
pages = browser_helpers.pages
quiet_directory = test_web_chat.quiet_directory

BUMPED = "19:bumped@thread.v2"
ACTIVE = "19:active@thread.v2"
DEL = "ThreadActivity/DeleteMember"
SW = 'input[data-k="pref.ignore_member_removed"]'
ORDER = "[...document.querySelectorAll('#rows > li[data-id]')].map(li => li.dataset.id)"


def _seed_archive(data_dir: Path) -> None:
    conv_bumped = {
        "id": BUMPED,
        "properties": {"consumptionhorizon": "100;100;0"},
        "lastMessage": {
            "id": "500",
            "composetime": _at(50),
            "messagetype": DEL,
            "content": "<deletemember><target>8:orgid:gone</target></deletemember>",
        },
    }
    conv_active = {
        "id": ACTIVE,
        "properties": {"consumptionhorizon": "200;200;0"},
        "lastMessage": {
            "id": "200",
            "composetime": _at(30),
            "messagetype": "RichText/Html",
            "content": "<p>active chat</p>",
            "imdisplayname": "Alice",
        },
    }
    idx = AS.Index(data_dir)
    idx.upsert_chat(BUMPED, label="Old Bumped", topic="Old Bumped", raw=conv_bumped)
    idx.upsert_chat(ACTIVE, label="Active Chat", topic="Active Chat", raw=conv_active)
    idx.close()

    store_b = AS.ChatStore(data_dir, BUMPED)
    store_b.insert_page(
        [
            {
                "id": "100",
                "composetime": _at(10),
                "messagetype": "RichText/Html",
                "content": "<p>old real</p>",
                "imdisplayname": "Bob",
            },
            {"id": "500", "composetime": _at(50), "messagetype": DEL, "content": ""},
        ]
    )
    store_b.close()

    store_a = AS.ChatStore(data_dir, ACTIVE)
    store_a.insert_page(
        [
            {
                "id": "200",
                "composetime": _at(30),
                "messagetype": "RichText/Html",
                "content": "<p>active chat</p>",
                "imdisplayname": "Alice",
            }
        ]
    )
    store_a.close()


@pytest.fixture
async def live_board(
    settings: Settings,
    quiet_directory: Any,
    tmp_path: Path,
    pages: Pages,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[W.Board, Path, Pages]]:
    data_dir = tmp_path / "data"
    _seed_archive(data_dir)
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
    board.link = "up"
    async with _served(board, settings) as host:
        pages.serve(host, board)
        yield board, prefs_path, pages
        await pages.close()


async def test_ignore_member_removed_switch_in_widget_split_and_hidden_in_list(
    live_board: tuple[W.Board, Path, Pages],
) -> None:
    """047-AC9: switch in widget and split chat syncs via server and is absent in list mode."""
    board, prefs_path, pages = live_board

    widget = await pages.open("/")
    await until(widget, "window.__frames.some(f => 'rows' in f)")
    assert await widget.evaluate(ORDER) == [BUMPED, ACTIVE]

    split = await pages.open(f"/chat/{quote(ACTIVE, safe='')}?chatnav=split")
    await until(split, "window.__frames.some(f => 'rows' in f)")
    assert await split.evaluate(ORDER) == [BUMPED, ACTIVE]

    # Open ⚙ on both widget and split chat: switch starts unchecked on both.
    await widget.click("#gear")
    await split.click("#gear")
    assert await widget.locator(SW).is_checked() is False
    assert await split.locator(SW).is_checked() is False

    # Toggle ON in widget: persists prefs.json, sinks BUMPED below ACTIVE on both views, syncs split switch.
    await widget.locator(SW).click()
    await until(widget, f"JSON.stringify({ORDER}) === JSON.stringify([{ACTIVE!r}, {BUMPED!r}])")
    await until(split, f"JSON.stringify({ORDER}) === JSON.stringify([{ACTIVE!r}, {BUMPED!r}])")
    assert await widget.locator(SW).is_checked() is True
    assert await split.locator(SW).is_checked() is True
    assert json.loads(prefs_path.read_text()) == {"ignore_member_removed": True}

    # Toggle OFF in split chat: restores BUMPED to the top on both views and syncs widget switch.
    await split.locator(SW).click()
    await until(widget, f"JSON.stringify({ORDER}) === JSON.stringify([{BUMPED!r}, {ACTIVE!r}])")
    await until(split, f"JSON.stringify({ORDER}) === JSON.stringify([{BUMPED!r}, {ACTIVE!r}])")
    assert await widget.locator(SW).is_checked() is False
    assert await split.locator(SW).is_checked() is False
    assert json.loads(prefs_path.read_text()) == {"ignore_member_removed": False}

    # List mode chat page has no chat list and must not show the switch.
    plain = await pages.open(f"/chat/{quote(ACTIVE, safe='')}?chatnav=list")
    await until(plain, "window.__frames.some(f => 'history' in f)")
    await plain.click("#gear")
    assert await plain.locator(SW).count() == 0
