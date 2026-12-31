"""JSON endpoints behind the live pages and the autosave.

Every endpoint here sits behind the same Basic auth and same-origin checks as
the pages: routes are ordinary entries in ``routes.py`` and go through the
server's one dispatch choke point.  The GET endpoints never write persisted
state, like every GET view; the ticket poll's ``active=1`` records viewer
presence in memory only.  The "seen" marker and both kinds of autosave are
POSTs.

HTML is never assembled in JavaScript.  The fragments are rendered from the
same ``_macros.html`` macros as the full pages, and the JSON adds only the
small scalars the script needs to decide whether to touch the DOM.
"""

from __future__ import annotations

import json
import logging
import secrets
from typing import Any
from urllib.parse import unquote

from pydantic import ValidationError

from symphony_linear.local_tracker import (
    QueuedReplyError,
    STATE_DRAFT,
    TARGET_DESCRIPTION,
    UPLOAD_TARGETS,
    LocalFile,
    LocalTicket,
    ProjectConflictError,
    ReplyAnswers,
    ReplyNotes,
    image_content_type,
)
from symphony_linear.tracker import TrackerError, TrackerNotFoundError
from symphony_linear.webui import editor, views
from symphony_linear.webui.clips import (
    ClipError,
    SPEECH_CONTENT_TYPE,
    reply_clip,
    ReplyClip,
    start_reply_clip,
)
from symphony_linear.webui.dictation import DictationError, mint_temporary_key
from symphony_linear.webui.http_types import Request, Response
from symphony_linear.webui.templates import render_macro
from symphony_linear.webui.title import schedule_generation
from symphony_linear.webui.ticket import (
    DRAFT_TEXT_STATES,
    MAX_TOKEN_LENGTH,
    RETRY_BODY,
    queue_snapshot,
    retry_allowed,
    snapshot,
    state_action_target,
    ticket_for,
)
from symphony_linear.webui.uploads import (
    UploadRefused,
    UploadShort,
    UploadStorageFailed,
    receive_upload,
)

logger = logging.getLogger(__name__)

#: Poll responses must never be replayed from the browser's cache.
_NO_STORE = (("Cache-Control", "no-store"),)

#: A maximum on the reply-draft text in characters, well under the 1 MiB body
#: cap.  A note longer than this is a mistake, not a draft.
_MAX_DRAFT_CHARS = 200_000


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _json(payload: dict[str, Any], *, status: int = 200) -> Response:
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


def _ticket(request: Request) -> LocalTicket | None:
    return ticket_for(request)


# ---------------------------------------------------------------------------
# List polling
# ---------------------------------------------------------------------------


def api_home(request: Request) -> Response:
    """Return the home list fragment, its version and the Needs Input count."""
    page = views.home_list(request)
    return _json(
        {
            "version": page.version,
            "html": render_macro("home_body", page),
            "needs_input_count": page.needs_input_count,
        }
    )


def _finished_list(page: views.FinishedList) -> Response:
    """Return one finished-ticket list fragment and the Needs Input count."""
    return _json(
        {
            "version": page.version,
            "html": render_macro("finished_body", page),
            "needs_input_count": page.needs_input_count,
        }
    )


def api_archive(request: Request) -> Response:
    """Return the archive list fragment and the Needs Input count."""
    return _finished_list(views.archive_list(request))


def api_parked(request: Request) -> Response:
    """Return the parked list fragment and the Needs Input count."""
    return _finished_list(views.parked_list(request))


# ---------------------------------------------------------------------------
# Dictation
# ---------------------------------------------------------------------------


