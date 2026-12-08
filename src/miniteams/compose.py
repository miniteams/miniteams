"""Composer text → Teams message HTML: a markdown subset, `:shortcode:` emojis, `@Name` mentions.

Pure (spec 012). No backtracking regex: closers are found with `str.find`.
"""

import bisect
import contextlib
import functools
import html
import itertools
import json
import re
import unicodedata
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from .chats import chat_kind
from .config import Settings
from .directory import UNKNOWN_USER, humans
from .emoji_table import SHORTCODES
from .messages import fold, is_me, snippet
from .send import MAX_HTML_BYTES, NOTES_THREAD, too_long

MAX_TEXT = 28 * 1024  # composer characters; send.too_long caps the posted HTML bytes
_ASYNCGW_HOST: str = Settings.model_fields["asyncgw_host"].default
EMOJI_NAME_RE = re.compile(r"[A-Za-z0-9_+-]{1,64}")  # what `:name:` expands

_MENTION = "http://schema.skype.com/Mention"
_CUSTOM_EMOJI = "http://schema.skype.com/CustomEmoji"
_SPECIAL_RE = re.compile(r"[\\`\[*_~]|https?://|@\{")
ESCAPABLE = frozenset("\\*_~`[@|")  # `\x` gives a literal x; `\\` only where a lone `\` would escape
_RUN_RE = re.compile(r"\*+|_+|~+")
# `'` only before a word character: `Hitchhiker's_Guide`, not `'https://a.com/x'|jq`.
_URL_RE = re.compile(r"https?://(?:[^\s<>\"`']|'(?=\w))+")
# Sentence punctuation after a URL; `-` stays (spec 028). `'"<>` never end a _URL_RE match.
_URL_TRAIL = frozenset(".,:;!?*_~…–—«»‹›“”‘’")
_URL_CLOSERS = {")": "(", "]": "[", "}": "{"}
_URL_HOST_RE = re.compile(r"https?://[^/?#']*")
_ORDERED_RE = re.compile(r"[0-9]{1,9}\. ")  # ASCII, as the page's list continuation reads it
_INDENT_RE = re.compile(r"[ \t]*")  # a line's indent: a no-break space is text
# The trailing `:` is a lookahead so an unknown name gives it back: `:nope::fire:` still finds `:fire:`;
# never a URL's `:` (`URL:https://…`), nor one glued to a word (`a:b:c`, `fe80::1:a:b`, `10:30:x:`).
_EMOJI = rf"(?<![A-Za-z0-9]):(?P<emoji>{EMOJI_NAME_RE.pattern})(?=:(?!//))"
_PREVIEW_LEN = 100  # characters of the quoted message a Reply block carries
_SPANS = (("**", "b"), ("~~", "s"), ("*", "i"), ("_", "i"))
MAX_MENTIONS = 50
MAX_NAME = 200
_FREE_LEN = MAX_FREE_NAME = 2 * MAX_NAME + 3  # `{Who|label}`, each part at most MAX_NAME
# What `plain_label` refuses (spec 033): a `{Who|label}` is read raw, markup and all, up to its `}`.
_LABEL_RULE = (
    "the label is one line of text: no | or }, no tab or other blank but the space, no control, format, "
    "private-use or unassigned character"
)
_LITERAL = " (\\@ for a literal @)"
_SCANS = 2 * MAX_MENTIONS  # `@` checked against picks or roster: the mentions plus as many that are not
# An `@` starting a word, which compose_html expands when a name follows; URLs matched first to skip theirs.
_CANDIDATE_RE = re.compile(rf"(?P<url>{_URL_RE.pattern})|(?<!\w)@")
_OPENS_RE = re.compile(r"[\w{]")  # what follows an `@` a sender resolves: a name or a `{Who|label}`
# What continues a word, so a name cannot end before it: `\w` and the marks (`re` has no \p{M}).
# Planes 0, 1 and 14 hold every mark.
_MARKS = "".join(
    chr(c)
    for c in itertools.chain(range(0x20000), range(0xE0000, 0xE1000))
    if unicodedata.category(chr(c))[0] == "M"
)
_JOINS = rf"[\w{_MARKS}]"
_JOINS_RE = re.compile(_JOINS)
_TRIM_RE = re.compile(rf"^[^\w{_MARKS}]+|[^\w{_MARKS}]+$")  # punctuation around a word

type OnText = Callable[[str, int], str]  # a plain run and where it starts in the text


