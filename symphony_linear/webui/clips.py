"""The core of making a speech clip, shared by every front end.

Three front ends produce the same three kinds of clip: the ticket page's speak
button (a reply), voice mode (a title and a text read-back), and the agent API
(all three).  What may be spoken, which cache key and comparison body a clip
gets, and the two upstream calls live here once, so a reply the browser
generated is served to the API instead of being paid for twice and the three
rules cannot drift apart.

The views keep only what differs between them: their own gate, their own
addresses for a clip and their own response and error shapes.  The browser
answers 404 where the agent API answers 501, and the browser addresses a reply
by its route while the API addresses every clip by the opaque id the cache
gives it.

The one write is a reply's spoken summary, stored on its comment the first time
it is needed; nothing here touches the seen marker or a ticket's
``updated_at``.  Making a clip is a POST because the upstream calls cost money,
and streaming one is a read of the in-memory cache only.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from symphony_linear.local_tracker import LocalTicket, LocalTicketStore
from symphony_linear.soniox import SonioxError, stream_speech
from symphony_linear.tracker import is_agent_kind
from symphony_linear.webui import views
from symphony_linear.webui.http_types import WebUIApp
from symphony_linear.webui.summary import get_or_generate_spoken_summary
from symphony_linear.webui.ticket import strip_footer

#: The mp3 Soniox returns and every clip route sends.
SPEECH_CONTENT_TYPE = "audio/mpeg"

#: A read-back is one or two sentences.  The limit exists because the text is
#: the one thing a client may ask the daemon to speak (every other clip names a
#: comment or a ticket), so it must not become a general speech service.
MAX_READ_BACK_CHARS = 2000

#: A spoken title is capped rather than reading a pasted paragraph into the
#: queue.  The cap keeps the clip short and the text cache key bounded.
MAX_TITLE_CHARS = 200

#: Cache key prefixes.  A comment id is the unprefixed key, so these keep the
#: three kinds apart even if a tracker ever hands out a comment id that looks
#: like a hash.
_TITLE_KEY_PREFIX = "title:"
_TEXT_KEY_PREFIX = "text:"


class ClipError(Exception):
    """A clip could not be started.

    The message is safe to show to the caller: it is Soniox's own message with
    the key redacted, or one short fallback.  Both front ends answer 502 with
    it, which is why the two upstream failures share one type.
    """


@dataclass(frozen=True)
class Clip:
    """One clip request.

    ``key`` and ``body`` are the cache key and the value the entry is compared
    against, exactly as the cache stores them.  ``text`` is what is sent to
    Soniox before any listening script is written, and ``identifier`` is the
    stable value the browsing front end puts in its own address (a comment id,
    a ticket id or a text digest).
    """

    key: str
    body: str
    text: str
    identifier: str


@dataclass(frozen=True)
class ReplyClip(Clip):
    """The clip of an agent reply, whose script is stored on its comment."""

    ticket_id: str


@dataclass(frozen=True)
class ClipRefusal:
    """Text that may not be spoken, with the browser's own explanation."""

    message: str


@dataclass(frozen=True)
class StartedClip:
    """The cache entry a request maps to, and whether this request made it."""

    clip_id: str
    created: bool


def reply_clip(ticket: LocalTicket, comment_id: str) -> ReplyClip | None:
    """Return the reply clip for one comment, or ``None`` when it is unreadable.

    The acceptance rule is the ticket page's speak button's: an agent-kind
    comment whose body is not empty once the bot footer is stripped.  Sharing
    it keeps a path one route refuses from existing only in another, which
    would let a client start audio it cannot fetch or fetch a reply that must
    not be read out.
    """
    comment = next((item for item in ticket.comments if item.id == comment_id), None)
    if comment is None or not is_agent_kind(comment.kind):
        return None
    text = strip_footer(comment.body).strip()
    if not text:
        return None
    return ReplyClip(
        key=comment.id,
        body=text,
        text=text,
        identifier=comment.id,
        ticket_id=ticket.id,
    )


def title_clip(store: LocalTicketStore, ticket: LocalTicket) -> Clip:
    """Return the clip that speaks a ticket's heading and project.

    No script is written: the text is derived from the ticket, so a caller
    cannot use this route to make the daemon speak arbitrary text.
    """
    text = spoken_title(views.display_title(ticket), spoken_project(store, ticket))
    return Clip(
        key=_TITLE_KEY_PREFIX + ticket.id,
        body=text,
        text=text,
        identifier=ticket.id,
    )


def text_clip(text: str) -> Clip | ClipRefusal:
    """Return the read-back clip for *text*, or why it may not be spoken."""
    text = text.strip()
    if not text:
        return ClipRefusal("Write some text to read back.")
    if len(text) > MAX_READ_BACK_CHARS:
        return ClipRefusal(
            f"Text to read back is limited to {MAX_READ_BACK_CHARS} characters."
        )
    digest = text_digest(text)
    if digest is None:
        return ClipRefusal("That text cannot be read back.")
    return Clip(
        key=_TEXT_KEY_PREFIX + digest,
        body=digest,
        text=text,
        identifier=digest,
    )


