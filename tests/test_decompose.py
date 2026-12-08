"""Teams message HTML → composer markdown (spec 019 phase 1): round trips, escapes, refusals."""

import html
import json
import random
import re
from typing import Any

import pytest
from test_compose import AC1_HTML, _best_ms

from miniteams import chat_verbs as CV
from miniteams import compose as compose_mod
from miniteams import decompose as D
from miniteams.compose import compose_html, reply_quote
from miniteams.decompose import Editable, decompose
from miniteams.directory import humans
from miniteams.images import Image, images_html
from miniteams.send import MAX_HTML_BYTES

OID = "0-weu-d1-feedc0ffee"
EMOJIS = {"fiesta": OID, "fire": "0-weu-d1-shadowed"}
ANN = {"name": "Ann Lee", "mri": "8:orgid:ann"}
EVERYONE = {"name": "everyone", "mri": "19:grp@thread.v2", "everyone": True}
MENTION = "http://schema.skype.com/Mention"
AMS = "https://eu-api.asm.skype.com/v1/objects/0-weu-d1-aaaa/views/imgo"


def _msg(content: str, msgtype: str = "RichText/Html", **props: Any) -> dict[str, Any]:
    return {"messagetype": msgtype, "content": content, "properties": props}


def _form(content: str, **props: Any) -> Editable:
    form = decompose(_msg(content, **props), EMOJIS)
    assert isinstance(form, Editable), form
    return form


def _round_trip(text: str, picks: list[dict[str, Any]] | None = None) -> Editable:
    """The core invariant: what compose wrote, decompose gives back as text that composes the same."""
    composed = compose_html(text, picks or [], EMOJIS, full=True)
    form = _form(composed[0], **(composed[1] or {}))
    assert compose_html(form.text, form.picks, EMOJIS, full=True) == composed
    return form


def _span(n: int, label: str) -> str:
    return f'<span itemtype="{MENTION}" itemscope itemid="{n}">{label}</span>'


def _mentions(*entries: tuple[str, str]) -> str:
    return json.dumps(
        [{"itemid": n, "mri": mri, "mentionType": kind} for n, (mri, kind) in enumerate(entries)]
    )


# --- round trips: compose → decompose → compose (019-AC4 server half) ---


@pytest.mark.parametrize(
    "text",
    [
        "plain words",
        "**bold**",
        "_italic_",
        "*italic*",
        "~~strike~~",
        "`code <b> & *x*`",
        "[label](https://x.test/a?b=1&c=2)",
        "[wiki](https://w.test/Foo_(bar))",
        "see https://x.test/_a_/*b* end",
        "🔥 and :fire: and 😀",
        "line one\nline two\n\nafter a blank\n",
        "```\ncode <b>\n  indented :fire: **x**\n```\nafter",
        "```\n```",
        "> quoted\n> **bold** quote\n>\nthen text",
        "- a\n- **b**\n* c",
        "1. one\n2. two\n10. ten",
        "- a\n\n- split list",
        "> q1\n\n> q2",
        "- a\n1. b\n> c\n```\nd\n```\ntext",
        "**bold _it_ ~~gone~~** and _x **y**_",
        "**[link](https://x.test)** `c`",
    ],
)
def test_every_element_round_trips(text: str) -> None:
    """019-AC4: bold, italic, strike, code, links, bare URLs, emojis, line breaks, fences, quotes, lists."""
    _round_trip(text)


@pytest.mark.parametrize(
    "text",
    [
        "2*3*4 snake_case_name [draft] a * b a _ b x~y",
        "C:\\path\\to and a \\- b",
        "*",
        "_a_b c",
        "**open and `open and ~~open",
        "- not a list\n* nor this\n> nor a quote\n>\n1. nor a number\n```nor a fence",
        "\\- a literal backslash before a dash",
        "[x](https://not.a/link) [y] (z)",
        "literal \\*stars\\* and \\\\",
        "a~~~b~~",
        "\\\\srv\\share and grep \\*\\.py and ^\\d+$",
        "runs \\\\\\x \\\\\\\\ end \\",
        "a\\\\**b** `c`\\\\_d_",
        "\u0661. a non-ASCII number is text",
    ],
)
def test_literal_text_round_trips(text: str) -> None:
    """019-AC5: characters typed literally survive an edit: what compose left as text stays text."""
    composed = compose_html(text, [], EMOJIS, full=True)
    form = _round_trip(text)
    assert compose_html(form.text, [], EMOJIS, full=True) == composed


def test_only_what_would_be_read_as_markdown_is_escaped() -> None:
    """019-AC5: `snake_case`, `2*3*4`, `[draft]`, `a * b` stay readable; a line that would start a list
    gets one leading backslash."""
    readable = "2*3*4 snake_case [draft] a * b"
    assert _round_trip(readable).text == readable
    assert _round_trip("\\- a\n\\1. b\n\\> c").text == "\\- a\n\\1. b\n\\> c"
    assert _round_trip("\u0661. a").text == "\u0661. a"  # only ASCII digits number an item
    assert _form("<p>*a* [x](https://y.test)</p>").text == "\\*a\\* \\[x](https://y.test)"


def test_mentions_come_back_as_picks_in_text_order() -> None:
    """019-AC4 + 019-AC8: a person and everyone, twice, as the composer's picks; text says `@Name`."""
    form = _round_trip("@Ann Lee and @everyone, again @Ann Lee", [ANN, EVERYONE])
    assert form.text == "@{Ann Lee|Ann Lee} and @everyone, again @{Ann Lee|Ann Lee}"
    braced = {"name": "{Ann Lee|Ann Lee}", "mri": ANN["mri"]}
    # Each anchored at its own `@` (spec 033).
    ats = [form.text.index("@{"), form.text.index("@every"), form.text.rindex("@{")]
    assert form.picks == [{**braced, "at": ats[0]}, {**EVERYONE, "at": ats[1]}, {**braced, "at": ats[2]}]


def test_custom_emoji_round_trips_as_its_shortcode() -> None:
    """019-AC4: a custom emoji the cache knows comes back as `:name:`; a stranger refuses."""
    assert _round_trip("party :fiesta:!").text == "party :fiesta:!"
    teams = (
        f'<img alt=":fiesta:" itemid="fiesta;{OID}" itemtype="http://schema.skype.com/CustomEmoji" src="x">'
    )
    assert _form(teams).text == ":fiesta:"
    for itemid in ("fiesta;0-other", "nope;x", "bad name;x"):
        tag = teams.replace(f"fiesta;{OID}", itemid)
        assert decompose(_msg(tag), EMOJIS) == "a custom emoji miniteams does not know", itemid


# --- what the Teams client writes ---


def test_teams_client_markup_reads_as_its_composer_equivalent() -> None:
    """019-AC4: strong/em/del, paragraphs, the animated emoji, a link whose text is its URL, and a name
    split into two mention spans."""
    emoji = ANIMATED[0]
    content = (
        f"<p>hi <strong>you</strong> <em>x</em> <del>y</del> {emoji}</p>\n"
        '<p><a href="https://x.test">https://x.test</a> <a href="https://y.test">why</a></p>'
        f"<p>{_span(0, 'Ann')} {_span(1, 'Lee')}</p>"
    )
    form = _form(content, mentions=_mentions(("8:orgid:ann", "person"), ("8:orgid:ann", "person")))
    assert form.text == "hi **you** _x_ ~~y~~ 🙂\nhttps://x.test [why](https://y.test)\n@{Ann|Ann} @{Lee|Lee}"
    assert form.picks == [
        {"name": "{Ann|Ann}", "mri": "8:orgid:ann", "at": 60},
        {"name": "{Lee|Lee}", "mri": "8:orgid:ann", "at": 71},
    ]
    assert _form("<pre><code>a\nb</code></pre>").text == "```\na\nb\n```"
    assert _form("<p>&nbsp;</p><div><div>x</div></div>").text == "\xa0\nx"
    assert _form('<div>\r\n<div itemprop="copy-paste-block"><p>pasted</p></div>\r\n</div>').text == "pasted"
    assert decompose(_msg('<div itemprop="other"><p>x</p></div>'), EMOJIS) == D.OTHER


# The animated-emoji wrappers stored Teams messages carry, verbatim in shape (attribute order, values).
ANIMATED = [
    '<span title="Smile" type="(smile)" class="animated-emoticon-50-smile" itemscope="">'
    '<img itemscope="" itemtype="http://schema.skype.com/Emoji" itemid="smile" '
    'src="https://statics.teams.cdn.office.net/evergreen-assets/personal-expressions/v2/assets/'
    'emoticons/smile/default/50_f.png?v=v4" '
    'title="Smile" alt="🙂" style="width:50px;height:50px;"></span>',
    '<span class="animated-emoticon-20-wink" title="(wink)" type="wink">'
    '<img itemscope="" itemtype="http://schema.skype.com/Emoji" itemid="wink" '
    'src="https://statics.teams.cdn.office.net//evergreen-assets/personal-expressions/v2/assets/'
    'emoticons//wink/default/100_f.png?v=v14" '
    'alt="😉" style="width:20px; height:20px"></span>',
]


