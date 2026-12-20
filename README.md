# miniteams

Personal Microsoft Teams client for your own account, over the same outbound **Trouter** channel
the official client uses: no inbound endpoint, no polling. One CLI streams your chats live, keeps a
resumable local archive, serves a local chat page and an MCP server for agents, sends, edits and
reacts as you, manages private group chats, and transcribes the calls you join.

Inspired by [`EionRobb/purple-teams`](https://github.com/EionRobb/purple-teams) (transport +
framing) and [`Gerenios/AADInternals`](https://github.com/Gerenios/AADInternals) (token tricks).

> Interop, not a sanctioned API. Uses a Microsoft first-party `client_id` and undocumented
> endpoints — expect breakage when Microsoft rotates flows. **Use only against your own account.**

## Status

Working, in daily use. Commands:

- Read: `login` (device code or browser), `stream` (live messages, reactions, attachments,
  auto-reconnect), `chats`, `dump` (history, `--jsonl`), `watch` (one JSON line per matching live
  event), `emojis`, `people`, `names`.
- Write, as you: `send`, `update`, `react`, `typing`, `chat` (create, rename, add and remove members of
  private group chats).
- `archive`: resumable local archive of chats, meetings and media; `--live` keeps it current.
- `follow`: live text transcript of the calls you join, speech to text running locally.
- `web`: local chat list and chat pages; `widget`: the same list in a desktop window with a tray icon.
- `mcp`: reading and writing as MCP tools over stdio, for an agent.

## Setup

```sh
cp .env.example .env        # then set MINITEAMS_TENANT_ID
uv sync
```

## Usage

```sh
uv run miniteams login            # device code: open the printed URL, enter the code (also copied to a desktop clipboard); masked tokens
uv run miniteams --browser-login login   # Azure CLI browser sign-in, Teams scope via FOCI (device code if refused)
uv run miniteams stream           # live: incoming messages, reactions, attachments
uv run miniteams stream --media images,transcripts   # download only these attachment types
uv run miniteams chats            # 20 most recent private chats (id + last activity + names)
uv run miniteams chats --since 2026-07-01 --until 2026-07-10   # activity window; --all, --jsonl
uv run miniteams send "hello"     # send to your Notes (write-safe default)
uv run miniteams send --thread 19:xxx@thread.v2 "hi"   # send to a conversation
uv run miniteams send --thread 19:xxx@thread.v2 "@Ann Lee **ready** :fire:"   # rendered as the chat
                                  # page's composer: markdown, :shortcode:, bare URLs, @mentions by full,
                                  # first or last name or leading words, @{Who|label} (below)
uv run miniteams send --file msg.txt              # body from a file (rendered the same way)
uv run miniteams send --file test.html --html     # raw RichText/Html, verbatim (no markdown, no @mentions)
uv run miniteams send "look" --thread 19:xxx@thread.v2 --image a.png --image b.jpg  # inline images after the text
uv run miniteams send "here" --thread 19:xxx@thread.v2 --attach f.pdf  # any file, as Teams does: to your OneDrive
                                  # chat files folder, shared with the chat (up to 10, 100 MiB each; --image too)
uv run miniteams update <msg-id-or-deep-link> "fixed **text**"   # edit a sent message, rendered as
                                  # send renders it (--file, --html, @mentions alike)
uv run miniteams react <msg-id-or-deep-link> like    # react (heart, laugh, 1f525_fire…)
uv run miniteams react <msg-id-or-deep-link> like --remove   # take it back
uv run miniteams typing --thread 19:xxx@thread.v2 --for 30   # show "is typing…" there for ~30 s
uv run miniteams emojis           # org custom emojis: creation date, name, creator
uv run miniteams emojis --jsonl --download   # + reaction key, image saved under ~/.cache/miniteams/emojis/
uv run miniteams archive          # resumable local archive under ./data: private chats, meetings,
                                  # and your own `48:` conversations (Notes, feeds)
uv run miniteams archive --thread 19:xxx@thread.v2     # archive one conversation
uv run miniteams archive --no-media                    # messages only, skip attachments
uv run miniteams archive --verify-media                # re-check every asset on disk, fetch missing
                                                       # (recovers old transcripts from SharePoint too)
uv run miniteams archive --videos --verify-media       # also grab meeting recordings + shared videos
                                                       # (large; --verify-media sweeps existing chats)
uv run miniteams archive --media transcripts --verify-media   # only these attachment types (below)
uv run miniteams archive --loop 600                    # re-run forever, sleeping 600s between runs
                                                       # (bare --loop = 300s); stops on auth expiry
uv run miniteams archive --live                        # catch up, then store each message as it
                                                       # arrives, plus a pass every 1800s (--live N);
                                                       # stops on auth expiry (exit 1)
uv run miniteams archive --live --verify-media         # same, plus one background media sweep
uv run --extra transcript miniteams archive --live --follow   # same, plus the meeting follower (below)
uv run miniteams archive --recheck-since 2026-09-22    # one-shot: re-walk chats active since the
                                                       # date down to it, filling any hole
uv run miniteams names --sweep    # learn the names the archive holds (--data-dir; below)
uv run miniteams web              # local live page: conversations newest-first (see below)
uv run miniteams web --limit 0 --bind 127.0.0.5:8765   # load every chat (with an archive that is
                                                       # every archived chat: a heavier page)
uv run miniteams web --data-dir /srv/teams-archive     # seed rows from an archive kept elsewhere
uv run --extra widget miniteams widget   # the running web's board in its own window + tray icon (spec 024)
uv run miniteams mcp              # MCP server over stdio for an agent (spec 008; see below)
uv run --extra transcript miniteams follow   # meeting follower on its own socket (spec 044; below)
                                                       # --capture DIR: debug dump, audio included
uv run miniteams follow --disable                      # switch off (--enable); --skip / --unskip THREAD:
                                                       # saved in `~/.config/miniteams/follow.json`;
                                                       # --status prints it; --disable and --skip also
                                                       # stop running followers
uv run miniteams watch --thread 19:xxx@thread.v2 --once   # one JSON line per matching live event
                                                       # (spec 009; docs/watch.md)
uv run miniteams dump             # dump your Notes' full history (oldest → newest)
uv run miniteams dump --thread 19:xxx@thread.v2        # dump a conversation
uv run miniteams dump --jsonl > notes.jsonl            # full-detail JSON per line
uv run miniteams people "Alice"                        # search people (native directory + names.db; --limit, --json)
uv run miniteams chat create "Alice" "Bob" --topic "Launch" --message "hello"   # create a named private group chat
uv run miniteams chat create --from-chat 19:xxx@thread.v2 --exclude "Bob" --topic "Subgroup" --dry-run
uv run miniteams chat add 19:xxx@thread.v2 "Clara" --history 7d   # add members (--from-chat, --history all|none|<N>d; default: all)
uv run miniteams chat remove 19:xxx@thread.v2 "Clara"             # remove a member (or `me` to leave)
uv run miniteams chat rename 19:xxx@thread.v2 "Launch v2"         # rename a private group chat
```

`mcp` serves your Teams to an MCP client over stdin/stdout (spec 008). Reads come from the
archive: `find_chats` (label, topic, participant, kind), `read_messages` (plain text, date window,
`next_since` cursor), `search_messages` (substring, case and accents ignored, 7 days back by
default, feeds left out), `read_transcript` (recordings and followed calls, then turns or
lines) and `search_transcripts` (spoken lines of followed calls and recording transcripts, case and
accents ignored, newest first, 7 days back by default, each hit with its speaker, time and the lines
around it). Results say where they come
from (`source`) and carry the archiver's heartbeat (`archiver_seen`, `archiver_state`,
`sync_started_at`, and `media_sweep: running` during an `archive --live --verify-media` sweep, written
by `archive` into `index.db`), so an agent can tell a stopped archiver
from a quiet one. When the archive cannot be reached (no `index.db`, or no answer in 3 s) the
first three read from the API instead, with `source: "api"`. Message records carry `cards`, one
plain-text line per app or bot card (`[]` when none). From the archive that is the latest refreshed
version kept in `cards.db` (spec 037), and `read_messages` first asks the apps again for their stale
cards, its requests stopping at 5 s per call (saving to a busy `cards.db` can take up to 4 s more),
returning the stored cards past that. `react` adds your reaction to a message, or removes it with
`remove: true`, as `miniteams react` does. `send_message` and `update_message`
write to Teams as you; with `send_at` (ISO 8601 with an offset, 5 seconds to 125 days ahead)
`send_message` schedules instead, and `list_scheduled`, `update_scheduled` and `cancel_scheduled`
manage what Teams is holding (`docs/scheduled-send-wire.md`). Their text, like `miniteams send`'s and `miniteams update`'s
without `--html`, is rendered as the chat page's composer does (spec 029): markdown (GFM tables included,
spec 046), built-in `:shortcode:` emojis, bare URLs as links. `@Ann Lee`, `@ann` or `@lee` (a member's full, first or last
name, or up to its first four words, `@Mary Jane` for Mary Jane Watts, where no full, first or last
name reads as far; case and accents ignored, longest first) mentions that member, shown as the roster spells that form
(`Ann Lee`, `Ann`, `Lee`); `@{Who|label}` mentions the member Who names (any of those forms, so the full
name settles a shared one) shown as `label`, the whole `@{Who|label}` read raw, markup and all, up to its
`}` (the last `|` splits; an empty label shows the full name; the label: one line, up to 200 characters, no `|` or `}`, no tab or other blank but the space, no control, format, private-use or unassigned character) (spec 033); `@everyone` mentions a group chat; `\@` is a literal `@`, and an email or code is never a mention. A name matching nobody or several members (`ambiguous
mention @Lee: Ann Lee, Bob Lee (\@ for a literal @)`), a malformed label, a roster that cannot be fetched, `@everyone` on a 1:1,
more than 50 mentions or 28 KB of HTML refuse the send (an MCP error, exit 2 for the CLI), nothing written. `send_message` also accepts `images` (PNG, JPEG, GIF, WebP; up to 8 images, 10 MiB each, 40 MiB total, sent inline) and `attachments` (up to 10 files, 100 MiB each, uploaded to OneDrive and shared with chat members) (spec 049). Both take absolute local file paths only (paths inside `config_dir` or `.env` are refused), make `text` optional when non-empty, and cannot be combined with `send_at`. `search_people` looks up people via Teams' native Substrate suggestions merged with local `names.db` (read-only); `create_chat`, `add_chat_members` (sharing all history by default, or `none`/`days` + `history_days`), `remove_chat_member` and `rename_chat` create and manage named private group chats (including importing human members from another chat via `from_chat` + `exclude`; spec 048). `--read-only` keeps every writing tool
out of the list. Nothing needs a token until the
API is called or `read_messages` meets an app card due a refresh (with no token: the stored card, no sign-in started); a dead credential makes an API call return a device-login URL and code, and `login` reports the
same flow. The server needs the project's `.env` and `data/`, so register it as
`uv run --directory /path/to/miniteams miniteams mcp` (a gitignored `.mcp.json` at the repo root
does it for Claude Code).

