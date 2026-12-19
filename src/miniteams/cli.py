"""miniteams CLI entrypoint."""

import argparse
import contextlib
import json
import os
import stat
import sys
from collections.abc import Callable
from datetime import UTC
from pathlib import Path
from typing import Any, BinaryIO

import structlog

from ._io import force_blocking_stdout
from .auth import AuthUnavailable, acquire_aad_token
from .config import Settings
from .logging import setup_logging
from .send import NOTES_THREAD, valid_reaction_key
from .skype import exchange_skype_token, persist_skype_token
from .trouter import get_or_create_epid, handshake, trouter_info

log = structlog.get_logger()

_NET_RETRIES = 4  # consecutive transport failures an archive run may burn before giving up
_NET_RETRY_MAX_BACKOFF = 30.0


def _ensure_skype_token(settings: Settings) -> tuple[dict[str, Any], str]:
    """Silent AAD (cached) → fresh skype token. Returns (aad_result, skype_token)."""
    aad = acquire_aad_token(settings)
    skype = exchange_skype_token(settings, aad["access_token"])
    return aad, skype["skype_token"]


def _mask(token: str, keep: int = 12) -> str:
    if len(token) <= keep * 2:
        return f"<{len(token)} chars>"
    return f"{token[:keep]}…{token[-keep:]} ({len(token)} chars)"


def cmd_login(settings: Settings, args: argparse.Namespace) -> int:
    """M0: prove client_id/scope/authz by minting an AAD token and a skype token."""
    aad = acquire_aad_token(settings)
    access_token = aad["access_token"]
    log.info("aad_token_acquired", expires_in=aad.get("expires_in"))

    skype = exchange_skype_token(settings, access_token)
    path = persist_skype_token(settings, skype)
    log.info("skype_token_persisted", path=str(path))

    print(f"\n--- M0: tokens acquired ({'FULL' if args.raw else 'masked'}) ---", file=sys.stderr)
    if args.raw:
        print(f"AAD access_token:\n{access_token}\n")
        print(f"Skype token:\n{skype['skype_token']}\n")
    else:
        print(f"AAD access_token: {_mask(access_token)}")
        print(f"Skype token:      {_mask(skype['skype_token'])}")
    return 0


def cmd_handshake(settings: Settings, args: argparse.Namespace) -> int:
    """M1: info call → surl+connectparams; session handshake → sessionId."""
    _, skype_token = _ensure_skype_token(settings)
    epid = get_or_create_epid(settings)
    info = trouter_info(settings, skype_token, epid)
    session_id = handshake(settings, info, skype_token, epid)

    print("\n--- M1: trouter handshake ---", file=sys.stderr)
    print(f"epid:          {epid}")
    print(f"socketio:      {info['socketio']}")
    print(f"surl:          {info['surl']}")
    print(f"connectparams: {sorted(info['connectparams'])}")
    print(f"sessionId:     {session_id}")
    return 0


def _open_regular(path: Path) -> BinaryIO:
    """`path` opened for reading if it is a regular file; ValueError for anything else."""
    try:
        # A FIFO or a device would block or never end (/dev/zero): refused before the open.
        if not stat.S_ISREG(os.stat(path).st_mode):
            raise ValueError(f"{path.name}: not a regular file")
        # Non-blocking and re-checked on the fd: a swap to a FIFO after the stat cannot hang us.
        fh = os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb")
    except OSError as exc:
        raise ValueError(f"{path.name}: {exc.strerror or exc}") from exc
    if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
        fh.close()
        raise ValueError(f"{path.name}: not a regular file")
    return fh


def _read_image(path: Path, limit: int) -> bytes:
    """A regular file's bytes, at most `limit`; ValueError for anything else."""
    with _open_regular(path) as fh:
        try:
            data = fh.read(limit + 1)  # a file growing past the cap is caught too
        except OSError as exc:
            raise ValueError(f"{path.name}: {exc.strerror or exc}") from exc
    if len(data) > limit:
        raise ValueError(f"{path.name}: over {limit >> 20} MiB")
    return data


def cmd_send(settings: Settings, args: argparse.Namespace) -> int:
    """Send a message — defaults to your own Notes (write-safe target)."""
    from .files import check_files
    from .images import MAX_IMAGE_BYTES, check_batch

    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    elif args.text is not None:
        text = args.text
    elif args.image or args.attach:
        text = ""
    else:
        log.error("send_no_input", hint="provide TEXT, --file, --image or --attach")
        return 2

    from .send import too_long

    # Before auth and uploads: nothing to clean up after. An `@Name` needs the roster, hence the token:
    # that text is rendered in _send, still before any upload.
    rendered: tuple[str, dict[str, Any] | None] | None = None
    if args.html:
        if too_long(text, is_html=True):
            log.error("send_too_long", hint="Teams caps a message at 28 KiB of HTML")
            return 2
    elif (
        not _holds_mention(text)
        # Without an `@Name` render_outgoing asks neither the roster nor me.
        and (rendered := _rendered(text, args.thread, lambda: None, lambda: "")) is None
    ):
        return 2
    with contextlib.ExitStack() as opened:
        images: list[tuple[str, bytes]] = []
        attached: list[tuple[str, BinaryIO, int]] = []
        try:  # before auth: a bad file never costs a login
            if args.image:
                images = [(Path(path).name, _read_image(Path(path), MAX_IMAGE_BYTES)) for path in args.image]
                check_batch([data for _, data in images])
            if args.attach:
                check_files([(Path(path).name, 0) for path in args.attach])  # the count, before any open
                for path in args.attach:
                    fh = opened.enter_context(_open_regular(Path(path)))
                    attached.append((Path(path).name, fh, os.fstat(fh.fileno()).st_size))
                check_files([(name, size) for name, _, size in attached])
        except ValueError as exc:
            log.error("send_bad_file", error=str(exc))
            return 2
        return _send(settings, args, text, rendered, images, attached)


def _holds_mention(text: str) -> bool:
    """compose.holds_mention; False for a text compose refuses: _rendered then logs why, before any login."""
    from .compose import holds_mention

    try:
        return holds_mention(text)
    except ValueError:
        return False


def _rendered(
    text: str,
    thread_id: str,
    members: Callable[[], list[dict[str, Any]] | None],
    me: Callable[[], str],
    event: str = "send_refused",
) -> tuple[str, dict[str, Any] | None] | None:
    """`text` rendered and its mentions resolved as MCP sends it (spec 029); None, logged, when refused."""
    from .compose import render_outgoing

    try:
        return render_outgoing(text, thread_id, members, me)
    except ValueError as exc:
        log.error(event, reason=str(exc))
        return None