@pytest.mark.parametrize("wrapper", ANIMATED)
def test_stored_animated_emoji_wrappers_convert(wrapper: str) -> None:
    """019-AC4: every animated emoji the Teams client stores reads as its character."""
    assert _form(f"<p>ok {wrapper} ok</p>").text[3:-3] in ("🙂", "😉")


def test_teams_hyperlinks_become_plain_links() -> None:
    """019-AC4: a Teams `HyperLink` reads as a link (its preview lives in properties, which Teams merges);
    a file link is not one."""
    link = (
        '<a href="https://x.test/a" rel="noreferrer noopener" target="_blank" title="https://x.test/a" '
        'itemtype="http://schema.skype.com/HyperLink" itemid="0-weu-d1-0000">{}</a>'
    )
    assert _form(f"<p>see {link.format('it')}</p>").text == "see [it](https://x.test/a)"
    assert _form(f"<p>{link.format('https://x.test/a')}</p>").text == "https://x.test/a"
    for kind in ("HyperLink/Files", "filesHyperlink", "Hyperlink"):
        files = link.replace("/HyperLink", f"/{kind}").format("it")
        assert decompose(_msg(f"<p>{files}</p>"), EMOJIS) == D.OTHER, kind


def test_a_link_title_may_differ_from_its_url_only_in_case() -> None:
    """019-AC4: Teams writes the title as typed, the href normalised."""
    link = '<a href="https://x.test/a" title="HTTPS://X.TEST/a">x</a>'
    assert _form(f"<p>{link}</p>").text == "[x](https://x.test/a)"


def test_a_no_op_font_size_span_is_transparent() -> None:
    """019-AC4: `font-size:inherit` changes nothing; any other size or colour refuses."""
    assert _form('<p>a <span style="font-size:inherit">b</span></p>').text == "a b"
    for style in ("font-size:x-large", "color:#000", "font-size:inherit; color:red"):
        assert decompose(_msg(f'<p><span style="{style}">b</span></p>'), EMOJIS) == "coloured or styled text"


def test_an_italic_inside_an_italic_takes_the_other_marker() -> None:
    """019-AC4: `<i>a <i>b</i> c</i>` comes back as `_a *b* c_`."""
    assert _form("<p><i>a <i>b</i> c</i></p>").text == "_a *b* c_"


def test_empty_paragraphs_around_reply_blocks_are_skipped() -> None:
    """019-AC6: older Teams replies put `<p></p>` before and after their Reply block."""
    block = reply_quote({"id": "1", "from": "8:orgid:ann", "messagetype": "Text", "content": "q"}, "Ann")
    form = _form(f"<p></p>\r\n{block}\r\n<p></p><p>answer</p>")
    assert (form.text, [q.key for q in form.quotes]) == ("answer", ["1"])
    assert _form(f"{block}<p>text</p><p></p>").text == "text"  # how most Teams replies end


@pytest.mark.parametrize(
    ("content", "text"),
    [
        ("<p>a</p><p></p>", "a"),
        ("<p></p><p>x</p>", "x"),
        ("<p>a</p><p></p><p>b</p>", "a\nb"),
        ("<p>a<br></p><p>b</p>", "a\nb"),
        ("<p>a</p><p><br></p><p>b</p>", "a\n\nb"),
        ("<p>a</p><p>&nbsp;</p><p>b</p>", "a\n\xa0\nb"),
    ],
)
def test_an_empty_paragraph_is_no_line(content: str, text: str) -> None:
    """019-AC4: `<p></p>` (or a paragraph's last `<br>`) renders nothing, so it is no line; a blank line
    Teams shows is `<p><br></p>` or `<p>&nbsp;</p>`, and stays one."""
    assert _form(content).text == text


def test_an_escaped_marker_inside_an_italic() -> None:
    """019-AC4: an italic holding a `*` and a non-inert `_` converts: the escaped one no longer closes."""
    form = _form("<p><i>a*b</i> <i>c_ d</i></p>")
    assert compose_html(form.text, [], EMOJIS, full=True)[0] == "<i>a*b</i> <i>c_ d</i>"


# Typed text the escapes must give back as typed, in both formats: line-start backslashes before a
# marker, a backslash cut from its marker by a URL, escapes next to a URL or an unfinished one.
TYPED = [
    r"\\- x",
    r"\\>",
    r"\\1. z",
    r"\\\- x",
    r"\- x",
    r"\\\\- x",
    r"\\\\\\> deep",
    r"  \- x",
    r"  \\- x",
    "\t\\\\\\- x",
    "x\n   \\1. z",
    r"\>http://#",
    r"\\>http://#",
    "http://`",
    "http:///`",
    "http://``",
    "see https://x.test/`a",
    ">",
    "> ",
    "a\n>\nb",
]


def _typed_round_trips(text: str, full: bool) -> None:
    composed = compose_html(text, [], {}, full=full)
    form = decompose(_msg(composed[0], **(composed[1] or {})), {})
    assert isinstance(form, Editable), (text, form)
    assert compose_html(form.text, [], {}, full=True) == composed, (text, form.text)


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("text", TYPED)
def test_typed_text_comes_back_as_typed(text: str, full: bool) -> None:
    """019-AC5: what the composer wrote from typed text (either format) is never refused nor altered."""
    _typed_round_trips(text, full)


_PIECES = [
    "\\",
    "\\",
    "-",
    ">",
    "1.",
    "*",
    "_",
    "~",
    "`",
    "[",
    "](https://x.test)",
    " ",
    "a",
    "\n",
    "https://h.t/",
    "#",
    "**",
    "~~",
    ":fire:",
]


@pytest.mark.parametrize("seed", range(4))
def test_random_backslash_and_marker_mixes_round_trip(seed: int) -> None:
    """019-AC5: bounded deterministic fuzz of backslashes, markers and URLs, in both formats.

    Lines starting with whitespace are left out: their leading whitespace is dropped (waived)."""
    rng = random.Random(seed)
    for _ in range(400):
        text = "\n".join(
            line.lstrip() for line in "".join(rng.choices(_PIECES, k=rng.randint(1, 12))).split("\n")
        )
        if not text.strip() or re.search(r"(?m)^([-*] |\d{1,9}\. |> ?)\s", text):
            continue
        for full in (False, True):
            _typed_round_trips(text, full)


@pytest.mark.parametrize(
    ("msgtype", "content", "text"),
    [
        ("Text", "a\n  - b", "a\n  \\- b"),
        ("Text", "  1. y", "  \\1. y"),
        ("Text", "x\n\t* y", "x\n\t\\* y"),
        ("RichText/Html", "<p>a<br>  - b</p>", "a\n  \\- b"),
        ("Text", "- y", "\\- y"),
        ("RichText/Html", "<p>\t&gt; </p>", "\t> "),
        ("RichText/Html", "<p>a<br>  &gt; x</p>", "a\n  > x"),
        ("Text", "  > x", "  > x"),
        ("Text", "1. y", "\\1. y"),
    ],
)
def test_an_indented_marker_line_stays_a_line(msgtype: str, content: str, text: str) -> None:
    """040 review: a plain line holding an indented marker edits as an escaped one, not a list."""
    form = decompose(_msg(content, msgtype), {})
    assert isinstance(form, Editable) and form.text == text
    composed = compose_html(form.text, [], {}, full=True)[0]
    assert "<li>" not in composed
    again = decompose(_msg(composed), {})
    assert isinstance(again, Editable) and again.text == text


# --- nested lists (spec 040) ---


@pytest.mark.parametrize(
    ("content", "text"),
    [
        ("<ul><li>a<ul><li>b</li></ul></li><li>c</li></ul>", "- a\n  - b\n- c"),
        ("<ol><li>a<ul><li>b</li></ul></li><li>c</li></ol>", "1. a\n  - b\n2. c"),
        ("<ul><li>a<ul><li>b</li></ul><ol><li>c</li></ol></li><li>d</li></ul>", "- a\n  - b\n  1. c\n- d"),
        (
            "<ol><li>a<ul><li>b<ol><li>c</li><li>d</li></ol></li></ul></li><li>e</li></ol>",
            "1. a\n  - b\n    1. c\n    2. d\n2. e",
        ),
        ("<ul><li><ul><li>b</li></ul></li></ul>", "- \n  - b"),
        (
            "<ul><li>a<ul><li>- b</li><li>1. c</li><li>\\- d</li></ul></li></ul>",
            "- a\n  - - b\n  - 1. c\n  - \\- d",
        ),
        ("<ul><li>a<ul><li>b</li></ul></li></ul><ul><li>c</li></ul>", "- a\n  - b\n\n- c"),
    ],
)
def test_a_nested_list_opens_indented_and_saves_unchanged(content: str, text: str) -> None:
    """040-AC6: sublists come back two spaces deeper per level, under bullets and numbers, kinds mixed;
    saving the text unchanged posts the same HTML."""
    assert _form(content).text == text
    assert compose_html(text, [], EMOJIS, full=True)[0] == content