def api_soniox_key(request: Request) -> Response:
    """Mint one temporary Soniox key for the browser's recording.

    The route is registered only when ``webui.soniox_api_key`` is set, and
    this second check keeps a direct caller from reaching Soniox without it.
    The mint itself is ``dictation.mint_temporary_key``, shared with the agent
    API's ``POST /api/v1/dictation-keys``.  Soniox's error message is relayed
    so the page can show why dictation failed; the long-lived key itself is
    only ever in the request header and is never logged or returned.

    The answer also carries the region's WebSocket URL.  The page must not
    hold a host of its own: the request, the socket it opens and the CSP
    origin all have to name the same region, and this is the one response that
    already knows the configured one.
    """
    webui = request.app.config.webui
    if webui is None or not webui.soniox_api_key:
        return _error("Dictation is not configured.", status=404)
    try:
        key = mint_temporary_key(
            api_key=webui.soniox_api_key, region=webui.soniox_region
        )
    except DictationError as exc:
        return _error(str(exc), status=502)
    return _json({"api_key": key.api_key, "websocket_url": key.websocket_url})


# ---------------------------------------------------------------------------
# Speech
# ---------------------------------------------------------------------------


def _readable_reply(request: Request) -> ReplyClip | Response:
    """Return the reply clip this request may speak, or a refusal.

    Both the POST that starts generation and the GET that streams the audio
    accept exactly the same thing: the rule is ``clips.reply_clip``, which the
    agent API uses too, so neither front end can offer a reply the other
    refuses.
    """
    if not request.app.speech_enabled:
        return _error("Speech is not configured.", status=404)
    ticket = _ticket(request)
    if ticket is None:
        return _error("Ticket not found.", status=404)
    match = request.match
    comment_id = match.group("comment_id") if match is not None else ""
    clip = reply_clip(ticket, comment_id)
    if clip is None:
        return _error("That reply cannot be read aloud.", status=404)
    return clip


def api_speech(request: Request) -> Response:
    """Start reading one agent reply aloud and answer without the audio.

    The route is registered only when both keys are set, and this second check
    keeps a direct caller from reaching either paid API without them.  It
    takes a comment id rather than text so a client cannot use the daemon as a
    general speech service, and it is a POST because each uncached call costs
    money: a GET is not same-origin checked, so another site could otherwise
    trigger one.

    The clip core waits for Soniox's status and headers only, then lets a
    background thread fill a cache entry while the answer goes out at once; the
    audio is fetched by ``api_speech_audio``.  The text is exactly what the
    entry's copy button offers: the stored body without the bot footer.  An
    existing entry, complete or still filling, answers before either API is
    called, so a second click on the same reply costs nothing.

    A failure before the audio starts answers 502 with a short readable
    message, never a mirrored 401: the browser would read that as "your Basic
    password is wrong" and prompt again.  Neither key is ever logged or
    returned.
    """
    resolved = _readable_reply(request)
    if isinstance(resolved, Response):
        return resolved
    try:
        start_reply_clip(request.app, resolved)
    except ClipError as exc:
        return _error(str(exc), status=502)
    return _json({"status": "generating"})


def api_speech_audio(request: Request) -> Response:
    """Stream the audio of an existing entry as Soniox produces it.

    Never calls Anthropic or Soniox and never creates an entry, so the GET
    costs nothing and writes no state, which is what lets it be a GET at all.
    A complete entry is sent the same way: every chunk from the start, ending
    when the connection closes.
    """
    resolved = _readable_reply(request)
    if isinstance(resolved, Response):
        return resolved
    entry = request.app.speech_cache.entry(resolved.key, resolved.body)
    if entry is None:
        return _error("No audio for that reply.", status=404)
    # The media element fetches this address itself and cannot ask for a cache
    # mode, so the response must forbid caching: a stored partial body would
    # be replayed on the next listen and sound cut off.  A cache-busting query
    # string would defeat the cache too, but it would make every listen a
    # different address for no gain.
    return Response(
        content_type=SPEECH_CONTENT_TYPE,
        headers=_NO_STORE,
        body_chunks=entry.iter_chunks(),
    )


# ---------------------------------------------------------------------------
# Ticket polling and mutations
# ---------------------------------------------------------------------------


