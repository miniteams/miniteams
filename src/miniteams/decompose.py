"""Teams message HTML → the composer's markdown (spec 019): the inverse of `compose_html`, or why not.

Pure. A conversion is only offered once its markdown composes back to the same message, so an element
read wrong refuses the edit instead of altering the message.
"""

import html
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from .attachments import object_id
from .compose import (
    _URL_CLOSERS,
    _URL_RE,
    _URL_TRAIL,
    EMOJI_NAME_RE,
    ESCAPABLE,
    MAX_NAME,
    MAX_TEXT,
    _indent,
    _literal,
    _word,
    compose_html,
    mention_ats,
    plain_label,
    trim_url,
)
from .images import OBJECT_ID_RE
from .messages import TEXT_TYPES, fold, json_list
from .send import MAX_HTML_BYTES

_DEPTH = 32  # open elements: two per list level, so 16 nested levels open; compose writes deeper ones
_REPLY = "schema.skype.com/Reply"
_IGNORED = " \t\n\r\f"  # HTML layout whitespace; a no-break space is text
_MARKS = {"b": "b", "strong": "b", "i": "i", "em": "i", "s": "s", "strike": "s", "del": "s"}
_MARKERS = {"b": "**", "i": "_", "s": "~~"}
_ITALICS = ("_", "*")  # `_x_` reads best; `*x*` where an underscore cannot close (`_snake_case_`)
_QUOTE_KEY_RE = re.compile(r"[0-9]{1,20}")  # a Reply block names the quoted message id
# Attributes an element may carry: one outside its set may hold meaning compose would drop.
_EMOJI_IMG = frozenset("itemscope itemtype itemid src alt title style width height".split())
_EMOJI_TAG = frozenset(("id", "alt", "title"))
_EMOJI_SPAN = frozenset(("itemscope", "itemtype", "itemid", "title"))
_ANIMATED = frozenset(("class", "itemscope", "title", "type"))  # Teams' animated emoji around its <img>
_MENTION_SPAN = frozenset(("itemscope", "itemtype", "itemid"))
# After an `@` starting a word, what compose reads as a mention (spec 033).
_NAMES_START = re.compile(r"[\w{]")
_LINK = frozenset(("href", "rel", "target", "title", "itemtype", "itemid"))
_HYPERLINK = "http://schema.skype.com/HyperLink"  # a Teams link (its preview lives in properties)
_TABLE = "a table"
# Compose's table (spec 046): each part's children; a part out of its place is no table compose writes.
_TABLE_PARTS = {"table": ("thead", "tbody"), "thead": ("tr",), "tbody": ("tr",), "tr": ("th", "td")}
_ALIGNS = {"": "---", "text-align:center": ":-:", "text-align:right": "--:"}  # a cell's style → its rule
_BLOCKED = {
    **dict.fromkeys(("thead", "tbody", "tr", "td", "th"), _TABLE),
    **dict.fromkeys(("h1", "h2", "h3", "h4", "h5", "h6"), "a heading"),
    "u": "underline",
    "ins": "underline",
    "font": "coloured or styled text",
}
OTHER = "formatting miniteams cannot write"
MISREAD = "a mention the edit would read as someone else"
IMAGE_IN_TEXT = "an image inside the text"
_NESTED = "a nested list"  # what compose cannot write around a sublist: text after it, a list in a list

# ("text", s) | ("b" | "i" | "s", tokens) | ("code", s) | ("a", href, label) | ("url", href)
# | ("mention", everyone, mri, typed) | ("emoji", name, object id); typed: what follows the `@`
type Token = tuple[Any, ...]
# ("line", tokens) | ("blockquote", lines) | ("ul" | "ol", items) | ("pre", code)
# | ("table", (("thead" | "tbody", (("tr", ((th | td, style, tokens), ...)), ...)), ...))
type Block = tuple[str, Any]
# A list item: (parts, sublists): its text's lines split at each <br>, each sublist ("ul" | "ol", items),
# after the item's text (spec 040).
type Item = tuple[tuple[tuple[Token, ...], ...], tuple[tuple[str, tuple[Any, ...]], ...]]


class Quote(NamedTuple):
    html: str  # verbatim from the message: kept as is on save
    key: str  # the quoted message id: names it across edits made elsewhere
    name: str
    line: str


class KeptImage(NamedTuple):
    html: str  # the verbatim <img> tag
    key: str  # its AMS object id
    src: str
    alt: str


@dataclass(frozen=True, slots=True)
class Editable:
    text: str
    picks: list[dict[str, Any]]  # the composer's picked mentions, one per occurrence in text order
    quotes: list[Quote]
    images: list[KeptImage]


class _Refused(Exception):
    pass


