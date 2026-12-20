"""MCP `send_message` with inline images and file attachments (spec 049, AC1-AC12)."""

import json
import os
import re
import struct
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO

import httpx
import pytest
from test_files import AAD, BOB, CAROL, HOST, FakeSharePoint
from test_files import ME as SP_ME
from test_images import jpeg, png, webp
from test_mcp import (
    GROUP,
    PRIVATE,
    _call,
    _dead_session,
    _member,
    _rpc,
    _scheduling,
    _server,
    _Source,
    _writes,
)

from miniteams import archive as AR
from miniteams import cli, files, images, send
from miniteams import mcp as M
from miniteams import mcp_api as API
from miniteams.archive_store import Index
from miniteams.config import Settings

ANN_MRI = "8:orgid:ann"
BOB_MRI = f"8:orgid:{BOB}"
CAROL_MRI = f"8:orgid:{CAROL}"
ROSTER = [
    _member(SP_ME, "Me"),
    _member(ANN_MRI, "Ann Lee"),
    _member(BOB_MRI, "Bob Roe"),
    _member(CAROL_MRI, "Carol Wu"),
    _member("28:bot", "Helper Bot"),
]
SK_SECRET = "sk-secret-token-xyz"  # pragma: allowlist secret


def _gif(width: int = 4, height: int = 3) -> bytes:
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00" * 20


