# 047 - Filter out member removed events from chat list activity

**Status**: shipped
**Requested by**: babs
**Date**: 2026-12-16

## Problem

When someone is removed from many chats (such as an offboarding wave), Teams emits `ThreadActivity/DeleteMember` as the latest event on every affected group and meeting chat. Both live Trouter updates and the startup conversation listing treat that event as new activity, bumping dormant chats to the top of the list, replacing their preview with `👥 member removed`, and marking already-read chats as unread because the removal id is newer than `consumptionhorizon`.

## Solution

Add a server-persisted board preference (`ignore_member_removed`), toggled from the `⚙` options menu in the widget and split chat list. When enabled, `ThreadActivity/DeleteMember` events no longer bump chats, replace their preview, or mark them unread:

- Live removals on an existing row refresh the chat label (member count) and still relay to open chat views, without changing `last_activity`, `last_id`, `sender`, `text`, or `unread`.
- Live removals on a chat not currently on the board do not add a row to the board.
- At startup (bootstrap) and when toggled on at runtime, any row whose latest Teams message is `ThreadActivity/DeleteMember` falls back to the newest non-`DeleteMember` board-eligible message (from Teams history or the local archive `messages.db`) for `last_activity`, `last_id`, `sender`, `text`, and `unread`.
- Toggling the option off immediately restores the raw `DeleteMember` state for affected rows on the board without restarting the server.

## Scope

- **Server-side persistence**: `prefs.json` in `settings.config_dir` (written atomically via `write_private`, mode `0600`), storing `{"ignore_member_removed": false}` by default. Missing files fall back to defaults; corrupt or unreadable files log a warning and fall back to defaults. Unknown keys are ignored on load.
- **WebSocket protocol**:
  - `Board.payload()` includes `"prefs": {"ignore_member_removed": <bool>}`.
  - Page verb `{"pref": "ignore_member_removed", "value": <bool>}` validates the key and strict boolean type, saves `prefs.json`, applies the change to `self.rows`, and broadcasts the updated payload to all connected board pages. Invalid keys or non-bool values return `{"pref": <key>, "ok": false, "error": "..."}` without touching `prefs.json`.
- **Live event handling** (`_new_message` when `ignore_member_removed` is `true` and `msgtype == "ThreadActivity/DeleteMember"`):
  - Off-board thread: skip creating a row. Relaying the event to open chat followers in `on_event` stays unchanged.
  - On-board thread: record the raw `DeleteMember` snapshot (for runtime toggle-off), keep `last_activity`, `last_id`, `sender`, `text`, and `unread` unchanged, still run the `_RELABEL_TYPES` label refresh, and broadcast only if the label changed.
  - When `ignore_member_removed` is `false`: keep existing behaviour and track `last_type` + raw snapshot so toggling on at runtime works immediately.
- **Bootstrap and startup** (`seed_from_archive`, `bootstrap`, `fill_from_listing`, `Board.replace`):
  - `seed_from_archive` still reads only `index.db` (no extra NFS fan-out during the index read) and records `last_type` and the archive folder name per chat.
  - When a listing conversation omits `lastMessage` (carrying only `version`, which Teams bumps on `marked_read` and member removals), `bootstrap` first replaces its activity (`last_activity`, `last_id`, `sender`, `text`, preserving `unread=false`) from the newest non-silent/non-`Control/*` message in `_recent` or `messages.db` (keeping `version` only when no message exists).
  - When `ignore_member_removed` is `true`, `bootstrap` resolves any conversation whose newest message (`conv.lastMessage` or the resolved head above) has `messagetype == "ThreadActivity/DeleteMember"` to the newest message whose `messagetype` is not `ThreadActivity/DeleteMember`, not `ThreadActivity/MemberConsumptionHorizonUpdate`, and not `Control/*`:
    1. Use the newest eligible message from the already-fetched `_recent` page (available for `rank < _MENTION_SCAN`).
    2. If none is found there (either `rank >= _MENTION_SCAN` or all messages in `_recent` were `DeleteMember`), query the chat's local `messages.db` via a read-only `archive_store` helper (through the archive pool, tolerating `ArchiveUnavailable` or missing file).
    3. If no archive message resolved it and `_recent` has not been fetched yet, fetch `_recent` once.
    4. If no eligible message exists (only removals exist, or both archive and API fail), keep the `DeleteMember` row unchanged so `last_activity` is never empty.
  - Recompute `last_activity`, `last_id`, `sender`, `text`, and `unread` (`is_unread(fallback_last_id, read_id)`) from the fallback message, and retain the raw `DeleteMember` snapshot on the board.
  - `Board.replace()` lets a resolved bootstrap row replace an unfiltered seeded `DeleteMember` row whose `last_activity` is newer, while still keeping rows updated by real live stream events during the fill.