@dataclass(slots=True)
class _Frame:
    tag: str
    kind: str  # lines | mark | raw | list | container | skip | emoji (no content) | animated | table | cell
    items: list[Any] = field(default_factory=list)  # lines: blocks; mark: tokens; list: items
    cur: list[Token] | None = None  # lines: the open text line
    attrs: dict[str, str] = field(default_factory=dict)
    subs: list[tuple[str, tuple[Item, ...]]] = field(default_factory=list)  # li: its sublists


def _only(attrs: dict[str, str], allowed: frozenset[str]) -> None:
    if not attrs.keys() <= allowed:
        raise _Refused(OTHER)


def _add(tokens: list[Token], token: Token) -> None:
    if token[0] == "text" and tokens and tokens[-1][0] == "text":
        tokens[-1] = ("text", tokens[-1][1] + token[1])
    elif token != ("text", ""):
        tokens.append(token)


class _Reader(HTMLParser):
    """Teams HTML → blocks in compose's own model; `_Refused` on anything compose cannot write."""

    def __init__(
        self, mentions: dict[str, dict[str, Any]], emojis: dict[str, str], names: dict[str, str]
    ) -> None:
        super().__init__(convert_charrefs=True)
        self.mentions, self.emojis, self.names = mentions, emojis, names
        self.stack = [_Frame("", "lines")]
        self.images: list[KeptImage] = []
        self.held: str | None = None  # a cell's own refusal, given once its table is known to be well formed

    def _refuse(self, reason: str) -> None:
        """A mention or emoji refused in a cell waits for its table's end: a misshapen table is "a table"."""
        if not any(f.kind == "cell" for f in self.stack):
            raise _Refused(reason)
        self.held = self.held or reason

    @property
    def root(self) -> _Frame:
        return self.stack[0]

    def _lines(self) -> _Frame:
        return next(f for f in reversed(self.stack) if f.kind == "lines")

    def _no_images_yet(self) -> None:
        if self.images:
            raise _Refused(IMAGE_IN_TEXT)

    def _target(self) -> _Frame:
        """Where inline content lands: the innermost span or lines, through transparent elements."""
        return next(f for f in reversed(self.stack) if f.kind not in ("skip", "container", "animated"))

    def _inline(self, token: Token) -> None:
        self._no_images_yet()
        target = self._target()
        if target.kind == "mark":
            _add(target.items, token)
            return
        if target.kind not in ("lines", "cell"):
            raise _Refused(OTHER)
        if target.subs:
            raise _Refused(_NESTED)  # compose writes no text after an item's sublist
        if target.cur is None:
            target.cur = []
        _add(target.cur, token)

    def _flush(self, lines: _Frame) -> None:
        if lines.cur is not None:
            lines.items.append(("line", tuple(lines.cur)))
            lines.cur = None

    def _push(self, tag: str, kind: str, attrs: dict[str, str] | None = None) -> None:
        if len(self.stack) > _DEPTH:  # the list's depth is the reason only when no wrapper holds the list
            raise _Refused(_NESTED if self._in("li") and self.stack[1].tag in ("ul", "ol") else OTHER)
        self.stack.append(_Frame(tag, kind, attrs=attrs or {}))

    def _block(self, tag: str, kind: str) -> None:
        """A block opens only between lines of the message itself: not in a quote, a list or a span."""
        self._no_images_yet()
        if kind == "list" and (li := self.stack[-1]).tag == "li":
            if li.cur and li.cur[-1][0] == "text":
                # The layout whitespace before a sublist renders nothing: no trailing space in the item.
                li.cur[-1] = ("text", li.cur[-1][1].rstrip(_IGNORED))
                if not li.cur[-1][1]:
                    li.cur.pop()
            self._flush(li)
            self._push(tag, kind)
            return
        if any(f.kind != "container" for f in self.stack[1:]):
            raise _Refused(_NESTED if tag in ("ul", "ol") and self._in("li") else OTHER)
        self._flush(self.root)
        self._push(tag, kind)

    def _in(self, kind: str) -> bool:
        return any(f.tag == kind for f in self.stack)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        itemtype = a.get("itemtype", "")
        top = self.stack[-1]
        if top.kind == "raw":
            if top.tag == "pre" and tag == "code" and not top.items and not a:
                self._push(tag, "skip")
            elif top.tag == "pre" and tag == "br" and not a:
                top.items.append("\n")
            elif top.tag == "span" and tag == "span" and not a:
                self._push(tag, "skip")
            else:
                raise _Refused(OTHER)
            return
        if top.kind == "emoji" or (
            top.kind == "animated" and not (tag == "img" and itemtype.endswith("/Emoji"))
        ):
            raise _Refused(OTHER)
        if top.kind == "list" and tag != "li":
            raise _Refused(_NESTED if tag in ("ul", "ol") else OTHER)
        if top.kind == "table":
            # Bare parts, a cell's alignment at most, in compose's order; the round trip is a safety net.
            cell = tag in ("th", "td")
            if (
                tag not in _TABLE_PARTS[top.tag]
                or a
                and not (cell and a.keys() == {"style"} and a["style"] in _ALIGNS)
                or not self._fits(tag, a.get("style", ""))
            ):
                raise _Refused(_TABLE)
            self._push(tag, "cell" if cell else "table", a)
            return
        if tag == "table":
            if a or any(f.kind != "container" for f in self.stack[1:]):
                raise _Refused(_TABLE)  # compose writes bare tables between lines only
            self._block(tag, "table")
            return
        if tag in _BLOCKED:
            raise _Refused(_BLOCKED[tag])
        if (
            tag == "span"
            and a.keys() == {"style"}
            and a["style"].replace(" ", "").rstrip(";") == "font-size:inherit"
        ):
            self._push(tag, "skip")  # the Teams client's no-op wrapper: the size it already has
            return
        if a.get("style") and tag != "img":
            raise _Refused("coloured or styled text")
        if "Forward" in itemtype:
            raise _Refused("a forwarded message")
        if a == {"itemprop": "copy-paste-block"} and tag == "div":
            a = {}  # what the Teams client wraps pasted text in: a paragraph like any other
        if a and tag not in ("img", "emoji", "span", "a"):
            raise _Refused(OTHER)  # compose writes these bare
        if tag == "img":
            self._img(a, itemtype)
        elif tag == "emoji":
            _only(a, _EMOJI_TAG)
            self._inline(("text", a.get("alt", "")))
            self._push(tag, "emoji")
        elif tag == "span":
            self._span(a, itemtype)
        elif tag == "a":
            _only(a, _LINK)
            href = a.get("href", "")
            if (
                a.get("title", href).casefold() != href.casefold()
                or a.get("itemtype", _HYPERLINK) != _HYPERLINK
            ):
                raise _Refused(OTHER)
            self._no_images_yet()
            self._push(tag, "raw", a)
        elif tag in _MARKS:
            self._no_images_yet()
            self._push(tag, "mark")
        elif tag == "code":
            self._no_images_yet()
            self._push(tag, "raw")
        elif tag == "br":
            self._no_images_yet()
            if (lines := self._target()).kind != "lines":
                raise _Refused(OTHER)
            if lines.subs:
                raise _Refused(_NESTED)
            lines.items.append(("line", tuple(lines.cur or ())))
            lines.cur = []
        elif tag in ("p", "div"):
            if top.kind not in ("lines", "container"):
                raise _Refused(OTHER)
            lines = self._lines()
            if not self.images:
                if lines.cur:
                    self._flush(lines)
                lines.cur = []
            self._push(tag, "container")
        elif tag == "blockquote":
            self._block(tag, "lines")
        elif tag in ("ul", "ol"):
            self._block(tag, "list")
        elif tag == "li":
            if top.kind != "list":
                raise _Refused(OTHER)
            self._push(tag, "lines")
        elif tag == "pre":
            self._block(tag, "raw")
        else:
            raise _Refused(OTHER)

    def _span(self, a: dict[str, str], itemtype: str) -> None:
        if itemtype.endswith("/Mention"):
            _only(a, _MENTION_SPAN)
            self._push("span", "raw", a)
        elif itemtype.endswith("/Emoji"):
            _only(a, _EMOJI_SPAN)
            self._push("span", "skip")  # its text is the character
        elif a.get("class", "").startswith("animated-emoticon"):
            _only(a, _ANIMATED)
            self._push("span", "animated")
        elif a:
            raise _Refused(OTHER)
        else:
            self._push("span", "skip")

    def _img(self, a: dict[str, str], itemtype: str) -> None:
        if itemtype.endswith("/Emoji"):
            _only(a, _EMOJI_IMG)
            self._inline(("text", a.get("alt", "")))
        elif itemtype.endswith("/CustomEmoji"):
            _only(a, _EMOJI_IMG)
            name, _, oid = a.get("itemid", "").partition(";")
            if not EMOJI_NAME_RE.fullmatch(name) or self.emojis.get(name) != oid:
                self._refuse("a custom emoji miniteams does not know")
                return
            self._inline(("emoji", name, oid))
        elif itemtype.endswith("/AMSImage"):
            # Only after the text, alone on its own lines: how miniteams posts them.
            src, lines = a.get("src", ""), self._lines()
            if lines is not self.root or lines.cur or any(f.kind != "container" for f in self.stack[1:]):
                raise _Refused(IMAGE_IN_TEXT)
            key = object_id(src) if "/objects/" in src else ""  # object_id() has a placeholder for none
            if urlsplit(src).scheme not in ("http", "https") or not OBJECT_ID_RE.fullmatch(key):
                raise _Refused(OTHER)
            lines.cur = None
            self.images.append(KeptImage(self.get_starttag_text() or "", key, src, a.get("alt", "")))
        else:
            raise _Refused(IMAGE_IN_TEXT)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in ("br", "img"):
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("br", "img"):
            return
        frame = self.stack[-1]
        if frame.tag != tag or len(self.stack) == 1:
            raise _Refused(OTHER)  # misnested or stray: not markup compose writes
        self.stack.pop()
        text = "".join(frame.items) if frame.kind == "raw" else ""
        if frame.kind == "mark":
            self._inline((_MARKS[tag], tuple(frame.items)))
        elif frame.kind == "cell":
            self.stack[-1].items.append((tag, frame.attrs.get("style", ""), _urls(tuple(frame.cur or ()))))
        elif frame.kind == "table":
            if not self._complete(frame):
                raise _Refused(_TABLE)
            (self.root.items if tag == "table" else self.stack[-1].items).append((tag, tuple(frame.items)))
            if tag == "table" and self.held:
                raise _Refused(self.held)
        elif frame.kind == "container":
            lines = self._lines()
            if lines.cur == []:
                lines.cur = None  # an empty paragraph renders nothing, nor does a block's last <br>
            elif not self.images:
                self._flush(lines)
        elif tag == "code" and frame.kind == "raw":
            self._inline(("code", text))
        elif tag == "a":
            href = frame.attrs.get("href", "")
            if urlsplit(href).scheme not in ("http", "https"):
                raise _Refused(OTHER)
            # Its own token, never merged: the text after it must not join the address on save.
            self._inline(("url", href) if text == href else ("a", href, text))
        elif tag == "span" and frame.kind == "raw":
            self._mention(frame.attrs.get("itemid", ""), text)
        elif tag == "pre":
            self.root.items.append(("pre", text))
        elif tag == "blockquote":
            self._flush(frame)
            self.root.items.append((tag, tuple(line for _, line in frame.items)))
        elif tag == "li":
            self._flush(frame)
            parts = tuple(line for _, line in frame.items) or ((),)
            if len(parts) > 1 and not parts[-1]:
                raise _Refused(OTHER)  # a <br> ending the item's text: compose writes no empty last line
            self.stack[-1].items.append((parts, tuple(frame.subs)))
        elif tag in ("ul", "ol"):
            parent = self.stack[-1]
            (parent.subs if parent.tag == "li" else self.root.items).append((tag, tuple(frame.items)))

    def _fits(self, tag: str, style: str) -> bool:
        """Whether `tag` opens where compose writes it: `thead` first, one header row of `th`, then one
        `tbody` of `td` rows, no longer than the header, each cell styled as its column."""
        top = self.stack[-1]
        if tag == "thead":
            return not top.items
        if tag == "tbody":
            return [part for part, _ in top.items] == ["thead"]
        if tag == "tr":
            return top.tag == "tbody" or not top.items
        if self.stack[-2].tag == "thead":
            return tag == "th"
        head = _head(self.stack[-3])
        return tag == "td" and len(top.items) < len(head) and head[len(top.items)][1] == style

    def _complete(self, frame: _Frame) -> bool:
        """Whether a closing part holds what compose writes: a header row a cell, a body row the header's
        count (compose pads a short one), a section a row, a table its header."""
        if frame.tag != "tr" or self.stack[-1].tag == "thead":
            return bool(frame.items)
        return len(frame.items) == len(_head(self.stack[-2]))

    def _mention(self, itemid: str, label: str) -> None:
        entry = self.mentions.get(itemid)
        kind = str(entry.get("mentionType") or "") if entry else ""
        if entry is None or len(label) > MAX_NAME:
            raise _Refused(OTHER)  # a label compose would refuse as a name: no `{label|label}` to write
        if kind not in ("person", "everyone"):
            self._refuse("a tag or team mention")
            return
        mri = str(entry.get("mri") or "")
        # Spec 033: a person always comes back braced, `{Full Name|label}`, or `{label|label}` with the name
        # unknown (or one a `{…}` cannot hold): one spelling for one person, which no name read on save can
        # extend. A label no `{…}` can hold would come back bare, readable as someone else: not offered.
        if kind == "person" and not plain_label(label):
            self._refuse(MISREAD)
            return
        name = brace_name(self.names.get(mri, ""))
        typed = f"{{{name or label}|{label}}}" if kind == "person" else label
        self._inline(("mention", kind == "everyone", mri, typed))

    def handle_data(self, data: str) -> None:
        top = self.stack[-1]
        if top.kind == "table":
            if data.strip(_IGNORED):
                raise _Refused(_TABLE)
            return  # Teams' line ends between a table's parts
        if top.kind == "raw":
            top.items.append(data if top.tag == "pre" else data.replace("\n", " "))
            return
        if top.kind in ("emoji", "animated"):
            if data.strip(_IGNORED):
                raise _Refused(OTHER)  # an emoji is its alt: text inside it would be lost
            return
        if top.kind == "skip" and (raw := self.stack[-2]).kind == "raw":
            raw.items.append(data if raw.tag == "pre" else data.replace("\n", " "))
            return
        target = self._target()
        if target.kind == "lines" and not target.cur:
            # A line's start after a <br>, or after a block: Teams' `\r\n` layout renders nothing.
            data = data.lstrip(_IGNORED if target.tag == "li" and target.items else "\r\n")
        # Layout whitespace: between blocks, or leading a line (where HTML renders none).
        if not data.strip(_IGNORED) and (
            target.kind == "list" or self.images or target.kind == "lines" and not target.cur
        ):
            return
        self._inline(("text", data.replace("\r", "").replace("\n", " ")))

    def blocks(self) -> list[Block]:
        self.close()
        if len(self.stack) > 1:
            raise _Refused(OTHER)
        self._flush(self.root)
        urls = {
            "line": _urls,
            "blockquote": lambda b: tuple(map(_urls, b)),
            "ul": _item_urls,
            "ol": _item_urls,
        }
        return [(kind, urls.get(kind, lambda b: b)(body)) for kind, body in self.root.items]


