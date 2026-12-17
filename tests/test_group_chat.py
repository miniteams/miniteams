"""Tests for native group chat creation, roster management, renaming, and people search (spec 048)."""

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from miniteams.auth import TokenSource
from miniteams.config import Settings
from miniteams.directory import Directory
from miniteams.group_chat import (
    MAX_TOPIC_LEN,
    SHARE_ALL_HISTORY,
    SHARE_NO_HISTORY,
    SUBSTRATE_SUGGESTIONS_URL,
    add_members,
    create_group_chat,
    fetch_thread_roster,
    filter_roster,
    parse_history,
    parse_thread_ref,
    remove_member,
    rename_chat,
    require_group_chat,
    resolve_person,
    search_people,
)
from miniteams.names_store import LIVE, NameStore, now_ms

GROUP_ID = "19:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa@thread.v2"
ONE_TO_ONE_ID = "19:00000000-0000-0000-0000-000000000001_00000000-0000-0000-0000-000000000002@unq.gbl.spaces"
MEETING_ID = "19:meeting_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb@thread.v2"
CHANNEL_ID = "19:cccccccccccccccccccccccccccccccc@thread.tacv2"

ME_MRI = "8:orgid:00000000-0000-0000-0000-000000000001"
ALICE_MRI = "8:orgid:00000000-0000-0000-0000-000000000002"
BOB_MRI = "8:orgid:00000000-0000-0000-0000-000000000003"
CLARA_MRI = "8:orgid:00000000-0000-0000-0000-000000000004"
BOT_MRI = "28:00000000-0000-0000-0000-000000000099"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        tenant_id="11111111-1111-1111-1111-111111111111",
        contacts_host="emea.ng.msg.teams.microsoft.com",
        config_dir=tmp_path / "cfg",
        cache_dir=tmp_path / "cache",
    )


def _response(
    method: str,
    url: str,
    status: int = 200,
    json_body: Any = None,
    headers: dict[str, str] | None = None,
    text: str | None = None,
) -> httpx.Response:
    req = httpx.Request(method, url)
    if text is not None:
        return httpx.Response(status, text=text, headers=headers or {}, request=req)
    if json_body is None:
        return httpx.Response(status, headers=headers or {}, request=req)
    return httpx.Response(status, json=json_body, headers=headers or {}, request=req)


def test_substrate_token_requests_foci_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """048-AC1: TokenSource.substrate_token redeems https://substrate.office.com/.default silently."""
    from miniteams import auth as auth_mod

    settings = _settings(tmp_path)
    monkeypatch.setattr(auth_mod, "_app", lambda *a, **k: MagicMock())
    ts = TokenSource(settings)
    with patch.object(ts, "_silent_scope", return_value="sub-tok") as silent:
        assert ts.substrate_token() == "sub-tok"
    silent.assert_called_once_with("https://substrate.office.com/.default")