`follow` (spec 044) starts one follower per call when you join it from any device. The
follower joins the call as a second endpoint of your account (meetings, group calls, and 1:1 calls, joined
on the push's conversation controller), transcribes each speaker, and leaves (`DELETE` on its call leg)
`follow_leave_grace_s` after your last device leaves the call (default 5 s, `MINITEAMS_FOLLOW_LEAVE_GRACE_S`;
it stays while another of your devices is in the call), when the call ends, or when it is stopped (*Stop
and skip* below). A failed join is retried once, unless the call is over, your last device has left, or
its Trouter socket stops after the join; the speech-to-text engines load while it joins, and engines that cannot load end the join (`"join":
"failed"`, `"error": "engines: …"`). When its own Trouter socket reconnects, or no media packet at all
arrives for a minute (RTCP included, which flows even in silence: a network outage), it re-attaches to the
call (hang-up, pause, fresh join on the call's controller) and the transcript goes on; the seconds in
between are lost. If a leave was already pending at that moment, it leaves instead; re-attaches go on for
`follow_reattach_deadline_s` (default 300 s, `MINITEAMS_FOLLOW_REATTACH_DEADLINE_S`), unless one shows the
call over, then the follower ends. The trigger runs on its own socket (`miniteams follow`) or on the
archiver's (`archive --live --follow`); each follower is a detached process, `miniteams follow
--call-file`, in a transient systemd scope of its own when `systemd-run` and a user manager are there, so
restarting the trigger's host leaves it running. A lock per call keeps it to one follower, whatever the
device, the redelivery or the number of triggers, even with different `--data-dir`s:
`<config-dir>/follow/<call>.lock` (`~/.config/miniteams/follow/`, host-local), next to the call's
`.ended` marker and its push (`.push.json`, 0600, removed on exit: the follower's argv names the file,
never the participants); its log is `<data-dir>/follow/<call>.log`. Both need the `transcript` extra
(`uv sync --inexact --extra transcript`: `--inexact` keeps the `widget` extra) and the speech-to-text
runtime; `follow` refuses to start without them, naming the fix, and `archive --live --follow` logs the
fix and archives without the trigger; no other command needs them.

**Follower setup**
- `uv sync --inexact --extra transcript` first: the build's whisper step runs in that environment.
- `scripts/build-transcribe.sh [parakeet|whisper|all]` (default `all`) builds libtranscribe (pinned commit) and
  fetches the pinned, sha256-checked models into `~/.cache/miniteams` (`transcribe/lib/`, `models/`): ~5 MB of
  library, ~710 MB for the parakeet GGUF, ~460 MB for whisper small. About a minute or two with `BUILD_JOBS=4`
  (default 2), plus the downloads. A re-run only re-checks what is in place.
- Needs an AVX2 CPU (libtranscribe), the network (sources, models), and Docker (used when present), or git,
  cmake and a C++ compiler.
- No setting is required: library and model paths default to where the script puts them. `.env.example`
  lists every follower setting and its default; `MINITEAMS_STT_ENGINE` picks `parakeet` (default) or `whisper`.
  Each engine process runs 4 threads on 8+ cores, else 2 (`MINITEAMS_STT_CPU_THREADS`).
- `MINITEAMS_STUN_SERVER` (`host:port`): the default, `stun.l.google.com:19302`, is a third party that sees this
  host's public address on each join; `MINITEAMS_STUN_SERVER=""` gathers host candidates only.

**Stop and skip**
- Ctrl-C stops the trigger (`miniteams follow`), not the followers: each runs until it leaves its call.
- `follow --disable` switches following off and stops every running follower; `follow --skip THREAD` puts a
  chat on the skip list and stops its followers. `--enable`, `--disable`, `--skip`, `--unskip THREAD`: one per
  run, saved in `~/.config/miniteams/follow.json`; `--status` prints the switch and the skip list.
- `THREAD`: a chat id from MCP `find_chats`, `miniteams chats` (`--all` for meeting chats) or a transcript
  header's `thread`; a 1:1 id matches in either spelling (its two member ids in either order).
- One follower alone: SIGTERM to the pid in its `.lock`.
- Off, or the chat skipped: the call is logged (`follow_skipped`, with its thread id), nothing starts.

**Transcripts**
- `<data-dir>/follow/<YYYY-MM>/<started>-<call>.ndjson`, appended live, text only; a rejoin of the call writes
  another file under the same call id.
- Header line: `call` (the call's correlationId), `thread`, `kind` (`meeting`, `group`, `1:1`), `started`,
  `engine`, `join` (`ok`, or `failed` with its `error`).
- Then one line per utterance: `t`, `end` (UTC ISO), `speaker`, `mri`, `text`, `engine`.
- MCP `read_transcript` lists a chat's followed calls next to its recordings (`live` while a follower on this
  host holds the call's lock) and pages one by `call`, during the call too; a data dir with followed calls
  but no archive (`miniteams follow` alone) answers with `source: "follow"` and no recordings.
- A 1:1 push names no chat: the header takes the 1:1 chat id built from its two participants. With someone
  who has no org id (a guest) there is none: `thread` is empty, and MCP reads the call with `thread_id` `""`
  and its `call`.

**Limits**
- The follower is you: it joins as your account, inside your one participant entry.
- Up to 4 people talking at once: a 5th talking over 4 others is lost (server limit).
- Only calls joined after the trigger starts: a call already running sends no push to replay.
- Text only. From end of speech to line written: median ~2 s (2.0 to 2.5 s), p90 2.6 to 3.6 s in the live runs
  (spec 044).
- Protocol breakage: a failed join is logged (`follow_join_failed`, its cause) and written in the header
  (`"join": "failed"`, `error`); `--capture` is the diagnostic.

`follow --capture DIR` is a debug tool for protocol breakage: each follower the trigger starts writes under
`DIR/<call>/<endpoint>/`, one directory per join (a retry or a re-attach gets its own), the call's RTP
headers and **payloads** (so the audio, `ssrc-<n>.pay`), RTCP arrivals, its
Trouter callbacks (diagnosis headers only) and every SDP, SRTP keys redacted. Under the archiver, set
`MINITEAMS_FOLLOW_CAPTURE=DIR` instead: the trigger passes it on each follower's command line.
Delete it after use; without it nothing but text is written.

`dump --jsonl` emits one full-detail record per message (raw resource + resolved sender/thread
+ attachment refs + reactions), every message type, no media download — pipe-friendly.

`web` serves a single page listing private, group and meeting chats newest-message-first
(label, last author — `You` for your own — snippet), updated live from the Trouter stream: new messages move a row
up, edits/deletes of the last message rewrite it, `✍ Name` shows who is typing (cleared after
10s if Teams never says so), and with `--reactions` a reaction becomes the row's last event.
Rows are seeded from the archive under `--data-dir` (default `./data`, read-only): the name, snippet
and read state of a chat `archive` already knows cost no API call, which is what makes a deep
`--limit` bearable — it defaults to 400 chats with an archive, 250 without. The page is served as
soon as the seed is read and fills in from the live listing afterwards; a small spinner at the
bottom right means that walk is still running, and the rows may reshuffle when it lands. Mentions
are scanned at startup on the newest rows only (50); older chats surface theirs when the next
message arrives. It binds a random `127.0.0.X:PORT` drawn once and kept in `~/.config/miniteams/web.json` so the
URL stays bookmarkable; when that address is taken, `web` exits with an error naming it and leaves `web.json` as is
(free the address, or delete `web.json` to draw a new one, then relaunch every browser with a token); `--bind` overrides it and refuses anything but loopback (IPv6 as `[::1]:PORT`). Media files, emoji and the WebSocket
need the auth cookie, see *First launch*. A click on a row follows ⚙ **Click opens**, by default the chat at its last message through `--opener` (default `xdg-open`
on an `msteams://` deep link, i.e. the desktop client; `--open-scheme https` for Teams web,
`--opener none` to open Teams web instead); opening does not mark the row
seen. Middle or Ctrl/⌘ click follows ⚙ **Middle click opens** (Teams web by default), Shift click opens Teams web.
Teams web goes through `--browser firefox` when set, else the page's own browser. `xdg-open` only works when the `msteams` handler's `.desktop` entry passes the
URL along (`Exec=… %u`); otherwise point `--opener` at the client binary, e.g.
`--opener "/path/to/teams-for-linux --no-sandbox"`. Hovering a preview cut by the row width shows the whole message (up to 1000 characters).
Hovering (or tabbing into) a row shows `✎`, `👁` (mark read in Teams) and `⋯`, a menu with **✓ Mark seen**,
**🔕 Mute** and **Section ▸** (same rows in the chat page's split list, without `✎`). Seen: the row leaves the Inbox until something
newer lands on that chat (state in `~/.config/miniteams/seen.json`); the **Seen** tab lists those rows dimmed,
where ⋯ → ↺ Unseen undoes it. A message that @mentions you gets a blue stripe and an `@ you` tag (`@ all` for an
@everyone), also when the mention was added by editing an older message; it clears once you mark the row seen
or read the chat in Teams after the mention. The `@` tab lists mentioned rows, **Unread** follows Teams' own
read marker. Mute is Teams' own mute, shared with the Teams client and your other devices: it takes a chat out of Inbox
whatever lands on it (listed under **Muted** until ⋯ → 🔔 Unmute; mentions still surface). The row turns muted once Teams
accepts the change; a refused one leaves it as it was. On its first start the widget pushes the chats of an older
local `muted.json` to Teams once, then renames the file `muted.json.migrated` (a chat Teams refuses is skipped; a token, network or Teams-side failure keeps the file for the next start). `✎` (or `r` on the row selected with the arrow keys, `Tab` from the filter) opens
a reply box under the row: Enter sends it to the chat as you and keeps the box open, Shift+Enter adds a line,
Escape closes it and keeps the draft; a failed send stays in its queue line with why (sending: see *Composer*). The ⚙ menu picks the theme (system by default), hides avatars for a denser list, toggles **Ignore member removed** (state in `~/.config/miniteams/prefs.json`; keeps `ThreadActivity/DeleteMember` events from bumping chats, replacing previews, or marking them unread, both live and at startup), and sets
**Click opens**, **Middle click opens** and **Chat navigation** (see *Chat page*). The
Teams session expired (refresh token dead): `web` logs `auth_expired` and waits, and pages show "Teams sign-in
expired: run `miniteams login`"; run `miniteams login` in another terminal and it reconnects within seconds (it
watches the token cache file).

**Sections** group chats, in the widget and the split list alike (state in `~/.config/miniteams/sections.json`):
- ⋯ → Section ▸ files the chat in a section, **None**, or a **New section…** named inline. A chat is in one section at most.
- Once a section exists, **Recent / Sections** in the list's header switches the arrangement; each view (widget, chat
  page) keeps its own choice. Sections mode shows the sections in order, chats with none under **Other**, last; the
  tabs filter as usual, and a search shows only the sections it reaches.
