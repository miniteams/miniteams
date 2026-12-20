# 049 - Send inline images and file attachments via MCP

**Status**: shipped
**Requested by**: babs
**Date**: 2026-12-20

## Problem

An agent using `miniteams mcp` can only send text messages with `send_message`. Sharing a screenshot, diagram, log, or PDF in Teams forces the agent to shell out to `miniteams send --image --attach`, bypassing the MCP server, its session cache, and its `--read-only` guard.

## Solution

Extend the MCP `send_message` tool with two optional parameters, `images` and `attachments`, accepting arrays of absolute local file paths. Inline images go through AMS after the text in one paragraph, and file attachments upload to the sender's OneDrive Teams chat files folder and share with the chat's members, matching `miniteams send --image --attach`. Text becomes optional when at least one image or attachment is supplied. Scheduled sends (`send_at`) refuse `images` and `attachments` upfront. All path, file, format, size, and length checks run before authentication or upload, and every error returns a clean MCP tool error without leaking tokens or URLs.

## Scope

- **MCP `send_message` schema (`src/miniteams/mcp.py`).**
  - Add optional `images` (`{"type": "array", "items": {"type": "string"}}`) for inline images (PNG, JPEG, GIF, WebP; up to 8 images, 10 MiB each, 40 MiB total).
  - Add optional `attachments` (`{"type": "array", "items": {"type": "string"}}`) for file attachments uploaded to OneDrive and shared with chat members (up to 10 files, 100 MiB each).
  - Change `required` from `("thread_id", "text")` to `("thread_id",)`. Omitting `text` or passing whitespace-only `text` is allowed when `images` or `attachments` is non-empty, and refused with a `ToolError` containing `non-empty` when both are omitted or empty. Empty arrays (`[]`) behave as omitted.
  - Preserve the exact text-only return payload `{"thread_id", "clientmessageid", "status"}`. When `images` is non-empty, add `"images": <count>`. When `attachments` is non-empty, add `"attachments": <count>`.
  - Support sending `images`, `attachments`, or both together in one call, with or without rendered markdown and `@mentions`.
  - Keep `send_message` as `read_only=False` so `--read-only` keeps hiding and refusing it before any filesystem check.

- **Interaction with `send_at`.**
  - Explicitly refuse `send_at` combined with non-empty `images` or `attachments` with a `ToolError` before touching the filesystem, authentication, or the network.

- **Shared regular-file helpers.**
  - Extract `_open_regular` and `_read_image` from `src/miniteams/cli.py` into a shared location (keeping `_open_regular` and `_read_image` available in `cli.py` so existing CLI behaviour and tests stay intact) and reuse them in `src/miniteams/mcp.py`.
  - Open attachment file descriptors under `contextlib.ExitStack` so every descriptor closes on both success and failure.

- **Path security and pre-auth validation order.**
  - JSON-RPC argument type validation via `_validate` (non-array or non-string item returns `-32602`).
  - Reject `send_at` combined with `images` or `attachments`.
  - Reject calls that have neither non-empty `text`, nor non-empty `images`, nor non-empty `attachments`.
  - Validate every path string in `images` and `attachments` before opening any file:
    - Refuse empty strings and strings containing `\x00`.
    - Require absolute paths (`Path(p).is_absolute()`); refuse relative paths and unexpanded `~` paths because `miniteams mcp` runs from the repository directory rather than the caller's working directory.
    - Resolve symlinks (`Path(p).resolve()`) and refuse any path inside `settings.config_dir.resolve()` (token caches, `web-secret`, `names.db`, endpoint ids) or matching `(Path.cwd() / ".env").resolve()`.
  - Validate counts, file types, image headers, and byte caps before authentication or thread lookup:
    - Check image count (`<= 8`) before opening any image; open each as a regular file (`stat` `S_ISREG`, `O_RDONLY | O_NONBLOCK`, `fstat` `S_ISREG`), read at most `MAX_IMAGE_BYTES + 1` bytes, and run `images.check_batch` (magic bytes, dimensions `1..100_000`, 10 MiB per image, 40 MiB total).
    - Check attachment count (`<= 10`) and OneDrive filenames (`files.check_files` with size `0`) before opening any attachment; open each as a regular file under `ExitStack`, read size via `fstat`, and run `files.check_files` with real sizes (100 MiB per file).
  - Render non-empty `text` without candidate `@mentions` before thread lookup and authentication, and check the 28 KiB HTML limit including the worst-case `images_html` block (`MAX_OBJECT_ID` placeholder) when `images` is non-empty.
  - Validate `thread_id` via `_known_thread`, then render `text` with `@mentions` (if any) and check the 28 KiB HTML limit (including worst-case `images_html` when `images` is non-empty) before any upload.

