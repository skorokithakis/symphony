"""Render untrusted Markdown (agent replies, user text) as safe HTML.

Three entry points:

* :func:`render_markdown` renders CommonMark plus tables; it is used for user
  messages and notices.
* :func:`render_markdown_sections` renders the same, but turns an agent reply
  into one collapsed ``<details class="sec">`` per heading of the shallowest
  heading level present, inside a ``<div class="secs">``.  A section that opens
  with a paragraph previews that paragraph's first two lines in its summary,
  and a section holding question cards counts them there.  A top-level
  ``> [!QUESTION] ...`` callout in that reply becomes a static question card
  instead of a quote.
* :func:`parse_questions` returns those cards as structured data, using the
  same detection the renderer uses, so the JSON API and the page cannot
  disagree about what counts as a question.

The input is model output and is therefore untrusted.  Raw HTML is never
emitted: the parser runs with ``html=False``, so tag-like input is escaped as
text, and link destinations go through markdown-it's default ``validateLink``
(``javascript:``, ``vbscript:``, ``file:`` and non-image ``data:`` URLs are
rejected).  Section titles and card fields are escaped plain text, not HTML.

No syntax highlighting.  Linkify is on, so a bare URL with a scheme
(``https://``, ``http://``, ``mailto:``) becomes a link, but its fuzzy modes are
off: ``README.md``, ``setup.py`` and ``www.example.com`` stay text, and a bare
domain never becomes a link.  Linkified destinations still pass through
``validateLink``.
"""

from __future__ import annotations

import copy
import html
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from markdown_it import MarkdownIt
from markdown_it.token import Token
from markdown_it.utils import EnvType, OptionsDict

from symphony_linear.local_tracker import (
    audio_content_type,
    upload_path,
    video_content_type,
)
from symphony_linear.webui.files import view_kind

# One parser for the whole process.  Parsing and rendering keep no mutable
# state on the instance, so sharing it between the web server's handler
# threads is safe.
_MD = MarkdownIt("commonmark", {"html": False, "linkify": True})
# The CommonMark preset registers neither of these, so the option alone would
# leave linkify inert.
_MD.enable("table")
_MD.enable("linkify")
# Only a URL carrying a scheme becomes a link.  Linkify's fuzzy modes turn a
# word with a known top-level domain (``README.md``, ``setup.py``) or a bare
# email address into a link, and a bare ``www.example.com`` into a link to a
# host the prose never presented as one.
_MD.linkify.set({"fuzzy_link": False, "fuzzy_email": False, "fuzzy_ip": False})
# Linkify also ships a protocol-neutral ``//`` schema and an ``ftp:`` one.  Only
# ``http:``, ``https:`` and ``mailto:`` are meant to link: ``//example.com``
# would point at a host the prose never named as one and ``ftp:`` is a scheme
# this UI has no business offering.  linkify-it disables a schema by re-adding
# it with no definition.
_MD.linkify.add("//", None)
_MD.linkify.add("ftp:", None)


def _table_open(
    tokens: Sequence[Token], idx: int, options: OptionsDict, env: EnvType
) -> str:
    """Open a table inside a horizontal-scroll wrapper.

    Raw HTML is disabled, so this rule is the only path by which a ``<table>``
    can reach the page.
    """
    return '<div class="scroll-x">' + _MD.renderer.renderToken(
        tokens, idx, options, env
    )


def _table_close(
    tokens: Sequence[Token], idx: int, options: OptionsDict, env: EnvType
) -> str:
    """Close a table and its horizontal-scroll wrapper."""
    return "</table></div>\n"


_MD.renderer.rules["table_open"] = _table_open
_MD.renderer.rules["table_close"] = _table_close


#: The copy control on a rendered code block.  Its handler is delegated in
#: ``static/app.js``, which copies the sibling ``<pre>``'s text, so the source
#: is not repeated in a ``data-`` attribute: that would double the payload of
#: every block for no gain.
_CODE_COPY_BUTTON = (
    '<button class="icon-btn code-copy" type="button" data-copy-code '
    'aria-label="Copy the code">'
    '<svg class="ic ic--sm" viewBox="0 0 20 20" aria-hidden="true">'
    '<path d="M7 7h9v9H7zM4 13V4h9"></path></svg></button>'
)

#: The renderer's own rules, kept so the wrapping rules below can delegate to
#: them: the escaping and the language class must stay exactly as markdown-it
#: emits them, since this module's output is the only HTML marked safe.
_fence_rule = _MD.renderer.rules["fence"]
_code_block_rule = _MD.renderer.rules["code_block"]


def _wrap_code_block(rendered: str) -> str:
    """Put the copy control and a positioning wrapper around one block."""
    return f'<div class="code">{_CODE_COPY_BUTTON}{rendered}</div>'


def _fence_with_copy(
    tokens: Sequence[Token], idx: int, options: OptionsDict, env: EnvType
) -> str:
    """Render a fenced block with its copy control.

    ``env["code_copy"]`` is how :func:`render_markdown` turns the control off;
    a caller that renders without setting it gets the control, which is what
    every surface wants except a live turn's steps.
    """
    rendered = _fence_rule(tokens, idx, options, env)
    if not env.get("code_copy", True):
        return rendered
    return _wrap_code_block(rendered)


def _code_block_with_copy(
    tokens: Sequence[Token], idx: int, options: OptionsDict, env: EnvType
) -> str:
    """Render an indented block with its copy control."""
    rendered = _code_block_rule(tokens, idx, options, env)
    if not env.get("code_copy", True):
        return rendered
    return _wrap_code_block(rendered)


_MD.renderer.rules["fence"] = _fence_with_copy
_MD.renderer.rules["code_block"] = _code_block_with_copy


# ---------------------------------------------------------------------------
# Audio and video players
# ---------------------------------------------------------------------------