- A section's header folds it (folds are kept per view); folded, it shows its unread count and `@`. Its ⋯ renames,
  sets **Recent** (by activity) or **Manual** order (an arrival never moves a chat), moves it up or down, and
  deletes it (its chats go to Other).
- Drag and drop (Sections mode): a chat onto a header (folded too) or a chat files it in that section, at the drop
  position in a Manual one; onto Other it leaves its section. A header dropped on another lands before it; Other stays last.
- Keys: ↑/↓ walk headers and chats; on a header Enter, ← and → fold and unfold; ← on a chat goes to its header;
  Alt+↑/↓ moves a chat within a Manual section. From a filter box, ←/→ act only while it is empty.

**First launch**
- Open `http://<bind>/#<token>`, both read from `web.json`; `web` logs the bare URL and the file at start (`web_listening url=… token_in=…`), never the token:
  ```bash
  chromium --class=miniteams --user-data-dir=$HOME/snap/chromium/common/miniteams/profile \
    --app="$(jq -r '"http://\(if (.host | contains(":")) then "[\(.host)]" else .host end):\(.port)/#\(.token)"' \
      "${XDG_CONFIG_HOME:-$HOME/.config}/miniteams/web.json")"
  ```
  It needs `jq`; `web.json` lives in the config dir (`$XDG_CONFIG_HOME/miniteams` when set, else `~/.config/miniteams`; `MINITEAMS_CONFIG_DIR` overrides it), and an IPv6 host is bracketed.
  `--user-data-dir` gives the widget its own profile and process, so it neither stacks with the other Chromium windows nor reuses their session; `--class=miniteams` gives it its own window class (taskbar entry, window rules). With a non-snap browser use any profile dir.