def api_ticket(request: Request) -> Response:
    """Return the ticket's new entries, its steps and the mutable fragments."""
    ticket = _ticket(request)
    if ticket is None:
        return _error("Ticket not found.", status=404)
    # The page adds active=1 while it is visible, focused and recently
    # interacted with.  This is deliberately a GET: it records only an
    # in-memory presence timestamp shared with the tracker, never the ticket
    # store, the workspace database or the seen marker, so it does not break the read-only
    # GET rule.
    if request.query.get("active", [""])[0] == "1" and request.app.presence is not None:
        request.app.presence.mark_active(ticket.id)
    after = request.query.get("after", [""])[0]
    # The page's step cursor, or None after a reload or a new turn.  A turn id
    # without a parsable number cannot be used, so it reads as "no cursor" and
    # the response asks the page to replace its list.
    turn = request.query.get("turn", [""])[0]
    raw_step = request.query.get("step", [""])[0]
    steps_cursor: tuple[str, int] | None = None
    if turn and raw_step:
        try:
            steps_cursor = (turn, int(raw_step))
        except ValueError:
            steps_cursor = None
    shown_queue_token = request.query.get("queued", [""])[0]
    return _json(snapshot(request, ticket, after, steps_cursor, shown_queue_token))


def _composer_snapshots(
    payload: dict[str, Any],
) -> tuple[ReplyAnswers | None, ReplyNotes | None] | Response:
    """Return the card answers and notes in *payload*, or a refusal."""
    answers: ReplyAnswers | None = None
    if "answers" in payload:
        try:
            answers = ReplyAnswers.model_validate(payload["answers"])
        except ValidationError:
            return _error("Bad request.", status=400)
        if len(answers.model_dump_json()) > _MAX_DRAFT_CHARS:
            return _error("The draft is too long.", status=413)
    notes: ReplyNotes | None = None
    if "notes" in payload:
        try:
            notes = ReplyNotes.model_validate(payload["notes"])
        except ValidationError:
            return _error("Bad request.", status=400)
        if len(notes.model_dump_json()) > _MAX_DRAFT_CHARS:
            return _error("The draft is too long.", status=413)
    return answers, notes


def api_draft_text(request: Request) -> Response:
    """Save the reply composer's text, card answers and notes.

    Last save wins; there is no merge.  An absent ``answers`` or ``notes`` key
    leaves that stored snapshot alone, so the text-only autosave keeps
    working; a present key is the page's whole snapshot, including an empty
    one, which is how clearing the last answer or note is stored.  Both are
    validated only for shape and size: the page owns their meaning.  The notes
    snapshot is additionally refused by the store when a human comment newer
    than its base exists, which is what stops a stale tab from restoring notes
    a Send consumed.
    """
    ticket = _ticket(request)
    if ticket is None:
        return _error("Ticket not found.", status=404)
    if ticket.state not in DRAFT_TEXT_STATES:
        return _error("This ticket has no reply composer.", status=409)
    payload = _body(request)
    if payload is None:
        return _error("Bad request.", status=400)
    text = _text(payload, "text")
    if len(text) > _MAX_DRAFT_CHARS:
        return _error("The draft is too long.", status=413)
    snapshots = _composer_snapshots(payload)
    if isinstance(snapshots, Response):
        return snapshots
    answers, notes = snapshots
    try:
        updated = request.app.store.set_reply_draft(ticket.id, text, answers, notes)
    except QueuedReplyError:
        return _error("A reply is queued; cancel it to edit.", status=409)
    response: dict[str, object] = {"saved_at": updated.reply_draft_saved_at}
    if notes is not None:
        # The store refuses the snapshot, and keeps the stored list, when a
        # human comment newer than its base exists.  The returned ticket is the
        # state written inside that same transaction, so an equal snapshot
        # means it was accepted.  An equal but refused snapshot needs no
        # retry: the stored list already says what the page sent.
        response["notes_saved"] = updated.reply_notes == notes
    return _json(response)


