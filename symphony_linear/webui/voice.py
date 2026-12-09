"""Voice mode: the queue of replies to read and the two extra clips.

Voice mode hands the driving user one Needs Input ticket at a time.  The page
itself is a shell today; this module serves it and the JSON behind it.

Three kinds of audio share :class:`~symphony_linear.webui.speech.SpeechCache`
with the ticket page's speak button, so they must not share keys: a comment id
is the plain key, and the title and read-back clips carry a ``title:`` or
``text:`` prefix.  The read-back GET address carries a hash of the text rather
than the text itself, because an address ends up in the browser's history and
in any proxy log in front of the daemon.  Its cache entry compares against the
hash, which is unique per text, so an entry is never served for text it was
not made from.

The queue is a GET and therefore read-only: it reuses the home page's Needs
Input group and ``views.unread_comments`` instead of re-sorting or re-deciding
what "unread" means, and it never advances the seen marker.  The seen marker
stays a POST from the page, after the reply has actually been heard.

Every route here is registered only when :func:`speech_is_enabled` holds, and
each view checks the same condition again so a bypassed route table still
cannot reach Soniox.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from typing import Any

from symphony_linear.local_tracker import (
    REPLY_STATES,
    STATE_NEEDS_INPUT,
    LocalComment,
    LocalTicket,
    display_title,
)
from symphony_linear.soniox import SonioxError, stream_speech
from symphony_linear.webui import views
from symphony_linear.webui.http_types import Request, Response
from symphony_linear.webui.templates import render
from symphony_linear.webui.ticket import (
    MAX_TOKEN_LENGTH,
    newest_agent_reply,
    ticket_for,
)

logger = logging.getLogger(__name__)

_NO_STORE = (("Cache-Control", "no-store"),)

_SPEECH_CONTENT_TYPE = "audio/mpeg"

#: A read-back is one or two sentences.  The limit exists because the text is
#: the one thing a client may ask the daemon to speak (every other route names
#: a comment or a ticket), so it must not become a general speech service.
_MAX_READ_BACK_CHARS = 2000

#: A spoken title is capped rather than reading a pasted paragraph into the
#: queue.  The cap keeps the clip short and the text cache key bounded.
_MAX_TITLE_CHARS = 200

#: Cache key prefixes.  A comment id is the unprefixed key, so these keep the
#: three kinds apart even if a tracker ever hands out a comment id that looks
#: like a hash.
_TITLE_KEY_PREFIX = "title:"
_TEXT_KEY_PREFIX = "text:"


def _json(payload: object, *, status: int = 200) -> Response:
    return Response.text(
        json.dumps(payload, ensure_ascii=False),
        status=status,
        content_type="application/json; charset=utf-8",
        headers=_NO_STORE,
    )


def _error(message: str, *, status: int) -> Response:
    return _json({"error": message}, status=status)


def _body(request: Request) -> dict[str, Any] | None:
    """Parse a JSON object body, or return None."""
    if not request.body:
        return None
    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _text(payload: dict[str, Any], name: str) -> str:
    value = payload.get(name)
    return value if isinstance(value, str) else ""


def _refusal(request: Request) -> Response | None:
    """Return the shared gate's refusal, or None when speech is configured."""
    if not request.app.speech_enabled:
        return _error("Speech is not configured.", status=404)
    return None


def _start_audio(
    request: Request, key: str, body: str, text: str, url: str
) -> Response:
    """Start one clip, or answer the one already in the cache.

    *key* is the cache key, *body* what the entry is compared against (the
    text for a title, its hash for a read-back), *text* what Soniox speaks and
    *url* the GET address the page should play.  An existing entry, complete or
    still filling, answers before Soniox is called, so a repeat click costs
    nothing.

    A refusal before any audio exists answers 502 with Soniox's own readable
    message, never a mirrored 401: the browser would read that as "your Basic
    password is wrong" and prompt again.
    """
    cache = request.app.speech_cache
    if cache.entry(key, body) is not None:
        return _json({"url": url})

    webui = request.app.config.webui
    # ``speech_enabled`` means both keys are present, so Soniox's is too.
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
        return _error(str(exc), status=502)

    if not cache.start_filling(key, body, stream):
        # Another request won the race and its producer owns the entry.
        stream.close()
    return _json({"url": url})


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------


