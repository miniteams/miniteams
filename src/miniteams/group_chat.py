"""Native Teams private group chat creation, roster management, renaming, and people search.

All calls use Teams' own endpoints (chat service `/v1/threads` with X-Skypetoken, Substrate
`v1/suggestions` with the silent FOCI token for `https://substrate.office.com/.default`).
No Microsoft Graph is used.
"""

import re
import sqlite3
import time
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, unquote, urlparse

import structlog

from .chats import chat_kind
from .config import Settings
from .directory import Directory, is_name, is_person
from .http import failure, get_with_retry
from .messages import fold
from .names_store import ARCHIVED, LIVE, NameStore, now_ms
from .send import _CLIENT, _check, _headers, send_message, too_long

log = structlog.get_logger()

SUBSTRATE_SUGGESTIONS_URL = "https://substrate.office.com/search/api/v1/suggestions"
SHARE_ALL_HISTORY = 0  # Teams wire value: share from the first message
SHARE_NO_HISTORY = -1  # Teams wire value: server clamps shareHistoryTime to join time
MAX_TOPIC_LEN = 250

_LINK_RE = re.compile(r"/l/(?:chat|message)/([^/?#]+)")
_DAYS_RE = re.compile(r"^(\d+)d$")
_MRI_RE = re.compile(r"^8:[A-Za-z0-9:._@+-]+$")
_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9:._@+-]+$")
_GROUP_THREAD_RE = re.compile(r"^19:[^@/\s]+@thread\.v2$")
_SEARCH_TIMEOUT = 15.0


def _bare_mri(value: str) -> str:
    return value.strip().rsplit("/", 1)[-1]


def _validate_thread_id(tid: str) -> str:
    if not tid or tid in (".", "..") or ".." in tid or not _THREAD_ID_RE.fullmatch(tid):
        raise ValueError(f"invalid thread_id: {tid!r}")
    return tid


def parse_thread_ref(value: str) -> str:
    """Accept a raw thread id or a Teams `/l/chat/<thread>/...` or `/l/message/<thread>/...` link."""
    text = value.strip()
    match = _LINK_RE.search(text)
    raw = unquote(match.group(1)).strip() if match else text
    return _validate_thread_id(raw)


def require_group_chat(thread_id: str) -> str:
    """Return the normalized thread id when it is a private group chat; raise ValueError otherwise."""
    tid = parse_thread_ref(thread_id)
    if tid.casefold().startswith("19:meeting_"):
        raise ValueError(f"only private group chats can be modified (got meeting: {tid})")
    kind = chat_kind(tid)
    if kind != "group" or not _GROUP_THREAD_RE.fullmatch(tid):
        raise ValueError(f"only private group chats can be modified (got {kind}: {tid})")
    return tid


def parse_history(
    spec: str = "all", *, days: int | None = None, now_s: float | None = None
) -> tuple[int, str]:
    """Parse a history-sharing setting into `(shareHistoryTime, canonical_label)`.

    Accepts `"all"`, `"none"`, `"<N>d"`, or `spec="days"` with positive integer `days`.
    """
    raw = spec.strip().lower()
    if days is not None:
        if isinstance(days, bool) or not isinstance(days, int) or days < 1:
            raise ValueError("history_days must be a positive integer")
        if raw not in ("days", f"{days}d"):
            raise ValueError(f"history_days cannot be combined with history={spec!r}")
        return _days_cutoff_ms(days, now_s), f"{days}d"
    if raw == "all":
        return SHARE_ALL_HISTORY, "all"
    if raw == "none":
        return SHARE_NO_HISTORY, "none"
    if raw == "days":
        raise ValueError("history='days' requires history_days (positive integer)")
    match = _DAYS_RE.fullmatch(raw)
    if match:
        n = int(match.group(1))
        if n < 1:
            raise ValueError("history days must be at least 1")
        return _days_cutoff_ms(n, now_s), f"{n}d"
    raise ValueError(f"invalid history value {spec!r} (expected 'all', 'none', or '<N>d')")