def api_seen(request: Request) -> Response:
    """Advance the ticket's seen marker to a comment the page has rendered."""
    ticket = _ticket(request)
    if ticket is None:
        return _error("Ticket not found.", status=404)
    payload = _body(request)
    if payload is None:
        return _error("Bad request.", status=400)
    comment_id = _text(payload, "comment_id").strip()
    if not comment_id:
        return _error("A comment id is required.", status=400)
    try:
        request.app.store.set_seen_comment(ticket.id, comment_id)
    except ValueError:
        return _error("Unknown comment.", status=400)
    return _json({"seen": comment_id})


def api_reply(request: Request) -> Response:
    """Append a reply and return a fresh idempotency token for the next one."""
    ticket = _ticket(request)
    if ticket is None:
        return _error("Ticket not found.", status=404)
    payload = _body(request)
    if payload is None:
        return _error("Bad request.", status=400)
    body = _text(payload, "body").strip()
    token = _text(payload, "token").strip()
    if not body or not token or len(token) > MAX_TOKEN_LENGTH:
        return _error("Write a reply first.", status=400)
    # Present only when the page rendered a Model select; an absent field
    # leaves a stored model alone instead of clearing it.
    set_model = "model" in payload
    model = (
        editor.model_from_form(request, {"model": [_text(payload, "model")]})
        if set_model
        else None
    )
    # The allowed-state check is inside the store call, in the same locked
    # transaction as the append.  A retry of an already accepted token still
    # succeeds even if the ticket has moved on since.
    try:
        comment = request.app.store.add_human_comment_once(
            ticket.id,
            body,
            token=token,
            model=model,
            set_model=set_model,
        )
    except ValueError:
        return _error(
            "This ticket cannot take a reply now. The agent may be working, "
            "or the ticket may have moved on; reload the page.",
            status=409,
        )
    request.app.on_wake()
    # "duplicate" means this token had already committed a reply: the first
    # attempt's text is the one on the ticket, which may differ from this
    # request's body (a retry after a lost response, with edits in between).
    # The page uses that to decide whether clearing the textarea is safe.
    # The accepted token is rotated for the same reason.  `comment_id` is the
    # comment this original attempt created; a duplicate names nothing, because
    # its first attempt's comment belongs to a response this page may never see.
    return _json(
        {
            "token": secrets.token_urlsafe(24),
            "duplicate": comment is None,
            "comment_id": comment.id if comment is not None else "",
        }
    )


def api_queue_reply(request: Request) -> Response:
    """Freeze the composer as the reply to send after the running turn.

    ``turn`` is the one the page was showing, so a reply written for an ended
    turn is refused instead of being queued on the next one.
    """
    ticket = _ticket(request)
    if ticket is None:
        return _error("Ticket not found.", status=404)
    payload = _body(request)
    if payload is None:
        return _error("Bad request.", status=400)
    body = _text(payload, "body").strip()
    token = _text(payload, "token").strip()
    if not body or not token or len(token) > MAX_TOKEN_LENGTH:
        return _error("Write a reply first.", status=400)
    draft = _text(payload, "draft")
    if len(draft) > _MAX_DRAFT_CHARS:
        return _error("The draft is too long.", status=413)
    snapshots = _composer_snapshots(payload)
    if isinstance(snapshots, Response):
        return snapshots
    answers, notes = snapshots
    set_model = "model" in payload
    model = (
        editor.model_from_form(request, {"model": [_text(payload, "model")]})
        if set_model
        else None
    )
    try:
        request.app.store.queue_reply(
            ticket.id,
            body,
            token=token,
            turn=_text(payload, "turn"),
            draft_text=draft,
            answers=answers,
            notes=notes,
            model=model,
            set_model=set_model,
        )
    except QueuedReplyError:
        return _error("A reply is already queued.", status=409)
    except ValueError:
        return _error("The turn has ended. Send your reply instead.", status=409)
    updated = request.app.store.get(ticket.id)
    if updated is None:
        return _error("Ticket not found.", status=404)
    return _json(
        {
            **queue_snapshot(request, updated),
            "queued_delivered": request.app.store.token_accepted(ticket.id, token)
            and updated.queued_reply is None,
        }
    )