@pytest.mark.parametrize(
    ("content", "text"),
    [
        (
            "<ul>\r\n<li>Alpha\r\n<ul>\r\n<li>One / TB</li><li>Two</li></ul>\r\n</li>"
            "<li>&nbsp; Beta\r\n<ul>\r\n<li>Three</li></ul>\r\n</li></ul>",
            "- Alpha\n  - One / TB\n  - Two\n- \xa0 Beta\n  - Three",
        ),
        (
            "<ul>\r\n\r\n\r\n<li>Gamma\r\n\r\n<ul>\r\n<li>Four</li></ul>\r\n\r\n</li><li>Delta</li></ul>",
            "- Gamma\n  - Four\n- Delta",
        ),
        ("<ul><li><b>Bold</b> \r\n<ul><li>x</li></ul></li></ul>", "- **Bold**\n  - x"),
    ],
)
def test_teams_nested_list_layout_round_trips(content: str, text: str) -> None:
    """040-AC7: Teams' `\\r\\n` layout around a sublist is no text (no trailing space in the item); its
    `&nbsp;` is, as in a flat item; the text composes back to the same blocks."""
    form = _form(content)
    assert form.text == text
    assert D._read(compose_html(text, [], EMOJIS, full=True)[0], {}, EMOJIS) == D._read(content, {}, EMOJIS)


def test_mentions_in_nested_items_come_back_in_text_order() -> None:
    """040-AC6 + spec 033: picks follow the text through sublists, each anchored at its own `@`."""
    form = _round_trip(
        "- @Ann Lee\n  - @everyone\n    - @Ann Lee again\n- @everyone", [ANN, EVERYONE, ANN, EVERYONE]
    )
    assert form.text == ("- @{Ann Lee|Ann Lee}\n  - @everyone\n    - @{Ann Lee|Ann Lee} again\n- @everyone")
    ats = [m.start() for m in re.finditer("@", form.text)]
    assert [p["at"] for p in form.picks] == ats
    assert [p.get("everyone", False) for p in form.picks] == [False, True, False, True]


@pytest.mark.parametrize("text", ["- a\n  - b\n- c", "1. a\n   - b\n2. c", "- a\n  - b\n    - c\n- d"])
def test_composed_nested_lists_round_trip(text: str) -> None:
    """040-AC6: what compose writes from an indented list, the edit flow reads back."""
    _round_trip(text)


@pytest.mark.parametrize(
    ("content", "text"),
    [
        ("<ul><li>a<br>b</li><li>c</li></ul>", "- a\\\n  b\n- c"),
        ("<ul>\r\n<li>a<br>\r\nb<br>\r\nc</li>\r\n</ul>", "- a\\\n  b\\\n  c"),  # Teams' layout
        ("<ul><li>a<ul><li>b<br>c</li></ul></li></ul>", "- a\n  - b\\\n    c"),
        ("<ol><li>a</li><li>b<br>c</li></ol>", "1. a\n2. b\\\n   c"),
        ("<ul><li>a<br>- b<br>1. c<br>&gt; d</li></ul>", "- a\\\n  \\- b\\\n  \\1. c\\\n  > d"),
        ("<ul><li>a<br><br>b</li></ul>", "- a\\\n  \\\n  b"),
        ("<ul><li><br>b</li></ul>", "- \\\n  b"),
        ("<ul><li>a\\<br>b</li></ul>", "- a\\\\\n  b"),  # a literal trailing backslash, then the break
        ("<ul><li>a\\</li><li>b</li></ul>", "- a\\\n- b"),  # no break line after it: stays literal
        ("<ul><li>a <b>b</b><br><b>c</b> x</li></ul>", "- a **b**\\\n  **c** x"),
    ],
)
def test_a_line_broken_item_opens_and_saves_unchanged(content: str, text: str) -> None:
    """040-AC17: `<br>` in an item opens as `\\` and a line indented to the item's text, nested items alike;
    saving the text unchanged posts the same HTML (Teams' layout whitespace aside)."""
    assert _form(content).text == text
    assert D._read(compose_html(text, [], EMOJIS, full=True)[0], {}, EMOJIS) == D._read(content, {}, EMOJIS)


@pytest.mark.parametrize(
    "content",
    [
        "<ul><li>a<br></li></ul>",  # nothing after the break
        "<ul><li>a<br>\r\n</li></ul>",
        "<ul><li>a<br><ul><li>b</li></ul></li></ul>",  # a break before a sublist
    ],
)
def test_a_break_compose_cannot_write_is_still_refused(content: str) -> None:
    """040-AC17: an item's text cannot end with an empty line."""
    assert decompose(_msg(content), EMOJIS) == D.OTHER


@pytest.mark.parametrize(
    "text", ["- a\\\n  b\n- c", "- a\n  - b\\\n    c\\\n    d\n- e", "1. a\\\n   @Ann Lee", "- \\\n  b"]
)
def test_composed_line_breaks_round_trip(text: str) -> None:
    """040-AC16 / AC17: what compose writes from a line-broken item, the edit flow reads back."""
    _round_trip(text, [ANN] if "@" in text else None)


def test_a_large_nested_list_converts_in_linear_time() -> None:
    """040: 4x the items must not take ~16x the time; the deepest accepted nesting still opens."""

    def run(n: int) -> None:
        assert isinstance(_form("<ul>" + "<li>x<ul><li>y</li></ul></li>" * n + "</ul>"), Editable)

    assert _best_ms(lambda: run(800)) / max(_best_ms(lambda: run(200)), 0.05) < 8
    deep = "<ul>" + "<li>x<ul>" * 14 + "<li>y</li>" + "</ul></li>" * 14 + "</ul>"
    assert _form(deep).text.endswith("\n" + "  " * 14 + "- y")


def test_a_text_message_is_its_own_lines() -> None:
    """019-AC4: a `Text` message (no HTML) converts its lines, markup characters escaped."""
    form = decompose({"messagetype": "Text", "content": "a <b> *x*\n- y"}, {})
    assert isinstance(form, Editable)
    assert form.text == "a <b> \\*x\\*\n\\- y"


def test_reply_quotes_and_trailing_images_are_split_off_verbatim() -> None:
    """019-AC6 + 019-AC7 (server half): leading Reply blocks and the images after the text, in order,
    with what the page shows of them; the HTML stays on the server."""
    first = reply_quote(
        {"id": "1", "from": "8:orgid:ann", "messagetype": "RichText/Html", "content": "<p>q &lt;1&gt;</p>"},
        "Ann <Lee>",
    )
    second = reply_quote(
        {"id": "2", "from": "8:orgid:bo", "messagetype": "RichText/Html", "content": "<p>q2</p>"}, "Bo"
    )
    pictures = images_html(
        "gw.test", [("0-weu-d1-aaaa", Image("png", 3, 2)), ("0-weu-d1-bbbb", Image("gif", 5, 4))]
    )
    form = _form(f"{first}\n{second}<p>answer <b>here</b></p>{pictures}")
    assert form.text == "answer **here**"
    assert form.quotes == [D.Quote(first, "1", "Ann <Lee>", "q <1>"), D.Quote(second, "2", "Bo", "q2")]
    tags = pictures.removeprefix("<p>").removesuffix("</p>").replace("><", ">\0<").split("\0")
    assert [image.html for image in form.images] == tags
    assert [(image.key, image.src, image.alt) for image in form.images] == [
        ("0-weu-d1-aaaa", "https://gw.test/v1/objects/0-weu-d1-aaaa/views/imgo", "image"),
        ("0-weu-d1-bbbb", "https://gw.test/v1/objects/0-weu-d1-bbbb/views/imgpsh_mobile_save_anim", "image"),
    ]
    assert _form(pictures).text == ""  # images alone, as miniteams sends them
    # A `> ` quote of my own is text, not a Reply block.
    assert _form("<blockquote>mine</blockquote>x").text == "> mine\nx"


# --- refusals (019-AC9 server half) ---