def test_search_people_substrate_merges_local_and_notes_names(tmp_path: Path) -> None:
    """048-AC1: Substrate search returns people, notes (mri, name) into names.db, merges local hits."""
    settings = _settings(tmp_path)
    store = NameStore(settings.config_dir / "names.db")
    try:
        store.put(
            [
                (CLARA_MRI, "Élodie Martin", LIVE, "roster", now_ms()),
                (ALICE_MRI, "Alice Old", LIVE, "roster", 1),
                (BOT_MRI, "Martin Bot", LIVE, "roster", now_ms()),
            ]
        )
    finally:
        store.close()

    payload = {
        "Groups": [
            {
                "Type": "People",
                "Suggestions": [
                    {
                        "MRI": ALICE_MRI,
                        "DisplayName": "Alice Martin",
                        "UserPrincipalName": "alice.martin@example.test",
                        "JobTitle": "Engineer",
                    },
                    {"MRI": BOT_MRI, "DisplayName": "Ignore Bot"},
                ],
            }
        ]
    }
    captured: dict[str, Any] = {}

    def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        captured["url"] = url
        captured["headers"] = kwargs["headers"]
        captured["json"] = kwargs["json"]
        return _response("POST", url, 200, payload)

    with patch("miniteams.group_chat._CLIENT.post", side_effect=fake_post):
        hits = search_people(settings, "martin", substrate_token="sub-tok", limit=10)

    assert captured["url"] == SUBSTRATE_SUGGESTIONS_URL
    assert captured["headers"]["Authorization"] == "Bearer sub-tok"
    assert [h["mri"] for h in hits] == [ALICE_MRI, CLARA_MRI]
    assert hits[0]["source"] == "directory"
    assert hits[0]["email"] == "alice.martin@example.test"
    assert hits[0]["job_title"] == "Engineer"
    assert hits[1]["source"] == "local"
    assert hits[1]["name"] == "Élodie Martin"

    reopened = NameStore(settings.config_dir / "names.db")
    try:
        assert reopened.get([ALICE_MRI])[ALICE_MRI].name == "Alice Martin"
    finally:
        reopened.close()

    # Combining-mark-only query folds to empty and does not dump the entire local store.
    assert search_people(settings, "\u0301", substrate_token=None) == []


def test_search_people_falls_back_to_local_on_substrate_error(tmp_path: Path) -> None:
    """048-AC1: Substrate failure falls back cleanly to local names.db matches."""
    settings = _settings(tmp_path)
    directory = Directory(settings)
    directory.note_name(CLARA_MRI, "Élodie Laurent")

    with patch("miniteams.group_chat._CLIENT.post", side_effect=httpx.ConnectError("down")):
        hits = search_people(settings, "elodie", substrate_token="sub-tok", directory=directory)

    assert len(hits) == 1
    assert hits[0]["mri"] == CLARA_MRI
    assert hits[0]["name"] == "Élodie Laurent"
    assert hits[0]["source"] == "local"


def test_directory_list_named_preserves_rank_invariant(tmp_path: Path) -> None:
    """048-AC1: Directory.list_named never lets stale lower-rank memory overwrite fresher LIVE names.db."""
    settings = _settings(tmp_path)
    directory = Directory(settings)
    directory.note_declared(ALICE_MRI, "Stale Declared Name", 1000)

    # Another process writes a LIVE name into names.db.
    store = NameStore(settings.config_dir / "names.db")
    try:
        store.put([(ALICE_MRI, "Fresh Live Name", LIVE, "profile", now_ms())])
    finally:
        store.close()

    assert dict(directory.list_named())[ALICE_MRI] == "Fresh Live Name"
    assert directory.known_name(ALICE_MRI) == "Fresh Live Name"