- `web.json` (`0600`) holds the bind and a single-use token; the page trades the token at `/auth` for the `mt` cookie (`HttpOnly; SameSite=Strict`, one year, refreshed on each page load) and drops it from the address bar. Each launch consumes the token and `web` writes the next one into `web.json`, so the same command always works, and once a browser holds the cookie the plain `http://host:port/` URL works too.
- An `open.html` left by an older version is no longer written nor read: delete it and switch launchers to the line above.
- The token sits in argv until the page has traded it, where a process reading `/proc` could spend it first; the page then shows `Not signed in`: relaunch.
- The secret never appears on a command line, in the terminal or in the browser history.
- Pages load without the cookie, but show `Not signed in` and stay empty until launched with a token: data (the socket, media, emoji) needs the cookie.
- Open the page by the bound address: any other `Host` name (e.g. `localhost`) gets 404 (DNS-rebinding guard).
- The secret is persistent, in `~/.config/miniteams/web-secret` (`0600`); delete it to rotate, then relaunch each browser with a token.
- Chat pages opened through `--browser` get the current token in their URL fragment, so a fresh `--browser` profile signs in on the first open.
- Known limit: the cookie is host-scoped, not port-scoped, so another HTTP server on the same `127.0.0.X` address receives it. `web` draws a dedicated `127.0.0.X` and keeps it across restarts to make that unlikely.
- Archive reads have a deadline: a hung mount answers `archive unavailable` (history, search, follow) or HTTP 503 (pages, media) and logs one `archive_unavailable` warning per 30 s. A chat page that missed live frames reloads its latest page. At exit, threads stuck on a dead mount do not hold the process.

