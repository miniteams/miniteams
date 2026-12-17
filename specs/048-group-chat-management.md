# 048 - Create and manage named private group chats

**Status**: shipped
**Requested by**: babs
**Date**: 2026-12-17

## Problem

`miniteams` can list, read, and reply in existing conversations, but cannot create a named private group chat, rename one, add or remove members, or copy the roster of another conversation into a new or existing chat. Creating a dedicated private chat or onboarding a set of people currently requires switching to the official Teams client or running ad-hoc scripts.

## Solution

Add native Teams private group chat management across the core library, CLI, MCP server, and Web UI (widget and chat page), without Microsoft Graph:

- **People search and resolution**: look up people by name, email/UPN, or raw `8:` MRI using Teams' native Substrate suggestions endpoint (`POST https://substrate.office.com/search/api/v1/suggestions` with the silent FOCI token for `https://substrate.office.com/.default`), merged with local `names.db` matches as fallback/offline supplement.
- **Create a named private group chat**: create a `@thread.v2` group chat with an optional topic (name), initial members (creator automatically included and deduplicated), optional roster import from one or more existing conversations (human members only, with optional exclusions), and an optional first message.
- **Add members**: add one or more people (and/or import human members from another conversation, with optional exclusions) to an existing private group chat, skipping people already present. History sharing defaults to **all history** (`shareHistoryTime: 0`), with explicit options for **no past history** (`none`) or the **last N days** (`<N>d`).
- **Remove a member**: remove a member from an existing private group chat (or leave it by removing self).
- **Rename a group chat**: set or change the `topic` of an existing private group chat.

## Scope

- **Protocol & core module** (native Teams/Skype endpoints only, no Microsoft Graph):
  - Silent FOCI scope `https://substrate.office.com/.default` on `TokenSource` (`substrate_token()`).
  - People search (`search_people`): query Substrate `v1/suggestions` (`EntityType: People`, `Provenances: ["Mailbox", "Directory"]`), return deduplicated `{mri, name, email, job_title}` entries for `8:` person MRIs, and merge/fallback with `names.db` substring matches (case- and accent-folded) when Substrate is unavailable or misses offline/departed names. Note resolved `(mri, name)` pairs into `names.db` at `LIVE` rank; do not persist emails, job titles, or search queries.
  - Person resolution helper for CLI/MCP: raw `8:...` MRIs pass through; name/email queries match exact email/UPN or exact folded name first, then substring matches; 0 matches or multiple matches fail cleanly and list the candidates (name, email if known, MRI) without mutating anything.
  - Roster import helper: fetch a source thread's roster (accepting raw thread ID or Teams `/l/chat/<thread>/...` link), keep only human MRIs (`is_person`, excluding `28:` bots/apps), optionally drop excluded members (matched by MRI or folded display name substring), deduplicate, and skip members already in the target chat. Works from any readable source conversation (group, meeting, or 1:1).
  - Group chat mutations on `contacts_host` (`/v1/threads`):
    - Create: `POST /v1/threads` with `threadType: "chat"`, `chatFilesIndexId: "2"`, optional `topic`, `members` (creator included as `Admin`, deduplicated). Returns the new `thread_id` from `Location`.
    - Add members: `POST /v1/threads/{id}/members` with `role: "User"` and `shareHistoryTime` (`all` = `0`, `days` = epoch ms of `now - N days`, `none` = exact Teams wire value verified live in Phase 1).
    - Remove member: `DELETE /v1/threads/{id}/members/{mri}`.
    - Rename: `PUT /v1/threads/{id}/properties?name=topic` with `{"topic": topic}`.
  - Target guard on `add`, `remove`, and `rename`: allow only private group chats (`chat_kind(thread_id) == "group"`, i.e. `@thread.v2` and not `19:meeting_*`); refuse 1:1 chats, meeting chats, channels, and `48:` system threads with a clear error.
  - Wire verification in Phase 1 on the test tenant: confirm live behaviour of create (with 1 other person + topic, and with 2+ others), rename, add with `all` / `days` / `none` (inspecting the emitted `ThreadActivity/AddMember` `<sharehistorytime>`), import from another chat, and remove; clean up throwaway chats afterwards.