@pytest.mark.parametrize(
    ("content", "props", "reason"),
    [
        ("<table><tr><td>x</td></tr></table>", {}, "a table"),
        ("<h2>title</h2>", {}, "a heading"),
        # 040-AC8: what compose cannot write around a sublist.
        ("<ul><li>a<ul><li>b</li></ul>tail</li></ul>", {}, "a nested list"),
        ("<ul><li>a<ul><li>b</li></ul><br></li></ul>", {}, "a nested list"),
        ("<ul><li>a<ul><li>b</li></ul><p>x</p></li></ul>", {}, "a nested list"),
        ("<ul><li>a<ul><li>b</li></ul>\r\n<b>x</b></li></ul>", {}, "a nested list"),
        ("<ul><ul><li>b</li></ul></ul>", {}, "a nested list"),
        ("<ul><li><b>a<ul><li>b</li></ul></b></li></ul>", {}, "a nested list"),
        ("<ul><li>a<blockquote>q</blockquote></li></ul>", {}, D.OTHER),
        ("<ul><li>a<pre>q</pre></li></ul>", {}, D.OTHER),
        ("<ul><li>a<ul><li>b</li></ul><ul><li>c</li></ul></li></ul>", {}, D.OTHER),  # one list on save
        ("<ul>" + "<li>x<ul>" * 16 + "<li>y</li>" + "</ul></li>" * 16 + "</ul>", {}, "a nested list"),
        # 16 levels open, but not one more element in the deepest item: the depth is still what refuses it.
        ("<ul>" + "<li>x<ul>" * 15 + "<li><b>y</b></li>" + "</ul></li>" * 15 + "</ul>", {}, "a nested list"),
        # Formatting in the deepest item counts toward the cap: 15 levels plus three marks are past it.
        (
            "<ul>" + "<li>x<ul>" * 14 + "<li><b><i><s>y</s></i></b></li>" + "</ul></li>" * 14 + "</ul>",
            {},
            "a nested list",
        ),
        # A wrapper blocks the list at any depth: the wrapper is the reason, not the depth.
        (
            "<div>" + "<ul>" + "<li>x<ul>" * 16 + "<li>y</li>" + "</ul></li>" * 16 + "</ul>" + "</div>",
            {},
            D.OTHER,
        ),
        ("<p><u>x</u></p>", {}, "underline"),
        ('<p><span style="color:red">x</span></p>', {}, "coloured or styled text"),
        ('<p><font color="red">x</font></p>', {}, "coloured or styled text"),
        ('<p><b style="color:red">x</b></p>', {}, "coloured or styled text"),
        ("<p>x</p>", {"cards": '[{"contentType": "x"}]'}, "a card"),
        ("<p>x</p>", {"files": '[{"fileName": "a.pdf"}]'}, "an attached file"),
        (f'<p>a <img itemtype="http://schema.skype.com/AMSImage" src="{AMS}"> b</p>', {}, D.IMAGE_IN_TEXT),
        (
            f'<p><img itemtype="http://schema.skype.com/AMSImage" src="{AMS}"></p><p>after</p>',
            {},
            D.IMAGE_IN_TEXT,
        ),
        (f'<p><b><img itemtype="http://schema.skype.com/AMSImage" src="{AMS}"></b></p>', {}, D.IMAGE_IN_TEXT),
        ('<p>x <img src="https://x.test/a.png"></p>', {}, D.IMAGE_IN_TEXT),
        ('<p><img itemtype="http://schema.skype.com/AMSImage" src="https://x.test/a.png"></p>', {}, D.OTHER),
        (
            f'<p>after text <img itemtype="http://schema.skype.com/AMSImage" src="{AMS}"></p>',
            {},
            D.IMAGE_IN_TEXT,
        ),
        (f"<p>{_span(0, 'Team')}</p>", {"mentions": _mentions(("t", "tag"))}, "a tag or team mention"),
        (f"<p>{_span(0, 'All')}</p>", {"mentions": _mentions(("t", "channel"))}, "a tag or team mention"),
        (f"<p>{_span(3, 'Ghost')}</p>", {}, D.OTHER),
        ('<blockquote itemtype="http://schema.skype.com/Forward">x</blockquote>', {}, "a forwarded message"),
        ("<hr>", {}, D.OTHER),
        ("<script>x</script>", {}, D.OTHER),
        ("<p><b>misnested</p></b>", {}, D.OTHER),
        # Markup carrying meaning compose cannot write (M2): unknown itemtypes, extra attributes.
        ('<p>a <span itemtype="http://schema.skype.com/Foo" itemid="1">z</span></p>', {}, D.OTHER),
        ('<p>a <span title="x" class="y">b</span></p>', {}, D.OTHER),
        ('<p><emoji alt="x">inner</emoji></p>', {}, D.OTHER),
        ('<p><emoji alt="x" data-k="1"></emoji></p>', {}, D.OTHER),
        ('<p><span class="animated-emoticon-50-x">text</span></p>', {}, D.OTHER),
        (
            '<p><span class="animated-emoticon-50-x" data-k="1">'
            '<img itemtype="http://schema.skype.com/Emoji" alt="🙂"></span></p>',
            {},
            D.OTHER,
        ),
        ('<p><img itemtype="http://schema.skype.com/Emoji" alt="🙂" onclick="x"></p>', {}, D.OTHER),
        ('<p><a href="https://x.test" title="elsewhere">x</a></p>', {}, D.OTHER),
        ('<p><a href="https://x.test" class="k">x</a></p>', {}, D.OTHER),
        ('<p><b class="k">x</b></p>', {}, D.OTHER),
        ('<p dir="rtl">x</p>', {}, D.OTHER),
        ("<pre class='language-py'><code>a</code></pre>", {}, D.OTHER),
        ('<blockquote itemtype="http://schema.skype.com/Foo">x</blockquote>', {}, D.OTHER),
        (f"<p>first</p>{reply_quote({'id': '1', 'from': 'x'}, 'Bo')}", {}, D.OTHER),
        (
            '<blockquote itemscope itemtype="http://schema.skype.com/Reply" itemid="x1">q</blockquote>',
            {},
            D.OTHER,
        ),
        (
            f'<p><span itemtype="{MENTION}" itemscope itemid="0" title="t">Ann</span></p>',
            {"mentions": _mentions(("8:orgid:ann", "person"))},
            D.OTHER,
        ),
        ("<p><b>unclosed</p>", {}, D.OTHER),
        ('<a href="javascript:x">j</a>', {}, D.OTHER),
        ('<a href="https://x.test"><b>formatted label</b></a>', {}, D.OTHER),
        ("<i>x</i>y", {}, D.OTHER),  # compose cannot close an italic before a letter
        ("<p>:fire: typed in Teams</p>", {}, D.OTHER),  # would expand on save
        ("<b>" * 40 + "x" + "</b>" * 40, {}, D.OTHER),
    ],
)
def test_what_compose_cannot_write_is_refused_with_its_reason(
    content: str, props: dict[str, Any], reason: str
) -> None:
    """019-AC9: a table, a heading, a nested list, underline, colour, a card, an image inside the text,
    a tag mention, or anything else compose cannot write back: refused, naming what blocks it."""
    assert decompose(_msg(content, **props), EMOJIS) == reason


def test_the_same_quote_or_image_twice_is_refused() -> None:
    """019-AC6 + 019-AC7: the page keeps quotes and images by key; two under one key could not be removed one
    at a time, so such a message is not editable here."""
    quote = reply_quote(
        {"id": "1", "from": "8:orgid:ann", "messagetype": "RichText/Html", "content": "<p>q</p>"}, "Ann"
    )
    other = reply_quote(
        {"id": "2", "from": "8:orgid:ann", "messagetype": "RichText/Html", "content": "<p>q</p>"}, "Ann"
    )
    image = Image("png", 3, 2)
    assert decompose(_msg(f"{quote}{quote}<p>x</p>"), EMOJIS) == "the same quote twice"
    twice = images_html("gw.test", [("0-weu-d1-aaaa", image), ("0-weu-d1-aaaa", image)])
    assert decompose(_msg(f"<p>x</p>{twice}"), EMOJIS) == "the same image twice"
    distinct = images_html("gw.test", [("0-weu-d1-aaaa", image), ("0-weu-d1-bbbb", image)])
    assert isinstance(decompose(_msg(f"{quote}{other}<p>x</p>{distinct}"), EMOJIS), Editable)


@pytest.mark.parametrize("msgtype", ["RichText/Media_Card", "RichText/Media_GenericFile", "Event/Call"])
def test_non_text_messages_are_refused(msgtype: str) -> None:
    """019-AC9: only text messages convert."""
    assert isinstance(decompose(_msg("<p>x</p>", msgtype), EMOJIS), str)


def test_a_literal_mention_name_is_escaped_rather_than_mentioning() -> None:
    """029-AC6: plain `@Ann Lee` next to a real mention of Ann comes back as `\\@Ann Lee`, so a save keeps
    it text; a `\\` before `@` stays one backslash."""
    content = f"<p>{_span(0, 'Ann Lee')} and @Ann Lee, a\\@b</p>"
    form = _form(content, mentions=_mentions(("8:orgid:ann", "person")))
    assert form.text == "@{Ann Lee|Ann Lee} and \\@Ann Lee, a\\\\\\@b"
    assert compose_html(form.text, form.picks, EMOJIS, full=True)[0] == content[3:-4].replace(
        "itemscope ", 'itemscope="" '
    )
    # 033: every sender resolves an unpicked `@team`: kept text only escaped.
    assert _form("<p>mail a@b.com or @team, @ 5</p>").text == "mail a@b.com or \\@team, @ 5"


def test_a_text_that_needs_every_escape_still_converts() -> None:
    """019-AC5: when the readable escaping misreads a boundary, every markup character gets one."""
    form = _form("<p>a~<s>b</s> [<a href='https://x.test'>x</a></p>")
    assert form.text == "a\\~~~b~~ \\[[x](https://x.test)"