**Native window** (spec 024)
- System package (X11): `libxcb-cursor0` (Debian/Ubuntu; Qt's xcb plugin fails to load without it).
- `uv sync --extra widget` once (PySide6 / QtWebEngine, ~260 MB download), then `uv run --extra widget miniteams widget`
  while `miniteams web` runs. It shows the board in its own window: 256 px icon in Alt-Tab, window class `miniteams`.
- It signs in with `web.json`'s token, then keeps the cookie in its own profile (`~/.config/miniteams/widget`, `0700`).
  It exits 1 when `web.json` is missing or nothing answers at its address. Launched again while it runs, it shows
  the running window and exits (one window per profile).
- Closing the window hides it to the tray (with no tray to bring it back, closing quits); the tray menu has **Show**,
  **Settings…** and **Quit**. A click on the icon shows the window; on a panel with *menu is primary* (XFCE's default) a left click opens the menu, a middle click shows it.
- ⚙ → **Tray** (native window only) picks the count on the icon: **Unread**, **@** (mentions, on an amber
  pill instead of red), **Inbox** or **None**; "99+" past 99, the tooltip says how many. Counts follow the tabs'
  rules, ignore the filter box, and keep updating while the window is hidden; disconnected from `web`, or while
  `web` is still seeding its list, the icon shows no count.
- ⚙ → **Notify** (native window only): one row per interaction, each with a notification switch, a sound and ▶ to
  hear it. Rows: **@ you** and **@ everyone** (a new mention, also in a muted chat as on the @ tab; on by default),
  **Direct message**, **Group message**, **Meeting chat** (a new message in a chat the Inbox shows: not muted, not
  older than its Seen mark; off by default) and **Meeting start** (a call starting in a meeting chat, muted or not,
  "📅 meeting started"; on by default; also when you are the first one in, not for an ad-hoc call you start). For
  one message the rows are asked in order, its mention first, then a meeting start, then its chat's row: the
  first one switched on notifies, with its own sound if it has one; at most one of each.
- Never for your own messages, nor for the board a (re)connection or the seeding loads; none while the window is in
  front. Title: sender · chat; body: the mentioning message's text for a mention, else the chat's last message, cut
  to 200 characters. One notification per chat: a newer one replaces it. Sent with `gdbus` (`libglib2.0-bin`) to
  the desktop's notification service.
- Sound: **None** (default), the freedesktop theme's notification sounds found on the machine, or **Custom file…**
  (an audio file; its path stays in `~/.config/miniteams/widget/sounds.json`, the row shows its name, "(missing)"
  once it is gone, checked each time ⚙ opens; from the keyboard, arrow onto it then Enter). A sound plays only with
  its row's notification (a row switched off dims its picker). Silent while the window is in front, in
  xfce4-notifyd's Do Not Disturb, and for 3 s after a sound (a burst plays one); ▶ always plays.
- The pre-039 choice (@ / Messages / None, the Meeting start switch) carries over once to the rows, unless a row
  was already set.
- A notification's **Open** button shows the window and opens the chat as clicking its row does. Dismissing it (or
  "clear all") opens nothing; xfce4-notifyd reports a body click only as a dismissal, so there a body click opens
  nothing either.
- Links that would open a new window or tab (and any page other than the board) open in the system browser;
  rows open chats as in the browser widget. A chat page (⚙ "miniteams" without `--browser`) gets `web.json`'s current
  token in its fragment, as with `--browser`, so that browser signs in.
- Chromium's sandbox needs unprivileged user namespaces or a setuid `chrome-sandbox`. Where AppArmor restricts the
  namespaces (`kernel.apparmor_restrict_unprivileged_userns=1`, Ubuntu's default), QtWebEngine uses
  `$CHROME_DEVEL_SANDBOX`, else `/usr/lib/chromium/chrome-sandbox`, else the chromium snap's; with none of them it fails to start.
  Never run it with the sandbox disabled.

**Connection banner** (spec 036)
- Under the header of the widget and the chat page, the worst problem first: "Disconnected from miniteams,
  reconnecting…" (the page lost `web`), "Teams sign-in expired: run `miniteams login`", "Teams connection lost,
  reconnecting…" (`web` lost Teams). It shows once a problem has lasted 2 s and hides on recovery.

**Presence** (spec 015)
- A dot on the avatar of 1:1 rows (widget and split list) and of message authors: green available, red busy or
  do-not-disturb, amber away, grey ring offline. Hover: `Availability · Activity` (e.g. `Busy · In a meeting`).
- Unknown presence (no answer, `PresenceUnknown`, refused subscription) shows no dot, never Offline.
- Followed: you, the peers of the 50 newest 1:1 rows, and the authors an open chat page shows (50 per page, 100 people in all).
- Native presence service + `web`'s own Trouter socket, no Graph; re-subscribed on every reconnect and every 10 min.
  Two periods (20 min) without a confirmation and the dots go. `web` counts as one of your Teams
  devices (published every 4 min), so closing the Teams client does not leave you Offline.
- Latest states are cached in `~/.cache/miniteams/presence.sqlite3` (local disk, `0600`): after a restart they show
  at once, faded and `(unconfirmed)`, until the service confirms them. Delete the file anytime; it is regenerated.

**My status** (spec 036)
- Your own dot sits in the header of the widget and the chat page; unknown is a dashed empty ring. Click it (or
  Enter, Space, ↓) for the Teams status menu: Available, Busy, Do not disturb, Be right back, Appear away, Appear
  offline, then Reset status, which lifts a forced status. The forced one is checked.
- `web` sets it on the native presence service (`PUT /v1/me/forceavailability/`), once, no retry; the dot changes
  when Teams confirms it. A failure shows "status not changed: <reason>" under the dot. Teams' own expiry applies
  (Busy and Do not disturb 1 day, Available, Be right back and Away 7 days, Appear offline never).
- Auto-Away: after 5 min without keyboard or mouse input, or 2 min without any miniteams page (widget, chat page)
  connected to `web`, with no status forced and not Busy or Do not disturb (meeting, call, presenting), `web` sets
  you Away. It lifts it when you are back, a page connected and the desktop active (unless you changed it in Teams
  meanwhile). A pick in the menu ends it and is never reset; stopping `web` lifts it, and it expires by itself
  within 15 min if `web` dies. Desktop idle is read from X11: on Wayland or without a display, Away comes only
  from no page connected. While it is set, activity on another device (phone, laptop) and a meeting or call that
  starts meanwhile show Away until you are back here. Run one `web` per account: a second one (another machine, a
  test instance on the real account) fights it, the one without pages forces Away and the other never lifts an
  Away it did not set.

### Chat page

A chat's own view, `/chat/<thread>`: history, live updates, composer. Settings are per browser (`localStorage`).

- **Click opens** and **Middle click opens** (Ctrl/⌘ click alike), in the widget's ⚙ and, for the split list, the chat
  page's: `Teams app` (the desktop client through `--opener`; Teams web without an opener or a message id), `Teams web`
  (through `--browser` when set, else a new tab) or `miniteams chat` (the chat page). Enter on the selected row follows Click.
  - Widget: Click `Teams app`, Middle click `Teams web` by default; `miniteams chat` opens the chat page through `--browser`
    when set, else in a new tab; a notification click (native window) follows Click.
  - Split list: `miniteams chat` by default for both: a click switches chats in place, a middle click opens a new tab
    (through `--browser` when set). A click on `Teams app` or `Teams web` keeps the chat shown.
- **`/?nav=chat`**: the board as a chat picker; the chat page's ◀ goes there. Click opens the chat in the same tab,
  middle or Ctrl/⌘ click in a new one, Shift click opens Teams.
- **Chat navigation** (⚙, on the widget and on the chat page): `List` (default) or `Split`. `Split` shows the list on the
  chat page's left instead of ◀: a click switches chats in place by default (Back returns), each chat keeps its draft and quotes.
  The widget adds `?chatnav=split` to the chat URLs it opens, so a page in another browser follows the setting.
  - Drag the list's edge to resize (or focus it: ←/→, Home/End, Enter or double click resets); width and fold are kept per browser.
  - ☰ folds the list, or opens it over the chat below 700px.
  - Ctrl+K jumps to the list's filter: ↑/↓ pick a row, Enter opens it as a click does. Seen and Muted sit behind ⋯ in a narrow list.
  - **Sections** (see above) work the same here, with their own Recent / Sections choice and folds.
- **Group chats** (spec 048): `+` in the widget header and the split chat list opens the **New group chat** dialog (optional title, live people search, **Import from chat** to pull human members from an existing conversation as removable chips, and an optional first message). On private group chats (`@thread.v2`, not 1:1, meetings, channels, or system threads), `✎` renames the chat inline and the members popover adds **+ Add people** (search or import from chat, history sharing defaulting to **All history** with **Last N days** and **No history**) and per-member `×` removal with confirmation.
- **Images**: served from the archive's `media/` folder, else fetched from Teams by `web` (memory only, never written
  to the archive; archives run with `--no-media` or without `images` in `--media` show theirs this way). One the page cannot load yet is retried
  for about 30 s, then reads `[image not archived]`. A Giphy GIF (spec 031) shows inline too: the archived copy
  (`giphy-<id>.<ext>`), else fetched from Giphy by `web` (no token), else loaded by the page from Giphy itself at once
  (no referrer), else the link below. Any other external image is a link to it, `[image: <alt>]` (`[image not archived]`
  without alt; the text alone inside a link): the page loads no other external image.
  A click opens an image full size: the wheel (or a pinch) zooms at the pointer, +/− at the centre, 0 resets, a drag
  pans the zoomed image; Escape, a click outside it, or a click on it unzoomed closes it.
  A Teams image shown as Teams' bounded view loads its full-resolution one on its first open (the archive's `.full`
  copy, else fetched live) and swaps it in, a zoomed view kept in place; without one the shown copy stays.