def _in(**delta: Any) -> str:
    return (datetime.now(UTC) + timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mention_span(n: int, label: str) -> str:
    return f'<span itemtype="http://schema.skype.com/Mention" itemscope="" itemid="{n}">{label}</span>'


@pytest.fixture
def data(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    index = Index(root)
    index.upsert_chat(
        PRIVATE,
        label="Élodie BERNARD",
        participants=[_member(SP_ME, "Me"), _member(ANN_MRI, "Élodie BERNARD")],
        raw={"lastMessage": {"composetime": "2026-07-03T09:00:00Z", "content": "x"}},
    )
    index.upsert_chat(
        GROUP,
        label="Paris office · 3p",
        topic="Paris office",
        participants=ROSTER,
        raw={"lastMessage": {"composetime": "2026-07-01T09:00:00Z", "content": "x"}},
    )
    index.set_meta("archiver_seen", "2026-07-04T00:00:30Z")
    index.set_meta("archiver_state", "following")
    index.close()
    return root


class _MediaSource(_Source):
    def __init__(
        self, *, state: str = "live", sp_token: str | None = "sp-token", display_name: str = "Me"
    ) -> None:
        super().__init__(state)
        self._sp_token = sp_token
        self._display_name = display_name

    def refresh(self) -> dict[str, Any]:
        result = super().refresh()
        return {**result, "access_token": AAD}

    def display_name(self) -> str:
        return self._display_name

    def sharepoint_token(self, host: str) -> str | None:
        return self._sp_token if host == HOST else None


class _MediaWire(FakeSharePoint):
    """FakeSharePoint extended with AMS inline image object creation and content upload."""

    def __init__(self) -> None:
        super().__init__()
        self.ams_objects: list[dict[str, Any]] = []
        self.ams_uploads: list[tuple[str, bytes]] = []
        self.events: list[str] = []
        self.ams_fail: dict[str, int] = {}
        self.custom_hook: Callable[[httpx.Request], httpx.Response | None] = lambda req: None
        self.hook = self._dispatch_ams

    def _dispatch_ams(self, req: httpx.Request) -> httpx.Response | None:
        url = str(req.url)
        path = req.url.path
        if url.startswith(Settings.model_fields["tenants_url"].default):
            self.events.append("onedrive:tenants")
        elif path.endswith("/GetMyProperties"):
            self.events.append("onedrive:personal")
        elif path.endswith("/v1/objects/") and req.method == "POST":
            self.events.append("ams:create")
        elif re.fullmatch(r"/v1/objects/[^/]+/content/imgpsh", path) and req.method == "PUT":
            self.events.append("ams:upload")
        elif path.endswith("/messages") and req.method == "POST":
            self.events.append("chat:post")

        if (custom := self.custom_hook(req)) is not None:
            return custom

        if path.endswith("/v1/objects/") and req.method == "POST":
            if "create" in self.ams_fail:
                return httpx.Response(
                    self.ams_fail["create"],
                    json={"message": f"ams create {self.ams_fail['create']}"},
                    request=req,
                )
            oid = f"0-weu-d1-{len(self.ams_objects):032x}"
            self.ams_objects.append(
                {"id": oid, "body": json.loads(req.content), "headers": dict(req.headers)}
            )
            return httpx.Response(201, json={"id": oid}, request=req)

        match = re.fullmatch(r"/v1/objects/([^/]+)/content/imgpsh", path)
        if match and req.method == "PUT":
            if "upload" in self.ams_fail:
                return httpx.Response(
                    self.ams_fail["upload"],
                    json={"message": f"ams upload {self.ams_fail['upload']}"},
                    request=req,
                )
            self.ams_uploads.append((match.group(1), bytes(req.content)))
            return httpx.Response(201, content=b"ok", request=req)

        return None


def _setup_live_media(
    settings: Settings,
    data: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    sp_token: str | None = "sp-token",
    roster: list[dict[str, str]] | None = ROSTER,
) -> tuple[M.Server, _MediaWire, list[str]]:
    server = _server(settings, data)
    source = _MediaSource(state="live", sp_token=sp_token)
    monkeypatch.setattr(M, "token_source", lambda s: source)
    monkeypatch.setattr(
        AR,
        "exchange_skype_token",
        lambda s, token: {"skype_token": SK_SECRET, "expires_in": 3600, "region": "emea"},
    )
    wire = _MediaWire()
    client = wire.client()
    monkeypatch.setattr(files, "_CLIENT", client)
    monkeypatch.setattr(send, "_CLIENT", client)

    async def thread(self: Any, thread_id: str, max_age: float | None = None) -> dict[str, Any] | None:
        return None if roster is None else {"topic": None, "members": roster}

    monkeypatch.setattr(API.Directory, "thread", thread)
    noted: list[str] = []
    monkeypatch.setattr(M, "note_sent", lambda s, cid: noted.append(cid))
    return server, wire, noted


def _forbid_io_and_auth(server: M.Server, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("unexpected filesystem, archive, or network access")

    monkeypatch.setattr(M, "open_regular", boom)
    monkeypatch.setattr(M, "read_image", boom)
    monkeypatch.setattr(server.session, "tokens", boom)


def _assert_no_leaks(text: str, settings: Settings) -> None:
    assert SK_SECRET not in text
    assert "sp-token" not in text
    assert "Bearer" not in text
    assert "https://" not in text
    assert HOST not in text
    assert settings.asyncgw_host not in text
    assert settings.contacts_host not in text


# --- 049-AC1: schema and --read-only ---


def test_send_message_schema_and_read_only_guard(
    settings: Settings, data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC1: tools/list exposes images & attachments with required=['thread_id']; --read-only blocks it."""
    tools = _rpc(_server(settings, data), "tools/list")["result"]["tools"]
    send_spec = next(t for t in tools if t["name"] == "send_message")
    schema = send_spec["inputSchema"]
    assert schema["required"] == ["thread_id"]
    assert send_spec["annotations"]["readOnlyHint"] is False
    assert schema["properties"]["images"]["type"] == "array"
    assert schema["properties"]["images"]["items"] == {"type": "string"}
    assert schema["properties"]["attachments"]["type"] == "array"
    assert schema["properties"]["attachments"]["items"] == {"type": "string"}

    ro = _server(settings, data, read_only=True)
    ro_names = [t["name"] for t in _rpc(ro, "tools/list")["result"]["tools"]]
    assert "send_message" not in ro_names

    _forbid_io_and_auth(ro, monkeypatch)
    resp = _rpc(
        ro,
        "tools/call",
        {
            "name": "send_message",
            "arguments": {"thread_id": PRIVATE, "images": ["/nope.png"], "attachments": ["/nope.pdf"]},
        },
    )
    assert resp["error"]["code"] == -32602
    assert "unknown tool" in resp["error"]["message"]


# --- 049-AC2: JSON-RPC argument type validation ---


@pytest.mark.parametrize(
    "bad_args",
    [
        {"thread_id": PRIVATE, "images": "/tmp/a.png"},
        {"thread_id": PRIVATE, "images": 123},
        {"thread_id": PRIVATE, "images": {"a": "b"}},
        {"thread_id": PRIVATE, "images": [123]},
        {"thread_id": PRIVATE, "images": ["/tmp/a.png", None]},
        {"thread_id": PRIVATE, "images": [True]},
        {"thread_id": PRIVATE, "attachments": "/tmp/a.pdf"},
        {"thread_id": PRIVATE, "attachments": 42},
        {"thread_id": PRIVATE, "attachments": [1]},
        {"thread_id": PRIVATE, "attachments": ["/tmp/a.pdf", False]},
    ],
)
def test_non_list_or_non_string_media_args_return_invalid_params(
    settings: Settings, data: Path, monkeypatch: pytest.MonkeyPatch, bad_args: dict[str, Any]
) -> None:
    """049-AC2: non-array or non-string media args return -32602 before disk, archive, or network access."""
    server = _server(settings, data)
    _forbid_io_and_auth(server, monkeypatch)
    monkeypatch.setattr(server.archive, "available", lambda: (_ for _ in ()).throw(AssertionError("archive")))
    resp = _rpc(server, "tools/call", {"name": "send_message", "arguments": bad_args})
    assert resp["error"]["code"] == -32602


# --- 049-AC3: text-only compatibility, empty arrays, and missing/blank text ---


def test_text_only_and_empty_media_arrays_keep_exact_payload_shape(
    settings: Settings, data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC3: text-only and empty images/attachments arrays keep the exact legacy payload shape."""
    server = _server(settings, data)
    _dead_session(server, monkeypatch, state="live")
    calls = _writes(monkeypatch)
    monkeypatch.setattr(
        M, "send_images", lambda *a, **k: (_ for _ in ()).throw(AssertionError("send_images called"))
    )
    monkeypatch.setattr(
        M, "send_files", lambda *a, **k: (_ for _ in ()).throw(AssertionError("send_files called"))
    )

    out_plain = _call(server, "send_message", thread_id=PRIVATE, text="hello")
    assert out_plain == {"error": False, "thread_id": PRIVATE, "clientmessageid": "cm1", "status": 201}
    assert "images" not in out_plain and "attachments" not in out_plain

    out_empty = _call(server, "send_message", thread_id=PRIVATE, text="hello", images=[], attachments=[])
    assert out_empty == {"error": False, "thread_id": PRIVATE, "clientmessageid": "cm1", "status": 201}
    assert "images" not in out_empty and "attachments" not in out_empty
    assert len(calls) == 2


@pytest.mark.parametrize(
    "args",
    [
        {"thread_id": PRIVATE},
        {"thread_id": PRIVATE, "text": ""},
        {"thread_id": PRIVATE, "text": "   \n\t  "},
        {"thread_id": PRIVATE, "images": [], "attachments": []},
        {"thread_id": PRIVATE, "text": "   ", "images": [], "attachments": []},
    ],
)
def test_missing_or_blank_text_without_media_returns_tool_error(
    settings: Settings, data: Path, monkeypatch: pytest.MonkeyPatch, args: dict[str, Any]
) -> None:
    """049-AC3: omitted or blank text without non-empty media returns isError with 'non-empty'."""
    server = _server(settings, data)
    _forbid_io_and_auth(server, monkeypatch)
    out = _call(server, "send_message", **args)
    assert out["error"] is True
    assert "non-empty" in out["text"]


# --- 049-AC4: inline images ---


@pytest.mark.parametrize("text_kw", [{}, {"text": "   \t  "}])
def test_send_images_only_without_text(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text_kw: dict[str, Any]
) -> None:
    """049-AC4: images alone (omitted or blank text) upload in order, post <p><img ...>, call note_sent."""
    first = tmp_path / "shot.png"
    second = tmp_path / "anim.gif"
    first.write_bytes(png(10, 6))
    second.write_bytes(_gif(8, 4))

    server, wire, noted = _setup_live_media(settings, data, monkeypatch)
    out = _call(server, "send_message", thread_id=GROUP, images=[str(first), str(second)], **text_kw)
    assert out["error"] is False
    assert out["thread_id"] == GROUP
    assert out["status"] == 201
    assert out["images"] == 2
    assert "attachments" not in out
    assert noted == [out["clientmessageid"]]

    assert [o["body"]["filename"] for o in wire.ams_objects] == ["shot.png", "anim.gif"]
    assert [data_bytes for _, data_bytes in wire.ams_uploads] == [png(10, 6), _gif(8, 4)]
    oid0, oid1 = wire.ams_objects[0]["id"], wire.ams_objects[1]["id"]
    (posted,) = wire.posted
    assert posted["content"].startswith("<p><img ")
    assert posted["content"].index(oid0) < posted["content"].index(oid1)
    assert f'src="https://{settings.asyncgw_host}/v1/objects/{oid0}/views/imgo"' in posted["content"]
    assert (
        f'src="https://{settings.asyncgw_host}/v1/objects/{oid1}/views/imgpsh_mobile_save_anim"'
        in posted["content"]
    )
    assert "properties" not in posted


def test_send_images_with_markdown_text_and_mentions(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC4: images with markdown + @mentions wrap text via before_images and keep properties.mentions."""
    first = tmp_path / "a.jpg"
    second = tmp_path / "b.webp"
    first.write_bytes(jpeg(320, 200))
    second.write_bytes(
        webp(b"VP8X", b"\x10\x00\x00\x00" + (19).to_bytes(3, "little") + (9).to_bytes(3, "little"))
    )

    server, wire, noted = _setup_live_media(settings, data, monkeypatch)
    out = _call(
        server,
        "send_message",
        thread_id=GROUP,
        text="**Check** @Ann Lee",
        images=[str(first), str(second)],
    )
    assert out["error"] is False
    assert out["images"] == 2 and "attachments" not in out
    assert noted == [out["clientmessageid"]]

    oid0, oid1 = wire.ams_objects[0]["id"], wire.ams_objects[1]["id"]
    (posted,) = wire.posted
    expected_prefix = f"<p><b>Check</b> {_mention_span(0, 'Ann Lee')}</p><p><img "
    assert posted["content"].startswith(expected_prefix)
    assert posted["content"].index(oid0) < posted["content"].index(oid1)
    mentions = json.loads(posted["properties"]["mentions"])
    assert [(m["itemid"], m["mri"], m["displayName"]) for m in mentions] == [(0, ANN_MRI, "Ann Lee")]
    assert "files" not in posted["properties"]


# --- 049-AC5: file attachments ---


def test_send_attachments_only_on_shared_chat(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC5: attachments alone resolve OneDrive (no Graph), share with human members excluding self."""
    doc = tmp_path / "report.pdf"
    log = tmp_path / "trace.txt"
    doc.write_bytes(b"%PDF-1.7\n")
    log.write_bytes(b"line 1\n")

    server, wire, noted = _setup_live_media(settings, data, monkeypatch)
    out = _call(server, "send_message", thread_id=GROUP, attachments=[str(doc), str(log)])
    assert out["error"] is False
    assert out["thread_id"] == GROUP
    assert out["status"] == 201
    assert out["attachments"] == 2
    assert "images" not in out
    assert noted == [out["clientmessageid"]]

    assert not any("graph.microsoft.com" in str(r.url) for r in wire.requests)
    assert len(wire.items) == 2
    for item in wire.items.values():
        assert item["shared"] == {
            "type": "edit",
            "scope": "users",
            "recipients": [{"objectId": BOB}, {"objectId": CAROL}],
        }
    (posted,) = wire.posted
    assert posted["content"] == ""
    cards = json.loads(posted["properties"]["files"])
    assert [c["fileName"] for c in cards] == ["report.pdf", "trace.txt"]
    assert "mentions" not in posted["properties"]


def test_send_attachments_with_markdown_and_mentions_merges_properties(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC5: attachments with markdown + @mentions merge properties.files and properties.mentions."""
    doc = tmp_path / "spec.pdf"
    doc.write_bytes(b"%PDF")

    server, wire, noted = _setup_live_media(settings, data, monkeypatch)
    out = _call(
        server,
        "send_message",
        thread_id=GROUP,
        text="See *attached* @Ann Lee",
        attachments=[str(doc)],
    )
    assert out["error"] is False
    assert out["attachments"] == 1 and "images" not in out
    assert noted == [out["clientmessageid"]]

    (posted,) = wire.posted
    assert posted["content"] == f"See <i>attached</i> {_mention_span(0, 'Ann Lee')}"
    cards = json.loads(posted["properties"]["files"])
    mentions = json.loads(posted["properties"]["mentions"])
    assert [c["fileName"] for c in cards] == ["spec.pdf"]
    assert [(m["itemid"], m["mri"]) for m in mentions] == [(0, ANN_MRI)]


def test_send_attachments_to_notes_shares_with_nobody(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC5: attachments to 48:notes skip roster lookup and sharing (no createLink, empty shareUrl)."""
    doc = tmp_path / "memo.txt"
    doc.write_bytes(b"note body")

    server, wire, noted = _setup_live_media(settings, data, monkeypatch)
    out = _call(server, "send_message", thread_id="48:notes", attachments=[str(doc)])
    assert out["error"] is False
    assert out["thread_id"] == "48:notes"
    assert out["attachments"] == 1
    assert noted == [out["clientmessageid"]]

    assert not any("graph.microsoft.com" in str(r.url) for r in wire.requests)
    assert not any("/v1/threads/" in r.url.path or r.url.path.endswith("/createLink") for r in wire.requests)
    (card,) = json.loads(wire.posted[0]["properties"]["files"])
    assert card["fileName"] == "memo.txt"
    assert card["fileInfo"]["shareUrl"] == ""


# --- 049-AC6: combined images + attachments + text + @mentions ---


def test_send_combined_images_attachments_text_and_mentions(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC6: combined send resolves OneDrive before first AMS upload and posts one unified message."""
    img1 = tmp_path / "one.png"
    img2 = tmp_path / "two.jpg"
    att1 = tmp_path / "deck.pdf"
    att2 = tmp_path / "notes.txt"
    img1.write_bytes(png(4, 3))
    img2.write_bytes(jpeg(8, 6))
    att1.write_bytes(b"%PDF")
    att2.write_bytes(b"hello")

    server, wire, noted = _setup_live_media(settings, data, monkeypatch)
    out = _call(
        server,
        "send_message",
        thread_id=GROUP,
        text="**Summary** for @Ann Lee",
        images=[str(img1), str(img2)],
        attachments=[str(att1), str(att2)],
    )
    assert out["error"] is False
    assert out["images"] == 2
    assert out["attachments"] == 2
    assert noted == [out["clientmessageid"]]

    first_ams = wire.events.index("ams:create")
    assert wire.events.index("onedrive:tenants") < first_ams
    assert wire.events.index("onedrive:personal") < first_ams
    assert wire.events.count("chat:post") == 1
    assert not any("graph.microsoft.com" in str(r.url) for r in wire.requests)

    (posted,) = wire.posted
    oid0, oid1 = wire.ams_objects[0]["id"], wire.ams_objects[1]["id"]
    assert posted["content"].startswith(f"<p><b>Summary</b> for {_mention_span(0, 'Ann Lee')}</p><p><img ")
    assert posted["content"].index(oid0) < posted["content"].index(oid1)
    assert [c["fileName"] for c in json.loads(posted["properties"]["files"])] == ["deck.pdf", "notes.txt"]
    assert [(m["itemid"], m["mri"]) for m in json.loads(posted["properties"]["mentions"])] == [(0, ANN_MRI)]


# --- 049-AC7: send_at refused with media ---


@pytest.mark.parametrize(
    "media_kw",
    [
        {"images": ["/nonexistent/a.png"]},
        {"attachments": ["/nonexistent/a.pdf"]},
        {"images": ["/nonexistent/a.png"], "attachments": ["/nonexistent/a.pdf"]},
        {"text": "later", "images": ["/nonexistent/a.png"]},
        {"text": "later", "attachments": ["/nonexistent/a.pdf"]},
    ],
)
def test_send_at_refuses_images_or_attachments_before_io_or_auth(
    settings: Settings, data: Path, monkeypatch: pytest.MonkeyPatch, media_kw: dict[str, Any]
) -> None:
    """049-AC7: send_at with images and/or attachments returns isError before filesystem, auth, or network."""
    server, drafts, calls = _scheduling(settings, data, monkeypatch)
    _forbid_io_and_auth(server, monkeypatch)
    monkeypatch.setattr(
        M, "_validate_media_path", lambda *a, **k: (_ for _ in ()).throw(AssertionError("path checked"))
    )
    out = _call(server, "send_message", thread_id=PRIVATE, send_at=_in(days=1), **media_kw)
    assert out["error"] is True
    assert "scheduled" in out["text"].lower()
    assert "images" in out["text"] and "attachments" in out["text"]
    assert drafts.requests == [] and calls == []


def test_send_at_with_empty_media_arrays_still_schedules(
    settings: Settings, data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC7 / 049-AC3: empty images=[] and attachments=[] behave as omitted for send_at."""
    server, drafts, _ = _scheduling(settings, data, monkeypatch)
    out = _call(
        server,
        "send_message",
        thread_id=PRIVATE,
        text="later",
        send_at=_in(days=1),
        images=[],
        attachments=[],
    )
    assert out["error"] is False and out["scheduled_id"]
    assert len(drafts.rows) == 1


# --- 049-AC8: path security ---


@pytest.mark.parametrize("field", ["images", "attachments"])
@pytest.mark.parametrize(
    "case",
    [
        "empty",
        "nul",
        "rel_plain",
        "rel_parent",
        "tilde",
        "config_direct",
        "config_symlink",
        "env_direct",
        "env_symlink",
    ],
)
def test_path_security_blocks_unsafe_paths_before_open_auth_or_api(
    settings: Settings,
    data: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    case: str,
) -> None:
    """049-AC8: empty, NUL, relative, ~, config_dir, .env (direct & symlink) are refused before open/auth."""
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    dotenv = workdir / ".env"
    dotenv.write_text("MINITEAMS_TENANT_ID=secret\n")

    settings.config_dir.mkdir(parents=True, exist_ok=True)
    cfg_secret = settings.config_dir / "tokens.bin"
    cfg_secret.write_bytes(png())

    cfg_link = tmp_path / "cfg_link.png"
    cfg_link.symlink_to(cfg_secret)
    env_link = tmp_path / "env_link.txt"
    env_link.symlink_to(dotenv)

    paths = {
        "empty": "",
        "nul": f"{tmp_path}/a\x00.png",
        "rel_plain": "a.png",
        "rel_parent": "../a.png",
        "tilde": "~/a.png",
        "config_direct": str(cfg_secret),
        "config_symlink": str(cfg_link),
        "env_direct": str(dotenv),
        "env_symlink": str(env_link),
    }

    server = _server(settings, data)
    _forbid_io_and_auth(server, monkeypatch)
    out = _call(server, "send_message", thread_id=PRIVATE, **{field: [paths[case]]})
    assert out["error"] is True


def test_benign_symlink_outside_protected_paths_is_allowed(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC8, 049-AC11: normal symlinks stay allowed and keep the caller-provided basename."""
    target_img = tmp_path / "secret_internal_name.png"
    target_img.write_bytes(png(4, 4))
    link_img = tmp_path / "alias.png"
    link_img.symlink_to(target_img)

    target_blob = tmp_path / "blob_9a8f2c"
    target_blob.write_bytes(b"%PDF-1.7\n")
    link_pdf = tmp_path / "report.pdf"
    link_pdf.symlink_to(target_blob)

    target_colon = tmp_path / "2026-12-20T14:00:00.pdf"
    target_colon.write_bytes(b"%PDF-1.7\n")
    link_clean = tmp_path / "clean-report.pdf"
    link_clean.symlink_to(target_colon)

    server, wire, _ = _setup_live_media(settings, data, monkeypatch)
    out = _call(
        server,
        "send_message",
        thread_id=GROUP,
        images=[str(link_img)],
        attachments=[str(link_pdf), str(link_clean)],
    )
    assert out["error"] is False and out["images"] == 1 and out["attachments"] == 2
    assert wire.ams_objects[0]["body"]["filename"] == "alias.png"
    cards = json.loads(wire.posted[0]["properties"]["files"])
    assert [(c["fileName"], c["fileType"]) for c in cards] == [
        ("report.pdf", "pdf"),
        ("clean-report.pdf", "pdf"),
    ]


@pytest.mark.parametrize("mode", ["final_swap", "parent_swap", "dotenv_hardlink"])
def test_symlink_swap_toctou_between_resolve_and_open_is_refused(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """049-AC8: swapping a file or parent dir to config_dir after resolve() (or hardlinking .env) fails."""
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    dotenv = workdir / ".env"
    dotenv.write_text("MINITEAMS_TENANT_ID=topsecret\n")

    settings.config_dir.mkdir(parents=True, exist_ok=True)
    secret = settings.config_dir / "secret.txt"
    secret.write_bytes(b"SECRET_TOKEN_BYTES")

    holder = tmp_path / "holder"
    holder.mkdir()
    target = holder / "secret.txt"
    if mode == "dotenv_hardlink":
        os.link(dotenv, target)
    else:
        target.write_bytes(b"benign")

    server, wire, _ = _setup_live_media(settings, data, monkeypatch)
    real_open = M.open_regular

    def swap_before_open(path: Path, *args: Any, **kwargs: Any) -> BinaryIO:
        if mode == "final_swap":
            target.unlink()
            target.symlink_to(secret)
        elif mode == "parent_swap":
            target.unlink()
            holder.rmdir()
            holder.symlink_to(settings.config_dir)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(M, "open_regular", swap_before_open)
    out = _call(server, "send_message", thread_id=GROUP, attachments=[str(target)])
    assert out["error"] is True
    assert wire.posted == [] and wire.items == {}


def test_send_combined_uses_already_acquired_bearer_for_mri(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC6: send_files uses self_mri(bearer) instead of re-invoking session.mri() after AMS upload."""
    img = tmp_path / "a.png"
    doc = tmp_path / "a.pdf"
    img.write_bytes(png(4, 3))
    doc.write_bytes(b"%PDF")

    server, wire, _ = _setup_live_media(settings, data, monkeypatch)
    real_images_body = M.images_body

    def expire_during_ams(*args: Any, **kwargs: Any) -> str:
        result = real_images_body(*args, **kwargs)
        # Simulate token expiry during the AMS upload: provider.bearer() must not be called again.
        monkeypatch.setattr(
            server.session, "mri", lambda: (_ for _ in ()).throw(AssertionError("re-called mri"))
        )
        return result

    monkeypatch.setattr(M, "images_body", expire_during_ams)
    out = _call(server, "send_message", thread_id=GROUP, images=[str(img)], attachments=[str(doc)])
    assert out["error"] is False and out["images"] == 1 and out["attachments"] == 1
    assert len(wire.posted) == 1


# --- 049-AC9: pre-auth validation, limits, and fd cleanup ---


@pytest.mark.parametrize("field", ["images", "attachments"])
def test_nonexistent_directory_and_fifo_refused_before_auth(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    """049-AC9: missing file, directory, and FIFO are refused before auth without hanging."""
    missing = tmp_path / "missing.bin"
    folder = tmp_path / "folder"
    folder.mkdir()
    fifo = tmp_path / "pipe.bin"
    os.mkfifo(fifo)

    server = _server(settings, data)
    monkeypatch.setattr(server.session, "tokens", lambda: (_ for _ in ()).throw(AssertionError("auth")))
    for target in (missing, folder, fifo):
        out = _call(server, "send_message", thread_id=PRIVATE, **{field: [str(target)]})
        assert out["error"] is True


@pytest.mark.parametrize("payload", [b"<html>not an image</html>", png(0, 2), png(100_001, 2)])
def test_invalid_image_bytes_or_dimensions_refused_before_auth(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: bytes
) -> None:
    """049-AC9: invalid magic bytes or out-of-range dimensions return isError before auth."""
    bad = tmp_path / "bad.png"
    bad.write_bytes(payload)

    server = _server(settings, data)
    monkeypatch.setattr(server.session, "tokens", lambda: (_ for _ in ()).throw(AssertionError("auth")))
    out = _call(server, "send_message", thread_id=PRIVATE, images=[str(bad)])
    assert out["error"] is True


def test_image_count_single_size_and_total_size_limits_before_auth(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC9: >8 images (before open), single image >10 MiB, and total >40 MiB fail before auth."""
    server = _server(settings, data)
    monkeypatch.setattr(server.session, "tokens", lambda: (_ for _ in ()).throw(AssertionError("auth")))

    # >8 images rejected before opening any file
    monkeypatch.setattr(M, "read_image", lambda *a, **k: (_ for _ in ()).throw(AssertionError("opened")))
    too_many = [str(tmp_path / f"img{i}.png") for i in range(images.MAX_IMAGES + 1)]
    out_many = _call(server, "send_message", thread_id=PRIVATE, images=too_many)
    assert out_many["error"] is True and str(images.MAX_IMAGES) in out_many["text"]
    monkeypatch.setattr(M, "read_image", files.read_image)

    # Single image > 10 MiB
    oversized = tmp_path / "huge.png"
    oversized.write_bytes(png(3, 2) + b"\x00" * images.MAX_IMAGE_BYTES)
    out_one = _call(server, "send_message", thread_id=PRIVATE, images=[str(oversized)])
    assert out_one["error"] is True and "10 MiB" in out_one["text"]

    # Total images > 40 MiB (5 * 9 MiB = 45 MiB, each < 10 MiB)
    chunk = tmp_path / "nine_mib.png"
    chunk.write_bytes(png(3, 2) + b"\x00" * (9 << 20))
    out_total = _call(server, "send_message", thread_id=PRIVATE, images=[str(chunk)] * 5)
    assert out_total["error"] is True and "in total" in out_total["text"]


def test_attachment_count_invalid_name_and_size_limit_with_fd_cleanup(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC9: >10 attachments and bad OneDrive names fail before open; >100 MiB fails and closes fds."""
    server = _server(settings, data)
    monkeypatch.setattr(server.session, "tokens", lambda: (_ for _ in ()).throw(AssertionError("auth")))

    # >10 attachments and invalid OneDrive names rejected before opening any file
    monkeypatch.setattr(M, "open_regular", lambda *a, **k: (_ for _ in ()).throw(AssertionError("opened")))
    too_many = [str(tmp_path / f"f{i}.txt") for i in range(files.MAX_FILES + 1)]
    out_many = _call(server, "send_message", thread_id=PRIVATE, attachments=too_many)
    assert out_many["error"] is True and str(files.MAX_FILES) in out_many["text"]

    bad_name = tmp_path / "bad:name.txt"
    out_name = _call(server, "send_message", thread_id=PRIVATE, attachments=[str(bad_name)])
    assert out_name["error"] is True and "OneDrive" in out_name["text"]

    # >100 MiB via mocked os.fstat, verifying opened fds are closed
    opened: list[BinaryIO] = []
    real_open = files.open_regular

    def spy_open(path: Path, *args: Any, **kwargs: Any) -> BinaryIO:
        fh = real_open(path, *args, **kwargs)
        opened.append(fh)
        return fh

    monkeypatch.setattr(M, "open_regular", spy_open)
    real_fstat = os.fstat
    small_a = tmp_path / "a.bin"
    small_b = tmp_path / "b.bin"
    small_a.write_bytes(b"ok")
    small_b.write_bytes(b"ok")

    def fake_fstat(fd: int) -> Any:
        st = real_fstat(fd)
        if opened and not opened[-1].closed and fd == opened[-1].fileno() and len(opened) == 2:
            return os.stat_result(
                (
                    st.st_mode,
                    st.st_ino,
                    st.st_dev,
                    st.st_nlink,
                    st.st_uid,
                    st.st_gid,
                    files.MAX_FILE_BYTES + 1,
                    st.st_atime,
                    st.st_mtime,
                    st.st_ctime,
                )
            )
        return st

    monkeypatch.setattr(M.os, "fstat", fake_fstat)
    out_big = _call(server, "send_message", thread_id=PRIVATE, attachments=[str(small_a), str(small_b)])
    assert out_big["error"] is True and "100 MiB" in out_big["text"]
    assert len(opened) == 2 and all(fh.closed for fh in opened)


def test_fd_cleanup_on_mid_batch_open_failure_and_on_success(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC9: opened attachment file descriptors are closed on both mid-batch failure and success."""
    good = tmp_path / "good.txt"
    good.write_bytes(b"hello")
    fifo = tmp_path / "pipe.txt"
    os.mkfifo(fifo)

    opened: list[BinaryIO] = []
    real_open = files.open_regular

    def spy_open(path: Path, *args: Any, **kwargs: Any) -> BinaryIO:
        fh = real_open(path, *args, **kwargs)
        opened.append(fh)
        return fh

    server, wire, _ = _setup_live_media(settings, data, monkeypatch)
    monkeypatch.setattr(M, "open_regular", spy_open)

    # First file opens, second is a FIFO -> first fd must be closed
    out_fail = _call(server, "send_message", thread_id=GROUP, attachments=[str(good), str(fifo)])
    assert out_fail["error"] is True
    assert len(opened) == 1 and opened[0].closed
    assert wire.requests == []

    # Success path -> fd must also be closed after upload
    opened.clear()
    out_ok = _call(server, "send_message", thread_id=GROUP, attachments=[str(good)])
    assert out_ok["error"] is False and out_ok["attachments"] == 1
    assert len(opened) == 1 and opened[0].closed


def test_28kb_html_cap_with_images_without_and_with_mentions(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC9: text + worst-case images_html > 28 KiB fails before auth (no mention) or before upload."""
    img = tmp_path / "pic.png"
    img.write_bytes(png(4, 3))

    # Without mention: rejected before auth
    server_no_mention = _server(settings, data)
    monkeypatch.setattr(
        server_no_mention.session, "tokens", lambda: (_ for _ in ()).throw(AssertionError("auth"))
    )
    near_cap_text = "a" * (send.MAX_HTML_BYTES - 50)
    out = _call(server_no_mention, "send_message", thread_id=GROUP, text=near_cap_text, images=[str(img)])
    assert out["error"] is True and "too long" in out["text"]

    # With mention: roster resolves, then rejected before any AMS upload
    server_mention, wire, _ = _setup_live_media(settings, data, monkeypatch)
    mention_near_cap = "@Ann Lee " + "a" * (send.MAX_HTML_BYTES - 150)
    out_m = _call(server_mention, "send_message", thread_id=GROUP, text=mention_near_cap, images=[str(img)])
    assert out_m["error"] is True and "too long" in out_m["text"]
    assert wire.requests == []


# --- 049-AC10: auth, upload, share, post errors, orphan cleanup, and redaction ---


def test_expired_credentials_return_device_login_tool_error(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC10: expired credentials return isError with device-login URL and code, never -32603."""
    img = tmp_path / "a.png"
    img.write_bytes(png(2, 2))
    server = _server(settings, data)
    _dead_session(server, monkeypatch, state="dead")

    resp = _rpc(
        server,
        "tools/call",
        {"name": "send_message", "arguments": {"thread_id": PRIVATE, "images": [str(img)]}},
    )
    assert "error" not in resp
    res = resp["result"]
    assert res["isError"] is True
    text = res["content"][0]["text"]
    assert "https://login.microsoftonline.com/x" in text and "CODE0" in text
    assert "secret-device-code" not in text


def test_missing_sharepoint_token_fails_before_any_ams_upload(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC10: missing SharePoint token returns isError before any AMS upload and leaks no tokens/URLs."""
    img = tmp_path / "a.png"
    att = tmp_path / "a.pdf"
    img.write_bytes(png(2, 2))
    att.write_bytes(b"%PDF")

    server, wire, noted = _setup_live_media(settings, data, monkeypatch, sp_token=None)
    resp = _rpc(
        server,
        "tools/call",
        {
            "name": "send_message",
            "arguments": {"thread_id": GROUP, "images": [str(img)], "attachments": [str(att)]},
        },
    )
    assert "error" not in resp
    assert resp["result"]["isError"] is True
    text = resp["result"]["content"][0]["text"]
    assert "no SharePoint token" in text
    assert SK_SECRET not in text and "sp-token" not in text and "Bearer" not in text
    assert "https://" not in text and settings.asyncgw_host not in text and settings.contacts_host not in text
    assert wire.ams_objects == [] and wire.ams_uploads == []
    assert wire.posted == [] and noted == []


def test_ams_upload_failure_returns_redacted_tool_error(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC10: AMS failure returns isError (not -32603) with no token or URL leak."""
    img = tmp_path / "a.png"
    img.write_bytes(png(2, 2))
    server, wire, noted = _setup_live_media(settings, data, monkeypatch)
    wire.ams_fail["upload"] = 403

    resp = _rpc(
        server,
        "tools/call",
        {"name": "send_message", "arguments": {"thread_id": GROUP, "images": [str(img)]}},
    )
    assert "error" not in resp
    assert resp["result"]["isError"] is True
    text = resp["result"]["content"][0]["text"]
    assert "403" in text
    assert SK_SECRET not in text and "sp-token" not in text and "Bearer" not in text
    assert "https://" not in text and settings.asyncgw_host not in text and settings.contacts_host not in text
    assert wire.posted == [] and noted == []


def test_onedrive_second_upload_failure_deletes_first_uploaded_file(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC10: failure on 2nd OneDrive upload deletes the 1st uploaded file and leaks nothing."""
    first = tmp_path / "first.pdf"
    second = tmp_path / "second.pdf"
    first.write_bytes(b"%PDF-1")
    second.write_bytes(b"%PDF-2")

    server, wire, noted = _setup_live_media(settings, data, monkeypatch)
    uploads_seen = 0

    def fail_second(req: httpx.Request) -> httpx.Response | None:
        nonlocal uploads_seen
        if req.method == "PUT" and ":/content" in req.url.path:
            uploads_seen += 1
            if uploads_seen == 2:
                return httpx.Response(500, json={"error": {"code": "err", "message": "boom"}}, request=req)
        return None

    wire.custom_hook = fail_second
    resp = _rpc(
        server,
        "tools/call",
        {"name": "send_message", "arguments": {"thread_id": GROUP, "attachments": [str(first), str(second)]}},
    )
    assert "error" not in resp
    assert resp["result"]["isError"] is True
    text = resp["result"]["content"][0]["text"]
    assert "500" in text
    assert SK_SECRET not in text and "sp-token" not in text and "Bearer" not in text
    assert "https://" not in text and settings.asyncgw_host not in text and settings.contacts_host not in text
    assert wire.items == {}
    assert any(r.method == "DELETE" for r in wire.requests)
    assert wire.posted == [] and noted == []


def test_onedrive_share_failure_deletes_uploaded_files(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """049-AC10: OneDrive createLink share failure deletes uploaded files and leaks nothing."""
    doc = tmp_path / "doc.pdf"
    doc.write_bytes(b"%PDF")

    server, wire, noted = _setup_live_media(settings, data, monkeypatch)
    wire.fail["share"] = 403
    resp = _rpc(
        server,
        "tools/call",
        {"name": "send_message", "arguments": {"thread_id": GROUP, "attachments": [str(doc)]}},
    )
    assert "error" not in resp
    assert resp["result"]["isError"] is True
    text = resp["result"]["content"][0]["text"]
    assert "403" in text
    assert SK_SECRET not in text and "sp-token" not in text and "Bearer" not in text
    assert "https://" not in text and settings.asyncgw_host not in text and settings.contacts_host not in text
    assert wire.items == {}
    assert any(r.method == "DELETE" for r in wire.requests)
    assert wire.posted == [] and noted == []


@pytest.mark.parametrize("mode", ["http_400", "envelope_2xx"])
def test_post_refusal_4xx_or_2xx_envelope_deletes_uploaded_files(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """049-AC10: 4xx or 2xx-error-envelope post refusals delete uploaded OneDrive files."""
    doc = tmp_path / "doc.pdf"
    doc.write_bytes(b"%PDF")

    server, wire, noted = _setup_live_media(settings, data, monkeypatch)
    if mode == "http_400":
        wire.fail["post"] = 400
    else:

        def envelope(req: httpx.Request) -> httpx.Response | None:
            if req.method == "POST" and req.url.path.endswith("/messages"):
                return httpx.Response(200, json={"errorCode": 42, "message": "denied"}, request=req)
            return None

        wire.custom_hook = envelope

    resp = _rpc(
        server,
        "tools/call",
        {"name": "send_message", "arguments": {"thread_id": GROUP, "attachments": [str(doc)]}},
    )
    assert "error" not in resp
    assert resp["result"]["isError"] is True
    text = resp["result"]["content"][0]["text"]
    assert SK_SECRET not in text and "sp-token" not in text and "Bearer" not in text
    assert "https://" not in text and settings.asyncgw_host not in text and settings.contacts_host not in text
    assert wire.items == {}
    assert any(r.method == "DELETE" for r in wire.requests)
    assert noted == []


@pytest.mark.parametrize("mode", ["http_502", "transport"])
def test_post_5xx_or_transport_failure_keeps_uploaded_files(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """049-AC10: ambiguous 5xx or transport post failures keep uploaded OneDrive files and leak nothing."""
    doc = tmp_path / "doc.pdf"
    doc.write_bytes(b"%PDF")

    server, wire, noted = _setup_live_media(settings, data, monkeypatch)
    if mode == "http_502":
        wire.fail["post"] = 502
    else:

        def drop(req: httpx.Request) -> httpx.Response | None:
            if req.method == "POST" and req.url.path.endswith("/messages"):
                raise httpx.ReadTimeout(f"timeout on {req.url} with {SK_SECRET}", request=req)
            return None

        wire.custom_hook = drop

    resp = _rpc(
        server,
        "tools/call",
        {"name": "send_message", "arguments": {"thread_id": GROUP, "attachments": [str(doc)]}},
    )
    assert "error" not in resp
    assert resp["result"]["isError"] is True
    text = resp["result"]["content"][0]["text"]
    assert ("502" in text) if mode == "http_502" else ("network error" in text)
    assert SK_SECRET not in text and "sp-token" not in text and "Bearer" not in text
    assert "https://" not in text and settings.asyncgw_host not in text and settings.contacts_host not in text
    assert len(wire.items) == 1
    assert not any(r.method == "DELETE" for r in wire.requests)
    assert noted == []


@pytest.mark.parametrize("shape", ["msal_network", "disk_io"])
def test_oserror_in_sharepoint_token_or_file_read_returns_redacted_tool_error(
    settings: Settings, data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    """049-AC10: OSError (MSAL requests.RequestException or file read I/O) is isError, never -32603."""
    import errno

    import requests

    doc = tmp_path / "doc.pdf"
    doc.write_bytes(b"%PDF")
    server, wire, noted = _setup_live_media(settings, data, monkeypatch)

    if shape == "msal_network":
        monkeypatch.setattr(
            server.session.source,
            "sharepoint_token",
            lambda host: (_ for _ in ()).throw(
                requests.exceptions.ConnectionError(
                    "HTTPSConnectionPool(host='login.microsoftonline.com', port=443): "
                    "Max retries exceeded with url: /t/oauth2/v2.0/token"
                )
            ),
        )
    else:
        monkeypatch.setattr(
            files,
            "_read",
            lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EIO, "Input/output error", str(doc))),
        )

    resp = _rpc(
        server,
        "tools/call",
        {"name": "send_message", "arguments": {"thread_id": GROUP, "attachments": [str(doc)]}},
    )
    assert "error" not in resp
    assert resp["result"]["isError"] is True
    text = resp["result"]["content"][0]["text"]
    assert ("network error" in text) if shape == "msal_network" else ("Input/output error" in text)
    assert "login.microsoftonline.com" not in text and "oauth2" not in text
    assert str(doc) not in text
    assert SK_SECRET not in text and "sp-token" not in text and "https://" not in text
    assert noted == []


# --- 049-AC11: shared file helpers preserved in cli.py and mcp.py ---


def test_shared_file_helpers_are_exposed_by_cli_and_reused_by_mcp() -> None:
    """049-AC11: cli._open_regular and cli._read_image stay exposed and point to files.py helpers."""
    assert cli._open_regular is files.open_regular
    assert cli._read_image is files.read_image
    assert M.open_regular is files.open_regular
    assert M.read_image is files.read_image


# --- 049-AC12: tool descriptions and README documentation ---


def test_send_message_descriptions_and_readme_document_media_rules(settings: Settings, data: Path) -> None:
    """049-AC12: tools/list and README.md document images, attachments, limits, paths, and send_at."""
    tools = _rpc(_server(settings, data), "tools/list")["result"]["tools"]
    send_spec = next(t for t in tools if t["name"] == "send_message")
    props = send_spec["inputSchema"]["properties"]
    tool_docs = " ".join(
        [
            send_spec["description"],
            props["text"]["description"],
            props["images"]["description"],
            props["attachments"]["description"],
            props["send_at"]["description"],
        ]
    )
    for token in ("images", "attachments", "8", "10 MiB", "40 MiB", "10", "100 MiB", "absolute", "send_at"):
        assert token in tool_docs
    assert "text" in send_spec["description"] and "non-empty" in send_spec["description"]
    assert "config" in send_spec["description"] and ".env" in send_spec["description"]

    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    mcp_start = readme.index("`mcp` serves your Teams")
    mcp_end = readme.index("\n`follow` (spec 044)", mcp_start)
    mcp_section = readme[mcp_start:mcp_end]
    for token in (
        "images",
        "attachments",
        "8 images",
        "10 MiB",
        "40 MiB",
        "10 files",
        "100 MiB",
        "absolute local file paths",
        "config_dir",
        ".env",
        "optional",
        "send_at",
    ):
        assert token in mcp_section