def test_accepted_attributes_still_convert() -> None:
    """019-AC4: what Teams and compose write around emojis, mentions and links is not refused."""
    emoji = '<emoji id="cool" alt="😎" title="Cool"></emoji>'
    link = '<a href="https://x.test" rel="noopener" target="_blank" title="https://x.test">go</a>'
    assert _form(f"<p>{emoji} {link}</p>").text == "😎 [go](https://x.test)"


def test_an_italic_an_underscore_cannot_close_uses_stars() -> None:
    """019-AC4: `<i>snake_case</i>` comes back as `*snake_case*` before any wide escaping."""
    assert _form("<p><i>snake_case</i> and _x_</p>").text == "*snake_case* and \\_x\\_"
    assert _round_trip("*snake_case*").text == "*snake_case*"


def test_a_backslash_converts_as_compose_reads_it() -> None:
    """019-AC5: a lone backslash or a pair before ordinary text stays bare; before markup it doubles."""
    assert _form("<p>\\\\srv\\share a\\<b>b</b> \\\\\\x</p>").text == "\\\\srv\\share a\\\\**b** \\\\\\\\x"


def test_the_size_cap_is_teams_send_limit() -> None:
    """A copy over the 28 KB Teams takes in a send is not one compose wrote: refused before parsing."""
    at_cap = "<p>" + "x" * (MAX_HTML_BYTES - 7) + "</p>"
    assert _form(at_cap).text == "x" * (MAX_HTML_BYTES - 7)
    assert decompose(_msg(at_cap.replace("x", "é", 1)), EMOJIS) == "too long"  # bytes, not characters


def test_long_bracket_runs_convert_in_linear_time() -> None:
    """4x a hostile text must not take ~16x the time (quadratic); linear is ~4."""

    def run(n: int) -> None:
        decompose(_msg("<p>" + "[" * n + "](" + "</p>"), {})

    assert _best_ms(lambda: run(28_000)) / max(_best_ms(lambda: run(7_000)), 0.05) < 8


# --- bare URLs as links (spec 028) ---


@pytest.mark.parametrize(
    "text",
    [
        "voici https://test.com/.",
        *(f"https://test.com/a{tail} b" for tail in ".,:;!?*_~)]}…–—«»‹›“”‘’"),
        "(voir https://test.com/a).",
        "see https://fr.wikipedia.org/wiki/Foo_(bar)) and https://x.test/a**",
        "**see https://test.com/a**.",
        "https://test.com/a\\_b_ and `https://c.test/`",
        "see https://en.wikipedia.org/wiki/Hitchhiker's_Guide.",
        "'quoted https://x.test/a'",
    ],
)
def test_a_bare_url_link_edits_back_to_the_text_typed(text: str) -> None:
    """028-AC3: an edit opens on the bare URL and its punctuation; saved unchanged, it posts the same HTML."""
    composed = compose_html(text, [], EMOJIS, full=True)[0]
    assert "<a href=" in composed
    assert _round_trip(text).text == text


@pytest.mark.parametrize("url", ["https://x.test/a.", "https://x.test/a?", "https://x.test/a_*"])
def test_a_link_to_its_own_address_with_trailing_punctuation_keeps_its_href(url: str) -> None:
    """028-AC3: a received link whose address ends in punctuation cannot be a bare URL: the cut would
    change its target."""
    form = _form(f'<p><a href="{url}">{url}</a></p>')
    assert form.text == f"[{url}]({url})"
    assert compose_html(form.text, [], EMOJIS, full=True)[0] == f'<a href="{url}">{url}</a>'


def test_a_link_to_its_own_address_ending_in_an_unopened_bracket_is_refused() -> None:
    """028-AC3: no markdown writes it back (`[x](…a))` ends at the first `)`): refused, not cut."""
    assert decompose(_msg('<p><a href="https://x.test/a)">https://x.test/a)</a></p>'), EMOJIS) == D.OTHER


@pytest.mark.parametrize(
    ("content", "editable"),
    [
        ('<a href="https://x.com">https://x.com</a>\'s docs', True),
        ('<a href="https://x.com/a b">https://x.com/a b</a>', False),
        ('<a href="https://x.com/a">https://x.com/a</a>(b)', True),
        ('<a href="https://x.com/a">https://x.com/a</a>b', True),
        ('<a href="https://x.com/a">https://x.com/a</a><a href="https://y.com">https://y.com</a>', True),
    ],
)
def test_a_self_titled_link_keeps_its_href_whatever_follows_it(content: str, editable: bool) -> None:
    """028-AC3: the text after a link to its own address never joins it on save; what no markdown writes
    back is refused, never altered."""
    form = decompose(_msg(f"<p>{content}</p>"), EMOJIS)
    assert isinstance(form, Editable) == editable, form
    if isinstance(form, Editable):
        composed = compose_html(form.text, form.picks, EMOJIS, full=True)[0]
        href = re.compile(r'href="([^"]*)"')
        assert href.findall(composed) == href.findall(content)
        assert D._read(composed, {}, EMOJIS) == D._read(f"<p>{content}</p>", {}, EMOJIS)


@pytest.mark.parametrize(
    "text", ["voir https://test.com/a et https://test.com/b.", "https://x.com's docs", "(https://x.com/a)"]
)
def test_a_url_sent_as_plain_text_stays_editable(text: str) -> None:
    """028-AC3: a message sent before links were written (plain-text URLs) still opens in the editor."""
    form = _form(f"<p>{html.escape(text)}</p>")
    assert form.text == text


@pytest.mark.parametrize(("html_", "md"), [("a@b.com", "a@b.com"), ("x_@y", "x\\_@y"), ("é@z", "é@z")])
def test_escape_everything_leaves_an_email_alone(html_: str, md: str) -> None:
    """029-AC6: in the escape-everything mode an `@` inside a word (an email) gets no backslash."""
    form = _form(f"<p>a~<s>b</s> [<a href='https://x.test'>x</a> {html_}</p>")
    assert form.text == f"a\\~~~b~~ \\[[x](https://x.test) {md}"


# --- every kept person mention comes back braced (spec 033, user decision) ---

ROSTER_033 = [
    {"mri": "8:orgid:me", "name": "Me Self"},
    {"mri": "8:orgid:ann", "name": "Ann Lee"},
    {"mri": "8:orgid:moore", "name": "Ann Moore"},
    {"mri": "8:orgid:leebob", "name": "Lee Bob"},
    {"mri": "8:orgid:john", "name": "John Doe | Sales"},
]
NAMES_033 = {m["mri"]: m["name"] for m in ROSTER_033}


def _saved(text: str, picks: list[dict[str, Any]], roster: list[dict[str, Any]] = ROSTER_033) -> list[Any]:
    """What a save resolves for `text` with the editor's picks given back unchanged, as chat_verbs does:
    each the copy's own (kept), anchored at its `@`, read on `roster`."""
    names = humans(roster)
    kept = CV._kept(tuple(picks), picks, names)
    anchored = CV._anchored_picks("19:grp@thread.v2", names, picks, kept)
    assert not isinstance(anchored, str), anchored
    return compose_mod.resolve_mentions(text, roster, "19:grp@thread.v2", "8:orgid:me", picks=anchored)