def _head(table: _Frame) -> tuple[Any, ...]:
    """The cells of an open table's header row: (thead, ((tr, cells),)) is its first part."""
    return tuple(table.items[0][1][0][1])


def _item_urls(items: tuple[Item, ...]) -> tuple[Item, ...]:
    """Recursion bounded by the reader's `_DEPTH`: each level is two open elements."""
    return tuple(
        (tuple(map(_urls, parts)), tuple((k, _item_urls(sub)) for k, sub in subs)) for parts, subs in items
    )


def _urls(tokens: tuple[Token, ...]) -> tuple[Token, ...]:
    """Bare URLs in text as the links compose makes of them: a URL sent as plain text reads as its link."""
    out: list[Token] = []
    for token in tokens:
        if token[0] in _MARKERS:
            out.append((token[0], _urls(token[1])))
            continue
        if token[0] != "text":
            out.append(token)
            continue
        text, pos = token[1], 0
        for m in _URL_RE.finditer(text):
            if url := trim_url(m.group()):
                _add(out, ("text", text[pos : m.start()]))
                out.append(("url", url))
                pos = m.start() + len(url)
        _add(out, ("text", text[pos:]))
    return tuple(out)


def _read(
    content: str, props: dict[str, Any], emojis: dict[str, str], names: dict[str, str] | None = None
) -> tuple[list[Block], list[KeptImage]]:
    entries = json_list(props.get("mentions"))
    mentions = {str(e.get("itemid")): e for e in entries if isinstance(e, dict)}
    reader = _Reader(mentions, emojis, names or {})
    try:
        reader.feed(content)
        return reader.blocks(), reader.images
    except _Refused:
        # In a table, what compose cannot write there is the table's shape (a cell's own reason waits).
        if any(f.kind in ("table", "cell") for f in reader.stack):
            raise _Refused(_TABLE) from None
        raise