def _rendered_on_roster(
    settings: Settings,
    aad: dict[str, Any],
    skype_token: str,
    text: str,
    thread_id: str,
    event: str = "send_refused",
) -> tuple[str, dict[str, Any] | None] | None:
    """`_rendered` once signed in: the chat's roster and my MRI at hand."""
    from .auth import self_mri

    token = str(aad.get("access_token") or "")
    return _rendered(
        text,
        thread_id,
        lambda: _roster(settings, skype_token, token, thread_id),
        lambda: self_mri(token),
        event,
    )


def _roster(settings: Settings, skype_token: str, bearer: str, thread_id: str) -> list[dict[str, Any]] | None:
    """The chat's members from the chat service, as MCP fetches them; None when they cannot be had."""
    import asyncio

    from .directory import Directory

    directory = Directory(settings)
    directory.set_token(skype_token, bearer)
    info = asyncio.run(directory.thread(thread_id))
    return None if info is None else list(info["members"])


def _send(
    settings: Settings,
    args: argparse.Namespace,
    text: str,
    rendered: tuple[str, dict[str, Any] | None] | None,
    images: list[tuple[str, bytes]],
    attached: list[tuple[str, BinaryIO, int]],
) -> int:
    from .auth import self_mri, token_source
    from .send import before_images, images_body, send_images, send_message

    aad, skype_token = _ensure_skype_token(settings)
    display_name = token_source(settings).display_name()
    token = str(aad.get("access_token") or "")
    if not args.html and rendered is None:
        rendered = _rendered_on_roster(settings, aad, skype_token, text, args.thread)
        if rendered is None:
            return 2
    props: dict[str, Any] | None = None
    if rendered is not None:
        content, props = rendered
        text = before_images(content) if images else content
    is_html = args.html or rendered is not None
    if attached:
        from .files import onedrive, send_files

        drive = onedrive(settings, token, token_source(settings).sharepoint_token)
        if images:
            text = images_body(settings, skype_token, args.thread, text, images, is_html=is_html)
        send_files(
            settings,
            skype_token,
            drive,
            self_mri(token),
            args.thread,
            text,
            attached,
            display_name,
            is_html=is_html or bool(images),
            properties=props,
        )
    elif images:
        send_images(
            settings, skype_token, args.thread, text, images, display_name, is_html=is_html, properties=props
        )
    else:
        send_message(
            settings, skype_token, args.thread, text, display_name, is_html=is_html, properties=props
        )
    print(f"sent → {args.thread}", file=sys.stderr)
    return 0


# Re-sent every 5 s, the indicator stayed up without a gap in the Teams client (2026-10-01).
_TYPING_RESEND = 5.0


def cmd_typing(settings: Settings, args: argparse.Namespace) -> int:
    """Show your typing indicator in a chat: once, or held for about --for seconds."""
    import time

    from .send import send_typing

    _, skype_token = _ensure_skype_token(settings)
    # ponytail: the skype token is not refreshed, a hold longer than its ~45 min life fails.
    deadline = time.monotonic() + args.duration
    try:
        while True:
            send_typing(settings, skype_token, args.thread)
            if deadline - time.monotonic() <= _TYPING_RESEND:
                break
            time.sleep(_TYPING_RESEND)
    except KeyboardInterrupt:
        log.info("interrupted")
    print(f"typing → {args.thread}", file=sys.stderr)
    return 0


def _message_target(args: argparse.Namespace) -> tuple[str, str]:
    """(thread, message id) from a Teams deep link, else a bare message id + --thread."""
    from .send import parse_message_link

    return parse_message_link(args.target) or (args.thread, args.target)


def cmd_update(settings: Settings, args: argparse.Namespace) -> int:
    """Edit a previously-sent message, identified by id or a Teams deep link, rendered as `send` renders."""
    from .send import edit_message, too_long

    thread_id, message_id = _message_target(args)
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    elif args.text is not None:
        text = args.text
    else:
        log.error("update_no_input", hint="provide TEXT or --file")
        return 2

    rendered: tuple[str, dict[str, Any] | None] | None = None
    if args.html:
        if too_long(text, is_html=True):
            log.error("update_too_long", hint="Teams caps a message at 28 KiB of HTML")
            return 2
    elif (
        not _holds_mention(text)
        and (rendered := _rendered(text, thread_id, lambda: None, lambda: "", "update_refused")) is None
    ):
        return 2  # refused before any login, as send does
    aad, skype_token = _ensure_skype_token(settings)
    if not args.html and rendered is None:
        rendered = _rendered_on_roster(settings, aad, skype_token, text, thread_id, "update_refused")
        if rendered is None:
            return 2
    content, props = rendered or (text, None)
    edit_message(settings, skype_token, thread_id, message_id, content, is_html=True, properties=props)
    print(f"edited → {thread_id}/{message_id}", file=sys.stderr)
    return 0


def cmd_react(settings: Settings, args: argparse.Namespace) -> int:
    """Add or remove your reaction on a message, identified by id or a Teams deep link."""
    from .send import react

    thread_id, message_id = _message_target(args)
    _, skype_token = _ensure_skype_token(settings)
    react(settings, skype_token, thread_id, message_id, args.key, remove=args.remove)
    print(
        f"{'unreacted' if args.remove else 'reacted'} {args.key} → {thread_id}/{message_id}", file=sys.stderr
    )
    return 0


def cmd_emojis(settings: Settings, args: argparse.Namespace) -> int:
    """List the organisation's custom emojis with their creator and creation date."""
    import asyncio

    from .auth import token_source
    from .emojis import list_emojis

    aad, skype_token = _ensure_skype_token(settings)
    csa_token = token_source(settings).csa_token()
    if not csa_token:
        log.error("csa_token_unavailable", hint="run `miniteams login`")
        return 1
    bearer = str(aad["access_token"])
    asyncio.run(
        list_emojis(settings, skype_token, bearer, csa_token, jsonl=args.jsonl, download=args.download)
    )
    return 0


def cmd_dump(settings: Settings, args: argparse.Namespace) -> int:
    """Dump a conversation's full message history (default: your Notes)."""
    import asyncio

    from .dump import dump_conversation

    aad, skype_token = _ensure_skype_token(settings)
    bearer = str(aad["access_token"])
    asyncio.run(
        dump_conversation(
            settings, skype_token, args.thread, args.page_size, args.max_pages, args.jsonl, bearer
        )
    )
    return 0


def cmd_chats(settings: Settings, args: argparse.Namespace) -> int:
    """List recent chats (default: private 1:1/group only), newest activity first."""
    import asyncio

    from .chats import list_chats, parse_when

    since = parse_when(args.since) if args.since else None
    until = parse_when(args.until, end=True) if args.until else None
    aad, skype_token = _ensure_skype_token(settings)
    bearer = str(aad["access_token"])
    asyncio.run(list_chats(settings, skype_token, bearer, args.limit, since, until, args.all, args.jsonl))
    return 0


