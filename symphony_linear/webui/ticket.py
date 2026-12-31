"""The ticket page: thread, reply composer and state actions.

The page is a plain HTML form so it works without JavaScript.  Every mutation
is a POST: the GET view only reads the ticket store and the StateManager, as
the server's safe-method contract requires.

Comment classification is driven by the ``kind`` the orchestrator stored with
the comment (see ``LocalComment.kind`` and ``LocalTracker.post_comment``):

* no kind         -- a human comment ("You")
* ``final``       -- an agent reply; ``context: N tokens`` does the same
* ``error``       -- an error alert
* ``workspace``   -- a one-line "workspace ready / session restored" notice
* anything else   -- a notice when it is one short line, otherwise a warning

The stored body ends with the bot footer (``*Symphony · kind*``); it is
removed here and never shown.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlencode

from symphony_linear.local_tracker import (
    STATE_DONE,
    STATE_DRAFT,
    STATE_IN_PROGRESS,
    STATE_NEEDS_INPUT,
    STATE_PARKED,
    STATE_QA,
    REPLY_STATES,
    LocalComment,
    LocalFile,
    LocalTicket,
)
from symphony_linear.state import TicketState
from symphony_linear.tracker import is_agent_kind
from symphony_linear.turn_activity import StepCursor, TurnStep
from symphony_linear.webui import editor
from symphony_linear.webui.files import FileChip, chips_for
from symphony_linear.webui.http_types import Request, Response
from symphony_linear.webui.markdown import (
    markdown_to_text,
    render_markdown,
    render_markdown_sections,
)
from symphony_linear.webui.secrets_page import read_names, secrets_path
from symphony_linear.webui.templates import render, render_macro
from symphony_linear.webui.views import (
    display_title,
    needs_input_count,
    projects_by_id,
    repo_names,
    ticket_repo,
    turn_failed,
)

#: State name -> (CSS class, label).  The labels follow the design mock, which
#: uses sentence case in the tag even though the workflow state is Title Case.
_STATE_TAGS: dict[str, tuple[str, str]] = {
    STATE_IN_PROGRESS: ("state--progress", "In progress"),
    STATE_NEEDS_INPUT: ("state--input", "Needs input"),
    STATE_QA: ("state--qa", "QA"),
    STATE_PARKED: ("state--parked", "Parked"),
    STATE_DONE: ("state--done", "Done"),
}

#: Actions allowed from each state, and the state they move the ticket to.
#: A ticket in any other state gets 409.  "send" is handled by its own route
#: and is allowed from Needs Input and QA; it deliberately does not change the
#: tracker state (the orchestrator moves the ticket itself when it picks the
#: comment up).  "qa" is likewise a pure transition and does not post the
#: composer text: a fresh human comment on a ticket that just entered QA is a
#: pending comment for the orchestrator, which would resume the agent and pull
#: the ticket straight back out of QA instead of starting the serve.  "park"
#: is Done's sibling: it un-triggers the ticket, so it is offered exactly where
#: Done is.
STATE_ACTIONS: dict[str, dict[str, str]] = {
    STATE_IN_PROGRESS: {"stop": STATE_NEEDS_INPUT},
    STATE_NEEDS_INPUT: {
        "qa": STATE_QA,
        "done": STATE_DONE,
        "park": STATE_PARKED,
    },
    STATE_QA: {
        "needs_input": STATE_NEEDS_INPUT,
        "done": STATE_DONE,
        "park": STATE_PARKED,
    },
}

#: Done and Parked have no entry in the map: Reopen's target depends on whether
#: the orchestrator still tracks the ticket.  See :func:`state_action_target`.
#: States that may post a reply.  Every other state's Send action is a 409,
#: including In Progress (the page disables the button) and Done or Parked (no
#: composer).  The store enforces the same set in the append transaction; this
#: alias keeps one definition.
COMPOSER_STATES = REPLY_STATES
_COMPOSER_STATES = COMPOSER_STATES

#: States whose page shows the reply composer.  The text stays editable and is
#: autosaved in all of them, including while the agent works; only Send is
#: disabled outside ``COMPOSER_STATES``.
DRAFT_TEXT_STATES = frozenset({STATE_IN_PROGRESS, STATE_NEEDS_INPUT, STATE_QA})

#: States with no composer: the page shows the read-only bar with Reopen
#: instead.  Done and Parked are both finished for now, from the page's point
#: of view, even though only one of them is finished for good.
READ_ONLY_STATES = frozenset({STATE_PARKED, STATE_DONE})

#: The read-only bar's sentence, keyed by state.  The bar's shape is the same
#: for both, so the poll sends this text rather than a reload: another tab can
#: move the ticket between Done and Parked, and ``has_composer`` alone would not
#: notice.
_READ_ONLY_TEXTS: dict[str, str] = {
    STATE_DONE: "This ticket is done. Reopen it to work on it again.",
    STATE_PARKED: "This ticket is parked. Reopen it to work on it again.",
}

#: The bot footer appended by the tracker adapter: "\n\n*Symphony · kind*".
_FOOTER_MARKER = "\n\n*Symphony · "

#: "**Symphony error**: " prefix on error bodies; the alert title carries it.
_ERROR_PREFIX_RE = re.compile(r"^\*\*Symphony error\*\*:\s*")

#: A body longer than this (or taller than four lines) is hidden behind a
#: "Show details" toggle inside an error alert.
_LONG_BODY = 400
_LONG_LINES = 4

#: A single line longer than this becomes a warning instead of a notice.
_SHORT_NOTICE = 180

#: Maximum accepted length of the client-generated send token.
MAX_TOKEN_LENGTH = 200
_MAX_TOKEN_LENGTH = MAX_TOKEN_LENGTH

#: An outline label is cut at this many characters.  The page's outline shows
#: it on one line and clamps it with CSS, so the cut only keeps a very long
#: opening line from travelling in full through every page load and poll.
OUTLINE_LABEL_CHARS = 140

#: The fixed human comment Retry posts.  It is deliberately a comment rather
#: than a state action: every failure path already resumes on a human comment
#: (the orchestrator's comment-gated retry is the only retry route there is).
RETRY_BODY = "Retry."


# ---------------------------------------------------------------------------
# Entry model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MetaItem:
    """One header fragment of an agent reply.

    ``text`` is what the narrow header shows; ``title`` is the hover text and
    keeps the untruncated value, so a shortened token count loses nothing.
    """

    text: str
    title: str = ""


#: The five model markers, in palette order.  Red and orange are excluded
#: because they already mean a failure and Needs Input, and black and white
#: vanish into one of the two themes.  The composer puts these emoji in its
#: option labels and the agent header uses CSS dots in the matching hues, so
#: one alias's marker looks the same in both places.  An alias's position in
#: ``config.models`` picks its entry, modulo this, so a longer map repeats
#: colours rather than inventing ones that would blur into the state colours.
MODEL_EMOJI: tuple[str, ...] = ("🔵", "🟣", "🟢", "🟡", "🟤")
MODEL_DOT_COLORS = len(MODEL_EMOJI)


@dataclass(frozen=True)
class ModelDot:
    """The agent reply header's model marker.

    ``color`` is a palette index, or ``None`` for the grey dot of a stored id
    that no configured alias maps to (a ``Model:`` label may name an id
    directly).  ``label`` is the hover and screen-reader text, so the dot
    carries the name the header used to print.
    """

    color: int | None
    label: str


@dataclass(frozen=True)
class Entry:
    """One item in the thread, with every display decision already made.

    ``kind`` is one of ``user``, ``agent``, ``error``, ``notice`` or
    ``warning``.  ``html`` is rendered Markdown and is the only value a
    template may mark safe; ``notice`` is escaped plain text.  ``markdown`` is
    the raw stored body behind the entry's copy button, which must paste as
    the agent wrote it (code fences and all), so it is deliberately not
    derived from ``html`` or from the plain-text form.  ``speech_url`` is the
    speak route for an agent reply that has a body, and empty for everything
    else; the URL names the comment rather than carrying its text, so the
    browser never sends a body back and the server can only read a reply it
    already stores.  ``new`` marks an entry posted after the ticket's seen
    marker when the page was opened; the page keeps the badge until it is
    reloaded.  ``meta`` holds the agent header's token label, with the hover
    text that carries the untruncated value.  ``model_dot`` is the agent
    header's model marker: the model's name does not fit beside the token
    count, the badge and the header controls on a phone.  ``label`` is the one
    line a human message, an agent reply or the ticket text is listed under in
    the page's outline; notices, errors and warnings have none.  An agent
    reply's label is its stored summary when there is one, because the summary
    says what the reply did rather than quoting its opening words, and the
    first line of its plain text otherwise: the summary arrives after the reply
    is posted, so an entry rendered before it exists needs that fallback.
    """

    kind: str
    label: str = ""
    who: str = ""
    created_at: str = ""
    clock: str = ""
    html: str = ""
    notice: str = ""
    markdown: str = ""
    #: Whether the speak button is offered, with the comment id it names.  The
    #: URL is built here rather than by the page script so an entry appended by
    #: the poll gets a working button from the same rule as the initial page.
    speech_url: str = ""
    meta: tuple[MetaItem, ...] = ()
    model_dot: ModelDot | None = None
    long: bool = False
    detail_html: str = ""
    anchor: str = ""
    new: bool = False
    files: tuple[FileChip, ...] = ()
    #: The retry form's action for an error entry, and whether this alert is
    #: the newest one a Retry may be offered on.  The page script re-derives
    #: both from the poll's retry flag, because entries are never re-rendered;
    #: the server-side flag only makes the initial page usable without script.
    retry_action: str = ""
    retry_visible: bool = False


@dataclass(frozen=True)
class StepView:
    """One step of the running turn, with its display text already decided.

    ``html`` is rendered Markdown for a text step, and the only value the
    steps macro may mark safe.  A tool step is plain text: its name in
    ``tool`` and its one-line summary in ``summary``, both escaped by Jinja.
    """

    kind: str
    html: str = ""
    tool: str = ""
    summary: str = ""


@dataclass(frozen=True)
class TicketPage:
    """Everything the ticket template needs, all of it already formatted."""

    ticket: LocalTicket
    title: str
    repo: str
    repo_url: str
    #: ``/projects/secrets?url=...`` when the ticket's project is in the managed
    #: list, or empty otherwise: the secrets page 404s for an unmanaged URL.
    secrets_url: str
    #: How many secrets the project's file defines, or ``None`` when the file
    #: is not available (or there is no link to show).
    secret_count: int | None
    state_class: str
    state_label: str
    branch: str
    model: str
    #: The newest agent reply's context count (e.g. "37,074 tokens"), or "—".
    #: Deliberately not a fallback to an older reply's count.
    context: str
    #: The newest agent reply's reported model, or "—".  It is the phone's
    #: only path to the real model; the header's hover text needs a pointer.
    last_ran_on: str
    workspace: str | None
    session: str | None
    entries: tuple[Entry, ...] = field(default_factory=tuple)
    working_for: str | None = None
    #: Age of the running turn's last output, already formatted (e.g. "40 s").
    #: None until the turn produces its first output, and always None outside
    #: In Progress.
    last_output_ago: str | None = None
    token: str = ""
    #: Retry's own idempotency token.  It is separate from ``token`` so a Retry
    #: whose response was lost can never be mistaken for a duplicate of a Send
    #: (or the other way round), which would clear a reply that never posted.
    retry_token: str = ""
    has_composer: bool = False
    #: The read-only bar's sentence, empty while the page has a composer.  It
    #: travels in the poll because another tab can move the ticket between Done
    #: and Parked, which changes this sentence without changing
    #: ``has_composer``.
    read_only_text: str = ""
    #: The header's Voice mode link, ``/voice?ticket=<id>``, or empty when the
    #: page shows none.  It is built here rather than by the template so the
    #: poll can offer it the moment a reply arrives, and so the three
    #: conditions that decide it live in one place.
    voice_url: str = ""
    state_actions: tuple[str, ...] = ()
    reply_draft: str = ""
    reply_draft_saved_at: str | None = None
    #: The saved card answers as compact JSON, for the page script to restore.
    #: It rides in a data attribute, escaped by Jinja, rather than in HTML the
    #: view would have to build.  ``"null"`` means nothing is stored.
    reply_answers_json: str = "null"
    #: The saved notes and their save base as compact JSON, for the page script
    #: to restore.  It rides in a data attribute, escaped by Jinja, like the
    #: answers.  ``"null"`` means nothing is stored.
    reply_notes_json: str = "null"
    pending_files: tuple[FileChip, ...] = ()
    last_comment_id: str = ""
    seen_comment_id: str | None = None
    needs_input_count: int = 0
    page_title: str = ""
    #: The composer's Model select: the aliases to offer, in configuration
    #: order, and the stored model when it is still one of them.  Like the
    #: editor, an alias the configuration no longer defines reads as Default.
    #: ``composer_emoji`` is the marker emoji each option's label carries.
    #: ``retry`` is set only in Needs Input when the last turn failed.
    composer_models: tuple[str, ...] = ()
    composer_model: str = ""
    composer_emoji: dict[str, str] = field(default_factory=dict)
    retry: bool = False
    #: Names the running turn when queuing a reply for it.
    turn: str = ""
    #: Empty when nothing is queued.
    queued_token: str = ""
    #: The queued reply's rendered body, the only other value marked safe.
    queued_html: str = ""


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


def _parse_datetime(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _clock(value: str) -> str:
    """Return the no-JavaScript fallback time shown in an entry header."""
    parsed = _parse_datetime(value)
    if parsed is None:
        return value
    return parsed.astimezone(timezone.utc).strftime("%H:%M UTC")


def _format_duration(seconds: int) -> str:
    """Format *seconds* the way the design mock does.

    Seconds under a minute are exact because that is the range a stalled turn
    is judged in; above that the minutes (and hours) carry the meaning.
    """
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min {seconds % 60} s"
    if seconds < 86400:
        return f"{seconds // 3600} h {(seconds % 3600) // 60} min"
    return f"{seconds // 86400} d {(seconds % 86400) // 3600} h"


def _elapsed(start: str) -> str:
    """Return a coarse but precise elapsed time, like the design mock."""
    parsed = _parse_datetime(start)
    if parsed is None:
        return "0 s"
    seconds = max(0, int((datetime.now(timezone.utc) - parsed).total_seconds()))
    return _format_duration(seconds)


def strip_footer(body: str) -> str:
    """Remove the bot footer from *body* when it ends with one.

    Public because the JSON API has to hand the same reply text to the question
    parser that the ticket page renders; two footer-stripping rules would let
    the page and the API disagree about which callouts are questions.
    """
    index = body.rfind(_FOOTER_MARKER)
    if index != -1 and body.rstrip().endswith("*"):
        return body[:index]
    return body


def _cut_label(text: str) -> str:
    """Cut a one-line label at :data:`OUTLINE_LABEL_CHARS` characters."""
    if len(text) > OUTLINE_LABEL_CHARS:
        return text[: OUTLINE_LABEL_CHARS - 1] + "…"
    return text


def _outline_label(plain: str) -> str:
    """Return the first non-empty line of *plain*, cut to an outline label.

    A reply that opens with a blank line, a heading marker or an empty code
    fence line is labelled by its first line with words on it.  An empty body
    gives an empty label.
    """
    for line in plain.splitlines():
        stripped = line.strip()
        if stripped:
            return _cut_label(stripped)
    return ""


def _agent_label(comment: LocalComment) -> str:
    """Return an agent reply's outline label: its summary, else its first line.

    The summary is cut like any other label, so the label the page renders
    for a reply whose summary has already landed is the same one the poll
    hands over to replace a fallback with.
    """
    summary = (comment.summary or "").strip()
    if summary:
        return _cut_label(summary)
    return _outline_label(markdown_to_text(strip_footer(comment.body)))


def _is_long(text: str) -> bool:
    return len(text) > _LONG_BODY or text.count("\n") >= _LONG_LINES


def _context_meta(tokens: int, used_model: str | None) -> MetaItem:
    """Abbreviate a reply's context count for the agent header.

    Below a thousand the exact number is already short (``850 tok``) and
    rounding it would throw away the only detail it carries.  Above that the
    label rounds to the nearest thousand, half up: Python's ``round`` rounds
    halves to even, so ``2,500`` would come out as ``2k`` where half up gives
    ``3k``.  The untruncated count stays in the hover text, with the model the
    turn really used when the harness reported one: the header has no room for
    another label and a phone cannot hover.
    """
    title = f"{tokens:,} tokens of context"
    if used_model:
        title += f" · {used_model}"
    if tokens < 1_000:
        return MetaItem(f"{tokens} tok", title)
    return MetaItem(f"{(tokens + 500) // 1_000}k tok", title)


def _reply_meta(comment: LocalComment) -> tuple[MetaItem, ...]:
    """Return the header's text metadata for an agent reply.

    The stored fields carry the count, so this never parses the footer's kind
    string; the model is not text here because the header shows it as a dot.
    """
    if comment.context_tokens is None:
        return ()
    return (_context_meta(comment.context_tokens, comment.used_model),)


def newest_agent_reply_in(comments: list[LocalComment]) -> LocalComment | None:
    """Return the newest agent reply among *comments*, or None."""
    return next(
        (comment for comment in reversed(comments) if is_agent_kind(comment.kind)),
        None,
    )


def newest_agent_reply(ticket: LocalTicket) -> LocalComment | None:
    """Return the ticket's newest agent reply, or None when it has none.

    The voice queue and the ticket page's Voice mode link both need this one:
    the queue reads the reply it returns, and the link's condition is that
    there is something to read.  One helper keeps them from disagreeing about
    which reply counts, and about whether a reply exists at all.
    """
    return newest_agent_reply_in(ticket.comments)


def context_label(comments: list[LocalComment]) -> str:
    """Return the Details panel's Context row for *comments*.

    Only the newest agent reply is read, never an older one: the count
    describes the conversation as of that turn, so falling back would show a
    stale figure as if it were current.  A newest reply with no stored count
    (a plain ``final`` reply) shows an em dash, exactly like a ticket with no
    agent reply at all.
    """
    reply = newest_agent_reply_in(comments)
    if reply is None or reply.context_tokens is None:
        return "—"
    return f"{reply.context_tokens:,} tokens"


def last_ran_on(comments: list[LocalComment]) -> str:
    """Return the Details panel's Last ran on row for *comments*.

    Like the Context row it reads only the newest agent reply, so an older
    turn's model is never shown as if it were the current one.  This row is
    the phone's only path to the real model, because the header's hover text
    cannot be reached without a pointer.
    """
    reply = newest_agent_reply_in(comments)
    if reply is None:
        return "—"
    return reply.used_model or "—"


def model_dot_for(model_id: str | None, models: Mapping[str, str]) -> ModelDot | None:
    """Return the header dot for a stored model id, or None when there is none.

    The stored field carries the resolved id, not the alias, so the alias is
    looked up in the ordered ``config.models`` map: the first alias with that
    id wins, and its position picks the colour.  An id no alias maps to is
    still a real model (a ``Model:`` label can name one directly), so it keeps
    a dot, grey, with the id itself as its text.
    """
    if not model_id:
        return None
    for index, (alias, value) in enumerate(models.items()):
        if alias and value == model_id:
            return ModelDot(index % MODEL_DOT_COLORS, f"{alias} ({model_id})")
    return ModelDot(None, model_id)


def composer_emoji(models: Mapping[str, str]) -> dict[str, str]:
    """Return the marker emoji of every selectable alias.

    The composer offers the configured aliases in configuration order, and an
    alias's label must carry the colour its own position gives it, not the
    first position of an id two aliases share.
    """
    return {
        alias: MODEL_EMOJI[index % MODEL_DOT_COLORS]
        for index, alias in enumerate(models)
        if alias
    }


def _notice_text(plain: str) -> str:
    """Turn visible plain text into the label of a system notice."""
    notice = plain.strip()
    if notice.startswith("Symphony: "):
        notice = notice[len("Symphony: ") :]
    return notice or "Symphony notice"


def _file_chips(
    ticket_id: str, html: str, files: list[LocalFile]
) -> tuple[FileChip, ...]:
    """Return chips for files the rendered comment does not already show.

    A link whose target is a stored file's ``/files/`` URL renders it as a
    download, so a chip under the same comment would repeat it.  An image
    target renders inline only when the stored name is an inline image type;
    the page serves every other type as an attachment, so Markdown image
    syntax on e.g. an ``.html`` file still leaves the chip as the way to reach
    it.  An audio or video target is hidden only by an actual ``<audio>`` or
    ``<video>`` player, not by any element carrying the same URL, so a media
    image left as an ``<img>`` behind another link still gets its player below.
    The check looks for the exact attribute value in the rendered HTML rather
    than the URL in the raw body: a URL inside a code fence is displayed, not
    linked, and must still get its chip.
    """
    chips = chips_for(ticket_id, files)
    visible: list[FileChip] = []
    for chip in chips:
        # A media chip is hidden only by a player, never by an ordinary link
        # or an <img> that happens to carry the same URL: a media image wrapped
        # in another link is left as an <img>, and the chip below is then the
        # only way to play it.  The URL is already restricted to the canonical
        # upload shape, so escaping it for the pattern is enough.
        if chip.audio:
            if re.search(rf'<audio\b[^>]*\bsrc="{re.escape(chip.url)}"', html):
                continue
            visible.append(chip)
            continue
        if chip.video:
            if re.search(rf'<video\b[^>]*\bsrc="{re.escape(chip.url)}"', html):
                continue
            visible.append(chip)
            continue
        if f'href="{chip.url}"' in html:
            continue
        if chip.image and f'src="{chip.url}"' in html:
            continue
        visible.append(chip)
    return tuple(visible)


# ---------------------------------------------------------------------------
# Entry assembly
# ---------------------------------------------------------------------------


def _entry_body(
    comment: LocalComment,
    ticket_id: str,
    *,
    speech_enabled: bool = False,
    models: Mapping[str, str] | None = None,
) -> Entry:
    kind = comment.kind
    created_at = comment.created_at
    clock = _clock(created_at)

    if kind is None:
        html = render_markdown(comment.body)
        return Entry(
            kind="user",
            who="You",
            created_at=created_at,
            clock=clock,
            html=html,
            markdown=comment.body,
            label=_outline_label(markdown_to_text(comment.body)),
            files=_file_chips(ticket_id, html, comment.files),
        )

    body = strip_footer(comment.body)

    if kind == "workspace":
        restored = body.lstrip().startswith("**Restored**")
        return Entry(
            kind="notice",
            created_at=created_at,
            clock=clock,
            notice="Session restored" if restored else "Workspace ready",
        )

    if is_agent_kind(kind):
        markdown = body.strip()
        html = render_markdown_sections(body, f"reply-{comment.id}")
        return Entry(
            kind="agent",
            who="Agent",
            created_at=created_at,
            clock=clock,
            html=html,
            markdown=markdown,
            label=_agent_label(comment),
            # No body means there is nothing to read: an empty reply gets no
            # button, exactly as it gets no copy button.
            speech_url=(
                f"/api/tickets/{ticket_id}/comments/{comment.id}/speech"
                if speech_enabled and markdown
                else ""
            ),
            meta=_reply_meta(comment),
            model_dot=model_dot_for(comment.requested_model, models or {}),
            files=_file_chips(ticket_id, html, comment.files),
            anchor=f"reply-{comment.id}",
        )

    if kind == "error":
        text = _ERROR_PREFIX_RE.sub("", body.strip())
        retry_action = f"/tickets/{ticket_id}/retry"
        if not _is_long(text):
            return Entry(
                kind="error",
                created_at=created_at,
                clock=clock,
                html=render_markdown(text),
                retry_action=retry_action,
            )
        # Keep the lead line visible and hide the rest behind the toggle, like
        # the design mock.  A body that has no lead line (or starts with a
        # code fence) is hidden whole.
        head, separator, rest = text.partition("\n")
        if separator and head and not head.lstrip().startswith("```"):
            return Entry(
                kind="error",
                created_at=created_at,
                clock=clock,
                html=render_markdown(head),
                long=True,
                detail_html=render_markdown(rest),
                retry_action=retry_action,
            )
        return Entry(
            kind="error",
            created_at=created_at,
            clock=clock,
            long=True,
            detail_html=render_markdown(text),
            retry_action=retry_action,
        )

    text = body.strip()
    plain = markdown_to_text(text)
    if "\n" not in plain and len(plain) <= _SHORT_NOTICE:
        return Entry(
            kind="notice",
            created_at=created_at,
            clock=clock,
            notice=_notice_text(plain),
        )
    return Entry(
        kind="warning",
        created_at=created_at,
        clock=clock,
        html=render_markdown(text),
    )


def build_entries(
    ticket: LocalTicket,
    *,
    unread_from: int | None = None,
    speech_enabled: bool = False,
    models: Mapping[str, str] | None = None,
) -> tuple[Entry, ...]:
    """Return the thread entries, oldest first, starting with the ticket text.

    ``unread_from`` is the index in ``ticket.comments`` of the seen marker, or
    ``None`` when nothing has been seen.  Every comment after it carries the
    "New" badge.  This is only used when the page is rendered: a later poll
    appends entries that are new by construction.  ``speech_enabled`` is the
    daemon's one gate for the speak button, applied to every agent reply here
    and in the poll so an entry cannot tell the two paths apart.  ``models`` is
    the configured alias map, used for the agent header's model dot.
    """
    description_html = render_markdown(ticket.description)
    entries = [
        Entry(
            kind="user",
            who="Ticket text",
            created_at=ticket.created_at,
            clock=_clock(ticket.created_at),
            html=description_html,
            markdown=ticket.description,
            label=_outline_label(markdown_to_text(ticket.description)),
            files=_file_chips(ticket.id, description_html, ticket.files),
        )
    ]
    for index, comment in enumerate(ticket.comments):
        new = unread_from is None or index > unread_from
        entries.append(
            entry_for(
                comment,
                new=new,
                ticket_id=ticket.id,
                speech_enabled=speech_enabled,
                models=models,
            )
        )
    return tuple(entries)


def entry_for(
    comment: LocalComment,
    *,
    new: bool = False,
    ticket_id: str,
    speech_enabled: bool = False,
    models: Mapping[str, str] | None = None,
) -> Entry:
    """Return the display entry for one stored comment."""
    entry = _entry_body(
        comment, ticket_id, speech_enabled=speech_enabled, models=models
    )
    return replace(entry, new=True) if new else entry


def _retry_on_newest_error(entries: tuple[Entry, ...]) -> tuple[Entry, ...]:
    """Mark the newest error alert as the only one offering Retry.

    Entries are never re-rendered, so the poll cannot take the button away
    from an older alert; the page script reconciles this on every poll.  Doing
    it here too keeps the initial page correct without script, where the Retry
    is the form's only fallback.
    """
    for index in range(len(entries) - 1, -1, -1):
        if entries[index].kind == "error":
            return (
                entries[:index]
                + (replace(entries[index], retry_visible=True),)
                + entries[index + 1 :]
            )
    return entries


def state_action_target(
    request: Request, ticket: LocalTicket, action: str
) -> str | None:
    """Return the state *action* moves *ticket* to, or None when not allowed.

    Reopen is decided here, at the moment of the click, by reading the
    ``StateManager`` (never writing it):

    * a state entry still exists -> Needs Input.  The daemon tracks the ticket,
      so a reply resumes the session through the normal path instead of
      leaving it "working" with nothing running.
    * no state entry -> In Progress.  The orchestrator's new-ticket pipeline
      picks it up and itself ends in Needs Input, with or without a session
      snapshot.  Send stays unavailable until then, which is what protects a
      reply written on the path that has no snapshot.

    Parked follows the same rule as Done: the daemon cleans up a parked
    ticket's workspace like a finished one, so whether it still tracks the
    ticket decides where Reopen can safely land.

    A projectless ticket has no repository or ``.symphony/serve`` script, so
    ``qa`` is never allowed for it.
    """
    if ticket.no_project and action == "qa":
        return None
    if ticket.state in READ_ONLY_STATES and action == "reopen":
        return (
            STATE_NEEDS_INPUT
            if _state_entry(request, ticket.id) is not None
            else STATE_IN_PROGRESS
        )
    return STATE_ACTIONS.get(ticket.state, {}).get(action)


def available_state_actions(request: Request, ticket: LocalTicket) -> tuple[str, ...]:
    """Return the state actions this ticket may take right now."""
    return tuple(
        action
        for action in STATE_ACTIONS.get(ticket.state, {})
        if state_action_target(request, ticket, action) is not None
    )


def _seen_index(ticket: LocalTicket) -> int | None:
    """Return the comment index the page has seen up to, or None."""
    if ticket.seen_comment_id is None:
        return None
    return next(
        (i for i, c in enumerate(ticket.comments) if c.id == ticket.seen_comment_id),
        None,
    )


# ---------------------------------------------------------------------------
# Page assembly
# ---------------------------------------------------------------------------


def _state_entry(request: Request, ticket_id: str) -> TicketState | None:
    """Read the ticket's StateManager entry without mutating anything."""
    for entry in list(request.app.state.tickets):
        if entry.ticket_id == ticket_id:
            return entry
    return None