def _escape(
    seg: str, wide: bool, line_start: bool, following: str, after_url: bool = False, cell: bool = False
) -> str:
    """`seg` (plain text, no URL, `following` the markdown after it) as composer text: a character
    compose would read as markup gets a backslash; `wide` escapes every one of them, `cell` every `|`."""
    out: list[str] = []
    i, n = 0, len(seg)
    link_end = seg.rfind("](")  # past it a `[` cannot open a link
    while i < n:
        ch = seg[i]
        if (after_url and not i) or seg.endswith(("http://", "https://"), 0, i):
            # A backslash here would extend the URL compose reads (`http://\``): the run stays bare.
            j = i + 1
            while ch == "`" and j < n and seg[j] == "`":
                j += 1
            out.append(seg[i:j])
            i = j
            continue
        if ch in "*_~":
            j = i
            while j < n and seg[j] == ch:
                j += 1
            prev, nxt = seg[i - 1 : i], seg[j : j + 1]
            # Intra-word or space-padded runs never open or close a span: `snake_case`, `a * b`.
            inert = bool(prev and nxt) and (
                (_word(prev) and _word(nxt))
                or (prev.isspace() and nxt.isspace())
                or (ch == "~" and j - i == 1)
            )
            out.append(seg[i:j] if inert and not wide else "".join("\\" + c for c in seg[i:j]))
            i = j
            continue
        # A literal `@Name`: since spec 033 every sender resolves an unpicked one, so it must not read as one.
        at = (
            ch == "@"
            and not _word(seg[i - 1 : i] or " ")
            and (wide or _NAMES_START.match(seg[i + 1 : i + 2] or following[:1] or " ") is not None)
        )
        # `|` in a cell, or wide (table-shaped text composes as a table): plain `a | b` reads better bare.
        if ch == "`" or (ch == "[" and (wide or i < link_end)) or at or (ch == "|" and (wide or cell)):
            out.append("\\" + ch)
        elif ch == "\\":
            j = i
            while j < n and seg[j] == "\\":
                j += 1
            k = j - i
            if (seg[j : j + 1] or following) in ESCAPABLE:
                out.append("\\" * 2 * k)
            elif (
                line_start
                and _indent(seg) >= i
                and _literal(rest := seg[:i] + "\\" + seg[j:] + following) != rest
            ):
                # Before a line-start marker compose strips a lone backslash, and collapses each pair
                # followed by another backslash: two read as one, m >= 3 as m - (m - 1) // 2.
                out.append("\\" * max(2 * k - 1, 2))
            else:  # compose collapses a pair only before an escapable character: the last two stay bare
                out.append("\\" * (2 * max(k - 2, 0) + min(k, 2)))
            i = j
            continue
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _text_md(text: str, wide: bool, line_start: bool, following: str, cell: bool) -> str:
    out: list[str] = []
    pos = 0
    for m in _URL_RE.finditer(text):  # compose reads a bare URL whole, backslashes included
        seg = _escape(text[pos : m.start()], wide, line_start and pos == 0, "h", pos > 0, cell)
        out += (seg, _piped(m.group(), cell))
        pos = m.end()
    out.append(_escape(text[pos:], wide, line_start and pos == 0, following, pos > 0, cell))
    return "".join(out)