def voice_page(request: Request) -> Response:
    """Render the voice mode shell.

    Markup only: the script that turns the states into behaviour, the tones and
    the styles are a separate change.  The page is a GET, so it writes nothing.
    """
    refusal = _refusal(request)
    if refusal is not None:
        return refusal
    return Response.html(
        render(
            "voice.html",
            app_class="app app--voice",
            needs_input_count=views.needs_input_count(request),
            push_public_key=request.app.push_public_key,
        ),
        # A cached page keeps its script URL, and that URL is immutable for a
        # year (see static.serve_static).  After a checkout and daemon restart
        # the browser would then run the old voice.js against the new page and
        # miss fixes such as the empty-queue hint.  The page is a tiny dynamic
        # render, so no-store is cheaper than a versioned page URL.
        headers=_NO_STORE,
    )


# ---------------------------------------------------------------------------
# The queue
# ---------------------------------------------------------------------------


def _queue_item(ticket: LocalTicket, reply: LocalComment) -> dict[str, Any]:
    """Return one queue item: the ticket, its newest reply and its addresses.

    The page builds every request from these URLs so the route table stays the
    only place they are defined.  ``state`` is the tracker state, which the
    page shows beside the identifier: the queue normally offers only Needs
    Input tickets, but a pinned one may be in QA.
    """
    base = f"/api/tickets/{ticket.id}"
    return {
        "id": ticket.id,
        "identifier": ticket.identifier,
        "state": ticket.state,
        "title": display_title(ticket),
        "url": f"/tickets/{ticket.id}",
        "comment_id": reply.id,
        "reply_speech_url": f"{base}/comments/{reply.id}/speech",
        "title_speech_url": f"{base}/title-speech",
        "seen_url": f"{base}/seen",
        "reply_url": f"{base}/voice-reply",
        "state_url": f"{base}/state",
    }


def api_voice_queue(request: Request) -> Response:
    """List the tickets to read, in the home page's Needs Input order.

    An item is offered when its newest agent reply is one the seen marker has
    not passed.  A ticket whose latest reply has been heard is finished with; a
    ticket with no reply at all has nothing to read.  A failed ticket is not
    excluded: its last turn may have posted an error after an earlier reply the
    human has still not heard, and that reply is readable.  The error notice
    itself is not an agent reply and is never read.  Unreadness comes from
    ``views.unread_comments``, so the queue and the list agree about which
    replies are new; the list can also be unread because of an error, which the
    queue has nothing to say about.

    ``?ticket=<id>`` is the ticket page's Voice mode link: it pins that ticket
    to the front of the queue so it is read first, and deliberately without the
    unread check, because the human asked for that ticket by name and may want
    a reply they have already heard played in full.  The state must still be
    one the voice-reply endpoint accepts (Needs Input or QA), which QA tickets
    also satisfy even though the home list never offers them.  Anything else
    (an unknown id, another state, no agent reply) leaves the parameter ignored
    rather than failing the queue, and the pinned ticket is removed from the
    rest of the list so it is never offered twice.

    Read-only: the list, the state snapshot and the marker are all read.
    """
    refusal = _refusal(request)
    if refusal is not None:
        return refusal

    pinned_id = (request.query.get("ticket") or [""])[0]
    pinned: str | None = None
    items: list[dict[str, Any]] = []
    if pinned_id:
        pinned_ticket = request.app.store.get(pinned_id)
        if pinned_ticket is not None and pinned_ticket.state in REPLY_STATES:
            pinned_reply = newest_agent_reply(pinned_ticket)
            if pinned_reply is not None:
                pinned = pinned_ticket.id
                items.append(_queue_item(pinned_ticket, pinned_reply))

    page = views.home_list(request)
    group = next(group for group in page.groups if group.title == STATE_NEEDS_INPUT)
    tickets = {ticket.id: ticket for ticket in request.app.store.list_tickets()}
    for row in group.rows:
        if row.id == pinned:
            continue
        ticket = tickets.get(row.id)
        if ticket is None:
            continue
        newest_reply = newest_agent_reply(ticket)
        if newest_reply is None:
            continue
        unread_ids = {comment.id for comment in views.unread_comments(ticket)}
        if newest_reply.id not in unread_ids:
            continue
        items.append(_queue_item(ticket, newest_reply))
    return _json(items)