#: One audio player, with the same class names as ``audio_player`` in
#: ``_macros.html``.  A Jinja macro and a renderer rule cannot share markup, so
#: both copies stay small and the class names are the contract: the CSS styles
#: ``.audio`` (in both the files list and a message body) and the chip
#: de-duplication in ``ticket._file_chips`` looks for the ``src`` attribute.
_AUDIO_PLAYER = (
    '<span class="audio">'
    '<audio controls preload="metadata" src="{url}"></audio>'
    '<span class="audio-name">{name}</span>'
    '<a class="audio-dl" href="{url}" download>Download</a>'
    "</span>"
)

#: One video player, mirroring the audio player's markup and class names; it
#: matches ``video_player`` in ``_macros.html``.
_VIDEO_PLAYER = (
    '<span class="video">'
    '<video controls preload="metadata" playsinline src="{url}"></video>'
    '<span class="video-name">{name}</span>'
    '<a class="video-dl" href="{url}" download>Download</a>'
    "</span>"
)

_PLAYERS = {"audio": _AUDIO_PLAYER, "video": _VIDEO_PLAYER}


def _media_file(
    url: str | None,
) -> tuple[Literal["audio", "video"], str] | None:
    """Return the media kind and stored name for one of our inline uploads.

    The URL is matched with ``local_tracker.upload_path``, the same strict rule
    the serving view and the markdown link helper use: only the canonical
    ``/files/<ticket>/<name>`` form counts, never an absolute URL or a
    percent-encoded alias.  The extension decides whether it is audio or video,
    exactly as the serving view decides, so a Markdown link can never promise a
    player for a file the browser would download instead.
    """
    if url is None:
        return None
    matched = upload_path(url)
    if matched is None:
        return None
    stored_name = matched[1]
    if audio_content_type(stored_name) is not None:
        return "audio", stored_name
    if video_content_type(stored_name) is not None:
        return "video", stored_name
    return None


def _image_alt(image: Token) -> str:
    """Return an image's alt text as the reader sees it.

    Markdown-it keeps a plain alt in ``content`` and parses a marked-up one into
    ``children``; taking the children when they exist drops the emphasis
    markers but keeps the words.
    """
    children = image.children or []
    text = _inline_text(children) if children else image.content
    return " ".join(text.split())


def _media_token(
    source: Token, url: str, label: str, kind: Literal["audio", "video"]
) -> Token:
    """Build the inline token that renders one audio or video player.

    The token's content is assembled here from an escaped label and a URL that
    :func:`_media_file` has already matched against our own upload shape, so it
    is the renderer's own output and never agent-authored HTML.  A
    ``html_inline`` token is still rendered verbatim even with ``html=False``,
    which is why this replacement happens after parsing and only here.
    """
    token = Token("html_inline", "", 0)
    token.content = _PLAYERS[kind].format(
        url=html.escape(url, quote=True), name=html.escape(label)
    )
    token.level = source.level
    return token


def _link_close_index(children: Sequence[Token], start: int) -> int | None:
    """Return the ``link_close`` matching the ``link_open`` at *start*."""
    depth = 0
    for index in range(start, len(children)):
        if children[index].type == "link_open":
            depth += 1
        elif children[index].type == "link_close":
            depth -= 1
            if depth == 0:
                return index
    return None


def _replace_media_players(children: list[Token]) -> list[Token]:
    """Replace links and images that point at our audio or video uploads.

    A Markdown link's label or an image's alt becomes the visible name, falling
    back to the stored file name when it is empty.  A target that does not match
    our upload shape, points at a non-media file, or sits in a code span or
    fence never reaches this function and renders as it did before.  An image
    wrapped in a link to somewhere else is left alone: the player carries its
    own download link, so replacing it there would nest one anchor in another.
    Both plain forms are whole-token replacements, so an image cannot be left
    as an ``<img>`` pointing at a recording.
    """
    replaced: list[Token] = []
    index = 0
    link_depth = 0
    while index < len(children):
        child = children[index]
        if child.type == "link_open":
            url = child.attrGet("href")
            media = _media_file(url)
            close = _link_close_index(children, index) if media is not None else None
            if url is not None and media is not None and close is not None:
                label = " ".join(_inline_text(children[index + 1 : close]).split())
                kind, name = media
                replaced.append(_media_token(child, url, label or name, kind))
                index = close + 1
                continue
            link_depth += 1
        elif child.type == "link_close":
            link_depth -= 1
        elif child.type == "image" and link_depth == 0:
            url = child.attrGet("src")
            media = _media_file(url)
            if url is not None and media is not None:
                kind, name = media
                replaced.append(
                    _media_token(child, url, _image_alt(child) or name, kind)
                )
                index += 1
                continue
        replaced.append(child)
        index += 1
    return replaced


def _render_media_players(tokens: list[Token]) -> None:
    """Turn every audio and video upload link and image into a player.

    The same visit also rewrites links to viewable documents (see
    :func:`_rewrite_view_links`).  Every inline token is visited, at any
    nesting depth, so a link in a list item or a blockquote renders the same
    way as one in a plain paragraph.
    """
    for token in tokens:
        if token.type == "inline" and token.children:
            token.children = _replace_media_players(token.children)
            _rewrite_view_links(token.children)


def _rewrite_view_links(children: list[Token]) -> None:
    """Point links to viewable uploads at the document viewer.

    A link whose target is one of our canonical ``/files/`` URLs and whose
    stored name the viewer shows gets the matching ``/view/`` URL, so the
    reader lands on a readable page instead of a download.  The same strict
    :func:`upload_path` match as the audio rule decides: an absolute URL, a
    percent-encoded alias or a query string is left exactly as written.  The
    new value is built from the two matched groups, whose characters the
    pattern already restricts, so it is the renderer's own output.  Images are
    left alone: an ``<img>`` cannot show a document, and rewriting its ``src``
    would only turn a broken image into a 404.
    """
    for child in children:
        if child.type != "link_open":
            continue
        url = child.attrGet("href")
        matched = upload_path(url) if url is not None else None
        if matched is not None and view_kind(matched[1]) is not None:
            ticket_id, stored_name = matched
            child.attrSet("href", f"/view/{ticket_id}/{stored_name}")