def test_resolve_person_mri_exact_guest_alias_and_ambiguity(tmp_path: Path) -> None:
    """048-AC2: raw 8: MRI passes through; guest EmailAddresses disambiguate; 0/>1 hits fail cleanly."""
    settings = _settings(tmp_path)
    directory = Directory(settings)
    directory.note_name(ALICE_MRI, "Alice Martin")

    with patch("miniteams.group_chat._CLIENT.post") as post:
        direct = resolve_person(settings, ALICE_MRI, substrate_token="sub-tok", directory=directory)
    post.assert_not_called()
    assert direct["mri"] == ALICE_MRI
    assert direct["name"] == "Alice Martin"

    # Control chars in MRI are rejected, never treated as a valid raw MRI.
    with (
        patch(
            "miniteams.group_chat._CLIENT.post",
            return_value=_response("POST", SUBSTRATE_SUGGESTIONS_URL, 200, {"Groups": []}),
        ),
        pytest.raises(ValueError, match="no person matching"),
    ):
        resolve_person(settings, "8:orgid:abc\x00def", substrate_token="sub-tok", directory=directory)

    ambiguous = {
        "Groups": [
            {
                "Suggestions": [
                    {
                        "MRI": ALICE_MRI,
                        "DisplayName": "Alice Martin",
                        "UserPrincipalName": "alice_partner.test#EXT#@tenant.example.test",
                        "EmailAddresses": ["alice@partner.test", "alias@partner.test"],
                    },
                    {
                        "MRI": BOB_MRI,
                        "DisplayName": "Bob Martin",
                        "UserPrincipalName": "bob@example.test",
                    },
                ]
            }
        ]
    }
    with patch(
        "miniteams.group_chat._CLIENT.post",
        return_value=_response("POST", SUBSTRATE_SUGGESTIONS_URL, 200, ambiguous),
    ):
        with pytest.raises(ValueError, match="ambiguous person") as exc_info:
            resolve_person(settings, "Martin", substrate_token="sub-tok", directory=directory)
        assert "Alice Martin" in str(exc_info.value)
        assert "Bob Martin" in str(exc_info.value)

        # Guest alias in EmailAddresses disambiguates even when UPN is #EXT#, and prefers non-#EXT# display.
        guest = resolve_person(settings, "alias@partner.test", substrate_token="sub-tok", directory=directory)
        assert guest["mri"] == ALICE_MRI
        assert guest["email"] == "alice@partner.test"

        exact_name = resolve_person(settings, "Alice Martin", substrate_token="sub-tok", directory=directory)
        assert exact_name["mri"] == ALICE_MRI

    # Single substring hit resolves unambiguously.
    single = {
        "Groups": [{"Suggestions": [{"MRI": CLARA_MRI, "DisplayName": "Clara Diaz"}]}],
    }
    with patch(
        "miniteams.group_chat._CLIENT.post",
        return_value=_response("POST", SUBSTRATE_SUGGESTIONS_URL, 200, single),
    ):
        one = resolve_person(settings, "Clar", substrate_token="sub-tok", directory=directory)
        assert one["mri"] == CLARA_MRI

    with (
        patch(
            "miniteams.group_chat._CLIENT.post",
            return_value=_response("POST", SUBSTRATE_SUGGESTIONS_URL, 200, {"Groups": []}),
        ),
        pytest.raises(ValueError, match="no person matching"),
    ):
        resolve_person(settings, "Nobody Here", substrate_token="sub-tok", directory=directory)


def test_create_group_chat_payload_first_message_and_guards(tmp_path: Path) -> None:
    """048-AC3: POST /v1/threads includes creator, deduplicates, sets topic, sends optional first message."""
    settings = _settings(tmp_path)
    sent: list[tuple[str, Any]] = []

    def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        sent.append((url, kwargs["json"]))
        if url.endswith("/v1/threads"):
            return _response(
                "POST",
                url,
                201,
                headers={
                    "Location": f"https://emea.ng.msg.teams.microsoft.com/v1/threads/{GROUP_ID}/?foo=bar"
                },
            )
        return _response("POST", url, 201, {})

    with patch("miniteams.group_chat._CLIENT.post", side_effect=fake_post):
        tid = create_group_chat(
            settings,
            "sk-tok",
            ME_MRI,
            [ME_MRI, ALICE_MRI, BOB_MRI, ALICE_MRI],
            topic="  Launch\nPrep  ",
            message="Welcome team",
            display_name="Me User",
        )

    assert tid == GROUP_ID
    assert sent[0][0] == "https://emea.ng.msg.teams.microsoft.com/v1/threads"
    assert sent[0][1] == {
        "members": [
            {"id": ME_MRI, "role": "Admin"},
            {"id": ALICE_MRI, "role": "Admin"},
            {"id": BOB_MRI, "role": "Admin"},
        ],
        "properties": {"threadType": "chat", "chatFilesIndexId": "2", "topic": "Launch Prep"},
    }
    assert sent[1][0].endswith("/messages")
    assert sent[1][1]["content"] == "Welcome team"
    assert sent[1][1]["imdisplayname"] == "Me User"

    # Without topic or message: omits topic property and sends no message.
    sent.clear()
    with patch("miniteams.group_chat._CLIENT.post", side_effect=fake_post):
        create_group_chat(settings, "sk-tok", ME_MRI, [ALICE_MRI])
    assert len(sent) == 1
    assert "topic" not in sent[0][1]["properties"]

    # Over-length first message is rejected before creating a thread.
    with (
        patch("miniteams.group_chat._CLIENT.post") as post,
        pytest.raises(ValueError, match="too long"),
    ):
        create_group_chat(settings, "sk-tok", ME_MRI, [ALICE_MRI], message="a" * 30_000)
    post.assert_not_called()

    with pytest.raises(ValueError, match="at least one other member"):
        create_group_chat(settings, "sk-tok", ME_MRI, [ME_MRI])

    with pytest.raises(ValueError, match="invalid person MRI"):
        create_group_chat(settings, "sk-tok", ME_MRI, [BOT_MRI])

    with pytest.raises(ValueError, match="invalid person MRI"):
        create_group_chat(settings, "sk-tok", ME_MRI, ["8:orgid:bad\x00mri"])

    with pytest.raises(ValueError, match=str(MAX_TOPIC_LEN)):
        create_group_chat(settings, "sk-tok", ME_MRI, [ALICE_MRI], topic="x" * (MAX_TOPIC_LEN + 1))