- **Mark read in Teams when shown** (⚙, on by default): a chat opened, and each message from someone else landing in
  it, marks it read in Teams once the window is visible, focused and at the latest message, and the archive has caught
  up (no "loading latest messages…"); one `read` a second per chat, the last one sent only if all that still holds.
- **Composer** (also the widget's quick reply): completes `:emoji` (a name containing 3+ typed characters too, the match in bold) and `@member` (`@everyone` on group chats, not 1:1;
  picked members are notified; a mention needs a non-word character before `@`; `@{` completes the Who of a free
  label, the pick inserting `@{Ann Lee|Ann Lee}` with the label selected, or a plain `@Name` when no label can hold
  the name). A pick stays on the `@` it was inserted at (spec 033): whatever the edit (selection deleted,
  Ctrl+Backspace, a word changed in the middle) that
  `@` is the picked person while what follows it is one of their forms, `@Ann Lee`, `@Ann` or `@Lee`, case and
  accents ignored, so namesakes shortened to `@Ann` and `@Moore` keep their own; another name there, or a longer
  one of someone else (`@Ann Moore` typed over `@Ann Lee`), reads as unpicked. Bold, italic or a list around it
  keep the pick; deleting, replacing or pasting over the `@` drops it, and so does an undo. An `@Ann`, `@Lee`,
  `@Ann Lee` or `@{Ann Lee|label}` with no pick is resolved on the chat's members as MCP does (spec 033, above):
  ambiguous or unknown, the send is refused, the text back in the empty composer and the reason on its line.
  Editing a message gives its plain `@word` back as `\@word`, so it stays text, and
  each person mention braced: `@{Full Name|label}`, or `@{label|label}` when the full name is unknown (no
  roster, or they left), one spelling per person. A message whose mention label no `{…}` can hold, or
  whose namesakes stay spelled alike, is not offered for editing. In an edit, a brace with no pick (an undo,
  or its Who edited) bearing a kept mention's label is that person's when its Who names them on the chat's
  members and no one so labelled has left, or, naming no member, is the label or their name in the message
  (one so labelled); else refused. Without the chat's members only `@{label|label}` is kept, any other Who is
  `roster unavailable`. A brace with no kept label resolves on
  the chat's members.
  Messages are limited to 28 KB and 50 mentions.
  - A backslash keeps markup literal: `\*` `\_` `\~` `` \` `` `\[` `\@` `\|`, and on the chat page a line starting `\- ` `\* `
    `\1. `, after any leading spaces or tabs, or `\> ` (or a line that is only `\>`) at its very start; `\\` is one
    backslash before another backslash or one of those, or (chat page) before a line-start marker; any other
    backslash stays as typed (`\\srv\share`), and backslashes inside `code`, link labels and URLs stay as typed.
    A list item's line ending in `\` breaks the item's line when the next line is indented at least to the item's
    text, is not blank and is not itself a list item; otherwise the `\` stays as typed.
  - A bare `http(s)://` URL is sent as a link (spec 028), without the punctuation that ends the sentence
    (`. , : ; ! ? * _ ~ ' "`, `… – — « » ‹ › “ ” ‘ ’`, and a closing `) ] } >` unless it closes a bracket opened
    inside the URL). A `'` is kept only before a letter or digit, and a `'` inside the host ends the URL
    (`https://x.com's`). Received messages show their bare URLs as links by the same rule.
  - Enter empties the box at once: sends queue one at a time per chat, in order. Queued sends survive a reload or a
    dropped connection and go out in order, an unanswered one checked (their images and files do not survive a reload).
    A chat page in list mode sends only its own chat's: other chats' wait for the widget (◀) or their own page.
  - The queue shows: greyed bubbles after the chat page's last message (`queued`, `sending…`, `sent` (acknowledged,
    waiting for Teams' echo), `failed` with its reason, `paused`), each replaced by the message once Teams echoes it;
    one line per message under the widget's reply, gone once sent. A failed send stays in the queue, even across a
    reload, the box untouched, the messages behind it `paused`: ↻ retries it, ✕ drops it, ✎ moves it into an empty box
    or edits it in place (Enter resends, Escape cancels). On the chat page a failed message Teams echoes counts as
    sent and the rest goes on (the widget sees no echo: ↻ checks and finds it); a `sent` bubble whose echo never
    comes leaves after 30 s.
  - Backspace after a picked full-name mention shortens it to the first name, a shortcut for one of the edits
    above (a kept `@{…}` from an edit is never shortened). Deleting a picked name's last words keeps the
    leading ones (`@Mary Jane Watts` → `@Mary Jane`).
  - Paste images (PNG, JPEG, GIF, WebP; up to 8, 10 MiB each, 40 MiB in all): thumbnails per chat, click to preview,
    × to drop; Enter sends them after the text, or alone. They upload to Teams only on send and live in the page:
    a reload drops them, the text draft stays. A failed or unanswered send may have gone out: ↻, or the unchanged
    message sent again, even after a reload, looks for it in the chat before posting again; an edited one goes out
    as a new message.
  - Attach any file with 📎 or by dropping it on the composer (up to 10, 100 MiB each): a chip with its name and size,
    × to drop. A dropped or pasted PNG, JPEG, GIF or WebP stays an inline image; 📎 attaches even those as files.
    A GIF copied from a web page is re-fetched from its https address (public hosts only) so it stays animated.
    Enter sends them with the text, as Teams does (your OneDrive chat files folder, shared with the chat). The page
    streams them to the local server, which spools them to unnamed temp files under `~/.cache/miniteams/uploads/`.
  - Widget: inline formatting.
  - Chat page: bold, italic, strike, code, lists, quotes through a toolbar or Ctrl+B / Ctrl+I, plus a preview of the message as posted.
  - Chat page, MCP and CLI: a GFM table (spec 046), a header row, a delimiter row (`---`, `:--` left, `:-:` centre,
    `--:` right) and body rows, leading and trailing pipes optional, posts as a Teams table; cells hold inline
    markdown and mentions (a `@{Who|label}` read whole: its `|` splits no cell), `\|` is a pipe in a cell (in code
    and links too). A body row with more cells than the header refuses the send ("table row N has more cells than
    its header"), a shorter one gets empty cells. A row whose markup crosses a `|` around a mention
    (`` `a|b` @{Ann|x} `c` ``) refuses it too: escape that `|` as `\|`. A blank line, a line without `|` (outside a
    mention), a list item, a quote or a code block ends it; tables inside lists or quotes stay text.
  - Chat page: a `- ` or `1. ` line indented further than the list item above it nests under that item (spec 040).
    Enter on a list item opens the next one (same indent, next number), the text after the caret moving into it;
    with the caret in the marker or indent it opens an empty item above; on an empty item it goes up a level or
    ends the list. A selection within one item, its line breaks included, is replaced by the split; reaching
    another item or plain text, a plain newline.
    Enter sends only outside a list (Ctrl+Enter sends anywhere). Shift+Enter on an item breaks its line: `\` and
    a new line at the line's indent (the item's text on an item line, its own indent on a break line), which
    posts as a line break inside the item. Tab on an item nests it in the item before it at its level (nothing on a
    list's first item), Shift+Tab moves it up a level, each with its sublists and line breaks (spec 041).
- **Messages**: hover for actions: reply with a quote, react, edit and delete your own. Right-click a message (or
  the Menu key / Shift+F10 on a focused one) for the same actions in a menu, plus Copy text when it has text (without
  reply quotes, secure context only like 🔗); a link, an image or selected text keeps the browser's own menu (spec 034). A mention shows its
  person's full name on hover when known (spec 033). The picker shows 8 favorites
  (default: Teams' 6 reactions plus 🙏 and 🙃) and `…`, which reacts with any emoji found by `:name`, the org's custom ones
  included. Set the favorites in ⚙ **Reactions**: click a slot to replace it, ◀ ▶ move the chosen slot, `Reset`; kept
  in this browser's `localStorage`. An emoji goes as Teams' name for it (`praying`) when it has one, else as its hex key
  (`1f98a_foxface`); a custom one as its `<name>;<id>` key. An emoji already under the message reacts with that
  chip's key, mine first. Every reaction chip toggles yours.
  Hover any reaction chip to see all the message's reactions, grouped by emoji with their participants.
  Native skin tones (`yes-tone1` → 👍🏻 through `yes-tone5` → 👍🏿) are preserved on supported emoji.
  A themed id sharing its character with another (`rock` vs 🤘) shows Teams' own art (spec 042), fetched once from
  its public CDN without a token and cached under `~/.cache/miniteams/teams-emojis/`; the character if it fails.
  Cards from bots and apps are rendered; runs of deleted messages are folded.
- **Up-to-date app cards** (spec 037): an app card that declares a refresh (a Jira link card, …) is asked again
  from its bot when shown, as Teams does, at most every 10 minutes; the row updates in place. The latest card is
  kept in `data/cards.db` and shown first next time, after a restart too; the archived message is unchanged.
- **Editing** (✎, spec 019): the message turns into an editor like the composer: `:emoji` / `@member` completion,
  Ctrl+B / Ctrl+I and a mini toolbar with a 👁 preview. It opens on the message's own markdown (formatting, links,
  emojis, mentions kept as picked, sublists indented two spaces per level), its reply quotes above and its pasted
  images under it, each removable (✕ / ×), none addable. Enter saves the message composed as a send, only
  outside a list (there Enter and Shift+Enter work as in the composer), Shift+Enter breaks the line, Escape
  cancels; Enter with nothing changed closes it without an edit (Teams would mark it edited).
  A message miniteams cannot write back (a table other than the GFM shape miniteams sends, which reopens as
  GFM lines, heading, text after a sublist,
  a list directly in a list, nested about 16 levels deep (less with formatting in the deepest item),
  underline, card, image inside the text, tag mention…)
  opens no editor: it says why, with Open in Teams.
  Edited in Teams meanwhile: "edited elsewhere at HH:MM", and "take that version" reloads it;
  saving still replaces it. A message changed so that a kept quote or image is gone is refused: "reopen" loads it again, keeping a text typed meanwhile; a reopen answered "not editable here" keeps that text read-only, to copy, with the reason and Open in Teams (Escape closes it).
- **Read receipts** (spec 011): each member's small avatar sits under the newest message they read, whoever wrote it.
  More than 3 readers on one message show 3 avatars and `+N`; hover lists every reader. Your own reads and an author's
  read of their own message are not shown. A member without a receipt (disabled, unsupported, not read yet) shows
  nothing, never "unread". Kept live from Teams' receipt events on `web`'s Trouter socket, reconciled by one read-only
  GET on chat open and after every reconnect; cached in the presence file so a reopened chat paints at once.
- **Browsing**: infinite scroll both ways, "↓ latest" when away from the bottom, header search, Open in Teams.
- **Message links**: every Open in Teams (header, ↗ Teams on a message, can't-edit line) is a real link: right-click,
  Copy link address. A plain click still goes through `--opener`; a modified (Ctrl, Shift…) or middle click is the browser's. 🔗 on a
  message copies its https Teams link; it shows only in a secure context (the loopback bind, or https behind a proxy), where the browser offers a clipboard.
- **Received files** (spec 027): a card per file (icon, name) linking the copy the archive saved for that file's own link (when held and ≤ 50 MiB), else its sharing link, else its objectUrl; a pasted file link reads as the file name.
  A document linked in a message body (or a pasted file link) opens that copy too when the archive holds one.
- **Reply quotes** (spec 021): click a quote (or Tab to it, Enter) to jump to the quoted message, loading the history around it; "quoted message not found" when it is gone.
- **Members** (spec 022): hover, click or Tab to "N members" for the people, You first then by name, with avatar and presence when known; 50 rows then "… and N more", bots and apps as "+ N apps", "members unavailable" when the roster cannot be had (a roster not cached is fetched without delaying the page). Escape or leaving closes it.
- **Private chat** (spec 023): in a chat with several people, click someone else's name (or Tab to it, Enter) to switch to your 1:1 with them; Back returns. Middle or Ctrl/⌘ click opens it in a new tab. The server finds the 1:1 in the board rows, then the archive index, with no Teams call; "no private chat with them yet" when there is none.
- **Archive**: history and search read the archive under `--data-dir`. Without one the page shows the latest API page only
  and search is off.

`watch` follows the stream and prints one JSON line per event matching its criteria: `--thread`,
`--from me|others|anyone`, `--event message|reaction`, `--after MSG` (also catches up from the
chat's history), `--reaction KEY`, `--once`, `--note`. Built for Claude Code's Monitor tool, which
turns each line into an event in the session; `docs/watch.md` has the call and the service lines
(`gap`, `suppressed`, `stopped`).

`stream` enriches each line with thread name + participants, resolves MRIs → display names
(kept in `~/.config/miniteams/names.db`, shared by every miniteams process; a person no source names
reads `Unknown user`, never their guid, with the MRI on hover in the chat page), downloads
images/files to `~/.cache/miniteams/media/` (full-res + optimized, shown as `file://`), and renders
reactions (`↳ 👍 Alice reacted`), edits (`✏ …`) and deletes (`🗑 …`). `--typing` adds `✍ is typing /
stopped` indicators.
`stream --jsonl` = per-event JSON; `stream --raw` = full firehose NDJSON of every frame (all
endpoints, presence/calls, named events), decoded.

`names --sweep` reads every chat of the archive (`--data-dir`, default `./data`) for people's names:
call records and member events (archived), the name each sender's message declares (declared), and
the rosters of `index.db`. A name only replaces one of a lower rank, or an older one of its rank. It
opens the archive read-only and creates no file in it (unless the archiver closes a chat at that very
moment: then SQLite's usual sidecars, which the next writer reuses), so it can run beside `archive
--live`; a chat it cannot read is skipped. It prints how many chats it read and how many people it
named. It exits 1 without a readable `index.db`, or when names.db stays unusable and names go unsaved.

`archive` keeps private chats, meeting chats and your own `48:` conversations: Notes, scheduled
and parked drafts, and the activity feeds (mentions, notifications, saved, …). `--all` adds
channels. A draft you cancel loses its text on Teams' side; the archive keeps the version it saw
before.

`archive` builds a resumable local archive under `./data/`: `index.db` (chat metadata) plus
one folder per conversation with a `messages.db` (every message as raw API JSON, keyed by id)
and a `media/` folder (attachments at original quality). `cards.db` beside them holds the latest
refreshed app cards (spec 037), written by `web` and the MCP server, never by `archive`. Interrupt anytime —
re-running resumes from the oldest stored message, tops up new ones, and skips media already on
disk. Assets the archive gave up on are remembered per chat: a 403 (deleted object, lost share
permission) or a 413 (transcript over the 50 MiB cap) is permanent, a 404 backs off (1h → 6h →
12h → 24h → 48h, then every 48h) because it may just be a transcript still being generated, and
a 415 (transcript of the wrong content type or encoding) backs off the same way.
`--retry-assets` forces them all, and refuses to run under `--loop`
— a one-shot override on a timer is not an override. Likewise a chat whose whole history is
403 (revoked meeting access) is skipped on later runs; `--retry-denied` re-attempts it. Every run
ends with an `archive_recap` log line (chats, failures, new messages, media files, avatars,
duration). `data/` is gitignored (personal chat data).

`--media TYPES` (spec 014, on `archive`, `archive --live` and `stream`) picks the attachment
types downloaded, comma-separated; the rest of the run is unchanged:

| Type | Downloads |
|---|---|
| `images` | inline pictures, full and optimized views; picture `URIObject`s; Giphy GIFs (`giphy-<id>.<ext>`, fetched without any token) |
| `files` | shared documents (SharePoint, linked in the body or sent as a file card) and other attachments (card and recording thumbnails) |
| `transcripts` | meeting transcripts, every format served (AMS by content type, SharePoint JSON + VTT) |
| `videos` | meeting recordings and shared video files (large) |

The default is `images,files,transcripts`. `--no-media` is an empty selection and `--videos` the
default plus `videos`; neither combines with `--media`. `--verify-media` and `--assets-only` only
fetch the selected types, and a deselected type is neither fetched nor annotated. Files already on
disk are never deleted, whatever the selection.

SharePoint files are saved under their own name; a different file arriving under a taken name is
saved as `name (2).ext`, `name (3).ext`… Each chat's `messages.db` records which file every
SharePoint link was saved as (`sp_files`): a held file costs no SharePoint call on later passes,
and the chat page opens each card's own copy, never one that merely shares its name. Files saved
before this record existed have none: their cards keep the hotlink until the chat's next media pass
(`--verify-media` sweeps every chat) spends one metadata call per such file. A copy whose size matches
SharePoint's is then recorded for good. Any other, or one SharePoint gives no size for, is taken for
another file: it stays, an `sp_file_legacy_mismatch` warning names it, and the file is downloaded again
as `name (2).ext`. SharePoint names past 250 bytes are cut
to fit, extension kept.

`archive --live` (spec 005) replaces the `--loop` timer with the event stream. It subscribes first,
buffers events while a normal pass catches the archive up, then applies them and writes each new
one as it arrives. Edits, reactions and deletes update `messages.raw`; the version they replace is
kept in `message_versions`. Attachments download in the background as each message arrives
(`--no-media`, `--videos` and `--media` apply). Read markers land in `index.db`. A reconnect, a real
`trouter.message_loss`, a failed write or the reconcile timer (`--live SECONDS`, default 1800)
triggers a new catch-up. A live write stays pending until a pass tops the chat up past it, so a
message the stream dropped without saying so is still fetched by the next pass. It uses its own Trouter endpoint,
so it runs beside `web` and `stream`. It cannot be combined with `--loop`, `--thread`,
`--assets-only`, `--retry-denied`, `--retry-assets` or `--recheck-since`.

`archive --live --verify-media` (spec 032) adds one media sweep after the first catch-up: chat by
chat, the `--assets-only` work over what is already archived (missing assets only, `--videos`,
`--media` and the asset backoff apply; `--no-media` is refused), while live messages keep being written at once.
It waits while a catch-up pass runs; a pass that starts mid-chat stops that chat, which is redone
after it. Downloads share the live ones' concurrency limit, and `MINITEAMS_SWEEP_PAUSE` (seconds,
default 5) spaces the chats. Progress is kept in `index.db`: restarted with `--verify-media` the
sweep resumes after the last chat done (never past one that failed, so it is retried), restarted
without it the progress is dropped. A finished
sweep logs `media_sweep_done` (chats, files, failures, duration) and does not run again until the
flag is given again.

The top-up stops at the newest message a complete walk reached. `--recheck-since WHEN` lowers
that bound to WHEN for every chat active since then: a one-shot repair for an archive that holds
a hole under a newer message, e.g. rows `--live` wrote before that bound existed. It only adds
missing messages; an edit missed meanwhile stays at the stored version.

Tokens cache under `~/.config/miniteams/` (`0600`); re-runs are silent until the refresh
token expires. Downloaded media (from `stream`) lives under `~/.cache/miniteams/media/`.

> **Writes go to real chats as you.** `send` defaults to `48:notes` (your own Notes), but
> `--thread` can post anywhere. `update`, `react`, `typing`, `chat`, the `web` UI and the MCP write
> tools act on real chats too. `web` also marks chats read in Teams (on by default) and sets you Away
> when idle, and `follow` joins calls as you.

## Config

All via `MINITEAMS_*` env vars / `.env` (see `.env.example`). `MINITEAMS_ENDPOINT_SUFFIX=-test` gives a
second `web`, `stream` or `archive --live` its own Trouter endpoint ids, so it does not take the
deliveries of the one already running; a second `web` also needs its own `--bind` (sharing the config
dir, it leaves the first one's `web.json` alone, and prints its own launch URL on
stderr at start and after each use: enter it through that URL, or with a cookie a browser already holds for that host).
Defaults are the purple-teams
**work/TFW** constants — override only if auth starts returning 4xx, after re-capturing from a
live browser session. `MINITEAMS_ASYNCGW_HOST` sets the custom emoji host (default `fr-prod.asyncgw.teams.microsoft.com`); set it when your tenant lives in another region.

## Dev

```sh
uv run ruff check . && uv run mypy src && uv run --extra transcript pytest   # full suite
uv run pytest                     # without the transcript extra: the follower's tests skip (fail under CI=1)
uv run --with playwright pytest tests/test_browser*.py   # opt-in headless Chrome; skipped without playwright, fails under CI=1
uv run --with playwright playwright install firefox     # scroll and typing tests also run in Firefox; skipped without it
pre-commit run --all-files
```

## License

[Apache-2.0](LICENSE)