def cmd_web(settings: Settings, args: argparse.Namespace) -> int:
    """Serve the live conversation-list widget on a loopback address (spec 002)."""
    import asyncio
    from pathlib import Path

    from .auth import self_mri, token_source
    from .web import run

    aad, skype_token = _ensure_skype_token(settings)
    bearer = str(aad["access_token"])
    me = self_mri(str(aad["access_token"]))
    if not me:
        log.warning("self_mri_unknown")  # mentions cannot be detected; the list still works
    try:
        asyncio.run(
            run(
                settings,
                skype_token,
                bearer,
                args.limit,
                args.bind,
                args.reactions,
                args.opener,
                args.open_scheme,
                args.browser,
                me=me,
                me_name=token_source(settings).display_name(),
                data_dir=Path(args.data_dir),
            )
        )
    except KeyboardInterrupt:
        log.info("interrupted")
    return 0


def cmd_widget(settings: Settings, args: argparse.Namespace) -> int:
    """The widget in its own window with a tray icon, on the running `miniteams web` (spec 024)."""
    from .widget import run

    return run(settings)


def cmd_archive(settings: Settings, args: argparse.Namespace) -> int:
    """Build/refresh a resumable local archive of chats under data/ (see spec 001)."""
    import asyncio
    import time
    from pathlib import Path

    import httpx

    from .archive import RefreshingToken, run_archive
    from .auth import token_source

    if args.follow and not _follow_extra_ok(settings):
        args.follow = False  # 044-AC17: the archive keeps running, without the trigger
    # Acquire once (may prompt), then hand a self-refreshing provider to the run: a full-account
    # archive outlives the ~45-min skype token, so it must be re-minted mid-run.
    source = token_source(settings)
    source.acquire()
    provider = RefreshingToken(settings, source)
    if args.live:
        from .archive_live import run_live

        try:
            asyncio.run(
                run_live(
                    settings,
                    Path(args.data_dir),
                    token_provider=provider,
                    include_all=args.all,
                    download_media=not args.no_media,
                    download_avatars=not args.no_avatars,
                    media_types=args.media,
                    reconcile=args.live,
                    verify_media=args.verify_media,
                    follow=args.follow,
                )
            )
        except KeyboardInterrupt:
            log.info("interrupted")
            return 0
        log.error("archive_stopped", reason="auth_expired", hint="run `miniteams login`")
        return 1
    net_failures = 0
    try:
        while True:
            try:
                auth_expired = asyncio.run(
                    run_archive(
                        settings,
                        Path(args.data_dir),
                        token_provider=provider,
                        thread=args.thread,
                        include_all=args.all,
                        download_media=not args.no_media,
                        download_avatars=not args.no_avatars,
                        media_types=args.media,
                        verify_media=args.verify_media,
                        assets_only=args.assets_only,
                        retry_denied=args.retry_denied,
                        retry_assets=args.retry_assets,
                        recheck_since=args.recheck_since,
                    )
                )
            # OSError also covers msal's transport layer: requests.exceptions.RequestException
            # subclasses it, so a reset during a token refresh lands here too.
            except (OSError, AuthUnavailable, httpx.TransportError, httpx.HTTPStatusError) as exc:
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
                    raise  # 401/403/404 do not heal by waiting
                reason = "auth" if isinstance(exc, AuthUnavailable) else "network"
                net_failures += 1
                if net_failures > _NET_RETRIES:
                    log.error("archive_stopped", reason=reason, attempts=net_failures, error=str(exc))
                    return 1
                delay = min(2.0**net_failures, _NET_RETRY_MAX_BACKOFF)
                log.warning(
                    "archive_retry",
                    reason=reason,
                    attempt=net_failures,
                    of=_NET_RETRIES,
                    delay=delay,
                    error=str(exc),
                )
                time.sleep(delay)
                continue  # the archive is reentrant: a fresh run resumes where this one died
            net_failures = 0  # a run that reached its recap clears the streak
            if auth_expired:
                log.error("archive_stopped", reason="auth_expired", hint="run `miniteams login`")
                return 1
            if args.loop is None:
                return 0
            log.info("archive_loop_sleep", seconds=args.loop)
            time.sleep(args.loop)
    except KeyboardInterrupt:
        log.info("interrupted")
        return 0


def cmd_watch(settings: Settings, args: argparse.Namespace) -> int:
    """Print one JSON line per live event matching the criteria (spec 009)."""
    import asyncio

    from .watch import run_watch

    try:
        return asyncio.run(run_watch(settings, args.watch))
    except KeyboardInterrupt:
        return 0


def cmd_mcp(settings: Settings, args: argparse.Namespace) -> int:
    """Serve the MCP tools over stdin/stdout (spec 008)."""
    from pathlib import Path

    from .mcp import Server

    return Server(settings, Path(args.data_dir), read_only=args.read_only).serve()


def cmd_names(settings: Settings, args: argparse.Namespace) -> int:
    """038-AC5: name everyone the archive names (call records, member events, senders), reading it only."""
    import sqlite3

    from .archive_store import chat_dirs, name_fields
    from .directory import Directory, roster_entries
    from .messages import message_names

    data_dir = Path(args.data_dir)
    try:
        folders = chat_dirs(data_dir)
        rosters = roster_entries(data_dir / "index.db")
    except (OSError, sqlite3.Error) as exc:
        log.error("names_sweep_no_archive", data_dir=str(data_dir), error=str(exc))
        return 1
    directory = Directory(settings)
    # Every run, not once like the long-running processes' import: rosters change between sweeps.
    directory.note_entries(rosters)
    named = {e[0] for e in rosters}
    read = 0
    for folder in folders:
        try:
            for page in name_fields(folder):
                entries = [e for message in page for e in message_names(message)]
                named.update(e[0] for e in entries)
                directory.note_entries(entries)
        except (OSError, sqlite3.Error) as exc:  # missing, locked or corrupt: the others still count
            log.warning("names_sweep_chat_skipped", chat_dir=str(folder), error=str(exc))
            continue
        read += 1
    print(f"{read}/{len(folders)} chats read, {len(named)} people named")
    return 0 if directory.flush() else 1


def _follow_extra_ok(settings: Settings) -> bool:
    """044-AC10, AC15: a call it cannot transcribe is never joined."""
    from .follow import stt_ready

    if fix := stt_ready(settings):
        log.error("follow_not_ready", engine=settings.stt_engine, fix=fix)
        return False
    return True