def _question_card_render(
    tokens: Sequence[Token], idx: int, options: OptionsDict, env: EnvType
) -> str:
    """Emit a card token's pre-built HTML.

    The card's inner HTML is assembled by :func:`_question_card_html` from
    already-rendered inline fragments, so this rule only has to return it.
    """
    return tokens[idx].content


def _inline_text(children: Sequence[Token]) -> str:
    """Return the visible text of an inline token's children.

    Markup is dropped (emphasis markers, backticks, link destinations, image
    targets) while the text itself is kept, so titles and word counts describe
    what the reader sees rather than the Markdown source.
    """
    parts: list[str] = []
    for child in children:
        if child.type in ("text", "code_inline", "image"):
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append(" ")
    return "".join(parts)


def _structured_inline_text(children: Sequence[Token]) -> str:
    """Return the visible text of inline children for the structured API.

    This is :func:`_inline_text` with one difference: an image contributes the
    text of its parsed alt Markdown rather than the raw description.  The
    page's ``data-text`` attributes keep the literal description because the
    browser copies them into the human's reply as literal Markdown, but the
    JSON API describes what the reader sees, so ``![**bold**](x)`` reads
    ``bold`` there.
    """
    parts: list[str] = []
    for child in children:
        if child.type == "image":
            parts.append(_structured_inline_text(child.children or []))
        elif child.type in ("text", "code_inline"):
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append(" ")
    return "".join(parts)


def _word_count(tokens: Sequence[Token]) -> int:
    """Count the whitespace-separated words of a block token stream.

    A question card carries the count of its own visible text in ``meta``,
    because the paragraphs and the list it was built from are no longer in the
    stream.
    """
    count = 0
    parts: list[str] = []
    for token in tokens:
        if token.type == "inline":
            parts.append(_inline_text(token.children or []))
        elif token.type in ("fence", "code_block"):
            parts.append(token.content)
        elif token.type == "question_card":
            count += int(token.meta.get("words", 0))
    return count + len(" ".join(parts).split())


def _section_preview(body: Sequence[Token]) -> str | None:
    """Return a section's first paragraph as one line of plain text.

    Only a section whose first block is a paragraph gets a preview.  A table,
    code block, list, quote or question card at the top means the section's
    shape is not prose, and its opening line is punctuation or a header row
    rather than a sentence, so a preview would be noise.  The text is returned
    plain, not escaped, because the caller has to escape it: this function
    cannot tell whether a later stage wants Markdown or HTML.
    """
    if not body or body[0].type != "paragraph_open":
        return None
    if len(body) < 2 or body[1].type != "inline":
        return None
    text = _collapsed_text(body[1].children or [])
    return text or None


def _question_count(body: Sequence[Token]) -> int:
    """Count the question cards a section body holds."""
    return sum(1 for token in body if token.type == "question_card")


def _heading_level(token: Token) -> int | None:
    """Return the level of a top-level heading token, or ``None``.

    Headings nested in a blockquote or a list item are deliberately excluded:
    splitting the token stream inside one would emit unbalanced HTML.
    """
    if token.type != "heading_open" or token.level != 0:
        return None
    return int(token.tag[1:])


def render_markdown(text: str, *, copy_buttons: bool = True) -> str:
    """Render *text* as safe HTML: CommonMark plus tables, no raw HTML.

    ``copy_buttons`` puts a copy control on every code block.  The running
    turn's steps turn it off: a step is transient live output that the poll
    replaces mid-scroll, so a button there would appear and vanish with it.
    """
    env: EnvType = {"code_copy": copy_buttons}
    tokens = _MD.parse(text, env)
    _render_media_players(tokens)
    return _MD.renderer.render(tokens, _MD.options, env)


def markdown_to_text(text: str) -> str:
    """Return the visible plain text of *text*, with markup dropped.

    Used where the design has no room for block markup, such as a one-line
    system notice or an alert title.  Code blocks keep their content; block
    boundaries become newlines.
    """
    env: EnvType = {}
    tokens = _MD.parse(text, env)
    parts: list[str] = []
    for token in tokens:
        if token.type == "inline":
            parts.append(_inline_text(token.children or []))
        elif token.type in ("fence", "code_block"):
            parts.append(token.content)
    return "\n".join(parts).strip()


# ---------------------------------------------------------------------------
# Question cards
# ---------------------------------------------------------------------------

#: The callout marker the agent is asked to use for questions.  The match is
#: exact and at the start of the first paragraph, so a NOTE or WARNING callout,
#: or a quoted instruction that merely mentions the marker mid-sentence, keeps
#: rendering as a quote.
_CARD_MARKER = "[!QUESTION]"

#: A choose-many item starts with an empty checkbox.  Checked boxes and plain
#: items both count as "not an empty checkbox"; a list with at least one empty
#: checkbox is choose-many, and its plain items become ordinary options.
_CARD_CHECKBOX = "[ ] "

#: Characters that can open an inline construct anywhere in a line.  The
#: backslash comes first so the escapes added here are not escaped again.
_INLINE_ESCAPES = ("\\", "`", "[", "<", "&")

#: Characters that can open a block construct only in the first column.
_BLOCK_MARKERS = frozenset("#>-+=~")

#: An ordered-list marker in the first column, whose delimiter also needs an
#: escape.
_ORDERED_MARKER_RE = re.compile(r"\d+[.)]")

_QuestionKind = Literal["choose-one", "choose-many", "free-text"]