# ---------------------------------------------------------------------------
# The reply
# ---------------------------------------------------------------------------


def api_voice_reply(request: Request) -> Response:
    """Append a voice reply without consuming the browser composer.

    The browser's Send owns the composer: its draft text, card answers and
    pending attachments were written for that reply, so posting consumes them.
    Voice mode speaks its own text and never touched the composer, so a reply
    from it must leave all three exactly as another tab left them.  The endpoint
    is separate rather than a flag on ``/reply`` so a client cannot ask for the
    non-consuming path outside voice mode's gate.

    The idempotency token is the same client-generated one: a retry after a lost
    response reuses it and the store reports the first comment as a duplicate.
    """
    refusal = _refusal(request)
    if refusal is not None:
        return refusal
    ticket = ticket_for(request)
    if ticket is None:
        return _error("Ticket not found.", status=404)
    payload = _body(request)
    if payload is None:
        return _error("Bad request.", status=400)
    body = _text(payload, "body").strip()
    token = _text(payload, "token").strip()
    if not body or not token or len(token) > MAX_TOKEN_LENGTH:
        return _error("Write a reply first.", status=400)
    try:
        comment = request.app.store.add_human_comment_once(
            ticket.id,
            body,
            token=token,
            consume_composer=False,
        )
    except ValueError:
        return _error(
            "This ticket cannot take a reply now. The agent may be working, "
            "or the ticket may have moved on; reload the page.",
            status=409,
        )
    request.app.on_wake()
    return _json(
        {
            "token": secrets.token_urlsafe(24),
            "duplicate": comment is None,
        }
    )


# ---------------------------------------------------------------------------
# The title clip
# ---------------------------------------------------------------------------


def _spoken_project(request: Request, repo: str) -> str:
    """Return the project name to speak, or "" for a ticket with no project.

    It starts from the label the pages show, then keeps only the part after the
    last slash: an ``owner/name`` label (derived, or a saved name seeded from
    it) is read badly by text-to-speech, and the owner adds nothing when
    listening.  A ticket with no project says nothing rather than "No project".
    """
    if not repo.strip():
        return ""
    names = views.repo_names(request.app.store.list_repos())
    return views.short_repo(repo, names).rsplit("/", 1)[-1].strip()


def _spoken_title(title: str, project: str = "") -> str:
    """Return the title clip's text, capped at a word boundary when possible.

    A ticket title can be a pasted paragraph.  Cutting at the last space keeps
    the clip from ending mid-word; a title that is one long word has no such
    boundary, so it is cut at the limit rather than dropped entirely.  Only the
    title is cut, so the project prefix always survives a long title.
    """
    prefix = f"Project: {project}. Ticket: " if project else "Ticket: "
    text = prefix + title
    if len(text) <= _MAX_TITLE_CHARS:
        return text
    cut = text[:_MAX_TITLE_CHARS]
    boundary = cut.rfind(" ")
    if boundary > len(prefix):
        cut = cut[:boundary]
    return cut.rstrip()