def _days_cutoff_ms(days: int, now_s: float | None) -> int:
    # Integer math avoids float overflow on huge N; clamp >= 1 so it never collides with 0 ("all").
    now_ms_val = int((time.time() if now_s is None else now_s) * 1000)
    return max(1, now_ms_val - days * 86_400_000)


def _thread_url(settings: Settings, thread_id: str) -> str:
    tid = _validate_thread_id(thread_id)
    return f"https://{settings.contacts_host}/v1/threads/{quote(tid, safe='')}"


def _open_local_names(settings: Settings) -> NameStore | None:
    path = settings.config_dir / "names.db"
    try:
        return NameStore(path)
    except (OSError, sqlite3.Error) as exc:
        log.warning("names_store_unavailable", path=str(path), error=str(exc))
        return None


def _read_local_names(settings: Settings, directory: Directory | None) -> list[tuple[str, str]]:
    if directory is not None:
        return directory.list_named()
    path = settings.config_dir / "names.db"
    if not path.is_file():
        return []
    store = _open_local_names(settings)
    if store is None:
        return []
    try:
        return store.list_named()
    except sqlite3.Error as exc:
        log.warning("names_store_failed", error=str(exc))
        return []
    finally:
        store.close()


def _known_local_names(settings: Settings, directory: Directory | None, mris: list[str]) -> dict[str, str]:
    """Known names (`rank >= ARCHIVED`) for `mris`, matching `Directory.known_names`."""
    if not mris:
        return {}
    if directory is not None:
        return directory.known_names(mris)
    path = settings.config_dir / "names.db"
    if not path.is_file():
        return {}
    store = _open_local_names(settings)
    if store is None:
        return {}
    try:
        rows = store.get(mris)
    except sqlite3.Error as exc:
        log.warning("names_store_failed", error=str(exc))
        return {}
    finally:
        store.close()
    return {m: r.name for m, r in rows.items() if r.name and r.rank >= ARCHIVED}


def _note_live_names(
    settings: Settings, directory: Directory | None, pairs: list[tuple[str, str]], source: str
) -> None:
    valid = [(mri, name) for mri, name in pairs if is_person(mri) and is_name(mri, name)]
    if not valid:
        return
    seen = now_ms()
    entries = [(mri, name, LIVE, source, seen) for mri, name in valid]
    if directory is not None:
        directory.note_entries(entries)
        return
    store = _open_local_names(settings)
    if store is None:
        return
    try:
        store.put(entries)
    except sqlite3.Error as exc:
        log.warning("names_store_failed", error=str(exc))
    finally:
        store.close()


def _extract_emails(item: dict[str, Any]) -> tuple[str, list[str]]:
    """Return `(preferred_display_email, all_unique_emails)` from Substrate `EmailAddresses` + UPN."""
    raw_list = item.get("EmailAddresses") or []
    upn = str(item.get("UserPrincipalName") or "").strip()
    candidates: list[str] = []
    if isinstance(raw_list, list):
        candidates.extend(str(e).strip() for e in raw_list if isinstance(e, str) and e.strip())
    if upn:
        candidates.append(upn)
    unique: list[str] = []
    seen: set[str] = set()
    for addr in candidates:
        key = addr.casefold()
        if key not in seen:
            seen.add(key)
            unique.append(addr)
    # Prefer a non-#EXT# SMTP address for display when a guest carries an external UPN.
    preferred = next((a for a in unique if "#ext#" not in a.casefold()), unique[0] if unique else "")
    return preferred, unique