def test_fetch_and_filter_roster_retry_errors_and_exclusions(tmp_path: Path) -> None:
    """048-AC4: import roster retries 429, rejects traversal/3xx/non-JSON, filters bots and exclusions."""
    settings = _settings(tmp_path)
    link = f"https://teams.microsoft.com/l/chat/{MEETING_ID}/conversations?context=%7B%7D"
    assert parse_thread_ref(link) == MEETING_ID

    # Path traversal and malformed ids are refused before any HTTP call.
    with patch("miniteams.group_chat._CLIENT.get") as get_mock:
        for bad_ref in ("", ".", "..", "19:abc/../../x@thread.v2", "19:bad\x00id@thread.v2"):
            with pytest.raises(ValueError, match="invalid thread_id"):
                fetch_thread_roster(settings, "sk-tok", bad_ref)
    get_mock.assert_not_called()

    roster_body = {
        "members": [
            {"userLink": f"https://host/v1/users/{ME_MRI}", "friendlyName": "Me User"},
            {"userLink": f"https://host/v1/users/{ALICE_MRI}", "friendlyName": "Alice Martin"},
            {"userLink": f"https://host/v1/users/{BOB_MRI}", "friendlyName": "Élodie Bob"},
            {"userLink": f"https://host/v1/users/{CLARA_MRI}", "friendlyName": "Clara Diaz"},
            {"userLink": f"https://host/v1/users/{BOT_MRI}", "friendlyName": "Some Bot"},
        ]
    }
    responses = [
        _response("GET", "https://example.test", 429, headers={"Retry-After": "0"}),
        _response("GET", "https://example.test", 200, roster_body),
    ]
    with (
        patch("miniteams.group_chat._CLIENT.get", side_effect=responses),
        patch("miniteams.http.time.sleep"),
    ):
        members = fetch_thread_roster(settings, "sk-tok", link)

    assert [m["mri"] for m in members] == [ME_MRI, ALICE_MRI, BOB_MRI, CLARA_MRI]

    # 3xx redirect and 200 non-JSON fail cleanly.
    with (
        patch(
            "miniteams.group_chat._CLIENT.get",
            return_value=_response("GET", "https://example.test", 302),
        ),
        pytest.raises(httpx.HTTPStatusError, match="302"),
    ):
        fetch_thread_roster(settings, "sk-tok", GROUP_ID)

    with (
        patch(
            "miniteams.group_chat._CLIENT.get",
            return_value=_response("GET", "https://example.test", 200, text="<html>oops</html>"),
        ),
        pytest.raises(RuntimeError, match="non-JSON"),
    ):
        fetch_thread_roster(settings, "sk-tok", GROUP_ID)

    kept, skipped, excluded = filter_roster(
        members,
        exclude=["elodie", CLARA_MRI],
        skip_mris={ME_MRI},
    )
    assert [m["mri"] for m in kept] == [ALICE_MRI]
    assert [m["mri"] for m in skipped] == [ME_MRI]
    assert [m["mri"] for m in excluded] == [BOB_MRI, CLARA_MRI]