_CUTS = "".join(_URL_TRAIL) + "".join(_URL_CLOSERS)


def _bare(href: str, out: list[str], following: str) -> bool:
    """Whether compose reads `href` back whole, no more, from it followed by the markdown in `out` (nearest
    last). Only a run of trailing punctuation can be cut: the first other character settles it."""
    right = ""
    for md in reversed(out):
        right += md
        if right.lstrip(_CUTS):
            break
    else:
        right += following
    m = _URL_RE.match(href + right)
    return m is not None and trim_url(m.group()) == href


def _joined(tokens: tuple[Token, ...]) -> tuple[Token, ...]:
    """A link to its own address back into the text after it where compose would cut it there again: written
    as one plain run, the URL keeps the text right after it unescaped, as compose reads it."""
    out: list[Token] = []
    for n, token in enumerate(tokens):
        prev = out[-1] if out else None
        if token[0] == "text" and prev and prev[0] == "url":
            run = prev[1] + token[1]
            ends = n == len(tokens) - 1
            if (m := _URL_RE.match(run)) and (ends or m.end() < len(run)) and trim_url(m.group()) == prev[1]:
                out.pop()
                _add(out, ("text", run))
                continue
        _add(out, token)
    return tuple(out)


def _piped(raw: str, cell: bool) -> str:
    """Text compose takes raw (code, a link, a URL) as a table cell holds it: `\\|` for `|` (GFM)."""
    return raw.replace("|", "\\|") if cell else raw