def api_cancel_queued_reply(request: Request) -> Response:
    """Drop the queued reply the page names, leaving the draft to edit."""
    ticket = _ticket(request)
    if ticket is None:
        return _error("Ticket not found.", status=404)
    payload = _body(request)
    if payload is None:
        return _error("Bad request.", status=400)
    token = _text(payload, "token").strip()
    if not token:
        return _error("Bad request.", status=400)
    return _json({"cancelled": request.app.store.cancel_queued_reply(ticket.id, token)})


def api_retry(request: Request) -> Response:
    """Post the fixed "Retry." comment and return a fresh retry token.

    Retry uses its own token, separate from Send's, so a lost response can
    never make the next reply look like a duplicate of this Retry (or the
    other way round).  The composer's text and pending files are not consumed
    by this comment, so they stay for the reply the human is still writing.

    Retry is narrower than a reply: only a Needs Input ticket whose last turn
    failed accepts it.  The Needs Input half is checked by the store inside
    the append transaction; the failed-turn half is the read-only StateManager
    check here.  A token that already committed still reports success, even if
    the ticket has moved on, because its first attempt did the work.
    """
    ticket = _ticket(request)
    if ticket is None:
        return _error("Ticket not found.", status=404)
    payload = _body(request)
    if payload is None:
        return _error("Bad request.", status=400)
    token = _text(payload, "retry_token").strip()
    if not token or len(token) > MAX_TOKEN_LENGTH:
        return _error("Reload the page and try again.", status=400)
    set_model = "model" in payload
    model = (
        editor.model_from_form(request, {"model": [_text(payload, "model")]})
        if set_model
        else None
    )
    # Eligibility first, the token only when ineligible: a replay whose first
    # attempt committed after this check began must still report success.
    if not retry_allowed(request, ticket.id) and not request.app.store.token_accepted(
        ticket.id, token
    ):
        return _error(
            "This ticket cannot retry now. Its last turn may not have failed, "
            "or the ticket may have moved on; reload the page.",
            status=409,
        )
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
        return _error(
            "This ticket cannot retry now. Its last turn may not have failed, "
            "or the ticket may have moved on; reload the page.",
            status=409,
        )
    request.app.on_wake()
    return _json(
        {
            "retry_token": secrets.token_urlsafe(24),
            "duplicate": comment is None,
        }
    )


def api_state(request: Request) -> Response:
    """Apply one state action; the page then polls for the new fragments."""
    ticket = _ticket(request)
    if ticket is None:
        return _error("Ticket not found.", status=404)
    payload = _body(request)
    if payload is None:
        return _error("Bad request.", status=400)
    action = _text(payload, "action").strip()
    target = state_action_target(request, ticket, action)
    if target is None:
        return _error("That action is not available now.", status=409)
    if not request.app.store.set_state_if(ticket.id, frozenset({ticket.state}), target):
        return _error("The ticket changed state; reload the page.", status=409)
    request.app.on_wake()
    return _json({"ok": True})


# ---------------------------------------------------------------------------
# Editor autosave and actions
# ---------------------------------------------------------------------------