def cmd_follow(settings: Settings, args: argparse.Namespace) -> int:
    """Meeting follower (spec 044): the trigger, a call's follower (--call-file), switch and skip list."""
    from . import follow
    from .presence import same_chat

    data_dir = Path(args.data_dir)
    if args.capture:
        settings.follow_capture = Path(args.capture).resolve()
    if args.call is not None or args.call_file is not None:
        if not _follow_extra_ok(settings):
            return 1
        if args.call_file is not None:
            payload = follow.read_push(Path(args.call_file))
        else:  # a trigger started before --call-file
            try:
                loaded = json.loads(args.call)
            except ValueError:
                loaded = None
            payload = loaded if isinstance(loaded, dict) else None
        return follow.run_call(settings, data_dir.resolve(), payload)
    if args.enable or args.disable or args.skip or args.unskip or args.status:
        switch = follow.load_switch(settings)
        if switch is None:
            return 1  # never overwrite a file the user may be editing
        enabled, skip = switch
        if args.enable or args.disable:
            enabled = bool(args.enable)
        # Same chat as the trigger matches: either spelling of a 1:1 id is one entry.
        if args.skip and not any(same_chat(t, args.skip) for t in skip):
            skip = [*skip, args.skip]
        if args.unskip:
            skip = [t for t in skip if not same_chat(t, args.unskip)]
        if not args.status:
            follow.save_switch(settings, enabled, skip)
            # Saved first: a follower launched meanwhile reads the new switch, a running one is stopped.
            if args.disable:
                follow.stop_running(settings)
            elif args.skip:
                follow.stop_running(settings, args.skip)
        print(json.dumps({"enabled": enabled, "skip": skip}))
        return 0
    if not _follow_extra_ok(settings):
        return 1
    import asyncio

    from .stream import run_forever

    async def ignore(_obj: dict[str, Any]) -> None:
        return None  # chat events: this socket only hosts the call trigger

    settings.use_device_code = True  # long-running, often headless: as `stream`
    try:
        asyncio.run(
            run_forever(
                settings,
                on_event=ignore,
                epid_name="endpoint_id-follow",
                on_call=follow.trigger(settings, data_dir),
            )
        )
    except KeyboardInterrupt:
        log.info("interrupted")
        return 0
    log.error("follow_stopped", reason="auth_expired", hint="run `miniteams login`")
    return 1


def cmd_stream(settings: Settings, args: argparse.Namespace) -> int:
    """Full chain → websocket → authenticate → register → stream, with auto-reconnect (M2-M4)."""
    import asyncio

    from .directory import Directory
    from .stream import run_forever

    # Stream is long-running and often headless (server/SSH) where a localhost browser redirect
    # can't complete: device-code even under `--browser-login`. A cached token still goes silent.
    settings.use_device_code = True
    directory = Directory(settings)
    directory.media = args.media
    try:
        asyncio.run(run_forever(settings, args.jsonl, args.raw, args.typing, directory=directory))
    except KeyboardInterrupt:
        log.info("interrupted")
    return 0


def _positive_int(value: str) -> int:
    # --loop 0 would hot-loop the API with no pause; negatives crash time.sleep. Reject both.
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return n


def _utc_floor(value: str) -> str:
    """ISO date/datetime → UTC `YYYY-MM-DDTHH:MM:SS`, comparable as text with message timestamps."""
    from .chats import parse_when

    try:
        return parse_when(value).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid ISO date/datetime: {value!r}") from exc


def _media_list(value: str) -> frozenset[str]:
    from .attachments import MEDIA_TYPES

    names = [n.strip() for n in value.split(",")]
    valid = ", ".join(MEDIA_TYPES)
    if not all(names):
        raise argparse.ArgumentTypeError(f"empty type in {value!r}; valid types: {valid}")
    unknown = [n for n in names if n not in MEDIA_TYPES]
    if unknown:
        raise argparse.ArgumentTypeError(f"unknown type {unknown[0]!r}; valid types: {valid}")
    if len(set(names)) != len(names):
        raise argparse.ArgumentTypeError(f"duplicate type in {value!r}; valid types: {valid}")
    return frozenset(names)


_MEDIA_HELP = (
    "comma-separated attachment types to download (default: images,files,transcripts): "
    "images = inline pictures; files = shared documents and other attachments (card and "
    "recording thumbnails); transcripts = meeting transcripts, every format served; "
    "videos = meeting recordings and shared video files (large)"
)


def _reaction_key(value: str) -> str:
    if not valid_reaction_key(value):
        raise argparse.ArgumentTypeError("a Teams reaction key, without spaces")
    return value


def _non_empty(value: str) -> str:
    if not value:
        raise argparse.ArgumentTypeError("must not be empty")
    return value


def _non_negative_int(value: str) -> int:
    n = int(value)
    if n < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return n


def _cli_substrate_token(settings: Settings) -> str | None:
    from .auth import token_source

    try:
        return token_source(settings).substrate_token()
    except Exception:  # noqa: BLE001 — degrade gracefully to local names.db
        return None


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def cmd_people(settings: Settings, args: argparse.Namespace) -> int:
    """Search people via native Substrate suggestions merged with local names.db."""
    from .group_chat import search_people

    query = (args.query or "").strip()
    if not query:
        print("people: query must not be empty", file=sys.stderr)
        return 2
    hits = search_people(
        settings,
        query,
        substrate_token=_cli_substrate_token(settings),
        limit=args.limit,
    )
    if args.as_json:
        _print_json(hits)
        return 0
    if not hits:
        print("no matching people", file=sys.stderr)
        return 0
    for p in hits:
        parts = [p["name"] or "?"]
        if p["email"]:
            parts.append(f"<{p['email']}>")
        if p["job_title"]:
            parts.append(f"[{p['job_title']}]")
        parts.append(p["mri"])
        parts.append(f"({p['source']})")
        print("  ".join(parts))
    return 0