- **CLI** (`miniteams`):
  - `miniteams people <query> [--limit N] [--json]`: search people (Substrate + local `names.db`).
  - `miniteams chat create [people...] [--topic NAME] [--from-chat THREAD]... [--exclude QUERY]... [--message TEXT] [--dry-run] [--json]`: create a private group chat (requires at least one member besides self, from `people` or `--from-chat`; supports `--dry-run` showing the resolved roster without creating).
  - `miniteams chat add <thread> [people...] [--from-chat THREAD]... [--exclude QUERY]... [--history all|none|<N>d] [--dry-run] [--json]`: add members to a group chat (`--history` defaults to `all`).
  - `miniteams chat remove <thread> <person> [--json]`: remove a member (or `me` / own MRI to leave) from a group chat.
  - `miniteams chat rename <thread> <topic> [--json]`: rename a group chat.
  - `<thread>` and `--from-chat` accept both raw thread IDs and Teams `/l/chat/...` links.

- **MCP** (`miniteams mcp`):
  - `search_people(query, limit=10)` (`read_only=True`): returns matching people `{mri, name, email, job_title, source}`.
  - `create_chat(members=[], topic=None, from_chat=None, exclude=[], message=None)` (`read_only=False`): creates a named private group chat and returns `{thread_id, topic, members, excluded}`.
  - `add_chat_members(thread_id, members=[], from_chat=None, exclude=[], history="all", history_days=None)` (`read_only=False`): adds members (`history` in `all` | `none` | `days`; defaults to `all`) and returns `{thread_id, added, skipped_existing, excluded, history}`.
  - `remove_chat_member(thread_id, member)` (`read_only=False`, `destructive=True`): removes a member and returns `{thread_id, removed}`.
  - `rename_chat(thread_id, topic)` (`read_only=False`): sets the chat topic and returns `{thread_id, topic}`.
  - All write tools respect `--read-only` (refused as existing write tools do) and invalidate cached thread info so subsequent reads reflect the change immediately.

- **Web UI** (`widget.html`, `chat.html`, `ui.js`, `web.py`, `chat_verbs.py`):
  - Authenticated over the existing loopback `web-secret` WebSocket session; no new unauthenticated HTTP routes.
  - New WS verbs:
    - `{"people_search": query}` -> `{"people_search": query, "items": [...]}` (or `error`).
    - `{"chat_roster": thread_id}` -> `{"chat_roster": thread_id, "members": [...]}` (human members of a source chat for import preview).
    - `{"chat_create": {"topic": ..., "members": [...], "message": ...}}` -> `{"chat_create": true, "ok": true, "thread_id": ...}` (or `ok: false, error`).
    - `{"chat_add_members": thread_id, "members": [...], "history": "all"|"none"|"days", "history_days": N}` -> `{"chat_add_members": thread_id, "ok": true, "added": [...], "skipped": [...]}` (or `ok: false, error`).
    - `{"chat_remove_member": thread_id, "mri": ...}` -> `{"chat_remove_member": thread_id, "ok": true, "mri": ...}` (or `ok: false, error`).
    - `{"chat_rename": thread_id, "topic": ...}` -> `{"chat_rename": thread_id, "ok": true, "topic": ...}` (or `ok: false, error`).
  - After any mutation (`create`, `add`, `remove`, `rename`), call `directory.forget(thread_id)`, refresh the board row / label, and push updated `members` / `chat` frames to open clients.
  - **New chat dialog**: opened from a compact `+` ("New chat") button in the widget header and the split chat list header. Contains:
    - Chat name (`topic`) input.
    - People search input with live suggestions and removable member chips.
    - **"Import from chat"** picker listing known chats (filterable); picking one fetches its human members and merges them as removable chips so the user can drop individuals before creating.
    - Optional first message input.
    - Create button (disabled while no member is selected or request is in flight); on success, opens the new chat (matching existing click/open behaviour in widget or switching to it in `chat.html`).
  - **In-chat management (`chat.html`, private group chats only)**:
    - Rename control next to the chat title (or inside the members popover / header edit inline): opens an inline input prefilled with the current topic, Enter saves, Escape cancels.
    - Upgraded members popover (`#mpop`): stays hover/focus-accessible, gains a **"Manage"** / click-to-pin behaviour (so interactive controls inside do not vanish on pointer jitter), shows:
      - Each member with a `×` remove button (with inline confirm before sending `chat_remove_member`, plus a brief note that past shared history remains readable).
      - **"Add people"** section with live people search, **"Import from chat"** picker, history-sharing selector (**All history** default, **Last N days**, **No history**), and **Add** button.
    - Hidden on 1:1 chats, meeting chats, channels, and system threads.
  - **README**: document the new CLI subcommands, MCP tools, and Web UI controls.

## Out of scope