- **Runtime toggle**:
  - `false` to `true`: resolve every on-board row currently headed by `ThreadActivity/DeleteMember` (using its cached resolved snapshot if known, else resolving via archive/API with `busy=True` while running) and broadcast.
  - `true` to `false`: restore the stored raw `DeleteMember` snapshot for affected rows and broadcast.
- **UI (`⚙` menu)**:
  - `widget.html`: add a **Chat list** section with the **"Ignore member removed"** switch bound to `payload.prefs.ignore_member_removed`, sending `{"pref": "ignore_member_removed", "value": checked}` on change.
  - `chat.html`: show the same switch in `split` mode only (not in `list` mode, which does not subscribe to the board).
  - Multiple open board pages stay in sync automatically via broadcast.
- **README**: document the new `⚙` setting and `prefs.json`.

## Out of scope

- Other `ThreadActivity/*` events (`AddMember`, `MemberJoined`, `MemberLeft`, `TopicUpdate`).
- Filtering `ThreadActivity/DeleteMember` out of an open chat's message timeline (`chat.html` still displays them).
- CLI flags or environment variables for this preference.
- Filtering `miniteams chats` CLI or MCP `find_chats` results.

## Acceptance criteria

- [x] **AC1** With no `prefs.json`, `ignore_member_removed` defaults to `false` and `ThreadActivity/DeleteMember` keeps existing behaviour (bumps row, updates snippet and unread state, creates row if off-board).
- [x] **AC2** Sending `{"pref": "ignore_member_removed", "value": true}` writes `prefs.json` (mode `0600`) in `config_dir`, survives a `Board` restart, and broadcasts `prefs.ignore_member_removed: true` to all connected board clients. Unknown keys or non-bool values (`1`, `0`, `"true"`, `null`) are refused with `ok: false` without modifying `prefs.json`.
- [x] **AC3** A corrupt or unreadable `prefs.json` logs a warning and falls back to `ignore_member_removed: false` without failing startup.
- [x] **AC4** Live, with `ignore_member_removed: true`: a `ThreadActivity/DeleteMember` on an existing row leaves `last_activity`, `last_id`, `sender`, `text`, and `unread` unchanged, refreshes `label` via `_RELABEL_TYPES` (broadcasting only if `label` changed), and still relays to open chat followers.
- [x] **AC5** Live, with `ignore_member_removed: true`: a `ThreadActivity/DeleteMember` on a thread not currently on the board creates no board row, while still relaying to any open chat follower of that thread.
- [x] **AC6** Bootstrap, with `ignore_member_removed: true`: a conversation whose Teams `lastMessage` is `ThreadActivity/DeleteMember` (including runs of consecutive `DeleteMember` events) resolves to the newest eligible message from `_recent` or local `messages.db`, updating `last_activity`, `last_id`, `sender`, `text`, and recomputing `unread` against `read_id` (clearing false unread when the real message was already read).
- [x] **AC7** Bootstrap edge cases: when no eligible earlier message exists (or archive and history both fail), the row keeps its `DeleteMember` activity without disappearing or crashing. When `seeded_rows` initially painted an unfiltered `DeleteMember` row, `Board.replace()` replaces it with the older resolved bootstrap row while still preserving rows touched by live stream events during the fill.
- [x] **AC8** Runtime toggle: switching `ignore_member_removed` from `false` to `true` resolves and sinks existing `DeleteMember`-headed rows immediately and broadcasts; switching back to `false` immediately restores their `DeleteMember` state and broadcasts.
- [x] **AC9** UI (`widget.html` and `chat.html` in `split` mode): the `⚙` menu renders the **"Ignore member removed"** switch matching `payload.prefs.ignore_member_removed`, toggling it sends the `pref` verb and updates all connected board views, and `chat.html` in `list` mode hides the switch.