def _form(payload: dict[str, Any]) -> dict[str, list[str]]:
    """Turn the JSON fields into the form shape the editor helpers expect."""
    no_project = payload.get("no_project")
    if isinstance(no_project, bool):
        no_project_value = "true" if no_project else ""
    else:
        no_project_value = _text(payload, "no_project")
    form = {
        "title": [_text(payload, "title")],
        "description": [_text(payload, "description")],
        "repo_new_url": [_text(payload, "repo_new_url")],
        "repo_new_name": [_text(payload, "repo_new_name")],
        "no_project": [no_project_value],
        "model": [_text(payload, "model")],
    }
    if "project_id" in payload:
        # The browser JSON API mirrors the editor form: an integer from a
        # client is a project id, a string is parsed by the editor, and any
        # other shape becomes a non-numeric marker so it is refused as a field
        # error rather than silently clearing the selection.
        project_value = payload["project_id"]
        if project_value is None:
            project_text = ""
        elif isinstance(project_value, bool):
            project_text = "!"
        elif isinstance(project_value, int):
            project_text = str(project_value)
        elif isinstance(project_value, str):
            project_text = project_value
        else:
            project_text = "!"
        form["project_id"] = [project_text]
    if "repo" in payload and "project_id" not in payload:
        form["repo"] = [_text(payload, "repo")]
    return form


def _saved(ticket: LocalTicket) -> dict[str, Any]:
    """Describe a saved Draft: its URL, the form actions and the API actions.

    The page updates its form actions from this response, so an editor that
    started at ``/new`` behaves like the saved Draft's editor from then on,
    including if the script later fails.
    """
    save_action, start_action, discard_action, keep_action = editor.action_paths(
        ticket.id
    )
    return {
        "id": ticket.id,
        "url": f"/tickets/{ticket.id}/edit",
        "saved_at": ticket.updated_at,
        "no_project": ticket.no_project,
        "actions": {
            "save": save_action,
            "start": start_action,
            "discard": discard_action,
            "keep": keep_action,
            "api_save": f"/api/tickets/{ticket.id}/edit",
            "api_start": f"/api/tickets/{ticket.id}/start",
            "api_discard": f"/api/tickets/{ticket.id}/discard",
            "api_upload": f"/api/tickets/{ticket.id}/files",
        },
    }


def api_create_draft(request: Request) -> Response:
    """Create the Draft on the first autosave that carries any content."""
    payload = _body(request)
    if payload is None:
        return _error("Bad request.", status=400)
    form = _form(payload)
    (
        title,
        description,
        project_id,
        no_project,
        model,
        repo,
        repo_name,
        project_error,
    ) = editor.editor_values(request, form, None, accept_select_marker=False)
    if project_error:
        return _error(project_error, status=400)
    if not (title or description.strip()):
        # An editor with no text stays just an editor; nothing is stored.  The
        # repository and model do not count, because /new preselects a
        # repository.  Files create the Draft through api_upload_new_file.
        return _json({"id": None, "saved_at": None})
    try:
        ticket = request.app.store.create_draft(
            title=title,
            description=description,
            project_id=project_id,
            model=model,
            no_project=no_project,
            repo=repo,
            repo_name=repo_name,
        )
    except ProjectConflictError as exc:
        return _error(str(exc), status=400)
    return _json(_saved(ticket))


def api_save_draft(request: Request) -> Response:
    """Replace the editable fields of an existing Draft."""
    ticket = _ticket(request)
    if ticket is None:
        return _error("Ticket not found.", status=404)
    if ticket.state != STATE_DRAFT:
        return _error("This ticket is no longer a draft.", status=409)
    payload = _body(request)
    if payload is None:
        return _error("Bad request.", status=400)
    form = _form(payload)
    (
        title,
        description,
        project_id,
        no_project,
        model,
        repo,
        repo_name,
        project_error,
    ) = editor.editor_values(request, form, ticket, accept_select_marker=False)
    if project_error:
        return _error(project_error, status=400)
    try:
        updated = request.app.store.update_draft(
            ticket.id,
            title=title,
            description=description,
            project_id=project_id,
            model=model,
            no_project=no_project,
            repo=repo,
            repo_name=repo_name,
        )
    except ProjectConflictError as exc:
        return _error(str(exc), status=400)
    except ValueError:
        return _error("This ticket is no longer a draft.", status=409)
    return _json(_saved(updated))