def _search_substrate(
    settings: Settings, substrate_token: str, query: str, limit: int
) -> list[tuple[dict[str, str], list[str]]]:
    headers = {
        "Authorization": f"Bearer {substrate_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": settings.user_agent,
    }
    body = {
        "EntityRequests": [
            {
                "EntityType": "People",
                "Size": max(limit, 10),
                "Query": {"QueryString": query},
                "Provenances": ["Mailbox", "Directory"],
                "Fields": ["DisplayName", "EmailAddresses", "MRI", "UserPrincipalName", "JobTitle"],
            }
        ],
        "AppName": "Microsoft Teams",
        "Scenario": {"Name": "sfb"},
        "Cvid": str(uuid.uuid4()),
    }
    resp = _CLIENT.post(SUBSTRATE_SUGGESTIONS_URL, headers=headers, json=body, timeout=_SEARCH_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict):
        return []
    results: list[tuple[dict[str, str], list[str]]] = []
    seen: set[str] = set()
    for group in data.get("Groups") or []:
        if not isinstance(group, dict):
            continue
        for item in group.get("Suggestions") or []:
            if not isinstance(item, dict):
                continue
            mri = _bare_mri(str(item.get("MRI") or ""))
            if not mri or not _MRI_RE.fullmatch(mri) or mri in seen:
                continue
            seen.add(mri)
            name = str(item.get("DisplayName") or item.get("Text") or "").strip()
            email, all_emails = _extract_emails(item)
            job_title = str(item.get("JobTitle") or "").strip()
            person = {
                "mri": mri,
                "name": name,
                "email": email,
                "job_title": job_title,
                "source": "directory",
            }
            results.append((person, all_emails))
    return results


def _search_people_with_emails(
    settings: Settings,
    query: str,
    *,
    substrate_token: str | None = None,
    directory: Directory | None = None,
    limit: int = 10,
) -> list[tuple[dict[str, str], list[str]]]:
    needle = query.strip()
    if not needle or limit <= 0:
        return []

    found: list[tuple[dict[str, str], list[str]]] = []
    seen: set[str] = set()

    if substrate_token:
        try:
            remote = _search_substrate(settings, substrate_token, needle, limit)
        except Exception as exc:  # noqa: BLE001 — degrade gracefully to local names.db
            log.warning("people_search_failed", error=failure(exc))
        else:
            _note_live_names(settings, directory, [(p["mri"], p["name"]) for p, _ in remote], "search")
            for person, emails in remote:
                if person["mri"] not in seen:
                    seen.add(person["mri"])
                    found.append((person, emails))

    folded = fold(needle)
    if folded:
        local_hits: list[tuple[int, str, str, str]] = []
        for mri, name in _read_local_names(settings, directory):
            bare = _bare_mri(mri)
            if not _MRI_RE.fullmatch(bare) or bare in seen or not is_name(bare, name):
                continue
            fname = fold(name)
            if folded not in fname:
                continue
            rank = 0 if fname == folded else (1 if fname.startswith(folded) else 2)
            local_hits.append((rank, fname, bare, name))
        local_hits.sort()
        for _, _, bare, name in local_hits:
            seen.add(bare)
            found.append(({"mri": bare, "name": name, "email": "", "job_title": "", "source": "local"}, []))

    return found[:limit]


def search_people(
    settings: Settings,
    query: str,
    *,
    substrate_token: str | None = None,
    directory: Directory | None = None,
    limit: int = 10,
) -> list[dict[str, str]]:
    """Search people via native Substrate suggestions, merged with local `names.db` matches."""
    return [
        person
        for person, _ in _search_people_with_emails(
            settings, query, substrate_token=substrate_token, directory=directory, limit=limit
        )
    ]


def _format_candidate(person: dict[str, str]) -> str:
    name = person.get("name") or "?"
    email = person.get("email") or ""
    mri = person.get("mri") or ""
    return f"{name} <{email}> ({mri})" if email else f"{name} ({mri})"