def _inline_md(
    tokens: tuple[Token, ...],
    wide: bool,
    italic: str,
    line_start: bool = False,
    following: str = "",
    cell: bool = False,
) -> str:
    """Right to left: a text's last backslash depends on the markdown that follows it. `cell`: in a table
    cell, where every `|` is escaped."""
    markers = {**_MARKERS, "i": italic}
    tokens = _joined(tokens)
    out: list[str] = []
    for n in range(len(tokens) - 1, -1, -1):
        token, after = tokens[n], out[-1][:1] if out else following
        kind = token[0]
        if kind == "text":
            out.append(_text_md(token[1], wide, line_start and n == 0, after, cell))
        elif kind in markers:
            mark = markers[kind]
            # An italic inside an italic takes the other marker, or the inner one would close the outer.
            inner = _ITALICS[_ITALICS.index(italic) - 1] if kind == "i" else italic
            out.append(mark + _inline_md(token[1], wide, inner, following=mark[0], cell=cell) + mark)
        elif kind == "code":
            out.append(f"`{_piped(token[1], cell)}`")
        elif kind == "a":
            out.append(f"[{_piped(token[2], cell)}]({_piped(token[1], cell)})")
        elif kind == "url":
            url = _piped(token[1], cell)
            out.append(url if _bare(url, out, following) else f"[{url}]({url})")
        elif kind == "mention":
            out.append("@everyone" if token[1] else f"@{token[3]}")
        else:
            out.append(f":{token[1]}:")
    return "".join(reversed(out))