def _title_clip(request: Request) -> tuple[str, str, str] | Response:
    """Return ``(key, text, url)`` for the routed ticket's title clip."""
    ticket = ticket_for(request)
    if ticket is None:
        return _error("Ticket not found.", status=404)
    text = _spoken_title(display_title(ticket), _spoken_project(request, ticket.repo))
    return _TITLE_KEY_PREFIX + ticket.id, text, f"/api/tickets/{ticket.id}/title-speech"


def api_title_speech(request: Request) -> Response:
    """Speak the ticket's heading without asking Anthropic for a script.

    It takes only the ticket id: the text is derived from the ticket, exactly
    like the reply route derives its text from the comment, so neither route
    can be used to make the daemon speak arbitrary text.
    """
    refusal = _refusal(request)
    if refusal is not None:
        return refusal
    resolved = _title_clip(request)
    if isinstance(resolved, Response):
        return resolved
    key, text, url = resolved
    return _start_audio(request, key, text, text, url)


def api_title_speech_audio(request: Request) -> Response:
    """Stream the title clip's audio, never creating it.

    The address is stable per ticket, so the page may keep it across a poll;
    a title that changed regenerates because the entry is compared against the
    current text.
    """
    refusal = _refusal(request)
    if refusal is not None:
        return refusal
    resolved = _title_clip(request)
    if isinstance(resolved, Response):
        return resolved
    key, text, _url = resolved
    entry = request.app.speech_cache.entry(key, text)
    if entry is None:
        return _error("No audio for that title.", status=404)
    return Response(
        content_type=_SPEECH_CONTENT_TYPE,
        headers=_NO_STORE,
        body_chunks=entry.iter_chunks(),
    )


# ---------------------------------------------------------------------------
# Reading arbitrary text back
# ---------------------------------------------------------------------------


def api_speech_text(request: Request) -> Response:
    """Make audio of one capped piece of text, and answer with its GET address.

    This is the only route that accepts text rather than naming a stored
    object.  It stays a POST because every uncached call costs money, and the
    cap keeps it from becoming a general speech service; the same-origin check
    on POST keeps another site from spending the configured key.

    The GET address embeds a hash of the text, never the text: an address lands
    in the browser's history and in any proxy log in front of the daemon.  The
    cache entry is keyed by that hash and compares against it, so two texts can
    never share a clip and a replay of the same text costs nothing.
    """
    refusal = _refusal(request)
    if refusal is not None:
        return refusal
    payload = _body(request)
    if payload is None:
        return _error("Bad request.", status=400)
    text = _text(payload, "text").strip()
    if not text:
        return _error("Write some text to read back.", status=400)
    if len(text) > _MAX_READ_BACK_CHARS:
        return _error(
            f"Text to read back is limited to {_MAX_READ_BACK_CHARS} characters.",
            status=400,
        )
    try:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    except UnicodeEncodeError:
        # JSON can carry a lone surrogate in a \ud800 escape; it is a valid
        # Python string but not valid UTF-8, and Soniox must never see it.
        return _error("That text cannot be read back.", status=400)
    return _start_audio(
        request,
        _TEXT_KEY_PREFIX + digest,
        digest,
        text,
        f"/api/speech/text/{digest}",
    )


def api_speech_text_audio(request: Request) -> Response:
    """Stream a read-back clip, never creating one.

    The digest in the path is both the cache key and the body the entry was
    made from, so a GET for text that was never spoken is a 404 and costs
    nothing.
    """
    refusal = _refusal(request)
    if refusal is not None:
        return refusal
    match = request.match
    digest = match.group("digest") if match is not None else ""
    entry = request.app.speech_cache.entry(_TEXT_KEY_PREFIX + digest, digest)
    if entry is None:
        return _error("No audio for that text.", status=404)
    return Response(
        content_type=_SPEECH_CONTENT_TYPE,
        headers=_NO_STORE,
        body_chunks=entry.iter_chunks(),
    )