- **Auth, upload order, and error handling.**
  - Acquire `(skype_token, bearer)` via `server.session.tokens()` (dead credentials return the existing device-login `ToolError`).
  - When `attachments` is non-empty, resolve OneDrive via `files.onedrive(server.settings, bearer, server.session.source.sharepoint_token)` before uploading any inline image, so a missing SharePoint token or tenant lookup failure aborts before AMS uploads.
  - Reuse `send.before_images`, `send.images_body`, `send.send_images`, `files.send_files`, and `watch.note_sent` on every send path.
  - Catch `ValueError`, `RuntimeError`, `OSError`, `httpx.HTTPStatusError`, and `httpx.TransportError` from local checks, uploads, and message posts and return them as `ToolError` (`isError: true`, never JSON-RPC `-32603`), using `http.failure()` or `exc.strerror` so tokens, full paths, and full URLs never appear in error text.
  - Keep `files.upload_files` and `files.post_files` orphan cleanup semantics unchanged. Failed OneDrive uploads or shares and 4xx or 2xx-error-envelope post refusals delete uploaded OneDrive files. Ambiguous 5xx or transport post failures keep them so a posted message's cards stay valid.

- **Documentation.**
  - Update the `send_message` tool description and parameter descriptions in `src/miniteams/mcp.py`.
  - Update the MCP section of `README.md` to document `images`, `attachments`, their limits, optional `text`, absolute path rules, and the `send_at` refusal.

- **Tests.**
  - Add unit tests covering schema, `--read-only`, backwards compatibility, inline images, file attachments, combined sends, `@mentions` with media, `send_at` refusal, path security (relative, `~`, NUL, `config_dir`, `.env`, symlink traversal into `config_dir`/`.env`), pre-auth validation (FIFO, directory, missing file, limits, magic bytes, 28 KiB cap with images), fd cleanup, and upload/post failure handling including OneDrive orphan cleanup and token/URL redaction.

## Out of scope

- Scheduled messages (`send_at`) with inline images or file attachments.
- Editing an existing message's images or attachments (`update_message`).
- Accepting base64 payloads or remote URLs in `images` or `attachments`.
- Configurable directory allowlists (such as `--allow-dir` or `MINITEAMS_MCP_ALLOW_DIRS`).
- Sharing existing OneDrive or SharePoint files by URL or item id.
- Changing CLI flags or Web UI composer upload behaviour.

## Acceptance criteria