def _start_error(errors: dict[str, str]) -> Response:
    return _error(" ".join(errors.values()), status=400)


def api_start_new(request: Request) -> Response:
    """Validate an unsaved editor, create the Draft and start it."""
    payload = _body(request)
    if payload is None:
        return _error("Bad request.", status=400)
    form = _form(payload)
    values = editor.editor_values(request, form, None, accept_select_marker=False)
    (
        title,
        description,
        project_id,
        no_project,
        model,
        repo,
        repo_name,
        project_error,
    ) = values
    if project_error:
        return _error(project_error, status=400)
    errors = editor.validation_errors(
        request, title, description, project_id, no_project, repo
    )
    if errors:
        return _start_error(errors)
    try:
        ticket = request.app.store.create_started_draft(
            title=title,
            description=description,
            project_id=project_id,
            model=model,
            no_project=no_project,
            repo=repo,
            repo_name=repo_name,
        )
    except TrackerNotFoundError:
        # A Start that races the Draft's deletion is a 404, not a 500.
        return _error("Ticket not found.", status=404)
    request.app.on_wake()
    schedule_generation(request.app.store, ticket.id, request.app.config)
    return _json({"redirect": f"/tickets/{ticket.id}"})


def api_start_draft(request: Request) -> Response:
    """Validate a saved Draft, persist the fields and start it."""
    ticket = _ticket(request)
    if ticket is None:
        return _error("Ticket not found.", status=404)
    if ticket.state != STATE_DRAFT:
        return _json({"redirect": f"/tickets/{ticket.id}"})
    payload = _body(request)
    if payload is None:
        return _error("Bad request.", status=400)
    form = _form(payload)
    values = editor.editor_values(request, form, ticket, accept_select_marker=False)
    (
        title,
        description,
        project_id,
        no_project,
        model,
        repo,
        repo_name,
        project_error,
    ) = values
    if project_error:
        return _error(project_error, status=400)
    errors = editor.validation_errors(
        request, title, description, project_id, no_project, repo
    )
    if errors:
        return _start_error(errors)
    try:
        request.app.store.start_draft(
            ticket.id,
            title=title,
            description=description,
            project_id=project_id,
            model=model,
            no_project=no_project,
            repo=repo,
            repo_name=repo_name,
        )
    except TrackerNotFoundError:
        # A Start that races the Draft's deletion is a 404, not a 500.
        return _error("Ticket not found.", status=404)
    except ProjectConflictError as exc:
        return _error(str(exc), status=400)
    except ValueError:
        # Another tab started the ticket between the read and the write; the
        # ticket page shows the current state.
        return _json({"redirect": f"/tickets/{ticket.id}"})
    request.app.on_wake()
    schedule_generation(request.app.store, ticket.id, request.app.config)
    return _json({"redirect": f"/tickets/{ticket.id}"})


def api_discard_new(request: Request) -> Response:
    """Discard an unsaved editor; nothing is stored to delete."""
    return _json({"redirect": "/"})


def api_discard_draft(request: Request) -> Response:
    """Delete a Draft that the page has already confirmed."""
    ticket = _ticket(request)
    if ticket is None:
        return _error("Ticket not found.", status=404)
    try:
        request.app.store.delete_draft(ticket.id)
    except ValueError:
        return _json({"redirect": f"/tickets/{ticket.id}"})
    return _json({"redirect": "/"})


# ---------------------------------------------------------------------------
# Uploaded files
# ---------------------------------------------------------------------------


def _upload_name(request: Request) -> str | None:
    """Return the original file name query parameter, or None."""
    name = request.query.get("name", [""])[0]
    return name if name else None


def _upload_target(request: Request) -> str | None:
    """Return the requested upload target, or None when it is not known."""
    value = request.query.get("target", [TARGET_DESCRIPTION])[0]
    return value if value in UPLOAD_TARGETS else None