- Creating a first 1:1 chat (`@unq.gbl.spaces`, covered by spec 023 phase 2).
- Teams channels (`@thread.tacv2`), Team creation, or meeting chats (`19:meeting_*`) mutation.
- Changing member roles (`Admin` vs `User`) or custom group chat avatars/icons.
- Bulk-creating chats from CSV/files.
- Using Microsoft Graph.

## Acceptance criteria

- [x] **AC1** `search_people` returns matching people (`mri`, `name`, `email`, `job_title`) from native Substrate suggestions using the silent FOCI token (`https://substrate.office.com/.default`), notes resolved `(mri, name)` pairs into `names.db`, and falls back to / merges with local `names.db` matches when Substrate is unavailable or returns no hit.
- [x] **AC2** Resolving a person by name or email refuses 0 hits or >1 ambiguous hits cleanly (listing candidates) without calling any write endpoint; a raw `8:` MRI is accepted directly.
- [x] **AC3** Creating a group chat posts to `/v1/threads` with `threadType: "chat"`, `chatFilesIndexId: "2"`, optional `topic`, creator auto-included and deduplicated, returns the new `thread_id`, and sends the optional first message when requested.
- [x] **AC4** Importing members from another conversation (`from_chat`) reads its roster (from a thread ID or `/l/chat/...` link), keeps only human `8:` MRIs (excluding `28:` bots/apps), applies `exclude` filters, deduplicates, and (on `add`) skips members already in the target chat.
- [x] **AC5** Adding members posts to `/v1/threads/{id}/members` with `shareHistoryTime` set to `0` for `all` (default), epoch ms of `now - N days` for `days`, and the verified Teams no-history wire value for `none`; non-group targets (1:1, meeting, channel, system) are refused without making a write request.
- [x] **AC6** Removing a member deletes `/v1/threads/{id}/members/{mri}` and renaming puts `{"topic": topic}` to `/v1/threads/{id}/properties?name=topic`; both refuse non-group targets and empty topics (for rename) cleanly.
- [x] **AC7** CLI commands (`miniteams people`, `chat create`, `chat add`, `chat remove`, `chat rename`) work end-to-end, honour `--dry-run`, `--from-chat`, `--exclude`, `--history`, `--message`, and `--json`, and exit non-zero with a clear stderr message on error.
- [x] **AC8** MCP tools (`search_people`, `create_chat`, `add_chat_members`, `remove_chat_member`, `rename_chat`) work end-to-end, enforce `--read-only` on the four write tools, invalidate cached thread info, and return structured JSON results or errors.
- [x] **AC9** Web UI: `+` ("New chat") in both `widget.html` and split `chat.html` opens the creation dialog, supports people search, importing/removing chips from an existing chat, topic, and optional first message, and opens the created chat on success.
- [x] **AC10** Web UI (`chat.html`): on a private group chat, renaming updates the header and board label live; the members popover allows adding members (via search or import from another chat) with the history-sharing choice (defaulting to All history) and removing a member with confirmation; none of these controls appear on 1:1, meeting, channel, or system threads.
- [x] **AC11** Live test-tenant verification: on the test tenant (no real colleagues notified), create a named group chat, verify its topic and roster, add a member with `all`, `days`, and `none` history options (checking the emitted `ThreadActivity/AddMember` `<sharehistorytime>`), import members from an existing chat, rename the chat, remove a member, and clean up the throwaway chat afterwards.

## Phases

### Phase 1 - Protocol, people search, and live test-tenant verification
- Work: add `substrate_token()` to `auth.py`; add `src/miniteams/group_chat.py` (people search + local `names.db` merge/fallback, person resolution, roster import + exclude, `create_group_chat`, `add_members`, `remove_member`, `rename_chat`, target-kind guards); run live verification against the test tenant to confirm all wire payloads (especially `shareHistoryTime` for `none`/`days`/`all`, 2-person named group chat creation, rename, and remove); unit tests covering every payload, error, ambiguity, and edge case.
- **Covers**: AC1, AC2, AC3, AC4, AC5, AC6, AC11
- **Data model impact**: none (reuses existing `names.db` for resolved display names).
- **DoD**: `uv run pytest tests/test_group_chat.py`, `uv run mypy src/`, `uv run ruff check src/ tests/` pass; live test-tenant probe results recorded under `## Decisions` and throwaway chat cleaned up.