- [x] **AC1** `tools/list` exposes `images` and `attachments` (`array` of `string`) on `send_message` with `required: ["thread_id"]`; under `--read-only`, `send_message` stays absent from `tools/list` and `tools/call` returns `-32602` without touching the filesystem or network.
- [x] **AC2** Non-array `images`/`attachments` or arrays containing non-string items return JSON-RPC `-32602` before any filesystem, archive, or network access.
- [x] **AC3** Text-only `send_message` preserves its exact wire call and response shape `{"thread_id", "clientmessageid", "status"}`; omitting `text` or passing whitespace-only `text` without non-empty `images` or `attachments` returns `isError: true` containing `non-empty` with no filesystem, auth, or network call. Empty arrays `images: []` and `attachments: []` behave as omitted.
- [x] **AC4** `send_message` with `images` (with or without `text`, including markdown and `@mentions`) uploads each image to AMS in order, wraps non-empty inline text with `before_images`, appends the inline `<p><img ...></p>` block, posts one message carrying `properties.mentions` when present, calls `note_sent`, and returns `{"thread_id", "clientmessageid", "status", "images": N}`.
- [x] **AC5** `send_message` with `attachments` (with or without `text`, including markdown and `@mentions`) resolves OneDrive using the session's AAD token and silent SharePoint token (never Microsoft Graph), uploads each file, shares with the chat's human members excluding self (nobody for `48:notes`), posts one message carrying `properties.files` (merged with `properties.mentions` when present), calls `note_sent`, and returns `{"thread_id", "clientmessageid", "status", "attachments": M}`.
- [x] **AC6** `send_message` with both `images` and `attachments` (and optional `text` with `@mentions`) resolves OneDrive before uploading any inline image, uploads images and files, posts a single message containing the rendered text, inline images, and `properties.files` (plus `properties.mentions`), calls `note_sent`, and returns both `images` and `attachments` counts.
- [x] **AC7** `send_message` with `send_at` and non-empty `images` or `attachments` returns `isError: true` stating that scheduled messages do not support images or attachments, before any filesystem read, auth, or network call.
- [x] **AC8** Empty paths, paths containing NUL bytes, relative paths, `~`-prefixed paths, and paths resolving (directly or through symlinks) inside `settings.config_dir` or to `(Path.cwd() / ".env").resolve()` return `isError: true` before opening any file, minting any token, or calling any API.
- [x] **AC9** Non-existent files, directories, FIFOs, invalid image bytes or dimensions, >8 images, an image >10 MiB, images totalling >40 MiB, >10 attachments, an attachment >100 MiB, invalid OneDrive filenames, and rendered `text` + worst-case `images_html` exceeding 28 KiB all return `isError: true` before any upload (and before auth when no `@mention` roster lookup is needed), with all opened file descriptors closed.
- [x] **AC10** Auth, upload, share, and post failures return `isError: true` (never `-32603`) without leaking tokens or full URLs. Dead credentials return the device-login URL and code; a missing SharePoint token fails before any AMS upload; OneDrive upload/share failures and 4xx or 2xx-error-envelope post refusals delete uploaded OneDrive files; ambiguous 5xx or transport post failures keep uploaded OneDrive files.
- [x] **AC11** Shared regular-file and image-reading helpers preserve `miniteams send --image --attach` behaviour and keep existing CLI, image, and file tests green.
- [x] **AC12** `send_message` tool/parameter descriptions in `src/miniteams/mcp.py` and the MCP section in `README.md` document `images`, `attachments`, limits, optional `text`, absolute path rules, and the `send_at` restriction.

## Phases

### Phase 1 - Shared file helpers and MCP `send_message` implementation
- Work: extract `open_regular` and `read_image` into a shared module reused by `cli.py` and `mcp.py` (preserving `cli._open_regular` and `cli._read_image` aliases); extend `send_message` schema, descriptions, path security validation, pre-auth file/image/length validation, `send_at` guard, OneDrive + AMS upload wiring, `note_sent` call, and `ToolError` handling in `src/miniteams/mcp.py`.
- **Covers**: AC1, AC2, AC3, AC4, AC5, AC6, AC7, AC8, AC9, AC10, AC11
- **Data model impact**: none
- **DoD**: `uv run pytest tests/test_cli.py tests/test_images.py tests/test_files.py tests/test_mcp.py`, `uv run mypy src/`, and `uv run ruff check src/ tests/` pass.

### Phase 2 - Dedicated MCP media test suite and README
- Work: add `tests/test_mcp_send_media.py` covering every scenario in AC1 through AC10 (mocked AMS, `FakeSharePoint` / mocked OneDrive, FIFO via `os.mkfifo`, symlink traversal into `config_dir` and `.env`, fd cleanup, orphan cleanup, token/URL redaction); update the MCP section of `README.md`.
- **Covers**: AC1, AC2, AC3, AC4, AC5, AC6, AC7, AC8, AC9, AC10, AC12
- **Data model impact**: none
- **DoD**: `uv run pytest`, `uv run mypy src/`, `uv run ruff check src/ tests/`, and `pre-commit run --all-files` pass.