def _markdown(blocks: list[Block], wide: bool, italic: str) -> str:
    out: list[str] = []
    prev = ""
    for kind, body in blocks:
        if kind == prev and kind != "line" and kind != "pre":
            out.append("")  # two lists (or quotes) in a row would read as one
        if kind == "line":
            line = _inline_md(body, wide, italic, line_start=True)
            # A leading `- `, `> `, `1. ` would start a block: the backslash keeps the line text.
            cut = _indent(line)
            escaped = line[:cut] + "\\" + line[cut:]
            out.append(escaped if _literal(escaped) != escaped else line)
        elif kind == "blockquote":
            out += (f"> {_inline_md(item, wide, italic)}" for item in body)
        elif kind in ("ul", "ol"):
            _list_md(kind, body, wide, italic, "", out)
        elif kind == "table":
            out += _table_md(body, wide, italic)
        else:
            out.append(f"```\n{body}\n```")
        prev = kind
    return "\n".join(out)


def _list_md(kind: str, items: tuple[Item, ...], wide: bool, italic: str, pad: str, out: list[str]) -> None:
    """Sublists two spaces deeper per level (spec 040); depth bounded by the reader's `_DEPTH`."""
    for n, (parts, subs) in enumerate(items, 1):
        marker = "- " if kind == "ul" else f"{n}. "
        # A line break: `\` ends the line, the next one starts at the item's text.
        text = pad + " " * len(marker)
        lines = [_inline_md(parts[0], wide, italic)]
        for part in parts[1:]:
            line = text + _inline_md(part, wide, italic, line_start=True)
            escaped = text + "\\" + line[len(text) :]  # read as a text line: an item marker stays text
            lines.append(escaped if _literal(escaped) != escaped else line)
        out.append(pad + marker + "\\\n".join(lines))
        for sub_kind, sub in subs:
            _list_md(sub_kind, sub, wide, italic, pad + "  ", out)


def _table_md(sections: tuple[Any, ...], wide: bool, italic: str) -> list[str]:
    """GFM lines, the first row the header; a table compose would write otherwise fails the round trip."""
    rows = [cells for _, section in sections for _, cells in section]

    def line(cells: list[str]) -> str:
        return "| " + " | ".join(cells) + " |"

    def row(cells: tuple[Any, ...]) -> list[str]:
        return [_inline_md(tokens, wide, italic, following=" ", cell=True) for _, _, tokens in cells]

    def body(cells: tuple[Any, ...]) -> str:
        md = row(cells)
        while len(md) > 1 and not md[-1]:
            md.pop()  # compose pads a short row: the row as typed
        return line(md)

    rules = [_ALIGNS[style] for _, style, _ in rows[0]]
    return [line(row(rows[0])), line(rules), *map(body, rows[1:])]


def brace_name(name: str) -> str:
    """`name` as the Who of a kept `{Who|label}` (spec 033), or "" when it cannot be one: blank, or holding
    a `}` (which closes the token) or a line break. Then the label braces itself."""
    return name if name.strip() and "}" not in name and "\n" not in name else ""


def _picks(blocks: list[Block]) -> list[dict[str, Any]]:
    picks: list[dict[str, Any]] = []

    def walk(tokens: tuple[Token, ...]) -> None:
        for token in tokens:
            if token[0] == "mention":
                everyone, mri, typed = token[1:]
                picks.append(
                    {"name": "everyone", "mri": mri, "everyone": True}
                    if everyone
                    else {"name": typed, "mri": mri}
                )
            elif token[0] in _MARKERS:
                walk(token[1])

    def items(body: tuple[Item, ...]) -> None:
        for parts, subs in body:
            for tokens in parts:
                walk(tokens)
            for _, sub in subs:
                items(sub)

    for kind, body in blocks:
        if kind == "line":
            walk(body)
        elif kind == "blockquote":
            for line in body:
                walk(line)
        elif kind == "table":
            for _, section in body:
                for _, cells in section:
                    for _, _, tokens in cells:
                        walk(tokens)
        elif kind != "pre":
            items(body)
    return picks


def _skip(content: str, pos: int) -> int:
    """Past whitespace and the empty paragraphs older Teams clients put before a Reply block."""
    while True:
        while pos < len(content) and content[pos].isspace():
            pos += 1
        if not content.startswith("<p></p>", pos):
            return pos
        pos += len("<p></p>")