@dataclass(frozen=True)
class QuestionOption:
    """One option of a question card, as the reader sees it.

    ``detail`` is the text after a leading bold label, and is ``""`` when the
    option has no such split.  Both fields are plain text with whitespace
    collapsed, not the escaped ``data-text`` form: a consumer that copies them
    into a comment must apply the escaping the renderer already applies.
    ``recommended`` is the agent's marked recommendation and is independent of
    the option's label text, which has no marker.
    """

    label: str
    detail: str
    recommended: bool = False


@dataclass(frozen=True)
class Question:
    """One well-formed question callout of an agent reply.

    ``kind`` is ``choose-one`` for a bullet list, ``choose-many`` for a task
    list (or a list with at least one ``[ ]`` item) and ``free-text`` for a callout with no list.  ``options`` is empty
    for ``free-text``.
    """

    kind: _QuestionKind
    question: str
    options: tuple[QuestionOption, ...] = ()


@dataclass(frozen=True)
class _CardOption:
    """An option's tokens, split into its label and its detail."""

    label: tuple[Token, ...]
    detail: tuple[Token, ...]
    recommended: bool = False


@dataclass(frozen=True)
class _Card:
    """A well-formed question callout, still holding its tokens for rendering."""

    kind: _QuestionKind
    question: tuple[Token, ...]
    options: tuple[_CardOption, ...]
    prose: tuple[Token, ...]
    prose_after: tuple[Token, ...]
    words: int


#: The agent's recommendation marker in an option's text.  Only a plain text
#: token can carry it; the same words in a code span are literal option text.
_RECOMMENDED_MARKER_RE = re.compile(r"\(recommended\)", re.IGNORECASE)

#: Punctuation that must not be separated from the preceding word when the
#: recommendation marker is removed.
_MARKER_PUNCTUATION = frozenset(",.;:!?)]}%")


def _escape_underscores(text: str) -> str:
    """Escape underscores that can open emphasis or a horizontal rule.

    An underscore between two alphanumeric characters is intraword and inert
    (``max_retries``), so leaving it alone keeps identifiers readable.  A
    leading, trailing or repeated underscore (``_production_``, ``__init__``,
    ``___``) can become emphasis or a rule once the plain form is copied into
    the answer, so it is escaped.
    """
    escaped: list[str] = []
    for index, character in enumerate(text):
        if character == "_":
            previous = text[index - 1] if index else ""
            following = text[index + 1] if index + 1 < len(text) else ""
            if not (previous.isalnum() and following.isalnum()):
                escaped.append("\\")
        escaped.append(character)
    return "".join(escaped)


def _escape_plain_inline(text: str) -> str:
    """Escape every character of *text* that can open an inline construct.

    The backslash comes first so the escapes added for the other characters are
    not escaped again, and every ``*`` becomes U+2217, exactly as
    ``markdown_link_text`` does, because ``*Symphony · `` is the bot footer
    marker ``is_bot_comment`` looks for and an answer must not look like a bot
    comment.
    """
    for character in _INLINE_ESCAPES:
        text = text.replace(character, "\\" + character)
    return _escape_underscores(text).replace("*", "\u2217")


def _escape_plain_line_start(plain: str) -> str:
    """Escape a block marker or ordered-list delimiter in the first column."""
    if plain[:1] in _BLOCK_MARKERS:
        return "\\" + plain
    ordered = _ORDERED_MARKER_RE.match(plain)
    if ordered is not None:
        delimiter = ordered.end() - 1
        return plain[:delimiter] + "\\" + plain[delimiter:]
    return plain


#: Link token markups whose visible text is a URL rather than a label.
_URL_LINK_MARKUP = frozenset(("linkify", "autolink"))


def _question_plain_tokens(children: Sequence[Token]) -> str:
    """Return an inline token run as one line that stays literal Markdown.

    A later stage copies these forms into a human comment: the question after
    ``> `` on a quote line, an option label after ``- `` or at the start of a
    paragraph.  That comment is rendered as Markdown, so the form must produce
    the same visible text and nothing else in all three positions.  Everything
    that can open a construct is escaped: a backslash first, then backticks,
    ``[``, ``<`` and ``&`` anywhere, underscores that are not intraword, and a
    block marker or an ordered-list delimiter only in the first column.
    Ordinary punctuation is left alone so the raw comment stays readable for the
    agent and in an edit field.

    A URL's own text is copied verbatim instead of escaped, because escaping it
    changes the destination the copied comment points at: the linkifier sees
    the raw source before escape processing, so ``https://example.com/?a=1&b=2``
    copied as ``https://example.com/?a=1\\&b=2`` renders an href carrying a
    literal backslash.  A URL never contains whitespace, and ``*Symphony · ``
    needs one, so the verbatim text cannot forge the bot footer; every other
    part of the answer is still escaped.  Every ``*`` becomes U+2217 as
    everywhere else, and all whitespace, including the Unicode line separators,
    collapses to one space.
    """
    parts: list[str] = []
    in_url_link = False
    for child in children:
        if child.type == "link_open":
            in_url_link = child.markup in _URL_LINK_MARKUP
            continue
        if child.type == "link_close":
            in_url_link = False
            continue
        if child.type in ("softbreak", "hardbreak"):
            parts.append(" ")
            continue
        if child.type not in ("text", "code_inline", "image"):
            continue
        parts.append(
            child.content.replace("*", "\u2217")
            if in_url_link
            else _escape_plain_inline(child.content)
        )
    return _escape_plain_line_start(" ".join("".join(parts).split()))


def _starts_with_checkbox(children: Sequence[Token]) -> bool:
    """Tell whether a list item's first inline token is an empty checkbox.

    Classification and stripping share this predicate so a code span holding
    the literal ``[ ]`` cannot be read as a checkbox in one place and left
    intact in the other.
    """
    return (
        bool(children)
        and children[0].type == "text"
        and children[0].content.startswith(_CARD_CHECKBOX)
    )