def resolve_person(
    settings: Settings,
    query: str,
    *,
    substrate_token: str | None = None,
    directory: Directory | None = None,
) -> dict[str, str]:
    """Resolve one person by raw `8:` MRI, email/UPN, or name; fail cleanly on 0 or >1 hits."""
    raw = query.strip()
    if not raw:
        raise ValueError("empty person query")
    if _MRI_RE.fullmatch(raw):
        known = _known_local_names(settings, directory, [raw]).get(raw, "")
        return {"mri": raw, "name": known, "email": "", "job_title": "", "source": "mri"}

    hits = _search_people_with_emails(
        settings, raw, substrate_token=substrate_token, directory=directory, limit=25
    )
    if not hits:
        raise ValueError(f"no person matching {raw!r}")

    low = raw.casefold()
    exact_email = [p for p, emails in hits if any(e.casefold() == low for e in emails)]
    if len(exact_email) == 1:
        return exact_email[0]

    folded = fold(raw)
    exact_name = [p for p, _ in hits if p["name"] and fold(p["name"]) == folded]
    if len(exact_name) == 1:
        return exact_name[0]

    if len(hits) == 1:
        return hits[0][0]

    shown = ", ".join(_format_candidate(p) for p, _ in hits[:8])
    extra = f" (+{len(hits) - 8} more)" if len(hits) > 8 else ""
    raise ValueError(f"ambiguous person {raw!r}: matched {len(hits)} ({shown}{extra})")


def fetch_thread_roster(
    settings: Settings,
    skype_token: str,
    thread_id: str,
    *,
    directory: Directory | None = None,
) -> list[dict[str, str]]:
    """Fetch human (`8:`) members of any readable conversation (group, meeting, or 1:1)."""
    tid = parse_thread_ref(thread_id)
    url = f"{_thread_url(settings, tid)}?view=msnp24Equivalent"
    resp = get_with_retry(_CLIENT, url, headers=_headers(skype_token, settings))
    try:
        data = resp.json()
    except ValueError as exc:
        raise RuntimeError(f"fetch roster returned non-JSON body for {tid}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"fetch roster returned unexpected body for {tid}")

    raw_entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    to_note: list[tuple[str, str]] = []
    unnamed: list[str] = []
    for raw_member in data.get("members") or []:
        if not isinstance(raw_member, dict):
            continue
        mri = _bare_mri(
            str(
                raw_member.get("linkedMri")
                or raw_member.get("userLink")
                or raw_member.get("mri")
                or raw_member.get("id")
                or ""
            )
        )
        if not mri or not _MRI_RE.fullmatch(mri) or mri in seen:
            continue
        seen.add(mri)
        name = str(raw_member.get("friendlyName") or raw_member.get("friendlyname") or "").strip()
        if is_name(mri, name):
            to_note.append((mri, name))
            raw_entries.append((mri, name))
        else:
            unnamed.append(mri)
            raw_entries.append((mri, ""))

    _note_live_names(settings, directory, to_note, "roster")
    resolved_local = _known_local_names(settings, directory, unnamed)
    return [{"mri": mri, "name": name or resolved_local.get(mri, "")} for mri, name in raw_entries]


def _matches_exclude(member: dict[str, str], needles: list[tuple[str, str]]) -> bool:
    mri = _bare_mri(member["mri"])
    fname = fold(member.get("name") or "")
    for raw, folded in needles:
        if _MRI_RE.fullmatch(raw) and mri == raw:
            return True
        if folded and fname and folded in fname:
            return True
    return False


def filter_roster(
    members: list[dict[str, str]],
    *,
    exclude: list[str] | tuple[str, ...] = (),
    skip_mris: set[str] | frozenset[str] = frozenset(),
) -> tuple[list[dict[str, str]], list[dict[str, str]], list[dict[str, str]]]:
    """Deduplicate human members, separating `(kept, skipped_existing, excluded)`."""
    skip = {_bare_mri(m) for m in skip_mris if m}
    needles = [(e.strip(), fold(e.strip())) for e in exclude if e and e.strip()]
    kept: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    excluded: list[dict[str, str]] = []
    seen: set[str] = set()
    for member in members:
        mri = _bare_mri(str(member.get("mri") or ""))
        if not mri or not _MRI_RE.fullmatch(mri) or mri in seen:
            continue
        seen.add(mri)
        entry = {"mri": mri, "name": str(member.get("name") or "")}
        # Skip immutable/existing MRIs before applying exclude so creator or already-present members
        # are never reported as excluded.
        if mri in skip:
            skipped.append(entry)
        elif needles and _matches_exclude(entry, needles):
            excluded.append(entry)
        else:
            kept.append(entry)
    return kept, skipped, excluded


def collect_members(
    settings: Settings,
    skype_token: str,
    *,
    people: list[str] | tuple[str, ...] = (),
    from_chats: list[str] | tuple[str, ...] = (),
    exclude: list[str] | tuple[str, ...] = (),
    skip_mris: set[str] | frozenset[str] = frozenset(),
    substrate_token: str | None = None,
    directory: Directory | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, str]], list[dict[str, str]]]:
    """Resolve explicit `people` and import human rosters from `from_chats`, then filter."""
    combined: list[dict[str, str]] = []
    for query in people:
        person = resolve_person(settings, query, substrate_token=substrate_token, directory=directory)
        combined.append({"mri": person["mri"], "name": person["name"]})
    for source in from_chats:
        combined.extend(fetch_thread_roster(settings, skype_token, source, directory=directory))
    return filter_roster(combined, exclude=exclude, skip_mris=skip_mris)