### Phase 2 - CLI and MCP tools
- Work: add `people` and `chat {create,add,remove,rename}` subcommands to `cli.py`; add `search_people`, `create_chat`, `add_chat_members`, `remove_chat_member`, `rename_chat` tools to `mcp.py`; add unit tests for CLI and MCP (including `--read-only`, `--dry-run`, ambiguity refusal, roster import, cache invalidation); run live CLI/MCP smoke on the test tenant.
- **Covers**: AC7, AC8
- **Data model impact**: none
- **DoD**: `uv run pytest tests/test_cli.py tests/test_mcp*.py tests/test_group_chat.py`, `uv run mypy src/`, `uv run ruff check src/ tests/` pass; live CLI smoke on test tenant succeeds and cleans up.

### Phase 3 - Web UI (widget + chat page), UX check, and README
- Work: add WS verbs in `chat_verbs.py` / `web.py` (`people_search`, `chat_roster`, `chat_create`, `chat_add_members`, `chat_remove_member`, `chat_rename`) with roster/board cache invalidation and broadcast; add shared New chat modal in `ui.js` wired into `widget.html` and split `chat.html`; add inline rename and member add/import/remove controls in `chat.html` for private group chats; add Playwright browser tests; run UX self-check (headless screenshots in light, dark, and narrow widths); update `README.md`.
- **Covers**: AC9, AC10
- **Data model impact**: none
- **DoD**: browser tests pass, full `uv run pytest` and `pre-commit run --all-files` pass, UX screenshots verified in both themes and narrow layout, live check on a test server (`--bind`) against the test tenant confirms end-to-end UI flow.

## Data model impact (summary)

None. Resolved person names reuse the existing `<config_dir>/names.db` store (`LIVE` rank, `source="search"`). No new tables, columns, or config files are added.

## Open questions

- none

## Decisions

- **Surfaces**: CLI, MCP, and Web UI (`widget.html` + `chat.html`) all included (user choice, 2026-12-17).
- **Operations**: create named group chat, add/remove members, rename topic, plus import members from another conversation (user choices, 2026-12-17). First 1:1 creation remains in spec 023 phase 2.
- **People lookup**: native Teams Substrate suggestions (`https://substrate.office.com/search/api/v1/suggestions` via silent FOCI scope `https://substrate.office.com/.default`, verified live read-only on the test tenant returning `DisplayName`, `EmailAddresses`, `JobTitle`, `MRI`, `UserPrincipalName`) plus `names.db` fallback and raw `8:` MRI pass-through. No Microsoft Graph.
- **Default history sharing on add**: `all` (`shareHistoryTime: 0`) by default, with explicit `none` and `<N>d` (`days`) options (user choice, 2026-12-17).
- **Import scope**: `--from-chat` / `from_chat` accepts any readable source conversation (group, meeting, or 1:1) and filters to human `8:` MRIs only (excluding `28:` bots/apps), so spinning off a clean private group chat from a meeting or existing chat takes one step.
- **Mutation target guard**: `add`, `remove`, and `rename` only target private group chats (`chat_kind == "group"`), refusing 1:1s, meetings, channels, and `48:` system threads.
- **Auth & privacy**: Web UI verbs reuse the existing authenticated loopback `web-secret` WebSocket session; only `(mri, name)` is noted into `names.db` (`0600`), never emails or search queries.
- **Live wire verification (Phase 1, test tenant, 2026-12-17)**:
  - `POST /v1/threads` with 2 members (self + 1 other) + `topic` returns HTTP 201 and a `@thread.v2` thread with `properties.topic` set.
  - `PUT /v1/threads/{id}/properties?name=topic` returns HTTP 200 and updates `properties.topic` immediately.
  - `POST /v1/threads/{id}/members`: `shareHistoryTime: 0` stores `shareHistoryTime: 0` and emits `<sharehistorytime>0</sharehistorytime>` (all history); `shareHistoryTime: -1` (or omitted) sets `shareHistoryTime` to the join `rosterVersion` ms (no past history); a positive epoch ms stores that cutoff verbatim when after thread creation (and imposes no cutoff when earlier than thread creation).
  - `DELETE /v1/threads/{id}/members/{mri}` returns HTTP 200 for both other members and self (leaving/cleaning up).

## Logged deviations

- **Exotic (Phase 3 review)**: `_refresh_group_chat` in `src/miniteams/web.py` returns `fresh or current or thread_id`; on an archived off-board group chat (`current == ""`) where `_fetch_thread` fails immediately after an `add`/`remove`, `m.label` falls back to `thread_id`. Accepted as low-impact exotic edge case.