def _without_checkbox_prefix(children: Sequence[Token]) -> list[Token]:
    """Drop the leading ``[ ] `` of a choose-many item, if it has one."""
    if not _starts_with_checkbox(children):
        return list(children)
    first = copy.copy(children[0])
    first.content = first.content[len(_CARD_CHECKBOX) :]
    return ([first] if first.content else []) + list(children[1:])


#: Inline tokens that carry visible content but are not ``text`` tokens.
_VISIBLE_NON_TEXT = ("code_inline", "image")


def _trim_trailing_whitespace(tokens: list[Token]) -> None:
    """Remove whitespace at the end of *tokens*, crossing inline closers.

    A code span or image is visible content, so trimming stops there: crossing
    it would eat the space before it (``as `code` (recommended)`` became
    ``as`code```).
    """
    index = len(tokens) - 1
    while index >= 0:
        token = tokens[index]
        if token.type in _VISIBLE_NON_TEXT:
            return
        if token.type != "text":
            index -= 1
            continue
        if not token.content.strip():
            del tokens[index]
            index -= 1
            continue
        token.content = token.content.rstrip()
        return


def _trim_leading_whitespace(tokens: list[Token]) -> None:
    """Remove whitespace at the start of *tokens*, crossing inline openers.

    Stops at a code span or image for the same reason as
    :func:`_trim_trailing_whitespace`.
    """
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.type in _VISIBLE_NON_TEXT:
            return
        if token.type != "text":
            index += 1
            continue
        if not token.content.strip():
            del tokens[index]
            continue
        token.content = token.content.lstrip()
        return


def _strip_recommended(
    children: Sequence[Token],
) -> tuple[list[Token], bool]:
    """Remove the first ``(recommended)`` marker from an option's tokens.

    The agent may put the marker inside the bold label, after it, or at the end
    of a plain option, so the whole inline run is searched rather than only the
    label.  Only a plain text token counts: a code span holding the same words
    is literal option text.

    The marker is removed with the whitespace at the cut normalised across
    token boundaries: exactly one space remains between two words (even when
    the neighbour is inside emphasis, bold, a code span or a link), none remains
    before punctuation, and a cut at the start or end of the option leaves no
    leading or trailing space.  Returns the changed tokens and whether a marker
    was found; a later marker is left alone.

    Text inside a URL link is skipped: ``(recommended)`` there is part of the
    destination and the visible URL, not a marker, so removing it would
    tag the option as recommended and shorten its text while the link still went to the
    original address.
    """
    in_url_link = False
    for index, token in enumerate(children):
        if token.type == "link_open":
            in_url_link = token.markup in _URL_LINK_MARKUP
            continue
        if token.type == "link_close":
            in_url_link = False
            continue
        if in_url_link or token.type != "text":
            continue
        match = _RECOMMENDED_MARKER_RE.search(token.content)
        if match is None:
            continue
        start, end = match.span()
        before = token.content[:start]
        after = token.content[end:]
        before_tokens = list(children[:index])
        after_tokens = list(children[index + 1 :])
        if before:
            prefix = copy.copy(token)
            prefix.content = before
            before_tokens.append(prefix)
        if after:
            suffix = copy.copy(token)
            suffix.content = after
            after_tokens.insert(0, suffix)

        # Decide from the untrimmed visible text whether the cut had a space,
        # then remove the whitespace from the two sides and put back exactly
        # the space the new neighbours need.
        before_visible = _inline_text(before_tokens)
        after_visible = _inline_text(after_tokens)
        had_space = before_visible != before_visible.rstrip() or (
            after_visible != after_visible.lstrip()
        )
        _trim_trailing_whitespace(before_tokens)
        _trim_leading_whitespace(after_tokens)
        before_text = _inline_text(before_tokens).strip()
        after_text = _inline_text(after_tokens).strip()
        # A cut at the start or end of the option must not leave a line break
        # either.
        if not before_text:
            while after_tokens and after_tokens[0].type in ("softbreak", "hardbreak"):
                del after_tokens[0]
        if not after_text:
            while before_tokens and before_tokens[-1].type in (
                "softbreak",
                "hardbreak",
            ):
                before_tokens.pop()
        add_space = False
        if before_text and after_text:
            if after_text[0] in _MARKER_PUNCTUATION:
                add_space = False
            elif before_text[-1].isalnum() and after_text[0].isalnum():
                add_space = True
            else:
                add_space = had_space
        if add_space:
            space = Token("text", "", 0)
            space.content = " "
            space.level = token.level
            before_tokens.append(space)
        return before_tokens + after_tokens, True
    return list(children), False


def _leading_strong(
    children: Sequence[Token],
) -> tuple[list[Token], list[Token]] | None:
    """Split a leading bold span into its label and the remaining tokens.

    The label of an option is its leading bold span when it starts with one,
    else the whole option text.  Tokens are split rather than the rendered
    string so the label stays escaped by the inline renderer.  Markdown-it
    puts an empty text token before a paragraph that opens with emphasis, so
    those are skipped rather than mistaken for a plain option.
    """
    start = 0
    while (
        start < len(children)
        and children[start].type == "text"
        and not children[start].content
    ):
        start += 1
    if start == len(children) or children[start].type != "strong_open":
        return None
    for index in range(start + 1, len(children)):
        if (
            children[index].type == "strong_close"
            and children[index].level == children[start].level
        ):
            return list(children[start + 1 : index]), list(children[index + 1 :])
    return None