def _quotes(content: str) -> tuple[list[Quote], int]:
    """The Reply blocks leading `content`, verbatim, and where its own text starts."""
    quotes: list[Quote] = []
    pos = 0
    while True:
        start = _skip(content, pos)
        if not content.startswith("<blockquote", start):
            break
        head_end = content.find(">", start)
        close = content.find("</blockquote>", head_end)
        if head_end < 0 or close < 0 or _REPLY not in content[start:head_end]:
            break
        pos = close + len("</blockquote>")
        block = content[start:pos]
        key, name, line = _QuoteText.read(block)
        if not _QUOTE_KEY_RE.fullmatch(key):
            raise _Refused(OTHER)
        quotes.append(Quote(block, key, name, line))
    return quotes, pos


class _QuoteText(HTMLParser):
    """A Reply block's author and preview line."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: dict[str, list[str]] = {"mri": [], "preview": []}
        self.into: tuple[str, list[str]] | None = None
        self.key: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.key is None:  # the block's own tag
            self.key = dict(attrs).get("itemid") or ""
        prop = dict(attrs).get("itemprop") or ""
        if prop in self.parts:
            self.into = (tag, self.parts[prop])

    def handle_endtag(self, tag: str) -> None:
        if self.into and self.into[0] == tag:
            self.into = None

    def handle_data(self, data: str) -> None:
        if self.into:
            self.into[1].append(data)

    @classmethod
    def read(cls, block: str) -> tuple[str, str, str]:
        """(quoted message id, author, preview)."""
        parser = cls()
        parser.feed(block)
        parser.close()
        name, line = (" ".join("".join(parser.parts[k]).split()) for k in ("mri", "preview"))
        return parser.key or "", name, line


def decompose(
    message: dict[str, Any], emojis: dict[str, str], names: dict[str, str] | None = None
) -> Editable | str:
    """One of my messages as the editor opens it, or what keeps it from being edited here.

    `emojis`: custom name → AMS object id, as `compose_html` takes it; `names`: MRI → full name, from the
    chat's roster: each person mention comes back as `@{Full Name|label}`, or `@{label|label}` with the
    name unknown (spec 033). Two people still spelled alike (namesakes, no name known) refuse the edit."""
    props = message.get("properties")
    props = props if isinstance(props, dict) else {}
    msgtype, content = str(message.get("messagetype") or ""), str(message.get("content") or "")
    if msgtype == "RichText/Media_Card" or json_list(props.get("cards")):
        return "a card"
    if json_list(props.get("files")):
        return "an attached file"
    if msgtype not in TEXT_TYPES:
        return OTHER
    if msgtype == "Text":
        content = html.escape(content).replace("\n", "<br>")
    if len(content.encode()) > MAX_HTML_BYTES:  # more than Teams takes in a send: not one miniteams wrote
        return "too long"
    try:
        quotes, start = _quotes(content)
        blocks, images = _read(content[start:], props, emojis, names)
        # The page keeps quotes and images by key: two under one key could not be removed one at a time.
        if len({q.key for q in quotes}) < len(quotes):
            return "the same quote twice"
        if len({image.key for image in images}) < len(images):
            return "the same image twice"
        picks = _picks(blocks)
        if _alike(picks):
            return MISREAD
        refused, composed_any = OTHER, False
        for wide in (False, True):
            for italic in _ITALICS:
                text = _markdown(blocks, wide, italic)
                try:
                    composed, composed_props = compose_html(text, picks, emojis, full=True)
                except ValueError as exc:
                    if len(text) > MAX_TEXT:
                        return "too long"
                    refused = str(exc)  # this spelling's (a table row too long), or every one's
                    continue
                if _read(composed, composed_props or {}, emojis, names) == (blocks, []):
                    return Editable(text, _anchor(text, picks), quotes, images)
                composed_any = True
        if not composed_any:
            return refused  # what compose refuses in every spelling (too many mentions)
        # A table no spelling gives back: one GFM cannot write (no header, a short row, a column's styles).
        return _TABLE if any(kind == "table" for kind, _ in blocks) else OTHER
    except _Refused as exc:
        return str(exc)


def _anchor(text: str, picks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each pick anchored at its `@` in `text` (spec 033): the `@`s read, in order, each the next pick's
    when it spells it (an `@` an escape leaves at a run's start, `x\\_@y`, is no mention's)."""
    ats = iter(mention_ats(text))
    try:
        return [{**p, "at": next(at for at in ats if text.startswith("@" + p["name"], at))} for p in picks]
    except StopIteration:
        raise _Refused(OTHER) from None


def _alike(picks: list[dict[str, Any]]) -> bool:
    """Whether two people's mentions are spelled alike (`{Ann|Ann}` twice, no full name known)."""
    people: dict[str, set[str]] = {}
    for pick in picks:
        if not pick.get("everyone"):
            people.setdefault(fold(str(pick["name"])), set()).add(str(pick["mri"]))
    return any(len(mris) > 1 for mris in people.values())