def text_digest(text: str) -> str | None:
    """Return the sha256 of *text*, or ``None`` when it is not valid UTF-8.

    JSON can carry a lone surrogate in a ``\\ud800`` escape; it is a valid
    Python string but not valid UTF-8, and Soniox must never see it.
    """
    try:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()
    except UnicodeEncodeError:
        return None


def text_clip_key(digest: str) -> str:
    """Return the cache key of the read-back clip for *digest*.

    The digest in a read-back address is both the cache key's suffix and the
    value the entry is compared against, so the GET needs no stored text.
    """
    return _TEXT_KEY_PREFIX + digest


def spoken_project(store: LocalTicketStore, ticket: LocalTicket) -> str:
    """Return the project name to speak, or "" for a ticket with no project.

    It starts from the label the pages show, then keeps only the part after the
    last slash: an ``owner/name`` label (derived, or a saved name seeded from
    it) is read badly by text-to-speech, and the owner adds nothing when
    listening.  A ticket with no project says nothing rather than "No project".
    """
    all_projects = store.list_projects(include_archived=True)
    projects = views.projects_by_id(all_projects)
    names = views.repo_names(all_projects)
    _label, repo = views.ticket_repo(ticket, projects, names)
    if not repo:
        return ""
    return views.short_repo(repo, names).rsplit("/", 1)[-1].strip()


def spoken_title(title: str, project: str = "") -> str:
    """Return the title clip's text, capped at a word boundary when possible.

    A ticket title can be a pasted paragraph.  Cutting at the last space keeps
    the clip from ending mid-word; a title that is one long word has no such
    boundary, so it is cut at the limit rather than dropped entirely.  Only the
    title is cut, so the project prefix always survives a long title.
    """
    prefix = f"Project: {project}. Ticket: " if project else "Ticket: "
    text = prefix + title
    if len(text) <= MAX_TITLE_CHARS:
        return text
    cut = text[:MAX_TITLE_CHARS]
    boundary = cut.rfind(" ")
    if boundary > len(prefix):
        cut = cut[:boundary]
    return cut.rstrip()


def start_reply_clip(app: WebUIApp, clip: ReplyClip) -> StartedClip:
    """Return the cached reply clip, or make it, script included.

    The cache is checked first, so a clip that already exists costs neither
    upstream call.  Soniox speaks the reply's stored spoken summary, never the
    reply text itself; a reply without one gets it written and stored here.
    """
    entry = app.speech_cache.entry(clip.key, clip.body)
    if entry is not None:
        return StartedClip(entry.clip_id, created=False)
    webui = app.config.webui
    # Both views check their gate before calling, so a missing key here is a
    # programming error rather than a configuration a caller can reach.
    assert webui is not None and webui.anthropic_api_key is not None
    script = get_or_generate_spoken_summary(
        app.store,
        clip.ticket_id,
        clip.identifier,
        api_key=webui.anthropic_api_key.strip(),
        base_url=webui.anthropic_base_url,
    )
    if script is None:
        raise ClipError("Could not summarise the reply. Try again.")
    # The wait for the script can outlast another request's whole clip.
    entry = app.speech_cache.entry(clip.key, clip.body)
    if entry is not None:
        return StartedClip(entry.clip_id, created=False)
    return _fill(app, clip, script)


def start_plain_clip(app: WebUIApp, clip: Clip) -> StartedClip:
    """Return the cached clip for *clip*, or make it from its text directly."""
    entry = app.speech_cache.entry(clip.key, clip.body)
    if entry is not None:
        return StartedClip(entry.clip_id, created=False)
    return _fill(app, clip, clip.text)


def _fill(app: WebUIApp, clip: Clip, text: str) -> StartedClip:
    """Start one Soniox stream and fill a cache entry from it in the background.

    Waits only for the status and headers, so a refusal is raised as
    :class:`ClipError` before anything is cached.  A lost race closes the
    unused stream and reports the entry the winner stored, which is the one the
    caller must address.
    """
    webui = app.config.webui
    assert webui is not None and webui.soniox_api_key is not None
    try:
        stream = stream_speech(
            text,
            api_key=webui.soniox_api_key.strip(),
            voice=webui.tts_voice,
            speed=webui.tts_speed,
            region=webui.soniox_region,
        )
    except SonioxError as exc:
        raise ClipError(str(exc)) from None
    entry, stored = app.speech_cache.start_filling(clip.key, clip.body, stream)
    if not stored:
        # Another request won the race while the script and the request were
        # being made.  Its producer owns the entry, so this stream is unused.
        stream.close()
    return StartedClip(entry.clip_id, created=stored)