def _split_option_label(
    children: Sequence[Token],
) -> tuple[list[Token], list[Token]]:
    """Return an option's label and detail tokens.

    A leading bold span is the label when it has visible text.  An empty span is
    what remains when the bold text was only the recommendation marker: drop it
    and the whitespace after it, then run the same split on what remains.  That
    keeps every option on the normal leading-bold path, including one whose
    real label is a second bold span.
    """
    current = list(children)
    while True:
        strong = _leading_strong(current)
        if strong is None:
            return current, []
        label_tokens, detail_tokens = strong
        if _inline_text(label_tokens).strip():
            return label_tokens, detail_tokens
        current = list(detail_tokens)
        while current and current[0].type in ("softbreak", "hardbreak"):
            current = current[1:]
        while current and current[0].type == "text" and not current[0].content.strip():
            current = current[1:]
        if current and current[0].type == "text":
            first = copy.copy(current[0])
            first.content = first.content.lstrip()
            current = ([first] if first.content else []) + list(current[1:])
        if not current:
            return [], []


def _question_card_options(
    tokens: Sequence[Token], start: int, end: int
) -> tuple[list[list[Token]], int] | None:
    """Read one tight bullet list of single-paragraph items.

    Returns each item's inline children and the index just after the closing
    ``bullet_list_close``, or ``None`` for any other shape.  A nested list, an
    item with several blocks and an item with no inline content are all
    "not clearly well formed", which must fall back to a quote rather than
    lose text.
    """
    if start >= end or tokens[start].type != "bullet_list_open":
        return None
    items: list[list[Token]] = []
    index = start + 1
    while index < end and tokens[index].type != "bullet_list_close":
        if tokens[index].type != "list_item_open":
            return None
        index += 1
        if index >= end or tokens[index].type != "paragraph_open":
            return None
        index += 1
        if index >= end or tokens[index].type != "inline":
            return None
        items.append(list(tokens[index].children or []))
        index += 1
        if index >= end or tokens[index].type != "paragraph_close":
            return None
        index += 1
        if index >= end or tokens[index].type != "list_item_close":
            return None
        index += 1
    if index >= end or not items:
        return None
    return items, index + 1


def _collapsed_text(tokens: Sequence[Token]) -> str:
    """Return the visible text of *tokens* with whitespace collapsed.

    This feeds the API, which describes what the reader sees, so images use
    :func:`_structured_inline_text`'s parsed alt text instead of the literal
    description the page keeps for its ``data-text`` attributes.
    """
    return " ".join(_structured_inline_text(tokens).split())


def _parse_question_card(tokens: Sequence[Token], start: int, end: int) -> _Card | None:
    """Read the callout at ``tokens[start:end]``, or return ``None``.

    ``None`` leaves the blockquote to the normal renderer, which is the
    documented fallback: a callout that is not clearly well formed, or that
    uses any block shape this function does not understand, keeps every word of
    the reply visible as an ordinary quote.  The rendered card and
    :func:`parse_questions` both go through this one function, so the page and
    the JSON API cannot disagree about what is a question.

    The first paragraph holds the question: the marker, then the text either on
    the same line or after a line break.  Later paragraphs are prose.  A single
    bullet list supplies the options.  Detection is on the token stream rather
    than on the source text so the exact Markdown rules the page already uses
    decide where a paragraph ends.
    """
    if end - start < 4:
        return None
    if (
        tokens[start].type != "blockquote_open"
        or tokens[start + 1].type != "paragraph_open"
        or tokens[start + 2].type != "inline"
        or tokens[start + 3].type != "paragraph_close"
        or tokens[end - 1].type != "blockquote_close"
    ):
        return None

    children = list(tokens[start + 2].children or [])
    if (
        not children
        or children[0].type != "text"
        or not children[0].content.startswith(_CARD_MARKER)
    ):
        return None
    first = copy.copy(children[0])
    first.content = first.content[len(_CARD_MARKER) :].lstrip()
    question_children = ([first] if first.content else []) + children[1:]
    while question_children and question_children[0].type in ("softbreak", "hardbreak"):
        question_children.pop(0)
    question_text = _inline_text(question_children)
    if not question_text.strip():
        return None

    prose: list[Token] = []
    prose_after: list[Token] = []
    item_tokens: list[list[Token]] | None = None
    index = start + 4
    while index < end - 1:
        token = tokens[index]
        if token.type == "paragraph_open":
            if (
                index + 2 >= end
                or tokens[index + 1].type != "inline"
                or tokens[index + 2].type != "paragraph_close"
            ):
                return None
            # Prose after the list keeps its place below the options rather
            # than moving above them.
            target = prose_after if item_tokens is not None else prose
            target.extend(tokens[index : index + 3])
            index += 3
        elif token.type == "bullet_list_open":
            if item_tokens is not None:
                return None
            parsed = _question_card_options(tokens, index, end - 1)
            if parsed is None:
                return None
            item_tokens, index = parsed
        # Any other block (a heading, a nested quote, a code block) is a
        # shape the cards do not promise, so the whole callout stays a quote.
        else:
            return None

    kind: _QuestionKind = "free-text"
    options: list[_CardOption] = []
    words = len(question_text.split())
    if item_tokens is not None:
        # One checkbox is enough for choose-many.  Agents sometimes mix the
        # two forms (an exclusive "only X" bullet beside combinable checkbox
        # add-ons), and the human preferred a usable card over the quote
        # fallback: choose-many still allows a single pick, while choose-one
        # would forbid the combinations the checkboxes asked for.
        checkboxes = [_starts_with_checkbox(item) for item in item_tokens]
        kind = "choose-many" if any(checkboxes) else "choose-one"
        for item in item_tokens:
            option_tokens, recommended = _strip_recommended(
                _without_checkbox_prefix(item)
            )
            option_text = _inline_text(option_tokens)
            if not option_text.strip():
                return None
            words += len(option_text.split())
            label_tokens, detail_tokens = _split_option_label(option_tokens)
            if not _inline_text(label_tokens).strip():
                return None
            options.append(
                _CardOption(tuple(label_tokens), tuple(detail_tokens), recommended)
            )

    return _Card(
        kind=kind,
        question=tuple(question_children),
        options=tuple(options),
        prose=tuple(prose),
        prose_after=tuple(prose_after),
        words=words + _word_count(prose) + _word_count(prose_after),
    )