def _save(text: str, picks: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """The (MRI, label) a save sends for `text` and its picks, on the roster above."""
    return [(p["mri"], p["label"]) for p in _saved(text, picks)]


def _labelled(*spans: tuple[str, str, str]) -> dict[str, Any]:
    """A message of mentions (mri, label) each followed by text."""
    content = (
        "<p>" + "".join(f"{_span(n, label)}{after}" for n, (_, label, after) in enumerate(spans)) + "</p>"
    )
    return _msg(content, mentions=_mentions(*((mri, "person") for mri, _, _ in spans)))


@pytest.mark.parametrize(
    ("label", "typed"),
    [
        ("Lee", "{Ann Lee|Lee}"),
        ("Ann", "{Ann Lee|Ann}"),
        ("Ann Lee", "{Ann Lee|Ann Lee}"),
        ("the boss", "{Ann Lee|the boss}"),
        ("lee", "{Ann Lee|lee}"),
        ("Ann Lee Jr", "{Ann Lee|Ann Lee Jr}"),
        ("{x", "{Ann Lee|{x}"),  # a label opening a brace a `{…}` can hold
    ],
)
def test_a_person_always_comes_back_braced_with_the_full_name(label: str, typed: str) -> None:
    """033-AC8: `@{Full Name|label}` whatever the label: one spelling for one person, which no name read on
    save can extend; the text and picks compose back to the same span and entry."""
    form = decompose(_labelled(("8:orgid:ann", label, " hi")), {}, NAMES_033)
    assert isinstance(form, Editable), form
    assert (form.text, form.picks) == (f"@{typed} hi", [{"name": typed, "mri": "8:orgid:ann", "at": 0}])
    assert _save(form.text, form.picks) == [("8:orgid:ann", label)]


@pytest.mark.parametrize("names", [{}, {"8:orgid:ann": "  "}])
def test_with_the_name_unknown_the_label_braces_itself(names: dict[str, str]) -> None:
    """033 user decision: no name known (no roster, or they left): `@{label|label}`, read by its kept pick
    only, so a save, the roster back or not, keeps the same person."""
    form = decompose(_labelled(("8:orgid:ann", "the boss", " hi")), {}, names)
    assert isinstance(form, Editable), form
    assert (form.text, form.picks) == (
        "@{the boss|the boss} hi",
        [{"name": "{the boss|the boss}", "mri": "8:orgid:ann", "at": 0}],
    )


def test_a_name_holding_a_bar_comes_back_whole() -> None:
    """033-AC8: `John Doe | Sales` labelled `boss` → `@{John Doe | Sales|boss}`, the last `|` splitting."""
    composed = compose_html("@x", [{"name": "x", "mri": "8:orgid:john", "label": "boss"}], {}, full=True)
    form = decompose(_msg(composed[0], **(composed[1] or {})), {}, NAMES_033)
    assert isinstance(form, Editable) and form.text == "@{John Doe | Sales|boss}"
    assert compose_html(form.text, form.picks, {}, full=True) == composed


@pytest.mark.parametrize(
    "label", ["snake_case", "a * b", "the *boss*", "a~b", "a`b", "[x]", "[x](https://y.test)", "a\\b"]
)
def test_a_label_with_markup_comes_back_braced_and_raw(label: str) -> None:
    """033 user decision: a `{Who|label}` is read raw, so a Teams label holding markup characters comes back
    braced as typed, and the save sends the same mention under the same label."""
    form = decompose(_labelled(("8:orgid:ann", label, " hi")), {}, NAMES_033)
    assert isinstance(form, Editable), form
    assert form.text == f"@{{Ann Lee|{label}}} hi"
    assert _save(form.text, form.picks) == [("8:orgid:ann", label)]


@pytest.mark.parametrize("label", ["a|b", "a}b", "{a*b}", "{x}"])
def test_a_label_no_brace_can_hold_is_not_offered(label: str) -> None:
    """033 user decision: a label holding `|` or `}` cannot sit in a `{Who|label}`; bare, it could be read as
    someone else on save, so the message is not offered for editing, and the reason says why."""
    assert decompose(_labelled(("8:orgid:ann", label, " hi")), {}, NAMES_033) == D.MISREAD


@pytest.mark.parametrize("full", ["Ann } Lee", "Ann\nLee"])
def test_a_full_name_no_brace_can_hold_braces_the_label_on_itself(full: str) -> None:
    """033 review: a roster name holding `}` or a line break cannot be Who: `@{label|label}` instead."""
    form = decompose(_labelled(("8:orgid:ann", "Ann", " hi")), {}, {"8:orgid:ann": full})
    assert isinstance(form, Editable) and form.text == "@{Ann|Ann} hi"


@pytest.mark.parametrize("plain", ["@Ann", "@home", "@{x}", "@{Ann Lee|x}", "(@Ann)"])
def test_a_plain_at_comes_back_escaped(plain: str) -> None:
    """033: every sender resolves an unpicked `@form`: plain text that would read as one comes back with
    `\\@`, the real mention braced, and the save sends the same message."""
    picks = [{"name": "x", "mri": "8:orgid:ann", "label": "Lee"}]
    composed = compose_html(f"{plain} and @x", picks, {}, full=True)
    form = decompose(_msg(composed[0], **(composed[1] or {})), {}, NAMES_033)
    assert isinstance(form, Editable), form
    assert form.text == plain.replace("@", "\\@") + " and @{Ann Lee|Lee}"
    assert compose_html(form.text, _saved(form.text, form.picks), {}, full=True) == composed


@pytest.mark.parametrize(
    ("spans", "text"),
    [
        (
            [
                ("8:orgid:moore", "Ann", " Lee and "),
                ("8:orgid:ann", "Lee", " and "),
                ("8:orgid:moore", "Moore", ""),
            ],
            "@{Ann Moore|Ann} Lee and @{Ann Lee|Lee} and @{Ann Moore|Moore}",
        ),
        (
            [
                ("8:orgid:ann", "Ann Lee", ", "),
                ("8:orgid:ann", "Lee", " Bob, "),
                ("8:orgid:moore", "Ann", ""),
            ],
            "@{Ann Lee|Ann Lee}, @{Ann Lee|Lee} Bob, @{Ann Moore|Ann}",
        ),
        ([("8:orgid:moore", "Ann", " Lee")], "@{Ann Moore|Ann} Lee"),  # `@Ann Lee` would be Ann Lee
        ([("8:orgid:ann", "Lee", " Bob")], "@{Ann Lee|Lee} Bob"),  # `@Lee Bob` would be Lee Bob
    ],
)
def test_a_save_reads_every_braced_mention_as_its_own_person(
    spans: list[tuple[str, str, str]], text: str
) -> None:
    """033 review regression: whatever follows a label (a surname, another member's name), the braced
    mention is read on save as the copy's own person, under its own label."""
    form = decompose(_labelled(*spans), {}, NAMES_033)
    assert isinstance(form, Editable), form
    assert form.text == text
    assert _save(form.text, form.picks) == [(mri, label) for mri, label, _ in spans]


@pytest.mark.parametrize("roster", [[], ROSTER_033])
def test_with_no_roster_a_label_and_a_surname_stay_the_same_person(roster: list[dict[str, str]]) -> None:
    """033 user decision regression: `Ann` (Ann Moore) then ` Lee`, opened with no roster: `@{Ann|Ann} Lee`;
    saved with or without the roster, still Ann Moore."""
    form = decompose(_labelled(("8:orgid:moore", "Ann", " Lee")), {}, {})
    assert isinstance(form, Editable) and form.text == "@{Ann|Ann} Lee"
    assert [(p["mri"], p["label"]) for p in _saved(form.text, form.picks, roster)] == [
        ("8:orgid:moore", "Ann")
    ]


@pytest.mark.parametrize(
    ("names", "mris", "want"),
    [
        (NAMES_033, ("8:orgid:ann", "8:orgid:moore"), "@{Ann Lee|Ann} and @{Ann Moore|Ann}"),
        ({"8:orgid:ann": "Ann Lee"}, ("8:orgid:ann", "8:orgid:moore"), "@{Ann Lee|Ann} and @{Ann|Ann}"),
        ({}, ("8:orgid:ann", "8:orgid:moore"), D.MISREAD),
        ({"8:orgid:moore": "  "}, ("8:orgid:ann", "8:orgid:moore"), D.MISREAD),
        (NAMES_033, ("8:orgid:ann", "8:orgid:ann"), "@{Ann Lee|Ann} and @{Ann Lee|Ann}"),  # one person twice
    ],
)
def test_namesakes_come_back_told_apart_or_not_at_all(
    names: dict[str, str], mris: tuple[str, str], want: str
) -> None:
    """033 review: namesakes both `Ann` come back with their full names; spelled alike still (no name known
    for either), the message is not offered for editing."""
    form = decompose(_labelled((mris[0], "Ann", " and "), (mris[1], "Ann", "")), {}, names)
    assert (form.text if isinstance(form, Editable) else form) == want


@pytest.mark.parametrize(
    ("tag", "label", "md"),
    [("b", "b**", "**"), ("i", "a*_", "_"), ("s", "x~~", "~~"), ("b", "**", "**"), ("i", "a* b", "_")],
)
def test_a_span_around_a_label_holding_its_marker_round_trips(tag: str, label: str, md: str) -> None:
    """033 review: `<b>x @{…|b**}</b>` and the like are editable: the span closes after the token, and the
    text composes back to the same message."""
    content = f"<p><{tag}>x {_span(0, label)}</{tag}></p>"
    form = decompose(_msg(content, mentions=_mentions(("8:orgid:ann", "person"))), {}, NAMES_033)
    assert isinstance(form, Editable), form
    assert form.text == f"{md}x @{{Ann Lee|{label}}}{md}"
    assert compose_html(form.text, form.picks, {}, full=True)[0] == content[3:-4].replace(
        "itemscope ", 'itemscope="" '
    )


# --- table-shaped text (spec 046) -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "text", "html_"),
    [
        (  # composed bare it is a table: the pipes come back escaped
            "<p>a | b<br>--- | ---<br>1 | 2</p>",
            "a \\| b\n--- \\| ---\n1 \\| 2",
            "a | b<br>--- | ---<br>1 | 2",
        ),
        (  # composed bare its row is too long: refused by compose, not "too long"
            "<p>a|b<br>-|-<br>1|2|3</p>",
            "a\\|b\n-\\|-\n1\\|2\\|3",
            "a|b<br>-|-<br>1|2|3",
        ),
        ("<p>a \\| b</p>", "a \\\\| b", "a \\| b"),  # a literal `\|` typed before `|` was escapable
        ("<p>a | b</p>", "a | b", "a | b"),  # an ordinary pipe stays bare
        ("<p>a\\|b<br>--|--</p>", "a\\\\\\|b\n--\\|--", "a\\|b<br>--|--"),
    ],
)
def test_table_shaped_text_reopens_as_text_that_composes_the_same(
    content: str, text: str, html_: str
) -> None:
    """046 (table-shaped text opened for edit): an existing message whose text a table would read still
    opens, its pipes escaped only when bare ones would compose a table; the text composes back the same."""
    form = _form(content)
    assert form.text == text
    assert compose_html(form.text, form.picks, EMOJIS, full=True) == (html_, None)