def cmd_chat_create(settings: Settings, args: argparse.Namespace) -> int:
    """Create a named private group chat, optionally importing members from other chats."""
    from .auth import self_mri, token_source
    from .group_chat import clean_topic, collect_members, create_group_chat, parse_thread_ref
    from .send import too_long

    people = list(args.people or [])
    from_chats = list(args.from_chat or [])
    exclude = list(args.exclude or [])
    if not people and not from_chats:
        print("chat create: specify at least one person or --from-chat", file=sys.stderr)
        return 2
    try:
        topic = clean_topic(args.topic, required=False)
        from_chats = [parse_thread_ref(src) for src in from_chats]
    except ValueError as exc:
        print(f"chat create: {exc}", file=sys.stderr)
        return 2
    if args.message and args.message.strip() and too_long(args.message):
        print("chat create: message too long for Teams", file=sys.stderr)
        return 2

    aad, skype_token = _ensure_skype_token(settings)
    me = self_mri(str(aad.get("access_token") or ""))
    if not me:
        print("chat create: token has no oid claim", file=sys.stderr)
        return 1
    sub_tok = _cli_substrate_token(settings)
    try:
        kept, _skipped, excluded = collect_members(
            settings,
            skype_token,
            people=people,
            from_chats=from_chats,
            exclude=exclude,
            skip_mris={me},
            substrate_token=sub_tok,
        )
    except ValueError as exc:
        print(f"chat create: {exc}", file=sys.stderr)
        return 2
    if not kept:
        print("chat create: no other members left after exclusions", file=sys.stderr)
        return 2

    if args.dry_run:
        plan = {
            "dry_run": True,
            "topic": topic,
            "members": kept,
            "excluded": excluded,
            "message": args.message,
        }
        if args.as_json:
            _print_json(plan)
        else:
            if topic:
                print(f"topic: {topic}", file=sys.stderr)
            for m in kept:
                print(f"  + {m['name'] or '?'}  {m['mri']}", file=sys.stderr)
            for m in excluded:
                print(f"  - excluded: {m['name'] or '?'}  {m['mri']}", file=sys.stderr)
            print(f"dry-run: would create group chat with {len(kept) + 1} members", file=sys.stderr)
        return 0

    display_name = token_source(settings).display_name()
    thread_id = create_group_chat(
        settings,
        skype_token,
        me,
        [m["mri"] for m in kept],
        topic=topic,
        message=args.message,
        display_name=display_name,
    )
    if args.as_json:
        _print_json(
            {
                "thread_id": thread_id,
                "topic": topic,
                "members": kept,
                "excluded": excluded,
            }
        )
    else:
        print(thread_id)
    return 0


def cmd_chat_add(settings: Settings, args: argparse.Namespace) -> int:
    """Add people (and/or another chat's human members) to an existing private group chat."""
    from .group_chat import (
        add_members,
        collect_members,
        fetch_thread_roster,
        parse_history,
        parse_thread_ref,
        require_group_chat,
    )

    people = list(args.people or [])
    from_chats = list(args.from_chat or [])
    exclude = list(args.exclude or [])
    if not people and not from_chats:
        print("chat add: specify at least one person or --from-chat", file=sys.stderr)
        return 2
    try:
        tid = require_group_chat(args.thread)
        from_chats = [parse_thread_ref(src) for src in from_chats]
        share_ms, history_label = parse_history(args.history)
    except ValueError as exc:
        print(f"chat add: {exc}", file=sys.stderr)
        return 2

    _, skype_token = _ensure_skype_token(settings)
    sub_tok = _cli_substrate_token(settings)
    existing = fetch_thread_roster(settings, skype_token, tid)
    existing_mris = {m["mri"] for m in existing}
    try:
        kept, skipped, excluded = collect_members(
            settings,
            skype_token,
            people=people,
            from_chats=from_chats,
            exclude=exclude,
            skip_mris=existing_mris,
            substrate_token=sub_tok,
        )
    except ValueError as exc:
        print(f"chat add: {exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        plan = {
            "dry_run": True,
            "thread_id": tid,
            "history": history_label,
            "to_add": kept,
            "skipped_existing": skipped,
            "excluded": excluded,
        }
        if args.as_json:
            _print_json(plan)
        else:
            for m in kept:
                print(f"  + {m['name'] or '?'}  {m['mri']}", file=sys.stderr)
            print(
                f"dry-run: would add {len(kept)} ({len(skipped)} already present, "
                f"{len(excluded)} excluded, history={history_label})",
                file=sys.stderr,
            )
        return 0

    if kept:
        add_members(settings, skype_token, tid, [m["mri"] for m in kept], share_history_time=share_ms)
    if args.as_json:
        _print_json(
            {
                "thread_id": tid,
                "added": kept,
                "skipped_existing": skipped,
                "excluded": excluded,
                "history": history_label,
            }
        )
    elif kept:
        print(
            f"added {len(kept)} → {tid} ({len(skipped)} already present, history={history_label})",
            file=sys.stderr,
        )
    else:
        print(f"nothing to add ({len(skipped)} already in {tid})", file=sys.stderr)
    return 0


def cmd_chat_remove(settings: Settings, args: argparse.Namespace) -> int:
    """Remove a member (or 'me' to leave) from a private group chat."""
    from .auth import self_mri
    from .group_chat import remove_member, require_group_chat, resolve_member_target

    if not (args.person or "").strip():
        print("chat remove: person must not be empty", file=sys.stderr)
        return 2
    try:
        tid = require_group_chat(args.thread)
    except ValueError as exc:
        print(f"chat remove: {exc}", file=sys.stderr)
        return 2

    aad, skype_token = _ensure_skype_token(settings)
    me = self_mri(str(aad.get("access_token") or ""))
    sub_tok = _cli_substrate_token(settings)
    try:
        target = resolve_member_target(
            settings,
            skype_token,
            tid,
            args.person,
            creator_mri=me,
            substrate_token=sub_tok,
        )
    except ValueError as exc:
        print(f"chat remove: {exc}", file=sys.stderr)
        return 2

    remove_member(settings, skype_token, tid, target["mri"])
    if args.as_json:
        _print_json({"thread_id": tid, "removed": target})
    else:
        label = target["name"] or target["mri"]
        print(
            f"removed {label} from {tid} (note: previously shared history remains readable)",
            file=sys.stderr,
        )
    return 0