## Data model impact (summary)

None. No archive databases, config files, or schemas change.

## Open questions

None.

## Decisions

- **Parameter names (`images`, `attachments`).** Plural nouns match existing MCP array parameters (`members`, `exclude` in `create_chat` and `add_chat_members`) and avoid collision with CLI `--file`, which reads body text from a file.
- **Refuse `send_at` with media.** Scheduled drafts have never been wire-verified with AMS inline image cloning (`shouldCloneAmsReferences`, up to 125 days ahead), and attaching a OneDrive file at schedule time would immediately share it with recipients before `send_at` and leave an orphan shared file on `cancel_scheduled`.
- **Absolute paths only.** `miniteams mcp` runs with `--directory /path/to/miniteams`, not the agent's workspace, so relative paths resolve against the wrong directory. Requiring absolute paths removes CWD ambiguity without blocking normal paths like `/tmp/...` or project workspaces.
- **Self-secret protection without a hard allowlist.** `miniteams mcp` runs locally over stdio inside the user's trust boundary, so a mandatory directory allowlist would break normal usage. Blocking `settings.config_dir` and the active `.env` (after `resolve()`) stops prompt-injected exfiltration of `miniteams`'s own credentials while allowing normal symlinks elsewhere.
- **Backwards-compatible response payload.** Omit `images` and `attachments` keys from the JSON result when not used so existing text-only callers and tests see the exact same keys; include the counts when media is sent.
- **OneDrive lookup before AMS upload.** When both `images` and `attachments` are supplied, resolve `onedrive(...)` before calling `images_body(...)` (matching `cli.py`), so a missing SharePoint token or tenant lookup failure aborts before uploading inline images to AMS.
- **Count limits as `ToolError`.** `_validate` checks JSON Schema types and numeric bounds; count limits (`MAX_IMAGES = 8`, `MAX_FILES = 10`) are enforced in the handler before opening any file and return `isError: true`, matching how 28 KiB and `send_at` bounds work.

## Logged deviations

- **L1 (`style`, my-review round 1)**: `_assert_no_leaks` in `tests/test_mcp_send_media.py` is defined but unused while leak checks sit inline in 6 tests; logged per Triage without refactoring.
- **Claude:M1 (`style`, council round 1)**: `_send_message` mirrors the three-branch send dispatch of `cli._send` (`onedrive`/`images_body`/`send_files`, `send_images`, `send_message`); kept separate to hold to the smallest change.
- **Gemini:L2 (`style`, council round 1)**: `_validate_media_path` interpolates `{exc}` directly on `resolve()` error and text-only `send_at` without mentions calls `_compose` once pre-check and once in `_schedule`; logged without refactoring.
- **Claude:M1/L2 (`test`, council round 2)**: `test_symlink_swap_toctou_between_resolve_and_open_is_refused` covers `attachments` (not `images` separately, though `read_image` delegates to the same `open_regular(..., nofollow=True)` path) and does not explicitly test `os.rename(config_dir, ...)` for `deny_dirs`; logged per Triage.
- **Claude:L1 (`exotic`, council round 2)**: `deny_files` rejects hardlinks to `.env` but does not walk `config_dir` for hardlinks to individual files inside it (`0700` dir + `0600` files already block cross-UID hardlinks under `fs.protected_hardlinks`); logged as `exotic`.
- **Claude:L3/L4 (`doc-form`/`style`, council round 2)**: spec scope bullet summarizes CLI's `stat` + `O_NONBLOCK` + `fstat` without detailing MCP's `O_NOFOLLOW` component walk, and `_open_nofollow` error messages report `resolved.name` rather than the symlink alias; logged per Triage.