def retry_allowed(request: Request, ticket_id: str) -> bool:
    """Whether Retry should be accepted for *ticket_id* right now.

    This is only the failed-turn half; the store checks Needs Input inside its
    locked append transaction, where a state change cannot race it.  The
    read here is deliberately side-effect free.
    """
    return turn_failed(_state_entry(request, ticket_id))


def page_for(
    request: Request, ticket: LocalTicket, *, include_entries: bool = True
) -> TicketPage:
    state_entry = _state_entry(request, ticket.id)
    state_class, state_label = _STATE_TAGS.get(
        ticket.state, ("state--input", ticket.state)
    )
    working_for = (
        _elapsed(ticket.state_changed_at) if ticket.state == STATE_IN_PROGRESS else None
    )
    last_output_ago: str | None = None
    if working_for is not None and request.app.turn_activity is not None:
        output_age = request.app.turn_activity.output_age(ticket.id)
        if output_age is not None:
            last_output_ago = _format_duration(max(0, int(output_age)))
    title = display_title(ticket)
    all_projects = request.app.store.list_projects(include_archived=True)
    projects = projects_by_id(all_projects)
    names = repo_names(all_projects)
    repo_label, repo_url = ticket_repo(ticket, projects, names)
    project = projects.get(ticket.project_id) if ticket.project_id is not None else None
    secrets_url = ""
    secret_count: int | None = None
    if project is not None:
        secrets_url = f"/projects/secrets?{urlencode({'url': project.url})}"
        # Only the full page shows the count.  The three-second poll also
        # builds this page (without entries) and never uses it, so it must
        # not reread the secrets file on every tick.
        if include_entries:
            secret_names = read_names(secrets_path(request, project.url))
            if secret_names is not None:
                secret_count = len(secret_names)
    last_comment_id = ticket.comments[-1].id if ticket.comments else ""
    # An empty alias is not a selectable choice: "" is the Default option.
    models = request.app.config.models
    composer_models = tuple(alias for alias in models if alias)
    composer_markers = composer_emoji(models)
    # A stored alias the configuration no longer defines reads as Default, like
    # the editor's field.
    composer_model = (
        ticket.model
        if ticket.model is not None and ticket.model in composer_models
        else ""
    )
    # Retry belongs to the newest error alert: only a Needs Input ticket whose
    # last turn (or workspace setup) failed has anything to retry.  It is
    # computed before the entries so the initial page can show the button
    # without waiting for the script.
    retry = ticket.state == STATE_NEEDS_INPUT and turn_failed(state_entry)
    # The Voice mode link reads this ticket's newest reply first, even one
    # already heard, so it needs the speech gate (both keys, or /voice is a
    # 404), the states the voice-reply endpoint accepts, and a reply to read.
    voicable = newest_agent_reply(ticket) is not None
    voice_url = (
        f"/voice?ticket={ticket.id}"
        if request.app.speech_enabled and ticket.state in REPLY_STATES and voicable
        else ""
    )
    entries: tuple[Entry, ...] = ()
    if include_entries:
        entries = build_entries(
            ticket,
            unread_from=_seen_index(ticket),
            speech_enabled=request.app.speech_enabled,
            models=models,
        )
        if retry:
            entries = _retry_on_newest_error(entries)
    page = TicketPage(
        ticket=ticket,
        title=title,
        repo=repo_label,
        repo_url=repo_url,
        secrets_url=secrets_url,
        secret_count=secret_count,
        state_class=state_class,
        state_label=state_label,
        branch=state_entry.branch if state_entry else "",
        model=ticket.model or "Default",
        context=context_label(ticket.comments),
        last_ran_on=last_ran_on(ticket.comments),
        workspace=state_entry.workspace_path if state_entry else None,
        session=state_entry.session_id if state_entry else None,
        entries=entries,
        working_for=working_for,
        last_output_ago=last_output_ago,
        # The token is the Send idempotency token.  It is rendered on every
        # composer page, not only when Send is allowed, so that a state change
        # picked up by the poll re-enables Send without a fresh fragment.
        token=secrets.token_urlsafe(24),
        # Retry gets its own token rather than sharing Send's: the two actions
        # are independent requests, so a lost Retry response must not make the
        # next Send look like a duplicate (and clear the reply text).
        retry_token=secrets.token_urlsafe(24),
        has_composer=ticket.state not in READ_ONLY_STATES,
        read_only_text=_READ_ONLY_TEXTS.get(ticket.state, ""),
        voice_url=voice_url,
        state_actions=available_state_actions(request, ticket),
        reply_draft=ticket.reply_draft,
        reply_draft_saved_at=ticket.reply_draft_saved_at,
        reply_answers_json=(
            ticket.reply_answers.model_dump_json() if ticket.reply_answers else "null"
        ),
        reply_notes_json=(
            ticket.reply_notes.model_dump_json() if ticket.reply_notes else "null"
        ),
        pending_files=chips_for(ticket.id, ticket.pending_files),
        last_comment_id=last_comment_id,
        seen_comment_id=ticket.seen_comment_id,
        needs_input_count=needs_input_count(request),
        page_title=f"{ticket.id} · {title} · Symphony",
        composer_models=composer_models,
        composer_model=composer_model,
        composer_emoji=composer_markers,
        retry=retry,
        turn=ticket.state_changed_at,
        queued_token=ticket.queued_reply.token if ticket.queued_reply else "",
        queued_html=(
            render_markdown(ticket.queued_reply.body, copy_buttons=False)
            if ticket.queued_reply
            else ""
        ),
    )
    return page