#: Punctuation an agent puts between a bold option label and its detail
#: (``**Redis**: survives a restart.``).  The card shows it because the label
#: and detail sit side by side, but a JSON consumer gets them as separate
#: fields, where a leading ``: `` is only noise.
_DETAIL_SEPARATORS = " :;,-\u2013\u2014\u00b7|"


def _to_question(card: _Card) -> Question:
    """Return the structured, render-free form of one parsed card."""
    return Question(
        kind=card.kind,
        question=_collapsed_text(card.question),
        options=tuple(
            QuestionOption(
                label=_collapsed_text(option.label),
                detail=_collapsed_text(option.detail).lstrip(_DETAIL_SEPARATORS),
                recommended=option.recommended,
            )
            for option in card.options
        ),
    )


def _question_card_html(
    card: _Card, position: int, env: EnvType, anchor: str | None
) -> str:
    """Build the card HTML for one parsed question.

    ``position`` is the card's zero-based place among the questions of the
    reply; the browser reads it, with the kind and the one-line plain-text
    forms, from the data attributes.  The plain-text forms are the escaped
    forms a later stage copies into a human comment, so they are derived here
    from the same tokens the visible HTML is rendered from.  ``anchor`` is the
    reply's id; the card's own id adds the index so the question list can link
    to it.  Without an anchor the card keeps its previous, id-less HTML.
    """
    card_id = f' id="{html.escape(anchor)}-q{position}"' if anchor else ""
    parts = [
        f'<div class="qcard"{card_id} data-kind="{card.kind}" data-question-index="{position}">',
        f'<p class="qcard-q" data-text="{html.escape(_question_plain_tokens(card.question))}">'
        f"{_MD.renderer.renderInline(card.question, _MD.options, env)}</p>",
    ]
    if card.prose:
        parts.append(
            '<div class="qcard-prose">'
            + _MD.renderer.render(card.prose, _MD.options, env)
            + "</div>"
        )
    if card.options:
        parts.append('<ul class="qcard-opts">')
        for option in card.options:
            label_html = _MD.renderer.renderInline(option.label, _MD.options, env)
            detail_html = (
                _MD.renderer.renderInline(option.detail, _MD.options, env)
                if option.detail
                else ""
            )
            detail = (
                f'<span class="qcard-d">{detail_html}</span>' if detail_html else ""
            )
            tag = (
                ' <span class="qcard-rec">recommended</span>'
                if option.recommended
                else ""
            )
            mark = " data-recommended" if option.recommended else ""
            # The answer is the whole option, not only its bold label: a pick
            # sends this text and the pencil edits it, so both must carry the
            # detail too.  Sending only the label made an edit drop everything
            # after the colon of `**Label**: detail`.
            option_text = _question_plain_tokens(option.label + option.detail)
            parts.append(
                f'<li class="qcard-opt" data-text="{html.escape(option_text)}"{mark}>'
                '<span class="qcard-t">'
                f'<span class="qcard-l">{label_html}</span>{tag}{detail}'
                "</span></li>"
            )
        parts.append("</ul>")
    if card.prose_after:
        parts.append(
            '<div class="qcard-prose">'
            + _MD.renderer.render(card.prose_after, _MD.options, env)
            + "</div>"
        )
    parts.append("</div>")
    return "".join(parts)


def _blockquote_close_index(tokens: Sequence[Token], start: int) -> int | None:
    """Return the index of the ``blockquote_close`` matching ``start``.

    ``None`` means the token stream is unbalanced, which cannot happen for a
    parse of a text, but failing closed is cheaper than indexing past the end.
    """
    depth = 0
    for index in range(start, len(tokens)):
        if tokens[index].type == "blockquote_open":
            depth += 1
        elif tokens[index].type == "blockquote_close":
            depth -= 1
            if depth == 0:
                return index
    return None


def _replace_question_cards(
    tokens: list[Token], env: EnvType, anchor: str | None
) -> None:
    """Replace every well-formed top-level question callout with a card token.

    Only a top-level blockquote can become a card; one nested in a list or in
    another quote keeps rendering as a quote.  Replacing whole token runs, not
    the rendered string, keeps escaping in the renderer and lets the section
    pass notice a card without searching HTML.  The token also carries what
    the question list needs, so it is not parsed a second time.
    """
    position = 0
    index = 0
    while index < len(tokens):
        if tokens[index].type != "blockquote_open" or tokens[index].level != 0:
            index += 1
            continue
        close = _blockquote_close_index(tokens, index)
        if close is None:
            return
        card = _parse_question_card(tokens, index, close + 1)
        if card is None:
            index += 1
            continue
        card_token = Token("question_card", "", 0)
        card_token.content = _question_card_html(card, position, env, anchor)
        card_token.meta["words"] = card.words
        card_token.meta["question_index"] = position
        card_token.meta["question_text"] = _collapsed_text(card.question)
        tokens[index : close + 1] = [card_token]
        position += 1
        index += 1


def _question_groups(tokens: Sequence[Token]) -> list[list[Token]]:
    """Split the reply's cards into the groups the page's tabs use.

    A group is a run of ``question_card`` tokens with no other token between
    them.  That is exactly ``buildGroups`` in ``static/questions.js``: it joins
    cards that are direct element siblings, and the renderer emits one element
    per card without wrapping the run.  A section heading, a paragraph or any
    other block therefore starts a new group on both sides.  The rule must stay
    identical, or the question list would link into a group the tabs do not
    have; change both together.
    """
    groups: list[list[Token]] = []
    previous: int | None = None
    for index, token in enumerate(tokens):
        if token.type != "question_card" or token.level != 0:
            continue
        if previous is not None and index == previous + 1:
            groups[-1].append(token)
        else:
            groups.append([token])
        previous = index
    return groups