def cmd_chat_rename(settings: Settings, args: argparse.Namespace) -> int:
    """Set or change the topic of an existing private group chat."""
    from .group_chat import clean_topic, rename_chat, require_group_chat

    try:
        tid = require_group_chat(args.thread)
        cleaned = clean_topic(args.topic, required=True)
        assert cleaned is not None
    except ValueError as exc:
        print(f"chat rename: {exc}", file=sys.stderr)
        return 2

    _, skype_token = _ensure_skype_token(settings)
    rename_chat(settings, skype_token, tid, cleaned)
    if args.as_json:
        _print_json({"thread_id": tid, "topic": cleaned})
    else:
        print(f"renamed {tid} → {cleaned}", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="miniteams",
        description="Personal Microsoft Teams client: stream, archive, send, MCP, web UI, meeting follower.",
        allow_abbrev=False,
    )
    login_mode = parser.add_mutually_exclusive_group()
    login_mode.add_argument(
        "--browser-login",
        action="store_true",
        help="sign in through the Azure CLI browser flow, then get the Teams scope via FOCI",
    )
    login_mode.add_argument(
        "--device-code",
        action="store_true",
        help="force device code (the default unless MINITEAMS_USE_DEVICE_CODE=false)",
    )
    parser.add_argument("--log-level", default=None, help="override MINITEAMS_LOG_LEVEL")
    sub = parser.add_subparsers(dest="command", required=True)

    p_login = sub.add_parser("login", help="acquire + cache AAD and skype tokens (M0)")
    p_login.add_argument("--raw", action="store_true", help="print full tokens (secrets!)")
    p_login.set_defaults(func=cmd_login)

    p_handshake = sub.add_parser("handshake", help="trouter info + session handshake (M1)")
    p_handshake.set_defaults(func=cmd_handshake)

    p_dump = sub.add_parser("dump", help="dump a conversation's full message history")
    p_dump.add_argument(
        "--thread", default=NOTES_THREAD, help="conversation/thread id (default: Notes to self)"
    )
    p_dump.add_argument("--page-size", type=int, default=30, help="messages per page")
    p_dump.add_argument("--max-pages", type=int, default=0, help="0 = fetch all pages")
    p_dump.add_argument(
        "--jsonl", action="store_true", help="emit full-detail JSON per line (no media download)"
    )
    p_dump.set_defaults(func=cmd_dump)

    p_send = sub.add_parser("send", help="send a message (default target: your Notes)")
    p_send.add_argument("text", nargs="?", help="message text (omit when using --file)")
    p_send.add_argument("--file", help="read message body from this file instead of TEXT")
    p_send.add_argument(
        "--html",
        action="store_true",
        help="send TEXT/--file as raw RichText/Html, verbatim: no markdown, no @mention resolution",
    )
    p_send.add_argument(
        "--thread",
        default=NOTES_THREAD,
        help="target conversation/thread id (default: Notes to self)",
    )
    p_send.add_argument(
        "--image",
        action="append",
        metavar="FILE",
        help="attach an inline image (PNG, JPEG, GIF, WebP); repeat for several, sent after the text",
    )
    p_send.add_argument(
        "--attach",
        action="append",
        metavar="FILE",
        help="attach any file as Teams does (OneDrive, shared with the chat); up to 10, 100 MiB each",
    )
    p_send.set_defaults(func=cmd_send)

    p_update = sub.add_parser("update", help="edit a sent message (by id or Teams deep link)")
    p_update.add_argument("target", help="message id, or a /l/message/<thread>/<id> Teams link")
    p_update.add_argument(
        "text", nargs="?", help="new message text, rendered as `send` renders it (omit when using --file)"
    )
    p_update.add_argument("--file", help="read new body from this file instead of TEXT")
    p_update.add_argument(
        "--html",
        action="store_true",
        help="send TEXT/--file as raw RichText/Html, verbatim: no markdown, no @mention resolution",
    )
    p_update.add_argument(
        "--thread",
        default=NOTES_THREAD,
        help="thread id when target is a bare message id (default: Notes to self)",
    )
    p_update.set_defaults(func=cmd_update)

    p_react = sub.add_parser("react", help="add or remove your reaction on a message (id or deep link)")
    p_react.add_argument("target", help="message id, or a /l/message/<thread>/<id> Teams link")
    p_react.add_argument(
        "key",
        type=_reaction_key,
        help="reaction key (case-sensitive): like, heart, laugh, 1f525_fire, yes-tone1, or a custom "
        "emoji's key from `emojis`",
    )
    p_react.add_argument("--remove", action="store_true", help="remove your reaction instead")
    p_react.add_argument(
        "--thread",
        default=NOTES_THREAD,
        help="thread id when target is a bare message id (default: Notes to self)",
    )
    p_react.set_defaults(func=cmd_react)

    p_typing = sub.add_parser("typing", help="show your typing indicator in a chat (default: your Notes)")
    p_typing.add_argument(
        "--thread",
        default=NOTES_THREAD,
        help="target conversation/thread id (default: Notes to self)",
    )
    p_typing.add_argument(
        "--for",
        dest="duration",
        type=_non_negative_int,
        default=0,
        metavar="SECONDS",
        help="keep the indicator up for about this long (default: a single send); Ctrl-C stops it",
    )
    p_typing.set_defaults(func=cmd_typing)

    p_emojis = sub.add_parser("emojis", help="list the organisation's custom emojis (creator, date)")
    p_emojis.add_argument("--jsonl", action="store_true", help="one JSON object per emoji")
    p_emojis.add_argument(
        "--download", action="store_true", help="save each image under the cache dir (emojis/)"
    )
    p_emojis.set_defaults(func=cmd_emojis)

    p_chats = sub.add_parser("chats", help="list recent private chats (newest activity first)")
    p_chats.add_argument("--limit", type=int, default=20, help="max chats to list (0 = no limit)")
    p_chats.add_argument("--since", help="ISO date/datetime — only chats with activity at/after")
    p_chats.add_argument(
        "--until", help="ISO date/datetime — only chats with activity before (date = whole day)"
    )
    p_chats.add_argument("--all", action="store_true", help="include channels and meeting chats too")
    p_chats.add_argument("--jsonl", action="store_true", help="emit one JSON object per chat")
    p_chats.set_defaults(func=cmd_chats)

    p_people = sub.add_parser("people", help="search people in Teams directory and local names.db")
    p_people.add_argument("query", help="name or email fragment")
    p_people.add_argument("--limit", type=_positive_int, default=10, help="max results (default: 10)")
    p_people.add_argument("--json", dest="as_json", action="store_true", help="emit JSON output")
    p_people.set_defaults(func=cmd_people)

    p_chat = sub.add_parser("chat", help="create and manage named private group chats")
    chat_sub = p_chat.add_subparsers(dest="chat_command", required=True)

    p_chat_create = chat_sub.add_parser("create", help="create a named private group chat")
    p_chat_create.add_argument("people", nargs="*", help="person name, email, or raw 8: MRI")
    p_chat_create.add_argument("--topic", help="group chat title")
    p_chat_create.add_argument(
        "--from-chat",
        action="append",
        metavar="THREAD",
        help="import all human members from this chat id or /l/chat/... link (repeatable)",
    )
    p_chat_create.add_argument(
        "--exclude",
        action="append",
        metavar="QUERY",
        help="drop matching members by name fragment or MRI (repeatable)",
    )
    p_chat_create.add_argument("--message", help="optional first message to send into the new chat")
    p_chat_create.add_argument(
        "--dry-run", action="store_true", help="resolve the roster without creating the chat"
    )
    p_chat_create.add_argument("--json", dest="as_json", action="store_true", help="emit JSON output")
    p_chat_create.set_defaults(func=cmd_chat_create)

    p_chat_add = chat_sub.add_parser("add", help="add members to a private group chat")
    p_chat_add.add_argument("thread", help="target group chat id or /l/chat/... link")
    p_chat_add.add_argument("people", nargs="*", help="person name, email, or raw 8: MRI")
    p_chat_add.add_argument(
        "--from-chat",
        action="append",
        metavar="THREAD",
        help="import all human members from this chat id or /l/chat/... link (repeatable)",
    )
    p_chat_add.add_argument(
        "--exclude",
        action="append",
        metavar="QUERY",
        help="drop matching members by name fragment or MRI (repeatable)",
    )
    p_chat_add.add_argument(
        "--history",
        default="all",
        help="shared chat history: all (default), none, or <N>d (e.g. 7d)",
    )
    p_chat_add.add_argument("--dry-run", action="store_true", help="show who would be added without writing")
    p_chat_add.add_argument("--json", dest="as_json", action="store_true", help="emit JSON output")
    p_chat_add.set_defaults(func=cmd_chat_add)

    p_chat_remove = chat_sub.add_parser("remove", help="remove a member (or 'me') from a private group chat")
    p_chat_remove.add_argument("thread", help="target group chat id or /l/chat/... link")
    p_chat_remove.add_argument("person", help="member name, email, raw 8: MRI, or 'me' to leave")
    p_chat_remove.add_argument("--json", dest="as_json", action="store_true", help="emit JSON output")
    p_chat_remove.set_defaults(func=cmd_chat_remove)

    p_chat_rename = chat_sub.add_parser("rename", help="rename a private group chat")
    p_chat_rename.add_argument("thread", help="target group chat id or /l/chat/... link")
    p_chat_rename.add_argument("topic", help="new chat title")
    p_chat_rename.add_argument("--json", dest="as_json", action="store_true", help="emit JSON output")
    p_chat_rename.set_defaults(func=cmd_chat_rename)

    p_archive = sub.add_parser("archive", help="build/refresh a resumable local chat archive")
    p_archive.add_argument("--data-dir", default="data", help="archive root (default: ./data)")
    p_archive.add_argument("--thread", help="archive only this conversation (skip enumeration)")
    p_archive.add_argument("--all", action="store_true", help="include channels too")
    p_archive.add_argument(
        "--no-media",
        action="store_true",
        help="skip downloading attachments (messages only); same as an empty --media",
    )
    p_archive.add_argument(
        "--no-avatars", action="store_true", help="skip downloading group icons / member avatars"
    )
    p_archive.add_argument(
        "--videos",
        action="store_true",
        help="also download meeting recordings and shared video files (large — expect "
        "hundreds of MB per hour of meeting; combine with --verify-media or --assets-only "
        "to sweep chats already archived without videos); same as --media with videos added",
    )
    p_archive.add_argument("--media", type=_media_list, metavar="TYPES", help=_MEDIA_HELP)
    p_archive.add_argument(
        "--verify-media",
        action="store_true",
        help="re-check every message's assets against disk (even backfilled chats), "
        "downloading any that are missing; with --live, one background sweep, chat by chat",
    )
    p_archive.add_argument(
        "--assets-only",
        action="store_true",
        help="fast recovery pass: only download missing assets for already-archived chats "
        "(no history, no metadata, no avatars, no network enumeration)",
    )
    p_archive.add_argument(
        "--retry-denied",
        action="store_true",
        help="re-attempt chats whose history previously came back 403 (normally skipped for good)",
    )
    p_archive.add_argument(
        "--retry-assets",
        action="store_true",
        help="re-attempt assets the archive gave up on, skipping the backoff: the 403-denied and "
        "413 over-cap ones (normally permanent) and the 404 and 415 ones still waiting out their "
        "retry delay",
    )
    p_archive.add_argument(
        "--loop",
        type=_positive_int,
        nargs="?",
        const=300,
        metavar="SECONDS",
        help="re-run the archive indefinitely, sleeping SECONDS between runs (default 300); "
        "stops when authentication breaks",
    )
    p_archive.add_argument(
        "--live",
        type=_positive_int,
        nargs="?",
        const=1800,
        metavar="SECONDS",
        help="follow live events: catch up once, then write each message as it arrives; "
        "re-catches up after a disconnect and every SECONDS (default 1800) (spec 005)",
    )
    p_archive.add_argument(
        "--recheck-since",
        type=_utc_floor,
        metavar="WHEN",
        help="one-shot: re-walk the history of every chat active since WHEN (ISO date/datetime) "
        "down to it, filling any hole under the newest stored message",
    )
    p_archive.add_argument(
        "--follow",
        action="store_true",
        help="with --live: also start the meeting follower on each call I join (spec 044)",
    )
    p_archive.set_defaults(func=cmd_archive)

    p_follow = sub.add_parser(
        "follow",
        help="follow the calls I join: one follower per call (spec 044)",
        epilog="Bare `follow` (--data-dir and --capture aside) runs the trigger. --skip and --unskip match "
        "a 1:1 chat id in either spelling (its two member ids in either order).",
    )
    p_follow.add_argument("--data-dir", default="data", help="archive root (default: ./data)")
    p_follow.add_argument(
        "--capture",
        metavar="DIR",
        help="debug: dump each join's RTP, callbacks and SDP under DIR/<call>/<endpoint>/",
    )
    follow_mode = p_follow.add_mutually_exclusive_group()
    follow_mode.add_argument("--call-file", metavar="PATH", help=argparse.SUPPRESS)  # the trigger's launch
    follow_mode.add_argument("--call", metavar="PUSH", help=argparse.SUPPRESS)  # an older trigger's
    follow_mode.add_argument("--enable", action="store_true", help="turn following on (follow.json)")
    follow_mode.add_argument(
        "--disable", action="store_true", help="turn following off (follow.json), stop running followers"
    )
    follow_mode.add_argument(
        "--skip", type=_non_empty, metavar="THREAD", help="never follow calls of this chat, stop its follower"
    )
    follow_mode.add_argument(
        "--unskip", type=_non_empty, metavar="THREAD", help="take a chat off the skip list"
    )
    follow_mode.add_argument("--status", action="store_true", help="print the switch and the skip list")
    p_follow.set_defaults(func=cmd_follow)

    p_web = sub.add_parser("web", help="serve the live conversation-list widget (local page)")
    p_web.add_argument(
        "--limit",
        type=_non_negative_int,
        default=None,
        help="max conversations to load (0 = no limit; default 400 with an archive, 250 without)",
    )
    p_web.add_argument(
        "--data-dir",
        default="data",
        help="archive root: seeds rows, serves chat history, search and media (default: ./data)",
    )
    p_web.add_argument("--bind", help="ADDR:PORT to listen on (default: persisted random 127.0.0.X:PORT)")
    p_web.add_argument(
        "--reactions", action="store_true", help="a reaction becomes the row's last event and bumps it"
    )
    p_web.add_argument(
        "--opener",
        default="xdg-open",
        help="command run with the chat's deep link by a click set to Teams app (⚙) and by the chat page's "
        "Open in Teams (default: xdg-open; 'none' = those open Teams web instead)",
    )
    p_web.add_argument(
        "--open-scheme",
        choices=["msteams", "https"],
        default="msteams",
        help="deep-link scheme handed to --opener: msteams = desktop client, https = Teams web",
    )
    p_web.add_argument(
        "--browser",
        default="",
        help="command run with Teams web links a list row opens (a click set to Teams web, or to Teams app "
        "without an opener or a message id; Shift click) and with chat pages opened from the widget or the "
        "split list (e.g. firefox); default: the page's own browser",
    )
    p_web.set_defaults(func=cmd_web)

    p_widget = sub.add_parser(
        "widget", help="the widget in its own window with a tray icon (needs `miniteams web` running)"
    )
    p_widget.set_defaults(func=cmd_widget)

    p_watch = sub.add_parser("watch", help="one JSON line per live event matching the criteria (spec 009)")
    p_watch.add_argument("--event", choices=["message", "reaction"], default="message")
    p_watch.add_argument("--thread", default="", help="only this chat (a chat id)")
    p_watch.add_argument("--from", dest="sender", choices=["me", "others", "anyone"], default="anyone")
    p_watch.add_argument(
        "--after", default="", help="only messages newer than this message id; also catches up"
    )
    p_watch.add_argument("--reaction", default="", help="only this emotion key (like, heart, ...)")
    p_watch.add_argument("--once", action="store_true", help="exit after the first match")
    p_watch.add_argument("--note", default="", help="free text repeated in every line")
    p_watch.set_defaults(func=cmd_watch)

    p_mcp = sub.add_parser("mcp", help="serve the MCP tools over stdio (for Claude Code and co)")
    p_mcp.add_argument("--data-dir", default="data", help="archive root to read (default: ./data)")
    p_mcp.add_argument("--read-only", action="store_true", help="expose no tool that writes to Teams")
    p_mcp.set_defaults(func=cmd_mcp)

    p_names = sub.add_parser("names", help="people's names in names.db")
    p_names.add_argument(
        "--sweep", action="store_true", required=True, help="learn the names the archive holds (read-only)"
    )
    p_names.add_argument("--data-dir", default="data", help="archive root to read (default: ./data)")
    p_names.set_defaults(func=cmd_names)

    p_stream = sub.add_parser("stream", help="stream live incoming chat events (M2+)")
    p_stream.add_argument(
        "--jsonl", action="store_true", help="emit full-detail JSON per event (no media download)"
    )
    p_stream.add_argument(
        "--raw",
        action="store_true",
        help="firehose NDJSON: every frame (all endpoints, presence/calls, named events), decoded",
    )
    p_stream.add_argument(
        "--typing", action="store_true", help="show typing indicators (✍ is typing / stopped)"
    )
    p_stream.add_argument("--media", type=_media_list, metavar="TYPES", help=_MEDIA_HELP)
    p_stream.set_defaults(func=cmd_stream)

    # A prefix match would silently pick an option the user never typed (`--browser` → `--browser-login`).
    for subparser in (*sub.choices.values(), *chat_sub.choices.values()):
        subparser.allow_abbrev = False
    args = parser.parse_args(argv)
    # A one-shot override on a timer stops being an override: it would re-request every dead asset
    # every cycle, which is exactly the hammering the backoff exists to stop.
    for flag in ("retry_assets", "recheck_since"):
        if getattr(args, flag, None) and getattr(args, "loop", None) is not None:
            name = flag.replace("_", "-")
            parser.error(f"--{name} is a one-shot recovery flag; it cannot be combined with --loop")
    # --assets-only never fetches history: the recheck would silently do nothing.
    if getattr(args, "recheck_since", None) and getattr(args, "assets_only", False):
        parser.error("--recheck-since walks history; it cannot be combined with --assets-only")
    # --live runs forever over every chat: a single thread, a timer or a one-shot recovery contradict it,
    # and its passes never retry denied chats.
    if getattr(args, "live", False):
        flags = ("loop", "thread", "assets_only", "retry_denied", "retry_assets", "recheck_since")
        clash = [f for f in flags if getattr(args, f) not in (None, False)]
        if clash:
            parser.error(f"--live cannot be combined with --{clash[0].replace('_', '-')}")
    if getattr(args, "follow", False) and not getattr(args, "live", None):
        parser.error("--follow needs --live")
    if getattr(args, "func", None) is cmd_watch:
        from .watch import Watch

        args.watch = Watch(
            args.event, args.thread, args.sender, args.after, args.reaction, args.once, args.note
        )
        try:
            args.watch.validate()
        except ValueError as exc:
            parser.error(str(exc))
    # Videos ride the media pass; without it the flag would be a silent no-op.
    if getattr(args, "videos", False) and getattr(args, "no_media", False):
        parser.error("--videos requires media downloads; drop --no-media")
    if hasattr(args, "media"):
        from .attachments import DEFAULT_MEDIA

        # One way to say the selection per run: the shorthands are spelled-out --media values.
        shorthand = [f for f in ("no_media", "videos") if getattr(args, f, False)]
        if args.media is not None and shorthand:
            parser.error(f"--media cannot be combined with --{shorthand[0].replace('_', '-')}")
        if "no_media" in shorthand:
            args.media = frozenset()
        elif args.media is None:
            args.media = DEFAULT_MEDIA | {"videos"} if shorthand else DEFAULT_MEDIA
        if getattr(args, "live", None) and getattr(args, "verify_media", False) and not args.media:
            parser.error("--verify-media with --live sweeps media; drop --no-media")

    settings = Settings()  # type: ignore[call-arg]  # tenant_id comes from env/.env
    if args.device_code:
        settings.use_device_code = True
    elif args.browser_login:
        settings.use_device_code = False
    if args.log_level:
        settings.log_level = args.log_level
    setup_logging(settings.log_level)
    # Covers the sync commands (login/handshake/send); the async commands re-apply it inside
    # their event loop (see _io.force_blocking_stdout).
    force_blocking_stdout()

    try:
        return int(args.func(settings, args))
    except BrokenPipeError:
        # Downstream reader (head/jq/…) closed the pipe — exit quietly without a traceback.
        with contextlib.suppress(Exception):
            sys.stdout.close()
        return 0
    except Exception as exc:  # noqa: BLE001 — top-level guard; report and exit non-zero
        log.error("command_failed", error=str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