def queue_snapshot(request: Request, ticket: LocalTicket) -> dict[str, object]:
    """Describe the ticket's queued reply for the page script.

    ``queued_draft`` is the composer text the queued reply froze, which is what
    tells a page whether its own text went out with it.
    """
    page = page_for(request, ticket, include_entries=False)
    return {
        "turn": page.turn,
        "queued_token": page.queued_token,
        "queued_draft": ticket.reply_draft if page.queued_token else "",
        "queued_html": render_macro("queued_reply", page),
    }


def step_view(step: TurnStep) -> StepView:
    """Return the display form of one running-turn step.

    A text step is rendered with the plain Markdown renderer, never with
    ``render_markdown_sections``: steps must never contain a question card,
    because ``questions.js`` attaches answer controls to cards and a step is
    not something a human can answer.  ``copy_buttons=False`` is for the same
    reason: the poll replaces a step's HTML as the turn moves on, so a copy
    control there would come and go with the text it copies.
    """
    if step.kind == "text":
        return StepView(
            kind="text", html=render_markdown(step.text, copy_buttons=False)
        )
    return StepView(kind="tool", tool=step.tool or "", summary=step.text)


def snapshot(
    request: Request,
    ticket: LocalTicket,
    after: str,
    steps_cursor: StepCursor | None = None,
    shown_queue_token: str = "",
) -> dict[str, object]:
    """Build the poll response for a ticket page.

    Only comments after *after* are rendered, with the same entry macro as the
    full page.  An unknown anchor yields no entries rather than replaying the
    thread.  The read is side-effect free, as GET must be.

    ``steps_cursor`` is the page's ``(turn_identifier, last_step_number)``, or
    ``None`` for a page with no steps yet.  The steps are part of the working
    line's response only: a ticket that is not In Progress has no turn to
    watch, and its page has already dropped the block.  ``reply_anchor`` and
    ``reply_summary`` name the newest agent reply and its stored summary, which
    is the outline label of the entry when one exists.

    ``new_consuming_comment_ids`` names the comments in this delta that
    consumed the composer, and ``new_consuming_bodies`` maps each to its body.
    The page drops what those bodies carried when one is not its own committed
    Send, because the store has already cleared it; a Retry or agent-API reply
    leaves the composer alone.
    """
    # Header data only: rendering the whole thread here and then throwing it
    # away to render the delta again is the poll's dominant cost.
    page = page_for(request, ticket, include_entries=False)
    if after:
        ids = [comment.id for comment in ticket.comments]
        newer = ticket.comments[ids.index(after) + 1 :] if after in ids else []
    else:
        # The page was rendered with no comments at all; anything that exists
        # now is new to it.
        newer = list(ticket.comments)
    newer_entries = [
        entry_for(
            comment,
            ticket_id=ticket.id,
            speech_enabled=request.app.speech_enabled,
            models=request.app.config.models,
        )
        for comment in newer
    ]

    steps_html = ""
    steps_turn = ""
    steps_last = 0
    steps_total = 0
    steps_replace = False
    activity = request.app.turn_activity
    if page.working_for and activity is not None:
        step_page = activity.read_steps(ticket.id, steps_cursor)
        steps_html = "".join(
            render_macro("step_item", step_view(step)) for step in step_page.steps
        )
        steps_turn = step_page.turn_identifier or ""
        steps_total = step_page.total_steps
        steps_replace = step_page.replace
        if step_page.steps:
            steps_last = step_page.steps[-1].number
        elif steps_cursor is not None and not step_page.replace:
            # Nothing new since the cursor; repeat it, because zero would ask
            # for the whole window again on the next poll.
            steps_last = steps_cursor[1]

    # Only the newest reply's summary travels, never a map of all of them: the
    # response is built every few seconds and a map would grow with the thread.
    # It is empty when the reply has no summary yet, in which case the entry
    # the poll rendered already carries the first-line fallback.
    reply = newest_agent_reply_in(ticket.comments)
    reply_summary = (reply.summary or "").strip() if reply else ""
    queued_token = ticket.queued_reply.token if ticket.queued_reply else ""
    return {
        **queue_snapshot(request, ticket),
        # Whether the queued reply the page is showing was posted, as opposed
        # to cancelled or released by a turn that did not succeed.
        "queued_delivered": bool(shown_queue_token)
        and shown_queue_token != queued_token
        and request.app.store.token_accepted(ticket.id, shown_queue_token),
        "entries_html": "".join(
            render_macro("entry", entry) for entry in newer_entries
        ),
        "last_comment_id": page.last_comment_id,
        "new_consuming_comment_ids": [
            comment.id for comment in newer if comment.consumed_composer
        ],
        "new_consuming_bodies": {
            comment.id: comment.body for comment in newer if comment.consumed_composer
        },
        "title": page.title,
        "page_title": page.page_title,
        # The Details row shows the stored model, which a Send can change.
        "model": page.model,
        # The Context row follows the newest agent reply, so a completed turn
        # updates it on the next poll without a reload.
        "context": page.context,
        # The Last ran on row follows the same reply, for the same reason.
        "last_ran_on": page.last_ran_on,
        # The composer select's value for the same stored model.  The page
        # updates it only while the user has not made a choice of their own.
        "composer_model": page.composer_model,
        "state_html": render_macro("state_tag", page),
        # The Voice mode link is off the state tag on purpose (the compact bar
        # copies that tag), so it travels as its own fragment; empty string
        # means the page has no link and the page script removes any it has.
        "voice_html": render_macro("voice_link", page),
        "actions_html": render_macro("composer_actions", page),
        "state_menu_html": render_macro("state_menu", page),
        "state_forms_html": render_macro("state_forms", page),
        "working_html": render_macro("working", page) if page.working_for else "",
        "has_composer": page.has_composer,
        "read_only_text": page.read_only_text,
        "retry": page.retry,
        "needs_input_count": page.needs_input_count,
        # The running turn's steps, as list items only: the block itself is
        # part of the full page.  ``steps_last`` is the page's next cursor.
        "steps_html": steps_html,
        "steps_turn": steps_turn,
        "steps_last": steps_last,
        "steps_total": steps_total,
        "steps_replace": steps_replace,
        # The outline label of the newest agent reply, which is its summary
        # once that has been generated.  The page cannot re-render an entry it
        # has already appended, so it replaces that one label from these two
        # values; the anchor is the reply article's id.
        "reply_anchor": f"reply-{reply.id}" if reply else "",
        "reply_summary": _cut_label(reply_summary) if reply_summary else "",
    }