def resolve_member_target(
    settings: Settings,
    skype_token: str,
    thread_id: str,
    query: str,
    *,
    creator_mri: str = "",
    substrate_token: str | None = None,
    directory: Directory | None = None,
) -> dict[str, str]:
    """Resolve a member to remove from `thread_id`: `me`, raw MRI, target roster match, else directory."""
    raw = query.strip()
    if not raw:
        raise ValueError("member query is required")
    if raw.casefold() == "me":
        me = _bare_mri(creator_mri)
        if not _MRI_RE.fullmatch(me):
            raise ValueError("cannot resolve 'me': own MRI unavailable")
        known = _known_local_names(settings, directory, [me]).get(me, "")
        return {"mri": me, "name": known}
    if _MRI_RE.fullmatch(raw):
        person = resolve_person(settings, raw, substrate_token=None, directory=directory)
        return {"mri": person["mri"], "name": person["name"]}

    roster = fetch_thread_roster(settings, skype_token, thread_id, directory=directory)
    roster_by_mri = {m["mri"]: m for m in roster}
    folded = fold(raw)
    if folded:
        exact = [m for m in roster if m["name"] and fold(m["name"]) == folded]
        if len(exact) == 1:
            return exact[0]
        partial = [m for m in roster if m["name"] and folded in fold(m["name"])]
        if len(partial) == 1:
            return partial[0]
        if len(partial) > 1:
            shown = ", ".join(_format_candidate(p) for p in partial[:8])
            extra = f" (+{len(partial) - 8} more)" if len(partial) > 8 else ""
            raise ValueError(f"ambiguous member {raw!r} in chat: matched {len(partial)} ({shown}{extra})")

    person = resolve_person(settings, raw, substrate_token=substrate_token, directory=directory)
    if person["mri"] not in roster_by_mri:
        label = person["name"] or person["mri"]
        raise ValueError(f"{label} is not a member of {thread_id}")
    return {"mri": person["mri"], "name": person["name"] or roster_by_mri[person["mri"]]["name"]}


def clean_topic(topic: str | None, *, required: bool) -> str | None:
    if topic is None:
        if required:
            raise ValueError("topic is required")
        return None
    cleaned = " ".join(topic.strip().splitlines()).strip()
    if not cleaned:
        if required:
            raise ValueError("topic cannot be empty")
        return None
    if len(cleaned) > MAX_TOPIC_LEN:
        raise ValueError(f"topic exceeds {MAX_TOPIC_LEN} characters")
    return cleaned


def _validate_person_mris(mris: list[str]) -> list[str]:
    clean: list[str] = []
    seen: set[str] = set()
    for raw in mris:
        mri = _bare_mri(raw)
        if not _MRI_RE.fullmatch(mri):
            raise ValueError(f"invalid person MRI: {raw!r}")
        if mri not in seen:
            seen.add(mri)
            clean.append(mri)
    return clean