def test_a_long_table_shaped_line_reopens_and_a_text_past_the_cap_is_too_long() -> None:
    """046 (table-shaped text opened for edit): a long line of pipes reopens bare; "too long" only for a
    text past MAX_TEXT."""
    line = "a | " * (MAX_HTML_BYTES // 5)
    assert _form(f"<p>{line}</p>").text == line
    form = _form(f"<p>{line}<br>-|-</p>")
    assert compose_html(form.text, [], EMOJIS, full=True)[0] == f"{line}<br>-|-"
    assert decompose(_msg("<p>" + "`" * (compose_mod.MAX_TEXT // 2 + 1) + "</p>"), EMOJIS) == "too long"


def test_a_hostile_table_shaped_message_decomposes_quickly() -> None:
    """046 (table-shaped text opened for edit): every spelling tried on a 28 KB table-shaped message stays
    well under a second."""
    for row in ("a|b<br>-|-<br>", "a | _@{x|y}_ `c|d` https://x/@{e|f}<br>-|-<br>"):
        rows = row * (MAX_HTML_BYTES // (len(row) + 1))
        assert isinstance(decompose(_msg(f"<p>{rows}</p>"), EMOJIS), Editable)
        assert _best_ms(lambda rows=rows: decompose(_msg(f"<p>{rows}</p>"), EMOJIS)) < 1000


# --- tables (spec 046 phase 2) --------------------------------------------------------------------

AC4_HEAD = "| h0 | h1 | h2 | h3 | h4 | h5 |\n"
AC4_ROW = "| **b** | `c` | [l](https://x) | https://x.y/z | :fire: | @{Ann Lee|Ann Lee} |"
AC5_ROWS = "| a \\| b |\n| `x \\| y` |\n| [l \\| m](https://x/a\\|b) |\n| see https://x/a\\|b. |"


@pytest.mark.parametrize(
    ("typed", "text"),
    [
        ("| a | b |\n| --- | --- |\n| 1 | 2 |", None),  # AC1
        (  # AC3: `:-` is no style, a short row as typed
            "| a | b | c |\n| :- | :-: | -: |\n| 1 | 2 | 3 |\n| 4 |",
            "| a | b | c |\n| --- | :-: | --: |\n| 1 | 2 | 3 |\n| 4 |",
        ),
        (  # AC4, its mention braced
            AC4_HEAD + "|---|---|---|---|---|---|\n" + AC4_ROW.replace("{Ann Lee|Ann Lee}", "Ann Lee"),
            AC4_HEAD + "| --- | --- | --- | --- | --- | --- |\n" + AC4_ROW,
        ),
        ("| a |\n| - |\n" + AC5_ROWS, "| a |\n| --- |\n" + AC5_ROWS),  # AC5
        ("| a |\n| --- |\n| x \\\\ y |\n|  |", None),  # a backslash, an empty row
        ("| a | b |\n| --- | --- |\n| x \\| [y | @ z |", None),  # only a cell's pipe escaped
        ("| a |\n| --- |\n| **x \\| y** [z |", None),  # in a span too
        ("| a | b |\n| --- | --- |\n| https://x/a\\|b | c |", None),  # a URL alone
        ("intro\n| a | b |\n| --- | --- |\n| 1 | 2 |\nafter", None),
        ("intro\n\n| a |\n| --- |\n| 1 |\n\nafter\n", None),
        ("| a |\n| --- |\n| 1 |\n\n| b |\n| --- |\n| 2 |", None),  # two tables in a row
        ("| a | b |\n| :-: | --: |", None),  # a header alone
    ],
)
def test_a_table_compose_wrote_reopens_as_gfm_lines_and_saves_unchanged(typed: str, text: str | None) -> None:
    """046-AC9: AC1's, AC3's, AC4's and AC5's tables, and tables among text, open as GFM lines that post
    the same HTML."""
    assert _round_trip(typed, [ANN] if "@" in typed else None).text == (text or typed)


def test_a_mention_in_a_cell_reopens_braced_and_anchored_on_its_at() -> None:
    """046-AC9 (spec 033): a mention in a header or body cell reopens as `@{Ann Lee|Ann}`, each pick anchored
    on its `@`, and posts the same spans and entries."""
    pick = {"name": "Ann", "mri": ANN["mri"]}
    composed = compose_html(
        "| @Ann | x |\n|---|---|\n| **b** \\| y | @Ann |", [pick, pick], EMOJIS, full=True
    )
    form = decompose(_msg(composed[0], **(composed[1] or {})), EMOJIS, {ANN["mri"]: "Ann Lee"})
    assert isinstance(form, Editable), form
    assert form.text == "| @{Ann Lee|Ann} | x |\n| --- | --- |\n| **b** \\| y | @{Ann Lee|Ann} |"
    ats = [m.start() for m in re.finditer("@", form.text)]
    assert form.picks == [{"name": "{Ann Lee|Ann}", "mri": ANN["mri"], "at": at} for at in ats]
    assert compose_html(form.text, form.picks, EMOJIS, full=True) == composed


@pytest.mark.parametrize(
    ("content", "text"),
    [
        (AC1_HTML + "x | y<br>--- | ---", "| a | b |\n| --- | --- |\n| 1 | 2 |\nx \\| y\n--- \\| ---"),
        ("x | y<br>--- | ---" + AC1_HTML, "x \\| y\n--- \\| ---\n| a | b |\n| --- | --- |\n| 1 | 2 |"),
        (AC1_HTML + "| z", "| a | b |\n| --- | --- |\n| 1 | 2 |\n\\| z"),
    ],
)
def test_table_shaped_text_beside_a_table_stays_text(content: str, text: str) -> None:
    """046-AC9: text lines a table would read, around a real one, reopen escaped and stay text."""
    form = _form(content)
    assert form.text == text
    assert compose_html(form.text, form.picks, EMOJIS, full=True) == (content, None)


# What Teams gave back for `.scratchpad/046/live/table.md`, sent by `miniteams send` to Notes to self.
LIVE_TABLE_MD = (
    "046 live check\n\n| Bloc | Question | Source |\n| --- | :-: | --: |\n"
    "| **Open** (a / b) | `x \\| y` | Jira |\n| _Status_ | ok |\n\nfin\n"
)
LIVE_ECHO = (
    "046 live check<br>\r\n<table>\r\n<thead>\r\n<tr>\r\n<th>Bloc</th>\r\n"
    '<th style="text-align:center">Question</th>\r\n<th style="text-align:right">Source</th>\r\n</tr>\r\n'
    "</thead>\r\n<tbody>\r\n<tr>\r\n<td><b>Open</b> (a / b)</td>\r\n"
    '<td style="text-align:center"><code>x | y</code></td>\r\n<td style="text-align:right">Jira</td>\r\n'
    '</tr>\r\n<tr>\r\n<td><i>Status</i></td>\r\n<td style="text-align:center">ok</td>\r\n'
    '<td style="text-align:right"></td>\r\n</tr>\r\n</tbody>\r\n</table>\r\n<br>\r\nfin<br>'
)


@pytest.mark.parametrize(
    ("content", "text"),
    [
        ("<p>a<br>\r\nb</p>", "a\nb"),
        ("<p>x</p>\r\n<ul>\r\n<li>i</li>\r\n</ul>\r\ny", "x\n- i\ny"),
        ("<blockquote>q</blockquote>\r\ny", "> q\ny"),
        ("a<br>\r\nb<br>\r\n> c", "a\nb\n\\> c"),
    ],
)
def test_the_line_end_teams_adds_after_a_break_starts_no_line(content: str, text: str) -> None:
    """046: outside tables, the `\r\n` Teams writes after `<br>` and between blocks is no leading space"""
    assert _form(content).text == text


def test_the_table_teams_gave_back_reopens_as_typed() -> None:
    """046-AC11: Teams' copy of a sent table (a line end after each part and each `<br>`) reopens as the
    text typed, which posts the HTML sent."""
    form = _form(LIVE_ECHO)
    assert form.text == LIVE_TABLE_MD
    assert compose_html(form.text, form.picks, EMOJIS, full=True) == (LIVE_ECHO.replace("\r\n", ""), None)


def _table(head: str, body: str = "") -> str:
    return f"<table><thead><tr>{head}</tr></thead>{body and f'<tbody><tr>{body}</tr></tbody>'}</table>"


NOHEAD = "<table><tbody><tr><td>a</td></tr></tbody></table>"
CUSTOM = '<img itemtype="http://schema.skype.com/CustomEmoji" itemid="nope;0-weu-d1-x" alt="nope">'


@pytest.mark.parametrize(
    "content",
    [
        "<table><tbody><tr><td>a</td></tr></tbody></table>",  # AC10: no <thead>
        "<table><tr><td>a</td></tr></table>",
        _table('<th colspan="2">a</th>'),  # AC10
        _table("<th>a</th>", '<td rowspan="2">1</td>'),
        _table("<th><p>a</p></th>"),  # AC10
        _table("<th>a</th>", "<td><div>1</div></td>"),
        (  # AC10: what Teams writes for a pasted table
            '<div><table itemprop="copy-paste-table"><tbody><tr><td style="width:120px"><p>a</p></td>'
            "</tr></tbody></table></div>"
        ),
        '<table style="width:100%"><thead><tr><th>a</th></tr></thead></table>',
        _table("<th>a<br>b</th>"),
        _table("<th>a</th>", '<td><p style="margin-bottom:0px">x</p></td>'),  # pasted from Word
        _table("<th>a</th>", '<td><span style="color:red">x</span></td>'),
        _table("<th><h3>a</h3></th>"),
        _table("<th>a</th>", "<td><u>x</u></td>"),
        _table("<th>a</th>", "<td>1</td><td>2</td>"),  # a row longer than the header
        NOHEAD + "<h1>x</h1>",  # the shape refused before what follows
        NOHEAD + '<p style="margin-left:0">x</p>',
        _table("<th>a</th><th>b</th>", "<td>1</td>") + "<hr>",
        f"<table><tbody><tr><td>{CUSTOM}</td></tr></tbody></table>",
        _table("<th>a</th><th>b</th>", f"<td>{CUSTOM}</td>"),  # the shape refused after the cell
        _table('<th style="text-align:right">a</th>', '<td style="text-align:center">1</td>'),
        _table("<th>a</th>", '<td style="text-align:right">1</td>'),
        "<table><thead><tr><th>a</th></tr></thead><tbody><tr><td>1</td></tr></tbody><tbody><tr><td>2</td></tr>"
        "</tbody></table>",
        _table("<th>a</th>", "<td><ul><li>x</li></ul></td>"),
        _table("<th>a</th>", "<td><pre>x</pre></td>"),
        _table("<th>a</th>", "<td><blockquote>x</blockquote></td>"),
        _table("<th>a</th>", f"<td>{_table('<th>b</th>')}</td>"),
        _table('<th style="text-align:left">a</th>'),
        _table('<th style="text-align: center">a</th>'),
        _table('<th style="text-align:center">a</th>', "<td>1</td>"),  # a column's cells styled apart
        _table("<th>a</th><th>b</th>", "<td>1</td>"),  # a short row compose would pad
        _table("<td>a</td>"),
        _table("<th>a</th>", "<th>1</th>"),
        "<table><thead><tr><th>a</th></tr><tr><th>b</th></tr></thead></table>",  # two header rows
        "<table><thead><tr><th>a</th></tr></thead><tbody></tbody></table>",
        "<table><thead><tr><th>a</th></tr></thead><thead><tr><th>b</th></tr></thead></table>",
        "<table><tbody><tr><td>1</td></tr></tbody><thead><tr><th>a</th></tr></thead></table>",
        "<table></table>",
        _table(""),
        _table("x<th>a</th>"),
        "<table><thead><tr><th>a</tr></thead></table>",  # misnested
        "<table><thead><tr><th>a</th></tr></thead>",  # unclosed
        "<tr><td>a</td></tr>",
        "<ul><li>x" + _table("<th>a</th>") + "</li></ul>",
        "<blockquote>" + _table("<th>a</th>") + "</blockquote>",
        "<p><b>x" + _table("<th>a</th>") + "</b></p>",
    ],
)
@pytest.mark.parametrize("after", ["", "<h1>x</h1>"])
def test_a_table_compose_does_not_write_is_still_refused(content: str, after: str) -> None:
    """046-AC10: header-less, merged, styled or pasted tables, block content in a cell, a table in a list or
    a quote, and any other shape GFM cannot write: "a table", whatever follows it."""
    assert decompose(_msg(content + after), EMOJIS) == "a table"


@pytest.mark.parametrize(
    ("cell", "props", "reason"),
    [
        (_span(0, ""), {"mentions": _mentions(("8:orgid:ann", "person"))}, D.MISREAD),
        (_span(0, "Ops"), {"mentions": _mentions(("t", "tag"))}, "a tag or team mention"),
        (CUSTOM, {}, "a custom emoji miniteams does not know"),
    ],
)
@pytest.mark.parametrize("in_table", [False, True])
def test_a_mention_or_emoji_refusal_keeps_its_reason_in_a_table(
    cell: str, props: dict[str, Any], reason: str, in_table: bool
) -> None:
    """046-AC10: what a cell's mention or emoji refuses is that reason, in a table as on a line; an empty
    label, which compose would write back as text, is a mention read as someone else."""
    content = _table("<th>h</th>", f"<td>{cell}</td>") if in_table else f"<p>{cell}</p>"
    assert decompose(_msg(content, **props), EMOJIS) == reason


@pytest.mark.parametrize(
    ("cell", "props"),
    [
        (_span(0, ""), {"mentions": _mentions(("8:orgid:ann", "person"))}),
        (_span(0, "Ops"), {"mentions": _mentions(("t", "tag"))}),
    ],
)
@pytest.mark.parametrize(
    "shape",
    [
        "<table><tbody><tr><td>{}</td></tr></tbody></table>",  # no header, refused before the cell
        "<table><thead><tr><th>{}</th><th>b</th></tr></thead><tbody><tr><td>1</td></tr></tbody></table>",
    ],
)
def test_a_mention_refused_in_a_misshapen_table_is_a_table(
    cell: str, props: dict[str, Any], shape: str
) -> None:
    """046-AC10: in a table compose cannot write, whether the shape shows before or after the mention, the
    shape is the reason."""
    assert decompose(_msg(shape.format(cell), **props), EMOJIS) == "a table"


@pytest.mark.parametrize("in_table", [False, True])
def test_a_mention_label_past_the_name_cap_is_refused(in_table: bool) -> None:
    """046 review: a Teams label longer than compose takes as a name has no `{label|label}` to write."""
    span = _span(0, "a" * (compose_mod.MAX_NAME + 1))
    content = _table("<th>h</th>", f"<td>{span}</td>") if in_table else f"<p>{span}</p>"
    form = decompose(_msg(content, mentions=_mentions(("8:orgid:ann", "person"))), EMOJIS)
    assert form == ("a table" if in_table else D.OTHER)
    ok = _span(0, "a" * compose_mod.MAX_NAME)
    assert isinstance(
        decompose(_msg(f"<p>{ok}</p>", mentions=_mentions(("8:orgid:ann", "person"))), EMOJIS), Editable
    )


@pytest.mark.parametrize("in_table", [False, True])
def test_more_mentions_than_compose_takes_is_its_reason(in_table: bool) -> None:
    """046 review: 51 mentions, on a line or in a cell, are refused with compose's own reason."""
    spans = " ".join(_span(n, f"P{n}") for n in range(51))
    content = _table("<th>h</th>", f"<td>{spans}</td>") if in_table else f"<p>{spans}</p>"
    props = {"mentions": _mentions(*((f"8:orgid:p{n}", "person") for n in range(51)))}
    assert decompose(_msg(content, **props), EMOJIS) == "too many mentions (51 > 50)"


def test_hostile_tables_decompose_quickly() -> None:
    """046 (complexity): 28 KB of tables (many cells, 50 mentions, `|` in text, code and URLs), editable or
    refused after every spelling, stay well under a second."""
    cell = "<td>a | b <code>x|y</code> https://x/a|b _c_ \\</td>"
    mentions = _table("<th>h</th>" * 50, f"<td>{_span(0, 'Ann')}</td>" * 50)  # compose's cap: 50

    def fill(unit: str, used: str = "") -> str:
        return used + unit * ((MAX_HTML_BYTES - len(used)) // len(unit))

    wide = (MAX_HTML_BYTES - 100) // (len(cell) + len("<th>h</th>"))
    editable = [fill(_table("<th>h</th>", cell), mentions), _table("<th>h</th>" * wide, cell * wide)]
    refused = [  # a column styled apart, a short row: refused once no spelling gives it back
        fill(_table('<th style="text-align:right">h</th>', "<td>a|b</td>"), mentions),
        _table("<th>h</th>" * (wide + 1), cell * wide),
    ]
    props = {"mentions": _mentions(("8:orgid:ann", "person"))}
    for content in editable + refused:
        assert len(content.encode()) <= MAX_HTML_BYTES
        form = decompose(_msg(content, **props), EMOJIS)
        assert isinstance(form, Editable) if content in editable else form == "a table", form
        assert _best_ms(lambda content=content: decompose(_msg(content, **props), EMOJIS)) < 1000