def _question_list_html(tokens: Sequence[Token], anchor: str) -> str:
    """Build the index of a reply's questions, or ``""`` for one group.

    One group already reads as one block of questions, and a lone card has no
    strip to point at, so the list would only repeat it.  Two or more groups
    are spread over the reply, where an index earns its place.  Every item is
    the visible question as escaped plain text, linking to the card's id.
    """
    groups = _question_groups(tokens)
    if len(groups) < 2:
        return ""
    items: list[str] = []
    for group in groups:
        for token in group:
            index = int(token.meta["question_index"])
            text = html.escape(str(token.meta["question_text"]))
            target = html.escape(f"{anchor}-q{index}")
            items.append(
                f'<li data-question-index="{index}">'
                f'<a href="#{target}"><span class="qlist-t">{text}</span></a></li>'
            )
    return (
        '<nav class="qlist" aria-label="Questions"><ol>'
        + "".join(items)
        + "</ol></nav>"
    )


def parse_questions(text: str) -> list[Question]:
    """Return the well-formed question cards of *text*, in callout order.

    Only top-level callouts count, because those are the ones the ticket page
    turns into cards; a callout nested in a list or in another quote is left to
    the normal renderer there and is absent here too.  Malformed callouts and
    every block shape the cards do not understand are absent as well, so the
    JSON API never advertises a question the page would show as a quote.

    The bot footer is a plain paragraph, not a blockquote, so it does not need
    stripping first.
    """
    env: EnvType = {}
    tokens = _MD.parse(text, env)
    questions: list[Question] = []
    index = 0
    while index < len(tokens):
        if tokens[index].type != "blockquote_open" or tokens[index].level != 0:
            index += 1
            continue
        close = _blockquote_close_index(tokens, index)
        if close is None:
            break
        card = _parse_question_card(tokens, index, close + 1)
        if card is not None:
            questions.append(_to_question(card))
        # Everything inside the quote has a level above zero, so jumping past
        # it is the same scan the renderer's loop makes one token at a time.
        index = close + 1
    return questions


_MD.renderer.rules["question_card"] = _question_card_render


def render_markdown_sections(text: str, anchor: str | None = None) -> str:
    """Render *text* as safe HTML, one collapsible section per heading.

    The shallowest heading level present at the top level of the document
    defines the sections, and they are closed by default, except that a
    section holding a question card renders open.  Deeper headings inside a
    section render as ordinary headings.  Text before the first section heading
    stays visible above the ``<div class="secs">`` wrapper.  A text with no
    top-level heading renders exactly like :func:`render_markdown`.

    Each summary shows the section title and word count on its first line, a
    question count when the body holds cards, and a two-line preview of the
    body's first paragraph when it starts with one.  Collapsing a long reply
    into titles alone hides which section answers what; the preview is plain
    escaped text, and CSS clamps it, so no text is cut here.

    ``anchor`` is the reply entry's id.  It gives every card a unique id and,
    when the reply's cards fall into two or more groups, puts a list of the
    questions after the reply, where a phone reader finishes next to the
    composer; at the top it cost a scroll back.  Without an anchor the output
    keeps its previous HTML, links and list absent, because a link would have
    no target.
    """
    env: EnvType = {}
    tokens = _MD.parse(text, env)
    _replace_question_cards(tokens, env, anchor)
    question_list = _question_list_html(tokens, anchor) if anchor else ""
    levels = [level for token in tokens if (level := _heading_level(token)) is not None]
    if not levels:
        _render_media_players(tokens)
        return _MD.renderer.render(tokens, _MD.options, env) + question_list

    shallowest = min(levels)
    starts = [
        index
        for index, token in enumerate(tokens)
        if _heading_level(token) == shallowest
    ]

    # Read every section's summary and body before replacing media links with
    # players.  Word counts, previews and titles read the link's label through
    # the inline-text helper, which cannot see a player token; replacing first
    # would make an audio link vanish from its own section's summary.  The
    # bodies are token slices, so they still see the replacement when rendered.
    sections: list[tuple[list[Token], str, int, int, str | None]] = []
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(tokens)
        body_start = start + 1
        title = ""
        if body_start < end and tokens[body_start].type == "inline":
            title = _inline_text(tokens[body_start].children or []).strip()
            body_start += 1
        if body_start < end and tokens[body_start].type == "heading_close":
            body_start += 1
        body = tokens[body_start:end]
        sections.append(
            (
                body,
                title,
                _word_count(body),
                _question_count(body),
                _section_preview(body),
            )
        )

    _render_media_players(tokens)

    rendered: list[str] = [
        _MD.renderer.render(tokens[: starts[0]], _MD.options, env),
    ]
    rendered.append('<div class="secs">')
    for body, title, count, cards, preview in sections:
        unit = "word" if count == 1 else "words"
        opened = " open" if cards else ""
        badge = (
            f'<span class="sec-q">{cards} '
            f"{'question' if cards == 1 else 'questions'}</span>"
            if cards
            else ""
        )
        preview_html = (
            f'<span class="sec-p">{html.escape(preview)}</span>' if preview else ""
        )
        rendered.append(
            f'<details class="sec"{opened}><summary>'
            f'<span class="sec-t">{html.escape(title)}</span>'
            f'<span class="sec-n">{count} {unit}</span>'
            f"{preview_html}"
            f"{badge}"
            "</summary>"
            f'<div class="sec-b">{_MD.renderer.render(body, _MD.options, env)}</div>'
            "</details>"
        )
    rendered.append("</div>")
    rendered.append(question_list)
    return "".join(rendered)