def _file_json(ticket_id: str, record: LocalFile, target: str) -> dict[str, Any]:
    """Describe a stored file the way the uploader script expects it."""
    return {
        "name": record.name,
        "original_name": record.original_name,
        "size": record.size,
        "url": f"/files/{ticket_id}/{record.name}",
        "delete_url": (f"/api/tickets/{ticket_id}/files/{record.name}?target={target}"),
        "image": image_content_type(record.name) is not None,
    }


def _receive_upload(
    request: Request, ticket_id: str, name: str, target: str
) -> Response:
    """Stream one request body to a reserved file and attach it.

    The copy itself lives in :mod:`symphony_linear.webui.uploads`, shared with
    the agent API; this wrapper only turns its typed failures into the shape
    the page's uploader script expects.
    """
    if request.body_stream is None or request.content_length is None:
        return _error("Bad request.", status=400)

    try:
        record = receive_upload(request, ticket_id, name, target)
    except UploadShort:
        return _error("The upload ended early. Try again.", status=400)
    except UploadRefused:
        return _error("This ticket cannot take files now.", status=409)
    except UploadStorageFailed:
        return _error("The upload could not be saved.", status=500)

    ticket = request.app.store.get(ticket_id)
    if ticket is None:
        return _error("Ticket not found.", status=404)
    payload = _saved(ticket)
    payload["file"] = _file_json(ticket_id, record, target)
    return _json(payload)


def api_upload_file(request: Request) -> Response:
    """Attach one streamed upload to an existing ticket.

    ``?name=`` carries the original file name and ``?target=description`` or
    ``?target=reply`` selects the Draft's text or the pending reply.
    """
    ticket = _ticket(request)
    if ticket is None:
        return _error("Ticket not found.", status=404)
    name = _upload_name(request)
    if name is None:
        return _error("A file name is required.", status=400)
    target = _upload_target(request)
    if target is None:
        return _error("Unknown upload target.", status=400)
    return _receive_upload(request, ticket.id, name, target)


def api_upload_new_file(request: Request) -> Response:
    """Create the Draft from the first upload made on ``/new``.

    The first autosave already creates the Draft when the editor has content;
    an upload has no such content to send, so it creates the empty Draft
    itself.  If the upload fails, the new empty Draft is removed again rather
    than left behind.
    """
    name = _upload_name(request)
    if name is None:
        return _error("A file name is required.", status=400)
    ticket = request.app.store.create_draft()
    succeeded = False
    try:
        response = _receive_upload(request, ticket.id, name, TARGET_DESCRIPTION)
        succeeded = response.status == 200
        return response
    finally:
        if not succeeded:
            # The upload may fail after the Draft was created.  Remove the
            # placeholder, but never a Draft that was edited or gained a file
            # in the meantime; that check is under the store's lock.
            try:
                request.app.store.delete_draft_if_untouched(ticket.id)
            except Exception:
                logger.warning(
                    "webui: could not remove the Draft of a failed upload",
                    exc_info=True,
                )


def api_delete_file(request: Request) -> Response:
    """Delete one pending or description file and its bytes."""
    ticket = _ticket(request)
    if ticket is None:
        return _error("Ticket not found.", status=404)
    match = request.match
    if match is None:
        return _error("That file is no longer attached.", status=404)
    try:
        stored_name = unquote(match.group("name"), errors="strict")
    except UnicodeDecodeError:
        return _error("Bad request.", status=400)
    target = _upload_target(request)
    if target is None:
        return _error("Unknown upload target.", status=400)
    try:
        request.app.store.delete_file(ticket.id, stored_name, target=target)
    except FileNotFoundError:
        return _error("That file is no longer attached.", status=404)
    except (ValueError, TrackerError):
        return _error("That file cannot be removed now.", status=409)
    return _json({"ok": True})