def ticket_for(request: Request) -> LocalTicket | None:
    """Load the routed ticket id, or None when the route has no match."""
    match = request.match
    if match is None:
        return None
    return request.app.store.get(match.group("ticket_id"))


# ---------------------------------------------------------------------------
# Form helpers
# ---------------------------------------------------------------------------


def _form(request: Request) -> dict[str, list[str]] | None:
    """Parse an ``application/x-www-form-urlencoded`` body, or None."""
    try:
        text = request.body.decode("utf-8")
    except UnicodeDecodeError:
        return None
    try:
        return parse_qs(text, keep_blank_values=True)
    except ValueError:
        return None


def _field(form: dict[str, list[str]], name: str) -> str:
    values = form.get(name)
    return values[0] if values else ""


def _redirect(ticket_id: str) -> Response:
    return Response(status=303, headers=(("Location", f"/tickets/{ticket_id}"),))


def _not_found() -> Response:
    return Response.text("Not Found\n", status=404)


def _conflict() -> Response:
    return Response.text("Conflict\n", status=409)


def _bad_request() -> Response:
    return Response.text("Bad Request\n", status=400)


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


def ticket_page(request: Request) -> Response:
    """Render a started ticket; a Draft goes to the editor."""
    match = request.match
    if match is None:
        return _not_found()
    ticket = request.app.store.get(match.group("ticket_id"))
    if ticket is None:
        return _not_found()
    if ticket.state == STATE_DRAFT:
        return Response(
            status=303,
            headers=(("Location", f"/tickets/{ticket.id}/edit"),),
        )
    return Response.html(
        render(
            "ticket.html",
            app_class="app app--ticket",
            page=page_for(request, ticket),
            needs_input_count=needs_input_count(request),
            dictation_enabled=request.app.dictation_enabled,
            speech_enabled=request.app.speech_enabled,
            push_public_key=request.app.push_public_key,
        ),
        # The page carries one-time send tokens; a cached copy restored after
        # Back would hold tokens the server has already accepted.
        headers=(("Cache-Control", "no-store"),),
    )