def test_parse_history_and_add_members_payloads_and_guards(tmp_path: Path) -> None:
    """048-AC5: shareHistoryTime maps all=0, none=-1, Nd=epoch_ms; non-group targets refused."""
    now_s = 1_800_000_000.0
    assert parse_history("all") == (SHARE_ALL_HISTORY, "all")
    assert parse_history("none") == (SHARE_NO_HISTORY, "none")
    ms_7d, label_7d = parse_history("7d", now_s=now_s)
    assert label_7d == "7d"
    assert ms_7d == int(now_s * 1000) - 7 * 86_400_000
    assert parse_history("days", days=3, now_s=now_s) == (int(now_s * 1000) - 3 * 86_400_000, "3d")
    # Huge N clamps cleanly to 1 without OverflowError.
    assert parse_history("9" * 400 + "d", now_s=now_s)[0] == 1

    for bad in ("", " ", "0d", "forever", "days"):
        with pytest.raises(ValueError):
            parse_history(bad)
    with pytest.raises(ValueError):
        parse_history("all", days=5)
    with pytest.raises(ValueError):
        parse_history("days", days=True)  # type: ignore[arg-type]

    settings = _settings(tmp_path)
    sent: list[dict[str, Any]] = []

    def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        sent.append(kwargs["json"])
        return _response("POST", url, 201)

    with patch("miniteams.group_chat._CLIENT.post", side_effect=fake_post):
        assert add_members(settings, "sk-tok", GROUP_ID, [ALICE_MRI, BOB_MRI], share_history_time=0) == {
            "status": 201
        }
        add_members(settings, "sk-tok", GROUP_ID, [CLARA_MRI], share_history_time=SHARE_NO_HISTORY)
        add_members(settings, "sk-tok", GROUP_ID, [CLARA_MRI], share_history_time=ms_7d)

    assert sent[0]["members"][0]["shareHistoryTime"] == 0
    assert sent[1]["members"][0]["shareHistoryTime"] == -1
    assert sent[2]["members"][0]["shareHistoryTime"] == ms_7d

    # Non-group, malformed, and uppercase-meeting targets refused before any HTTP call.
    with patch("miniteams.group_chat._CLIENT.post") as post:
        for bad_target in (
            ONE_TO_ONE_ID,
            MEETING_ID,
            "19:MEETING_UPPER@thread.v2",
            "@thread.v2",
            "19:@thread.v2",
            CHANNEL_ID,
            "48:notes",
        ):
            with pytest.raises(ValueError, match="only private group chats|invalid thread_id"):
                add_members(settings, "sk-tok", bad_target, [ALICE_MRI])
    post.assert_not_called()