def create_group_chat(
    settings: Settings,
    skype_token: str,
    creator_mri: str,
    member_mris: list[str],
    *,
    topic: str | None = None,
    message: str | None = None,
    display_name: str = "",
    on_message_sent: Callable[[str], None] | None = None,
) -> str:
    """Create a private group chat (`@thread.v2`), optionally sending its first message; returns thread id."""
    me = _bare_mri(creator_mri)
    if not _MRI_RE.fullmatch(me):
        raise ValueError(f"invalid creator MRI: {creator_mri!r}")
    others = [m for m in _validate_person_mris(member_mris) if m != me]
    if not others:
        raise ValueError("at least one other member is required to create a group chat")
    cleaned_topic = clean_topic(topic, required=False)
    first_message = message if message and message.strip() else None
    if first_message is not None and too_long(first_message):
        raise ValueError("message too long for Teams")

    roster = [me, *others]
    properties: dict[str, Any] = {"threadType": "chat", "chatFilesIndexId": "2"}
    if cleaned_topic is not None:
        properties["topic"] = cleaned_topic

    url = f"https://{settings.contacts_host}/v1/threads"
    body = {
        "members": [{"id": m, "role": "Admin"} for m in roster],
        "properties": properties,
    }
    resp = _CLIENT.post(url, headers=_headers(skype_token, settings), json=body)
    _check(resp, "create chat")
    location = resp.headers.get("Location", "")
    path = urlparse(location).path.rstrip("/") if location else ""
    thread_id = unquote(path.rsplit("/", 1)[-1]) if path else ""
    if not thread_id:
        raise RuntimeError(f"create chat returned no Location header (HTTP {resp.status_code})")
    log.info(
        "group_chat_created",
        thread=thread_id,
        member_count=len(roster),
        has_topic=cleaned_topic is not None,
        status=resp.status_code,
    )
    if first_message is not None:
        try:
            sent = send_message(settings, skype_token, thread_id, first_message, display_name)
        except Exception as exc:  # noqa: BLE001 — preserve the newly created thread_id on partial failure
            raise RuntimeError(f"chat {thread_id} created, but first message failed: {failure(exc)}") from exc
        if on_message_sent is not None and (cid := str(sent.get("clientmessageid") or "")):
            on_message_sent(cid)
    return thread_id


def add_members(
    settings: Settings,
    skype_token: str,
    thread_id: str,
    member_mris: list[str],
    *,
    share_history_time: int = SHARE_ALL_HISTORY,
) -> dict[str, Any]:
    """Add members to an existing private group chat with the chosen `shareHistoryTime`."""
    tid = require_group_chat(thread_id)
    mris = _validate_person_mris(member_mris)
    if not mris:
        raise ValueError("at least one member is required")
    body = {"members": [{"id": m, "role": "User", "shareHistoryTime": share_history_time} for m in mris]}
    resp = _CLIENT.post(
        f"{_thread_url(settings, tid)}/members",
        headers=_headers(skype_token, settings),
        json=body,
    )
    result = _check(resp, "add members")
    log.info(
        "group_chat_members_added",
        thread=tid,
        count=len(mris),
        share_history_time=share_history_time,
        status=result["status"],
    )
    return result


def remove_member(
    settings: Settings,
    skype_token: str,
    thread_id: str,
    member_mri: str,
) -> dict[str, Any]:
    """Remove a member (or self, to leave) from an existing private group chat."""
    tid = require_group_chat(thread_id)
    mris = _validate_person_mris([member_mri])
    mri = mris[0]
    resp = _CLIENT.delete(
        f"{_thread_url(settings, tid)}/members/{quote(mri, safe='')}",
        headers=_headers(skype_token, settings),
    )
    result = _check(resp, "remove member")
    log.info("group_chat_member_removed", thread=tid, status=result["status"])
    return result


def rename_chat(
    settings: Settings,
    skype_token: str,
    thread_id: str,
    topic: str,
) -> dict[str, Any]:
    """Set or change the topic (display name) of an existing private group chat."""
    tid = require_group_chat(thread_id)
    cleaned = clean_topic(topic, required=True)
    resp = _CLIENT.put(
        f"{_thread_url(settings, tid)}/properties?name=topic",
        headers=_headers(skype_token, settings),
        json={"topic": cleaned},
    )
    result = _check(resp, "rename chat")
    log.info("group_chat_renamed", thread=tid, status=result["status"])
    return result