def post_reply(request: Request) -> Response:
    """Append a human reply.  The state is deliberately not changed."""
    match = request.match
    if match is None:
        return _not_found()
    ticket = request.app.store.get(match.group("ticket_id"))
    if ticket is None:
        return _not_found()

    form = _form(request)
    if form is None:
        return _bad_request()
    body = _field(form, "body").strip()
    token = _field(form, "token").strip()
    if not body or not token or len(token) > _MAX_TOKEN_LENGTH:
        return _bad_request()

    # An absent model field means the page had no Model select, so a stored
    # model stays as it is; a submitted field (including the empty Default
    # value) is validated exactly like the editor's and stored with the reply.
    set_model = "model" in form
    model = editor.model_from_form(request, form) if set_model else None

    # The allowed-state check lives inside the store call, in the same locked
    # transaction as the append; a state check here would be racy.
    try:
        request.app.store.add_human_comment_once(
            ticket.id,
            body,
            token=token,
            model=model,
            set_model=set_model,
        )
    except ValueError:
        return _conflict()
    request.app.on_wake()
    return _redirect(ticket.id)


def post_retry(request: Request) -> Response:
    """Post the fixed "Retry." comment for a failed turn.

    The no-JavaScript path only: the Retry button submits the composer form
    here with ``formaction``, so its own token and the Model choice arrive in
    the same shape Send reads.  Retry has a narrower window than a normal
    reply: the ticket must be in Needs Input (checked inside the store's
    locked transaction) and its last turn must have failed.  A duplicate token
    is still accepted and reports success, because its first attempt did the
    work.

    The submitted composer text is not part of the Retry comment, and pending
    files stay where they are.  A browser without JavaScript has not
    autosaved what the human typed, so a body that differs from the stored
    draft is saved as the draft before the redirect re-renders it.
    """
    match = request.match
    if match is None:
        return _not_found()
    ticket = request.app.store.get(match.group("ticket_id"))
    if ticket is None:
        return _not_found()

    form = _form(request)
    if form is None:
        return _bad_request()
    token = _field(form, "retry_token").strip()
    if not token or len(token) > _MAX_TOKEN_LENGTH:
        return _bad_request()

    set_model = "model" in form
    model = editor.model_from_form(request, form) if set_model else None
    # Eligibility first, the token only when ineligible: a replay whose first
    # attempt committed after this check began must still report success.
    if not retry_allowed(request, ticket.id) and not request.app.store.token_accepted(
        ticket.id, token
    ):
        return _conflict()
    try:
        comment = request.app.store.add_human_comment_once(
            ticket.id,
            RETRY_BODY,
            token=token,
            consume_composer=False,
            model=model,
            set_model=set_model,
            retry_only=True,
        )
    except ValueError:
        return _conflict()
    # A replayed token (comment is None) must not save its stale body over a
    # draft edited or sent since the first attempt.
    if comment is not None and "body" in form:
        body = _field(form, "body")
        if body != ticket.reply_draft:
            request.app.store.set_reply_draft(ticket.id, body)
    request.app.on_wake()
    return _redirect(ticket.id)


def post_state(request: Request) -> Response:
    """Apply one state action allowed from the ticket's current state."""
    match = request.match
    if match is None:
        return _not_found()
    ticket = request.app.store.get(match.group("ticket_id"))
    if ticket is None:
        return _not_found()

    form = _form(request)
    if form is None:
        return _bad_request()
    action = _field(form, "action").strip()
    if not action:
        return _bad_request()

    target = state_action_target(request, ticket, action)
    if target is None:
        # Known action from the wrong state, or no such action.  Either way
        # the request is refused rather than silently ignored.
        return _conflict()

    if not request.app.store.set_state_if(ticket.id, frozenset({ticket.state}), target):
        # Another request changed the state between the read and the write.
        return _conflict()
    request.app.on_wake()
    return _redirect(ticket.id)