def test_remove_member_and_rename_chat_and_guards(tmp_path: Path) -> None:
    """048-AC6: DELETE /members/{mri}, PUT /properties?name=topic, non-group & empty topic refused."""
    settings = _settings(tmp_path)
    calls: list[tuple[str, str, Any]] = []

    def fake_delete(url: str, **kwargs: Any) -> httpx.Response:
        calls.append(("DELETE", url, None))
        return _response("DELETE", url, 200)

    def fake_put(url: str, **kwargs: Any) -> httpx.Response:
        calls.append(("PUT", url, kwargs.get("json")))
        return _response("PUT", url, 200, {})

    with (
        patch("miniteams.group_chat._CLIENT.delete", side_effect=fake_delete),
        patch("miniteams.group_chat._CLIENT.put", side_effect=fake_put),
    ):
        assert remove_member(settings, "sk-tok", GROUP_ID, ALICE_MRI) == {"status": 200}
        assert rename_chat(settings, "sk-tok", GROUP_ID, "  New Name  ") == {"status": 200}

    assert calls[0][0] == "DELETE"
    assert "8%3Aorgid%3A00000000-0000-0000-0000-000000000002" in calls[0][1]
    assert calls[1][0] == "PUT"
    assert calls[1][1].endswith("/properties?name=topic")
    assert calls[1][2] == {"topic": "New Name"}

    with patch("miniteams.group_chat._CLIENT.put") as put, patch("miniteams.group_chat._CLIENT.delete") as dl:
        with pytest.raises(ValueError, match="topic cannot be empty"):
            rename_chat(settings, "sk-tok", GROUP_ID, "   ")
        for bad_target in (ONE_TO_ONE_ID, MEETING_ID, "19:MEETING_abc@thread.v2", CHANNEL_ID, "48:notes"):
            with pytest.raises(ValueError, match="only private group chats"):
                require_group_chat(bad_target)
            with pytest.raises(ValueError, match="only private group chats"):
                remove_member(settings, "sk-tok", bad_target, ALICE_MRI)
            with pytest.raises(ValueError, match="only private group chats"):
                rename_chat(settings, "sk-tok", bad_target, "Title")
    put.assert_not_called()
    dl.assert_not_called()


def test_http_errors_surface_reason(tmp_path: Path) -> None:
    """048-AC3/AC5/AC6: non-2xx responses raise HTTPStatusError with server message."""
    settings = _settings(tmp_path)
    err = _response("POST", "https://example.test", 403, {"message": "Forbidden roster"})
    with (
        patch("miniteams.group_chat._CLIENT.post", return_value=err),
        pytest.raises(httpx.HTTPStatusError, match="Forbidden roster"),
    ):
        create_group_chat(settings, "sk-tok", ME_MRI, [ALICE_MRI], topic="X")

    no_loc = _response("POST", "https://example.test", 201)
    with (
        patch("miniteams.group_chat._CLIENT.post", return_value=no_loc),
        pytest.raises(RuntimeError, match="Location"),
    ):
        create_group_chat(settings, "sk-tok", ME_MRI, [ALICE_MRI])


def test_create_first_message_partial_failure_preserves_thread_id(tmp_path: Path) -> None:
    """048-AC3: if sending the optional first message fails, error reports the created thread_id."""
    settings = _settings(tmp_path)
    responses = [
        _response(
            "POST",
            "https://emea.ng.msg.teams.microsoft.com/v1/threads",
            201,
            headers={"Location": f"https://emea.ng.msg.teams.microsoft.com/v1/threads/{GROUP_ID}"},
        ),
        _response("POST", "https://emea.ng.msg.teams.microsoft.com/v1/messages", 503),
    ]
    with (
        patch("miniteams.group_chat._CLIENT.post", side_effect=responses),
        pytest.raises(RuntimeError, match=GROUP_ID) as exc_info,
    ):
        create_group_chat(settings, "sk-tok", ME_MRI, [ALICE_MRI], message="Hello")
    assert "503" in str(exc_info.value)


def test_filter_roster_skips_before_exclude() -> None:
    """048-AC4: skip_mris (creator or existing) is skipped, never reported as excluded."""
    members = [
        {"mri": ME_MRI, "name": "Alice Creator"},
        {"mri": ALICE_MRI, "name": "Alice Other"},
        {"mri": BOB_MRI, "name": "Bob Chen"},
    ]
    kept, skipped, excluded = filter_roster(members, exclude=["Alice"], skip_mris={ME_MRI})
    assert [m["mri"] for m in kept] == [BOB_MRI]
    assert [m["mri"] for m in skipped] == [ME_MRI]
    assert [m["mri"] for m in excluded] == [ALICE_MRI]