def _word(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def trim_url(url: str) -> str:
    """A bare URL `_URL_RE` matched, without the trailing punctuation of the sentence around it; "" when
    nothing is left past the scheme. A closing bracket stays while the URL opens as many (GitHub's rule)."""
    host = _URL_HOST_RE.match(url)
    if host and url.startswith("'", host.end()):  # no host name holds a `'`: `x.com's API`
        url = url[: host.end()]
    unclosed = {c: url.count(c) - url.count(o) for c, o in _URL_CLOSERS.items()}
    end = len(url)
    while (ch := url[end - 1]) in _URL_TRAIL or unclosed.get(ch, 0) > 0:
        if ch in unclosed:
            unclosed[ch] -= 1
        end -= 1
    url = url[:end] if url.find("//") + 2 < end else ""
    try:
        urlsplit(url)  # "https://[x": a link no reader could parse back
    except ValueError:
        return ""
    return url


def _escaped(line: str, i: int) -> bool:
    """Whether `line[i]` follows an odd run of backslashes."""
    back = i
    while back and line[back - 1] == "\\":
        back -= 1
    return (i - back) % 2 == 1


def _inline(
    line: str, on_text: OnText, lead: bool = False, after: str = "", base: int = 0, cell: bool = False
) -> str:
    """One line of inline markup; `on_text` renders the plain runs between spans. `lead`: a full-mode
    text line, where `\\` before a block marker is one backslash; `after`: what follows a span's content;
    `base`: where `line` starts in the text; `cell`: a table cell, where `\\|` is a pipe in code and links
    too (GFM).

    Recursion stays shallow: a span's content cannot hold its own unescaped marker (the nearest one
    closes it).
    """
    find = line.find
    # Past the last `]` or `)` a link cannot close: an unclosed `[`/`(` run must not re-scan to the end.
    last_close, last_paren = line.rfind("]"), line.rfind(")")

    def closer(i: int, marker: str) -> int:
        # Intra-word or space-padded markers stay literal: `2*3*4`, `snake_case_name`, `a * b`.
        start = i + len(marker)
        if (i and _word(line[i - 1])) or start >= len(line) or line[start].isspace():
            return -1
        end = find(marker, start)
        # An escaped closer is text, and so is one inside a `@{Who|label}` the content's own reading will
        # take (`*see @{Ann|a* b}*`, `_@{Ann|a_ b}_`): look past it. Linear: tokens are walked lazily, only
        # as far as the candidate, and an unescaped candidate outside one ends the search.
        walked, token = start, (-1, -1)
        while end > start:
            while walked <= end:
                walked, *found = _atom(line, walked, end + 1, start, marker[0])
                token = (found[0], found[1]) if found[0] >= 0 else token
            if not (_escaped(line, end) or token[0] <= end <= token[1]):
                break
            end = find(marker, end + 1)
        after = end + len(marker)
        if end <= start or line[end - 1].isspace() or (after < len(line) and _word(line[after])):
            return -1
        return end

    out: list[str] = []
    bad_link = -1  # every `[` before the same `](…)` shares its verdict: check the URL once
    i = flushed = 0
    while (m := _SPECIAL_RE.search(line, i)) is not None:
        i = m.start()
        hit: tuple[str, int] | None = None
        ch = line[i]
        if ch == "h":  # a bare URL is no markup, markers and all: on_text links it
            url_m = _URL_RE.match(line, i)
            if url_m and cell and "\\|" in url_m.group():
                # GFM: a pipe in a cell's URL too. Read with the text before it; the run ends with the URL,
                # which no `@` is read in, so every `@` keeps its offset.
                out.append(on_text(line[flushed:i] + _cell_text(url_m.group(), cell), base + flushed))
                flushed = url_m.end()
            i = url_m.end() if url_m else i + 1
            continue
        if ch == "@":
            # `@{Who|label}` starting a word is read raw up to its `}`, before any markup (spec 033): its own
            # run, so a mention's label or a URL inside it is never split by `*`, `_`, `[`…
            if (end := _token_end(line, i)) > 0:
                out.append(
                    on_text(line[flushed:i], base + flushed)
                )  # first: mentions are numbered in text order
                flushed = i
                hit = on_text(line[i : end + 1], base + i), end + 1
            else:
                i += 1
                continue
        if ch == "`":
            end = find("`", i + 1)
            if end > i + 1:
                hit = f"<code>{html.escape(_cell_text(line[i + 1 : end], cell))}</code>", end + 1
        elif ch == "\\":
            if _escape_len(line, i, after, lead):  # none of the escaped characters needs HTML escaping
                hit = line[i + 1], i + 2
        elif ch == "[":
            close = find("]", i + 1) if i < last_close else -1
            if (
                close > i + 1
                and close != bad_link
                and close + 2 <= last_paren
                and line.startswith("(", close + 1)
            ):
                end = find(")", close + 2)
                url = line[close + 2 : end]
                if end > 0 and url.count("(") == 1:  # one balanced pair: wiki-style `Foo_(bar)`
                    end = find(")", end + 1)
                    url = line[close + 2 : end]
                if end > 0 and url.count("(") == url.count(")") <= 1 and _URL_RE.fullmatch(url):
                    label = html.escape(_cell_text(line[i + 1 : close], cell))
                    hit = f'<a href="{html.escape(_cell_text(url, cell))}">{label}</a>', end + 1
                else:
                    bad_link = close
        else:
            for marker, tag in _SPANS:
                if line.startswith(marker, i) and (end := closer(i, marker)) >= 0:
                    # Flushed before the span's content: mentions are numbered and paired in text order.
                    out.append(on_text(line[flushed:i], base + flushed))
                    flushed = i
                    inner = _inline(
                        line[i + len(marker) : end],
                        on_text,
                        after=marker[0],
                        base=base + i + len(marker),
                        cell=cell,
                    )
                    hit = f"<{tag}>{inner}</{tag}>", end + len(marker)
                    break
            else:
                # A rejected run stays literal whole, or `2**3**4` would open on its second `*`.
                run = _RUN_RE.match(line, i)
                i = run.end() - 1 if run else i
        if hit is None:
            i += 1
            continue
        out += (on_text(line[flushed:i], base + flushed), hit[0])
        i = flushed = hit[1]
    out.append(on_text(line[flushed:], base + flushed))
    return "".join(out)


def _cell_text(raw: str, cell: bool) -> str:
    """Text `_inline` takes raw (code, a link's label and URL, a bare URL), in a table cell without the `\\`
    of `\\|`."""
    return raw.replace("\\|", "|") if cell else raw


_ATOM_RE = re.compile(r"https?://|[\\`]|@\{")  # what `_inline` reads whole before markup: URL, escape, code


def _token_end(line: str, i: int, lo: int = 0, opened: bool = False) -> int:
    """The `}` ending the `@{Who|label}` token `_inline` reads at `i`, else -1: `@{` at a word start (the
    run's start `lo` or after a non-word character) or, with `opened`, right after a `_` that opens a span
    there (`a _@{…}_`), closed on the line (spec 033)."""

    def starts(k: int) -> bool:
        return k <= lo or not _word(line[k - 1])

    if not line.startswith("@{", i) or not (starts(i) or opened and line[i - 1] == "_" and starts(i - 1)):
        return -1
    return line.find("}", i + 2)


def _escape_len(line: str, i: int, after: str, lead: bool) -> int:
    """2 when `_inline` reads the backslash at `i` as escaping the next character, else 0 (kept as typed).
    `\\srv\\share` stays: a backslash pair collapses only before what it would escape."""
    nxt = line[i + 1 : i + 2]
    if nxt == "\\":
        escapes = (line[i + 2 : i + 3] or after) in ESCAPABLE or (
            lead and _indent(line) >= i and _literal(rest := line[:i] + line[i + 1 :]) != rest
        )
        return 2 if escapes else 0
    return 2 if nxt in ESCAPABLE else 0


def _atom(line: str, i: int, hi: int, lo: int, after: str) -> tuple[int, int, int]:
    """One step of reading a span's content `line[lo:]` as `_inline` reads it, from `i`, looking no further
    than `hi`: (where the next step starts, and the `@`/`}` of a `@{…}` token read on the way or -1, -1).
    URLs, escapes and code spans are taken whole, so nothing inside them is a token; a `_` right before a
    `@{` there opens the span, not a word."""
    if (m := _ATOM_RE.search(line, i, hi)) is None:
        return hi, -1, -1
    i, ch = m.start(), line[m.start()]
    if ch == "h":
        return (url.end() if (url := _URL_RE.match(line, i)) else i + 1), -1, -1
    if ch == "\\":
        return i + (_escape_len(line, i, after, False) or 1), -1, -1
    if ch == "`":
        end = line.find("`", i + 1)
        return (end + 1 if end > i + 1 else i + 1), -1, -1
    if (end := _token_end(line, i, lo, True)) > 0:
        return end + 1, i, end
    return i + 1, -1, -1


def _indent(line: str) -> int:
    return m.end() if (m := _INDENT_RE.match(line)) else 0


def _literal(line: str) -> str:
    """`line` without the `\\` that keeps its leading block marker literal: `- `, `* `, `1. ` after any
    indent, `> ` (or a bare `>`) at column 0, where quotes start."""
    cut = _indent(line)
    rest = line[cut + 1 :]
    if line.startswith("\\", cut) and (
        rest.startswith(("- ", "* "))
        or _ORDERED_RE.match(rest)
        or (not cut and (rest.startswith("> ") or rest == ">"))
    ):
        return line[:cut] + rest
    return line


def _list_item(line: str) -> tuple[str, int, int]:
    """(tag, indent, text start) of a `- `/`* `/`1. ` line after its spaces and tabs; tag "" if none."""
    indent = _indent(line)
    rest = line[indent:]
    if rest.startswith(("- ", "* ")):
        return "ul", indent, indent + 2
    if m := _ORDERED_RE.match(rest):
        return "ol", indent, indent + m.end()
    return "", indent, 0


def _continues(lines: list[str], i: int, cut: int) -> str | None:
    """`lines[i]` when it continues an item whose text starts at column `cut`: indented that far, not blank,
    not an item."""
    line = lines[i] if i < len(lines) else ""
    return line if _indent(line) >= cut and line.strip(" \t") and not _list_item(line)[0] else None


_ROW_START_RE = re.compile(r" {0,3}[^ \t]")  # a table's first two lines: GFM's indent
_DELIMITER_RE = re.compile(r"[ \t|:]*-[ \t|:-]*")  # no `-` before the first: linear
_DELIMITER_CELL_RE = re.compile(r":?-+:?")
_ALIGN = {(True, True): ' style="text-align:center"', (False, True): ' style="text-align:right"'}


def _quoted(line: str) -> bool:
    return line.startswith("> ") or line == ">"


def _cells(line: str) -> tuple[list[tuple[int, int]], list[tuple[int, int]]] | None:
    """`line`'s table cells as (start, end) in it: split on each unescaped `|` outside a `@{Who|label}` the
    line's own reading takes as a mention (spec 033; any other `@{` splits as GFM), a leading and a trailing
    one dropped, spaces and tabs around each cell off; and those mentions, `@` to `}`. None without such a
    `|`."""
    kept: list[tuple[int, int]] = []  # `@` to `}` of each such mention, in text order
    for at, rest in mention_reads(line, full=False) if "@{" in line else ():
        if rest.startswith("{"):
            with contextlib.suppress(ValueError):  # unclosed or refused: no mention, its `|` splits
                kept.append((at, at + 1 + len(free_label(rest)[0])))
    ats = [at for at, _ in kept]
    pipes = [
        k
        for k, ch in enumerate(line)
        if ch == "|"
        and not _escaped(line, k)
        and not ((n := bisect.bisect(ats, k) - 1) >= 0 and k < kept[n][1])
    ]
    if not pipes:
        return None
    lo, hi = len(line) - len(line.lstrip(" \t")), len(line.rstrip(" \t"))
    if pipes[0] == lo:
        lo = pipes.pop(0) + 1
    if pipes and pipes[-1] == hi - 1:
        hi = pipes.pop()
    spans = []
    for start, end in zip([lo, *(p + 1 for p in pipes)], [*pipes, hi], strict=True):
        cell = line[start:end]
        spans.append((start + len(cell) - len(cell.lstrip(" \t")), start + len(cell.rstrip(" \t"))))
    return spans, kept


def _table(
    lines: list[str], starts: list[int], i: int, fence_end: dict[int, int], on_text: OnText
) -> tuple[str, int] | None:
    """The GFM table whose header row is `lines[i]` → (its HTML, the line after it); None when `lines[i]`
    opens none. A row's leading marker and a first cell at its line's start read as a text line's
    (`_literal` and `lead`: `\\- a | b` is `- a`, `\\\\- a | b` is `\\- a`). ValueError for a body row with
    more cells than the header, rows numbered from 1 below the delimiter row, and for a row whose kept
    `@{Who|label}` its own cell does not read as a mention."""
    if i + 1 >= len(lines) or not all(_ROW_START_RE.match(lines[n]) for n in (i, i + 1)):
        return None
    head, rule = _literal(lines[i]), lines[i + 1]
    if _quoted(lines[i]) or _list_item(rule)[0] or not _DELIMITER_RE.fullmatch(rule):
        return None
    rule_cells, header = _cells(rule), _cells(head)
    if rule_cells is None or header is None or len(header[0]) != len(rule_cells[0]):
        return None
    dashes = [rule[s:e].strip(" \t") for s, e in rule_cells[0]]
    if not all(map(_DELIMITER_CELL_RE.fullmatch, dashes)):
        return None
    aligns = [_ALIGN.get((d.startswith(":"), d.endswith(":")), "") for d in dashes]

    def row(n: int, line: str, cells: tuple[list[tuple[int, int]], list[tuple[int, int]]], tag: str) -> str:
        # `_literal` may drop the `\` before the leading marker: it shifts every cell.
        base = starts[n] + len(lines[n]) - len(line)
        spans, kept = cells
        tds: list[str] = []
        for k, ((s, e), align) in enumerate(zip(spans, aligns, strict=False), 1):
            # A first cell at the line's start reads from there, its indent too (`lead`, the quote rule).
            lead = s == _indent(line)
            lo, after = 0 if lead else s, line[e : e + 1]
            # Markup crossing a `|` (`` `a|b` ``, `_a | b_`) reads a cell otherwise than its line: a mention
            # kept whole for the line would go out as text or code, unnoticed.
            if mine := [(at, end) for at, end in kept if s <= at < e]:
                reads = {lo + at for at in _cell_ats(line[lo:e], after, lead)}
                for at, end in mine:
                    if at not in reads:
                        where = f"table row {n - i - 1}" if n > i else "table header"
                        raise ValueError(
                            f"{where}, cell {k}: {line[at:end]} is not read as a mention (markup crossing"
                            " a |): escape that | as \\| or close the markup inside the cell"
                        )
            cell = _inline(line[lo:e], on_text, lead=lead, after=after, base=base + lo, cell=True)
            tds.append(f"<{tag}{align}>{cell.lstrip(' \t') if lead else cell}</{tag}>")
        tds += (f"<{tag}{align}></{tag}>" for align in aligns[len(spans) :])
        return f"<tr>{''.join(tds)}</tr>"

    out = [f"<table><thead>{row(i, head, header, 'th')}</thead>"]
    n = i + 2
    # A fenced block, a list item or a quote ends the table, as a line without `|` does.
    while (
        n < len(lines)
        and n not in fence_end
        and not _list_item(lines[n])[0]
        and not _quoted(lines[n])
        and (cells := _cells(lit := _literal(lines[n]))) is not None
    ):
        if len(cells[0]) > len(aligns):
            raise ValueError(f"table row {n - i - 1} has more cells than its header")
        out.append(("<tbody>" if n == i + 2 else "") + row(n, lit, cells, "td"))
        n += 1
    out.append("</tbody></table>" if n > i + 2 else "</table>")
    return "".join(out), n


def _cell_ats(cell: str, after: str, lead: bool) -> list[int]:
    """mention_ats of `cell` as `_table` reads it."""
    runs: list[tuple[str, int]] = []

    def collect(seg: str, at: int) -> str:
        runs.append((seg, at))
        return ""

    _inline(cell, collect, lead=lead, after=after, cell=True)
    return [at for at, _ in _reads(runs)]


def _blocks(text: str, on_text: OnText) -> str:
    """Full mode: fenced code, `> ` quotes, `- `/`* `/`1. ` lists nested by indent, GFM tables; other lines
    inline, joined by <br>."""
    lines = text.split("\n")
    starts = list(itertools.accumulate((len(line) + 1 for line in lines[:-1]), initial=0))
    fences = [n for n, line in enumerate(lines) if line.startswith("```")]
    fence_end = dict(zip(fences, fences[1:], strict=False))
    out: list[str] = []
    after_text = False
    i = plain_to = 0
    while i < len(lines):
        line = lines[i]
        if (close := fence_end.get(i)) is not None:
            code = html.escape("\n".join(lines[i + 1 : close]))
            out.append(f"<pre><code>{code}</code></pre>")
            i, after_text = close + 1, False
            continue
        if _list_item(line)[0]:
            levels: list[tuple[int, str]] = []  # open lists, (indent, tag), each with its last <li> open
            while i < len(lines) and (item := _list_item(lines[i]))[0]:
                tag, indent, cut = item
                if not levels or indent > levels[-1][0]:
                    levels.append((indent, tag))
                    out.append(f"<{tag}>")
                else:
                    while len(levels) > 1 and levels[-1][0] > indent:
                        out.append(f"</li></{levels.pop()[1]}>")
                    kind = levels[-1][1]
                    out.append("</li>" if kind == tag else f"</li></{kind}><{tag}>")
                    # The level now lines up with this item: only a line deeper than it nests under it.
                    levels[-1] = (indent, tag)
                text, base, lead, parts = lines[i][cut:], starts[i] + cut, False, []
                # A trailing `\` before a line indented to the item's text, not an item, continues it: <br>.
                # That line reads like a text line (an escaped marker is text), from its own indent.
                while text.endswith("\\") and (nxt := _continues(lines, i + 1, cut)) is not None:
                    parts.append(_inline(text[:-1], on_text, lead=lead, base=base))
                    i += 1
                    lit = _literal(nxt)
                    at = _indent(lit)
                    text, base, lead = lit[at:], starts[i] + len(nxt) - len(lit) + at, True
                parts.append(_inline(text, on_text, lead=lead, base=base))
                out.append(f"<li>{'<br>'.join(parts)}")
                i += 1
            out.extend(f"</li></{tag}>" for _, tag in reversed(levels))
            after_text = False
            continue
        if (table := _table(lines, starts, i, fence_end, on_text)) is not None:
            out.append(table[0])
            i, after_text = table[1], False
            continue
        end = i
        while i >= plain_to and end < len(lines) and _quoted(lines[end]):
            end += 1
        # `>` or `> ` alone is what was typed, not an empty quote; such a run is not scanned again (linear).
        plain_to = max(plain_to, end)
        if any(len(lines[n]) > 2 for n in range(i, end)):
            items = [_inline(lines[n][2:], on_text, base=starts[n] + 2) for n in range(i, end)]
            out.append(f"<blockquote>{'<br>'.join(items)}</blockquote>")
            i, after_text = end, False
        else:
            lit = _literal(line)
            out.append(
                ("<br>" if after_text else "")
                + _inline(lit, on_text, lead=True, base=starts[i] + len(line) - len(lit))
            )
            after_text = True
            i += 1
    return "".join(out)


def _render(text: str, full: bool, on_text: OnText) -> str:
    if len(text) > MAX_TEXT:
        raise ValueError(f"message too long ({len(text)} > {MAX_TEXT} characters)")
    if full:
        return _blocks(text, on_text)
    lines = text.split("\n")
    starts = itertools.accumulate((len(line) + 1 for line in lines[:-1]), initial=0)
    return "<br>".join(_inline(line, on_text, base=at) for line, at in zip(lines, starts, strict=True))


def compose_html(
    text: str,
    mentions: list[dict[str, Any]],
    emojis: dict[str, str],
    *,
    full: bool = False,
    asyncgw_host: str = _ASYNCGW_HOST,
) -> tuple[str, dict[str, Any] | None]:
    """Composer text → (content HTML, message `properties` or None).

    `mentions`: picked `{name, mri, label?, everyone?}`, `name` as typed and `label` as shown (default
    `name`, or the label of a `{Who|label}` name, spec 033), in the order picked: the n-th `@Name` goes to
    the n-th pick of that name, any further one to its last; `emojis`: custom name → AMS object id.
    `@Name` matches when `@` starts a word and the name is followed by the end or neither a word character
    nor a mark (a `{Who|label}` name ends at its `}`, whatever follows); names are tried longest first,
    case-sensitive, so `@Ann Lee` wins over `@Ann`. Code, link labels and URLs are never expanded. A
    backslash makes ESCAPABLE characters literal, and in full mode a leading block marker (spec 019).

    Trusts every `mri` as given: the caller checks each against the thread roster (the thread id
    for everyone). More than MAX_MENTIONS entries, a label or a name past MAX_NAME (a `{Who|label}` name:
    2 * MAX_NAME + 3) raises ValueError.
    """
    # Distinct ones: a resolver's pick spelled another way (`@ann` for `Ann`) is still that one mention.
    distinct = {
        (str(m.get("mri")), shown_label(str(m.get("label") or m.get("name"))), bool(m.get("everyone")))
        for m in mentions
    }
    if len(distinct) > MAX_MENTIONS:
        raise ValueError(f"too many mentions ({len(distinct)} > {MAX_MENTIONS})")
    by_name: dict[str, list[dict[str, Any]]] = {}
    for mention in mentions:
        if name := str(mention.get("name") or ""):
            limit = _FREE_LEN if name.startswith("{") else MAX_NAME
            if len(name) > limit or len(str(mention.get("label") or "")) > MAX_NAME:
                raise ValueError(f"mention name too long (> {limit} characters)")
            by_name.setdefault(name, []).append(mention)
    seen: dict[str, int] = {}  # name → occurrences so far
    names = sorted(by_name, key=len, reverse=True)
    braced = "|".join(re.escape(n) for n in names if n.startswith("{"))
    plain = "|".join(re.escape(n) for n in names if not n.startswith("{"))
    # A `{Who|label}` ends at its `}`, whatever follows, as free_label reads it (`_a_@{Ann|x}y`).
    alternatives = "|".join(filter(None, [braced, plain and f"(?:{plain})(?!{_JOINS})"]))
    mention_re = rf"(?<!\w)@(?P<name>{alternatives})|" if alternatives else ""
    # Bare URLs go first: no emoji or mention inside a URL.
    token_re = re.compile(rf"(?P<url>{_URL_RE.pattern})|" + mention_re + _EMOJI)
    entries: list[dict[str, Any]] = []

    def token(m: re.Match[str]) -> str | None:
        if m.group("url") is not None:
            if not (url := trim_url(m.group())):
                return html.escape(m.group())
            link = html.escape(url)
            return f'<a href="{link}">{link}</a>{html.escape(m.group()[len(url) :])}'
        if (name := m.group("name") if alternatives else None) is not None:
            if len(entries) == MAX_MENTIONS:  # a pick stands for every occurrence of its name
                raise ValueError(f"too many mentions (> {MAX_MENTIONS})")
            picks = by_name[name]
            picked = picks[min(seen.get(name, 0), len(picks) - 1)]
            seen[name] = seen.get(name, 0) + 1
            everyone = bool(picked.get("everyone"))
            label = "Everyone" if everyone else str(picked.get("label") or shown_label(name))
            entries.append(
                {
                    "@type": _MENTION,
                    "itemid": len(entries),
                    "mri": str(picked.get("mri") or ""),
                    "mentionType": "everyone" if everyone else "person",
                    "displayName": label,
                }
            )
            return (
                f'<span itemtype="{_MENTION}" itemscope="" itemid="{len(entries) - 1}">'
                f"{html.escape(label)}</span>"
            )
        emoji = m.group("emoji")
        # Custom first: `:name:` is what a custom pick inserts, a built-in pick inserts its character.
        if emoji in emojis:
            name, oid = html.escape(emoji), html.escape(emojis[emoji])
            # alt is the bare name, as in every CustomEmoji Teams wrote to the archive.
            return (
                f'<img alt="{name}" itemid="{name};{oid}" itemtype="{_CUSTOM_EMOJI}" '
                f'src="https://{asyncgw_host}/v1/objects/{oid}/views/imgt2_anim" '
                'style="width:20px; height:20px">'
            )
        return SHORTCODES.get(emoji)

    def on_text(seg: str, _at: int) -> str:
        out: list[str] = []
        pos = scan = 0
        while (m := token_re.search(seg, scan)) is not None:
            if (rendered := token(m)) is None:
                scan = m.end()
                continue
            out += (html.escape(seg[pos : m.start()]), rendered)
            pos = scan = m.end() + (m.group("emoji") is not None)  # consume the emoji's closing `:`
        out.append(html.escape(seg[pos:]))
        return "".join(out)

    content = _render(text, full, on_text)
    return content, ({"mentions": json.dumps(entries, ensure_ascii=False)} if entries else None)


def shown_label(name: str) -> str:
    """What a pick named `name` displays without a `label`: a well-formed `{Who|label}`'s label, else the
    name (`{x`, `{a*b}`: a label Teams wrote)."""
    try:
        source, _, label = free_label(name)
    except ValueError:
        return name
    return label if source == name and label else name


def _segments(text: str, full: bool = True) -> list[tuple[str, int]]:
    """The plain runs compose_html's `on_text` gets for `text`, each with where it starts in `text`: code,
    link labels and `\\@` never reach it."""
    found: list[tuple[str, int]] = []

    def on_text(seg: str, at: int) -> str:
        found.append((seg, at))
        return ""

    _render(text, full, on_text)
    return found


def _next_at(seg: str, pos: int) -> int:
    """Where the text after the next `@` starting a word begins, from `pos`, a URL met on the way skipped
    whole as compose_html's `on_text` skips it; -1 for none."""
    while (m := _CANDIDATE_RE.search(seg, pos)) is not None:
        if m.group("url") is None:
            return m.end()
        pos = m.end()
    return -1


def _opens(rest: str) -> bool:
    return _OPENS_RE.match(rest) is not None


def holds_mention(text: str, full: bool = True) -> bool:
    """Whether `text` holds an `@Name` to resolve, as compose_html reads it (spec 029): without any, nothing
    needs the roster."""
    return bool(mention_ats(text, full))


def _joins(ch: str) -> bool:
    """`ch` continues the word before it: a word character or a mark; compose_html's name end."""
    return _JOINS_RE.fullmatch(ch) is not None


def forms(name: str) -> list[str]:
    """The forms a member is mentioned by (spec 033): full name, its leading words (`Mary Jane Watts` →
    `Mary Jane`: a picked name with its tail deleted), first word, last word, all but the full name
    without the punctuation around them (`Doe, John` → `Doe`; `(Sales)` → `Sales`)."""
    words = name.split()
    if not words or name == UNKNOWN_USER:  # several unnamed people share it: it mentions none (038-AC6)
        return []
    ends = (words[0], words[-1])
    return list(dict.fromkeys((name, *_leading(name), *(w for e in ends if (w := _TRIM_RE.sub("", e))))))


_LEADING = 4  # most words a leading form keeps (`Mary Jane Ann Watts`)


def _leading(name: str) -> list[str]:
    """`name`'s leading words but the first, longest first, without the punctuation around them; one
    trimmed down to a word (`Ann -` → `Ann`) is the first name, not leading words."""
    # ponytail: each form costs every `@` sharing the first word; raise _LEADING if names need it.
    ends = [m.end() for m in re.finditer(r"\S+", name)][1:-1][: _LEADING - 1]
    return [form for end in reversed(ends) if len((form := _TRIM_RE.sub("", name[:end])).split()) > 1]


def _word_key(text: str) -> str:
    """`text`'s first word, folded: the forms an `@` can be followed by share it with the text after it."""
    return _fold(text[: next((i for i, c in enumerate(text) if not _joins(c)), len(text))])


def plain_label(label: str) -> bool:
    """Whether a `{Who|label}` can hold `label` (spec 033, _LABEL_RULE): no `|` or `}`, and nothing in
    Unicode's C or Z categories (line break, tab, blanks, control, format, private-use, unassigned) but the
    space."""
    return not any(c in "|}" or c != " " and unicodedata.category(c)[0] in "CZ" for c in label)


def free_label(rest: str) -> tuple[str, str, str]:
    """`rest` opening a `{Who|label}` → (that source, Who, label): up to the first `}`, the last `|`
    splitting (spec 033). Who may hold anything but `}` and a line break. A label of spaces only is ""
    (shown as the member's full name). ValueError for an unclosed one, or a missing, too long or refused
    label."""
    end = rest.find("}")
    if end < 0:
        raise ValueError(
            f"unclosed mention @{rest[:MAX_NAME]}: write @{{Who|label}}, {_LABEL_RULE}{_LITERAL}"
        )
    source = rest[: end + 1]
    who, bar, label = source[1:-1].rpartition("|")
    if not bar:
        raise ValueError(f"mention @{source} has no label: write @{{Who|label}}{_LITERAL}")
    if not label.strip(" "):
        return source, who.strip(), ""
    if not plain_label(label):
        raise ValueError(f"mention label refused @{source}: {_LABEL_RULE}{_LITERAL}")
    if len(label) > MAX_NAME:
        raise ValueError(f"mention label too long (> {MAX_NAME} characters){_LITERAL}")
    return source, who.strip(), label


def _typed_len(rest: str, form: str) -> int:
    """Length of the longest start of `rest` that is `form`, case and accents ignored, and ends a word; 0
    for none. Grown a character at a time, folded per character: folding changes lengths (`ß` → `ss`, a
    combining accent → "")."""
    want, got, best = _fold(form), 0, 0
    for k, ch in enumerate(rest, 1):
        if not want.startswith(part := _fold(ch), got):  # from `got` on: linear in what is read
            break
        got += len(part)
        if got == len(want) and not _joins(rest[k : k + 1] or " "):
            best = k
    return best


_fold_cached = functools.lru_cache(maxsize=4096)(fold)


def _fold(text: str) -> str:
    # Bounded in count and size: characters and short names repeat; a long key would pin its memory.
    return _fold_cached(text) if len(text) <= 64 else fold(text)


def _anchored(rest: str, pick: dict[str, Any]) -> tuple[str, str] | None:
    """What an anchored pick reads at its `@` (spec 033): (the text read, its label) when `rest` starts with
    one of its `forms` (the longest, as the roster spells it) or a `{Who|label}` whose Who is one of them
    or of its `whos` (shown as typed); else None."""
    if rest.startswith("{"):
        try:
            typed, who, label = free_label(rest)
        except ValueError:
            return None  # the roster's reading refuses it, with the reason
        whos = pick.get("whos", pick["forms"])
        return (typed, label) if who and any(_typed_len(who, w) == len(who) for w in whos) else None
    size, form = max(((_typed_len(rest, f), f) for f in pick["forms"]), default=(0, ""))
    return (rest[:size], form) if size else None


type _ByWord = dict[str, list[tuple[str, dict[str, Any], bool]]]  # form, member, form is leading words


def _forms_by_word(
    members: list[dict[str, Any]], thread_id: str, me: str, *, anyone: bool = False
) -> _ByWord:
    """Every member's forms (and everyone's, off 1:1s), by first word folded: a bucket per `@`. `anyone`
    keeps me, bots and apps in, mentionable or not."""
    named = {str(m["mri"]): str(m["name"] or "") for m in members} if anyone else humans(members)
    people = [
        (form, {"mri": mri, "label": form}, form in leading)
        for mri, name in named.items()
        if anyone or not is_me(mri, me)
        for leading in [set(_leading(name))]
        for form in forms(name)
    ]
    everyone = [("everyone", {"mri": thread_id, "everyone": True}, False)]
    by_word: _ByWord = {}
    for form, member, lead in (
        everyone if chat_kind(thread_id) not in ("private", "system") else []
    ) + people:
        by_word.setdefault(_word_key(form), []).append((form, member, lead))
    return by_word


def _whole_first(hits: list[tuple[dict[str, Any], bool]]) -> dict[str, dict[str, Any]]:
    """`hits`' members by MRI, a leading-words read dropped when a full, first or last name reads as far:
    `@Ann Lee` is Ann Lee, not Ann Lee Ma."""
    whole = [p for p, lead in hits if not lead]
    return {p["mri"]: p for p in whole or [p for p, _ in hits]}


def _named(by_word: _ByWord, who: str) -> dict[str, dict[str, Any]]:
    """The members a `{Who|label}`'s Who names whole, never a start of it: `{Ann Leeds|x}` is not Ann Lee."""
    return _whole_first(
        [
            (p, lead)
            for form, p, lead in by_word.get(_word_key(who), ())
            if who and "everyone" not in p and _typed_len(who, form) == len(who)
        ]
    )


def who_reader(members: list[dict[str, Any]], thread_id: str, me: str) -> Callable[[str], frozenset[str]]:
    """The MRIs a `{Who|label}`'s Who names on `members`, read as resolve_mentions reads it but me, bots
    and apps included: naming them is naming someone. The roster is indexed once, each Who read once."""
    by_word = _forms_by_word(members, thread_id, me, anyone=True)
    return functools.cache(lambda who: frozenset(_named(by_word, who)))


def resolve_mentions(
    text: str,
    members: list[dict[str, Any]],
    thread_id: str,
    me: str,
    *,
    full: bool = True,
    picks: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Each `@Name` of `text` → a compose_html pick `{name, mri, label?, everyone?}` (specs 029, 033).

    A member's full, first or last name matches, case and accents ignored, longest first; `name` is the
    spelling typed, `label` the roster's. `@{Who|label}` names the member Who matches whole, shown as
    `label`. Bots, apps and me are no candidates; `@everyone` is the chat's on groups, meetings and
    channels. `picks`: a page's, each `{at, mri, forms, whos?, kept?, everyone?}` anchored at the `@` at
    `text[at]`: that `@` is its person when one of its `forms` (or a brace whose Who is one, or one of `whos`)
    follows and no other member reads longer there (at a brace: Who names no other member whole, unless it
    is `kept`, the edit's own spelling, unchanged); else it reads as if unpicked; a pick at no `@` read here,
    or sharing its `@`, anchors nothing. One pick
    per `@`, in text order, named as typed: compose_html's pairing, done once, on the text walked as it
    walks it (resuming past each name read, URLs skipped whole). ValueError for a name matching nobody or
    several members, a malformed label, more than MAX_MENTIONS, or more than _SCANS `@` to read."""
    anchors: dict[int, dict[str, Any] | None] = {}
    for page_pick in picks or ():
        at = page_pick["at"]
        anchors[at] = None if at in anchors else page_pick  # two picks on one `@`: neither stands
    roster, by_word = humans(members), _forms_by_word(members, thread_id, me)

    def one(typed: str, found: dict[str, dict[str, Any]]) -> dict[str, Any]:
        shown = typed if typed.startswith("{") else typed[:MAX_NAME]
        if not found:
            if fold(typed) == "everyone":
                raise ValueError("@everyone is not available in this chat")
            raise ValueError(f"unknown mention @{shown}{_LITERAL}")
        if len(found) > 1:
            names = sorted((roster.get(mri, "Everyone") for mri in found), key=fold)
            raise ValueError(f"ambiguous mention @{shown}: {', '.join(names)}{_LITERAL}")
        return next(iter(found.values()))

    out: list[dict[str, Any]] = []
    scans = 0
    for seg, start in _segments(text, full):
        at = 0
        while (at := _next_at(seg, at)) >= 0:
            # A name past _FREE_LEN never matches: the rest of the text is not kept per `@`.
            rest = seg[at : at + _FREE_LEN + 1]
            pick = anchors.get(start + at - 1)
            read = _anchored(rest, pick) if pick else None
            if read is None and not _opens(rest):
                continue
            # Each `@` costs a scan of the roster: bounded whatever the text.
            if (scans := scans + 1) > _SCANS:
                raise ValueError(f"too many @ to check (> {_SCANS}){_LITERAL}")
            if len(out) == MAX_MENTIONS:
                raise ValueError(f"too many mentions (> {MAX_MENTIONS})")
            # The roster's reading of this `@` decides whether a pick there stands (spec 033): while no one
            # else reads longer there (namesakes reading as far: the pick decides), or, at a brace, while its
            # Who names no other member whole; a kept brace given back unchanged is the message's own.
            if brace := rest.startswith("{"):
                typed, who, label = free_label(rest)  # a malformed one is refused, picked or not
                named = _named(by_word, who)
                if pick and read and typed != pick.get("kept") and named and pick["mri"] not in named:
                    read = None
            else:
                # Only the forms sharing the first word typed: a large roster costs a bucket, not every name.
                hits = [
                    (n, p, lead)
                    for form, p, lead in by_word.get(_word_key(rest), ())
                    if (n := _typed_len(rest, form))
                ]
                size = max((n for n, _, _ in hits), default=0)
                if (
                    pick
                    and read
                    and size > len(read[0])
                    and any(p["mri"] != pick["mri"] for n, p, _ in hits if n == size)
                ):
                    read = None
            if pick is not None and read is not None:
                typed, label = read
                found = {"mri": pick["mri"], "label": label} | (
                    {"everyone": True} if pick.get("everyone") else {}
                )
            elif brace:
                found = {**one(typed, named), "label": label}  # Whole, never a start of Who: `{Ann Leeds|x}`
            else:
                typed = rest[: size or next((i for i, c in enumerate(rest) if not _joins(c)), len(rest))]
                found = one(typed, _whole_first([(p, lead) for n, p, lead in hits if n == size]))
            if brace and not label:  # `@{Ann|}`: the full name
                found["label"] = roster.get(found["mri"]) or who
            at += len(typed)  # compose_html resumes past the name: an `@` inside it is that name's
            out.append({**found, "name": typed})
    return out


def mention_reads(text: str, full: bool = True) -> list[tuple[int, str]]:
    """Each `@` resolve_mentions reads in `text` (`text[at] == "@"`), in text order, with the text after it
    as it reads it: its segment's, at most _FREE_LEN + 1 characters. As it does, a valid `@{…}` is read
    whole: an `@` inside is its Who's. Roster-free: an `@` inside a roster name holding " @" is listed."""
    return _reads(_segments(text, full))


def _reads(segments: list[tuple[str, int]]) -> list[tuple[int, str]]:
    """mention_reads on the plain runs `on_text` got, each with where it starts."""
    found: list[tuple[int, str]] = []
    for seg, start in segments:
        at = 0
        while (at := _next_at(seg, at)) >= 0:
            if _opens(rest := seg[at : at + _FREE_LEN + 1]):
                found.append((start + at - 1, rest))
                if rest.startswith("{"):
                    # A malformed one: resolve_mentions refuses it.
                    with contextlib.suppress(ValueError):
                        at += len(free_label(rest)[0])
    return found


def mention_ats(text: str, full: bool = True) -> list[int]:
    """Where each `@` resolve_mentions reads in `text` is (roster-free, see mention_reads): the offsets an
    edit's kept mentions are anchored at (spec 033)."""
    return [at for at, _ in mention_reads(text, full)]


def utf16_units(text: str) -> list[int]:
    """Each index of `text`, and its end, as the page's offset in UTF-16 code units (an astral character
    counts two): the unit mention anchors travel in (spec 033)."""
    return list(itertools.accumulate((2 if ord(c) > 0xFFFF else 1 for c in text), initial=0))


def render_outgoing(
    text: str, thread_id: str, members: Callable[[], list[dict[str, Any]] | None], me: Callable[[], str]
) -> tuple[str, dict[str, Any] | None]:
    """MCP and CLI text → (HTML, properties) as the chat page's composer renders it, each `@Name` resolved
    on `members()` (spec 029). `members` and `me` are only called for a text holding an `@Name`, Notes
    to self has nobody; `members()` None is an unavailable roster. ValueError for every refusal."""
    text = text.replace("\r\n", "\n")  # an agent's CRLF; the page sends none
    mentions: list[dict[str, Any]] = []
    if holds_mention(text):
        roster = [] if thread_id == NOTES_THREAD else members()
        if roster is None:
            raise ValueError("chat members unavailable")
        mentions = resolve_mentions(text, roster, thread_id, me())
    # Built-in shortcodes only: the custom emoji table needs another token and fetch.
    content, props = compose_html(text, mentions, {}, full=True)
    if too_long(content, is_html=True):
        raise ValueError(f"message too long: over Teams' limit of {MAX_HTML_BYTES // 1024} KB once rendered")
    return content, props


def reply_quote(message: dict[str, Any], name: str) -> str:
    """Teams' Reply block quoting `message`, in the shape the archive holds (spec 011)."""
    msg_id = html.escape(str(message.get("id") or ""))
    mri = html.escape(str(message.get("from") or "").rsplit("/", 1)[-1])
    props = message.get("properties")
    msgtype, content = str(message.get("messagetype") or ""), str(message.get("content") or "")
    preview = snippet(msgtype, content, props if isinstance(props, dict) else None)[:_PREVIEW_LEN]
    return (
        f'<blockquote itemscope itemtype="http://schema.skype.com/Reply" itemid="{msg_id}">'
        f'<strong itemprop="mri" itemid="{mri}">{html.escape(name)}</strong>'
        f'<span itemprop="time" itemid="{msg_id}"></span>'
        f'<p itemprop="preview">{html.escape(preview)}</p></blockquote>'
    )