## Phases

### Phase 1 - Server persistence, live filter, bootstrap fallback, and runtime toggle
- Work: add read-only latest-eligible-message query in `archive_store.py`; add `prefs.json` load/save, WS `pref` verb, `payload()` prefs, `_new_message` filtering + relabel, `bootstrap` fallback + `Board.replace` seeded-vs-live guard, and runtime toggle resolve/restore in `web.py`; add unit tests.
- **Covers**: AC1, AC2, AC3, AC4, AC5, AC6, AC7, AC8
- **Data model impact**: new `prefs.json` file in `settings.config_dir`; no SQLite schema change.
- **DoD**: `uv run pytest tests/test_web*.py tests/test_archive_store.py`, `uv run mypy src/`, and `uv run ruff check src/ tests/` all pass.

### Phase 2 - UI toggle and README
- Work: wire **"Ignore member removed"** switch in `widget.html` and split `chat.html` to `payload.prefs.ignore_member_removed` and the `pref` WS verb; add browser tests; update `README.md`.
- **Covers**: AC9
- **Data model impact**: none
- **DoD**: browser tests pass, full `uv run pytest` and `pre-commit run --all-files` pass, live check on a test server (`--bind`) confirms toggle, persistence, and sync between widget and split chat.

## Data model impact (summary)

- New config file `<config_dir>/prefs.json` (`0600`): `{"ignore_member_removed": <bool>}`.
- No SQLite tables, columns, or indexes added or modified.

## Open questions

- none

## Decisions

- **Default `false` (opt-in)**: preserves existing behaviour with no config file and avoids changing expectations for existing setups or tests; easy to flip to `true` if preferred.
- **Only `ThreadActivity/DeleteMember`**: verified against the live archive (`index.db` shows 154 `DeleteMember` heads and 0 `MemberLeft`), matching the offboarding wave that triggered this request.
- **No `messages.db` scan inside `seed_from_archive`**: keeping `seed_from_archive` on `index.db` alone keeps startup under 0.1 s and avoids hitting the 10 s `index` pool deadline on slow mounts; resolution runs per affected row in `bootstrap` and on runtime toggle.
- **Separate `prefs.json` instead of extending `sections.json` or `web.json`**: `sections.json` stores a JSON array of sections and `web.json` stores bind/auth state; a small object file in `config_dir` leaves room for future server-side board preferences cleanly.
- **Switch hidden in `chat.html` `list` mode**: matches `Click opens` / `Middle click opens`, since `list` mode has no chat list and does not subscribe to the board stream.

## Logged deviations

- L2 (`exotic`): `_on_pref` awaits resolution on the socket loop and `widget.html`/`chat.html` do not roll back an optimistic switch click if `_save_prefs` fails or the server replies `ok: false` (trusted local loopback server; next board broadcast or reload restores server state).
- L3 (`exotic`): `_safe_seeded_dir` filters `/`, `\`, `.`, and `..` but not embedded NUL bytes (`\x00`), which would require a hand-corrupted local `index.db` `dir` column.
- Round 2 L2 (`test`): `test_failed_fill_checks_pref_under_lock` uses a short `asyncio.sleep(0.05)` to wait for `asyncio.to_thread(_listed, ...)` to raise before toggling `board.prefs`.
- Empty-`lastMessage` follow-up L2 (`style`): when `_recent` returns empty on an empty-`lastMessage` conversation with `ignore_member_removed=True`, `bootstrap` opens `messages.db` twice (once to inspect head `messagetype`, once in `_resolve_delete_member`).
- Empty-`lastMessage` follow-up L3 (`test`): `test_bootstrap_resolves_empty_last_message_meeting_bumped_by_delete_member` covers replacing a seeded empty-`lastMessage` row, while live protection during fill is already covered by `test_bootstrap_keeps_delete_member_when_no_earlier_message_and_replace_handles_seed_vs_live`.
- Empty-`lastMessage` activity fix L1 (`exotic`): a live `ThreadActivity/DeleteMember` arriving on the same dormant empty-`lastMessage` meeting during `_apply_ignore_member_removed`'s `asyncio.gather` overwrites `_delete_member_raw[tid]` without `synthetic_last_id`.
