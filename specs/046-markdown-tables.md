# 046 — Markdown tables

**Status**: shipped
**Requested by**: babs
**Date**: 2026-12-08

## Problem

A GFM table typed in the composer, or sent through MCP and the CLI, posts as its raw lines: pipes and
dashes joined by `<br>`, unreadable in Teams. Agents write tables often. Editing a message that holds a
table is refused ("a table", spec 019), even one miniteams could have written.

## Solution

A GFM table (header row, delimiter row, body rows) posts as a Teams table, header in bold, columns
aligned as the delimiter row says. The chat already shows Teams tables. A message holding a table in
the shape miniteams writes opens in the editor as the same GFM lines and saves back unchanged.

## Scope

- Compose (chat page composer, message edit, MCP and CLI `format: full` sends):
  - A splitting `|` is an unescaped one outside a `@{Who|label}` mention.
  - A table starts at a line holding a splitting `|` followed by a delimiter row with the same number
    of cells: each cell `-`s with an optional `:` on either side, spaces around allowed.
  - Leading and trailing pipes optional; up to 3 leading spaces (GFM).
  - Body rows: every following line holding a splitting `|`. A blank line, a line without one, a list
    item, a quote or a fenced block ends the table.
  - A row whose kept `@{Who|label}` its own cell does not read as a mention (markup crossing a `|`)
    refuses the send: escape that `|` as `\|`.
  - The delimiter row holds at least one `|`: `Results |` over `---` stays text.
  - `\|` is a literal pipe, in code spans too (GFM).
  - Cells hold inline markdown, as a text line does: bold, italic, strike, code, links, bare URLs,
    `:shortcode:`, `@mentions` (each mention anchored on its own offset).
  - A body row shorter than the header gets empty cells; a longer one refuses the send with the row
    number (no silent drop).
  - Output shape, as Teams writes markdown-pasted tables:
    `<table><thead><tr><th>a</th></tr></thead><tbody><tr><td>b</td></tr></tbody></table>`; alignment
    `:-:` and `-:` as `style="text-align:center"` / `style="text-align:right"` on that column's cells
    (Teams writes the latter), `:-` and `-` as no style.
- Edit (decompose): a table in exactly the shape above reads back as GFM lines, `\|` for a pipe in a
  cell. The existing round-trip check refuses any other table, so those stay "a table".
- README composer section mentions tables.

## Out of scope

- Tables without a header row, with `colspan`/`rowspan`, widths, styles other than the alignment
  above, block content in cells (`<p>`, lists, line breaks): Teams' own and pasted tables. Still
  refused in the editor.
- Tables inside list items or quotes.
- Enter in a table row: it sends, as on any text line (Shift+Enter breaks the line).
- The widget's quick reply: inline text, no blocks.
- Card markdown (`card_markdown_html`).

## Acceptance criteria

- [x] **AC1** `| a | b |\n| --- | --- |\n| 1 | 2 |` posts
  `<table><thead><tr><th>a</th><th>b</th></tr></thead><tbody><tr><td>1</td><td>2</td></tr></tbody></table>`.
- [x] **AC2** Same table without leading/trailing pipes, and with 1 to 3 leading spaces on every row
  (the message that prompted this spec), posts the same HTML.
- [x] **AC3** Alignment `| :- | :-: | -: |` puts `style="text-align:center"` on every cell of column 2
  and `style="text-align:right"` on every cell of column 3, header included, nothing on column 1.
- [x] **AC4** `**b**`, `` `c` ``, `[l](https://x)`, a bare URL, `:fire:` and `@Ann Lee` in cells render
  as they do on a text line; the mention resolves and its `properties.mentions` entry is there.
- [x] **AC5** `a \| b` and `` `x \| y` `` in a cell render a literal pipe and stay one cell.
- [x] **AC6** Text before the header row (after a blank line or not) and after the table (after a blank
  line or a line without `|`) renders as today, joined to the table without stray `<br>`.
- [x] **AC7** A line with `|` not followed by a delimiter row, a delimiter row with another cell count,
  and `|` inside a fenced code block all render as today (plain text).
- [x] **AC8** A short body row gets empty `<td></td>` cells; a long one refuses the send with
  "table row N has more cells than its header".
- [x] **AC9** The edit flow opens AC1's, AC3's, AC4's and AC5's messages as GFM lines, and saving them
  untouched posts the same HTML.
- [x] **AC10** The edit flow still refuses a Teams table without `<thead>`, with `colspan`, or with a
  `<p>` in a cell: "a table".
- [x] **AC11** Live: a table sent by MCP to Notes to self (or the test tenant) comes back from Teams
  with the table HTML intact (read from the archive), the chat page shows it as a grid, and the edit
  flow reopens it as the same plain GFM lines that were sent.

## Phases

### Phase 1 — Send tables
- Work: table block in `compose._blocks`, `|` added to `ESCAPABLE`, row-length refusal, README.
- **Covers**: AC1, AC2, AC3, AC4, AC5, AC6, AC7, AC8, AC11
- **Data model impact**: none
- **DoD**: `uv run pytest tests/test_compose.py` green with one test per AC; MCP send to Notes to self
  read back from the archive matches the AC1 shape.

### Phase 2 — Edit tables
- Work: `decompose` reads `table/thead/tbody/tr/th/td` (alignment style only) into a table block and
  writes it as GFM; `_BLOCKED` keeps refusing the rest through the round-trip check.
- **Covers**: AC9, AC10
- **Data model impact**: none
- **DoD**: `uv run pytest tests/test_decompose.py` green; editing the AC11 message on the chat page
  opens it as GFM lines and an untouched save is a no-op.

## Data model impact (summary)

None.

## Open questions

- [ ] None.

## Decisions

- Alignment written as `style="text-align:…"`: the form Teams itself writes; dropping it would lose
  what the sender typed.
- Longer row refused rather than its extra cells dropped (GFM drops them): an agent sending a table
  learns its row is wrong instead of losing data.
- `|` becomes escapable everywhere (`\|` gives `|`), not only in cells: one rule, and `\|` before was a
  backslash and a pipe, which nobody types on purpose.
- Header-less, merged-cell and styled tables stay refused in the editor: GFM cannot write them.
- The editor drops the `\r\n` Teams writes after `<br>` and between blocks, outside tables too: it
  read as a leading space on the next line, which the page never showed.
- A `|` inside a `@{Who|label}` mention does not split cells: the mention reads whole to its `}` as
  on a text line (spec 033), and the editor writes person mentions that way, so AC9 needs it.
