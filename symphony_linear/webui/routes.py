"""The web UI route table.

This is the only place a new page needs to be registered.  Every route is
resolved by the single request pipeline in :mod:`symphony_linear.webui.server`,
which authenticates the request, enforces same-origin on non-GET/HEAD methods
and adds the security headers to the response.  Adding an entry here cannot
skip any of that.

A feature that has an on/off switch in the config registers its route
conditionally through :func:`routes_for` rather than adding it to ``ROUTES``:
a daemon without the feature must answer 404 for the path rather than expose
an endpoint that cannot work.

A view is ``Callable[[Request], Response]``.  Use a named group in the pattern
to read a path parameter, e.g. ``r"^/tickets/(?P<ticket_id>[^/]+)$"`` and
``request.match.group("ticket_id")``.

GET and HEAD views are read-only.  They bypass the same-origin check because
they are safe methods, and HEAD is dispatched to the GET view, so a GET view
must never mutate the ticket store, the workspace database or anything else
that persists.  Any save, state action or persisted "seen" marker belongs on a
POST/PUT/PATCH/DELETE route, which is same-origin guarded.

For a route that accepts a large body, set ``max_body_bytes`` and
``stream_body=True``.  The view then receives the unread ``body_stream`` plus
``content_length`` and must consume exactly that many bytes; the three file
upload routes (two in the browser API and one in ``/api/v1``) are the only
ones that do this today.
"""

from __future__ import annotations

import re

from symphony_linear.config import AppConfig
from symphony_linear.local_tracker import MAX_UPLOAD_BYTES
from symphony_linear.webui.agent_api import (
    api_dictation_key,
    api_models,
    api_repo_add,
    api_repo_delete,
    api_repo_rename,
    api_repos,
    api_projects,
    api_secret_delete,
    api_secret_set,
    api_secrets_list,
    api_speech_clip,
    api_speech_create,
    api_spoken_summary,
    api_ticket_action,
    api_ticket_comment,
    api_ticket_create,
    api_ticket_delete,
    api_ticket_delete_file,
    api_ticket_detail,
    api_ticket_edit,
    api_ticket_file,
    api_ticket_seen,
    api_ticket_start,
    api_ticket_upload,
    api_ticket_upload_urls,
    api_upload_token,
    api_tickets,
    guide,
    guide_voice,
)
from symphony_linear.webui.api import (
    api_archive,
    api_create_draft,
    api_delete_file,
    api_discard_draft,
    api_discard_new,
    api_draft_text,
    api_home,
    api_cancel_queued_reply,
    api_parked,
    api_queue_reply,
    api_reply,
    api_save_draft,
    api_seen,
    api_soniox_key,
    api_speech,
    api_speech_audio,
    api_start_draft,
    api_start_new,
    api_state,
    api_ticket,
    api_retry,
    api_upload_file,
    api_upload_new_file,
)
from symphony_linear.webui.editor import (
    edit_page,
    new_page,
    post_create_draft,
    post_discard_draft,
    post_discard_new,
    post_save_draft,
    post_start_draft,
    post_start_new,
)
from symphony_linear.webui.files import serve_file
from symphony_linear.webui.http_types import Route, speech_is_enabled
from symphony_linear.webui.mcp import mcp_endpoint
from symphony_linear.webui.push import api_push_subscription, serve_service_worker
from symphony_linear.webui.repos import (
    post_add_repo,
    post_remove_repo,
    post_restore_repo,
    post_update_repo,
    repos_page,
    repos_redirect,
)
from symphony_linear.webui.settings_page import post_settings, settings_page
from symphony_linear.webui.secrets_page import (
    post_remove_secret,
    post_secret,
    secrets_page,
)
from symphony_linear.webui.sentry import SENTRY_HOOK_PATH, sentry_hook
from symphony_linear.webui.static import serve_static
from symphony_linear.webui.ticket import (
    post_reply,
    post_retry,
    post_state,
    ticket_page,
)
from symphony_linear.webui.views import (
    archive,
    home,
    metrics_page,
    next_ticket,
    parked,
    search,
)
from symphony_linear.webui.viewer import serve_raw, serve_viewer
from symphony_linear.webui.voice import (
    api_speech_text,
    api_speech_text_audio,
    api_title_speech,
    api_title_speech_audio,
    api_voice_queue,
    api_voice_reply,
    voice_page,
)

_TICKET_EDIT = re.compile(r"^/tickets/(?P<ticket_id>[^/]+)/edit$")
_TICKET_START = re.compile(r"^/tickets/(?P<ticket_id>[^/]+)/start$")
_TICKET_DISCARD = re.compile(r"^/tickets/(?P<ticket_id>[^/]+)/discard$")
_TICKET_RETRY = re.compile(r"^/tickets/(?P<ticket_id>[^/]+)/retry$")

_API_TICKET = re.compile(r"^/api/tickets/(?P<ticket_id>[^/]+)$")
_API_TICKET_EDIT = re.compile(r"^/api/tickets/(?P<ticket_id>[^/]+)/edit$")
_API_TICKET_START = re.compile(r"^/api/tickets/(?P<ticket_id>[^/]+)/start$")
_API_TICKET_DISCARD = re.compile(r"^/api/tickets/(?P<ticket_id>[^/]+)/discard$")
_API_TICKET_DRAFT = re.compile(r"^/api/tickets/(?P<ticket_id>[^/]+)/draft$")
_API_TICKET_SEEN = re.compile(r"^/api/tickets/(?P<ticket_id>[^/]+)/seen$")
_API_TICKET_REPLY = re.compile(r"^/api/tickets/(?P<ticket_id>[^/]+)/reply$")
_API_TICKET_QUEUE = re.compile(r"^/api/tickets/(?P<ticket_id>[^/]+)/queue$")
_API_TICKET_QUEUE_CANCEL = re.compile(
    r"^/api/tickets/(?P<ticket_id>[^/]+)/queue/cancel$"
)
_API_TICKET_RETRY = re.compile(r"^/api/tickets/(?P<ticket_id>[^/]+)/retry$")
_API_TICKET_STATE = re.compile(r"^/api/tickets/(?P<ticket_id>[^/]+)/state$")
_API_TICKET_FILES = re.compile(r"^/api/tickets/(?P<ticket_id>[^/]+)/files$")
_API_TICKET_FILE = re.compile(
    r"^/api/tickets/(?P<ticket_id>[^/]+)/files/(?P<name>[^/]+)$"
)
_API_TICKET_COMMENT_SPEECH = re.compile(
    r"^/api/tickets/(?P<ticket_id>[^/]+)/comments/(?P<comment_id>[^/]+)/speech$"
)
_API_TICKET_TITLE_SPEECH = re.compile(
    r"^/api/tickets/(?P<ticket_id>[^/]+)/title-speech$"
)
#: Voice mode's reply, separate from the composer's Send because it must not
#: consume another tab's draft, answers or pending files.
_API_TICKET_VOICE_REPLY = re.compile(r"^/api/tickets/(?P<ticket_id>[^/]+)/voice-reply$")
_API_SPEECH_TEXT = re.compile(r"^/api/speech/text$")
_API_SPEECH_TEXT_AUDIO = re.compile(r"^/api/speech/text/(?P<digest>[0-9a-f]{64})$")

_FILES = re.compile(r"^/files/(?P<ticket_id>[^/]+)/(?P<name>[^/]+)$")
_VIEW = re.compile(r"^/view/(?P<ticket_id>[^/]+)/(?P<name>[^/]+)$")
_RAW = re.compile(r"^/raw/(?P<ticket_id>[^/]+)/(?P<name>[^/]+)$")

_API_V1_TICKETS = re.compile(r"^/api/v1/tickets$")
_API_V1_TICKET = re.compile(r"^/api/v1/tickets/(?P<ticket_id>[^/]+)$")
_API_V1_TICKET_START = re.compile(r"^/api/v1/tickets/(?P<ticket_id>[^/]+)/start$")
_API_V1_TICKET_ACTIONS = re.compile(r"^/api/v1/tickets/(?P<ticket_id>[^/]+)/actions$")
_API_V1_TICKET_COMMENTS = re.compile(r"^/api/v1/tickets/(?P<ticket_id>[^/]+)/comments$")
_API_V1_TICKET_COMMENT_SPOKEN_SUMMARY = re.compile(
    r"^/api/v1/tickets/(?P<ticket_id>[^/]+)/comments/"
    r"(?P<comment_id>[^/]+)/spoken-summary$"
)
_API_V1_TICKET_SEEN = re.compile(r"^/api/v1/tickets/(?P<ticket_id>[^/]+)/seen$")
_API_V1_TICKET_FILES = re.compile(r"^/api/v1/tickets/(?P<ticket_id>[^/]+)/files$")
_API_V1_TICKET_UPLOAD_URLS = re.compile(
    r"^/api/v1/tickets/(?P<ticket_id>[^/]+)/upload-urls$"
)
_API_V1_UPLOAD = re.compile(r"^/api/v1/uploads/(?P<token>[^/]+)$")
_API_V1_TICKET_FILE = re.compile(
    r"^/api/v1/tickets/(?P<ticket_id>[^/]+)/files/(?P<name>[^/]+)$"
)
_API_V1_REPOS = re.compile(r"^/api/v1/repos$")
_API_V1_PROJECTS = re.compile(r"^/api/v1/projects$")
_API_V1_PROJECTS_SECRETS = re.compile(r"^/api/v1/projects/secrets$")
_API_V1_MODELS = re.compile(r"^/api/v1/models$")
_API_V1_SPEECH = re.compile(r"^/api/v1/speech$")
_API_V1_SPEECH_CLIP = re.compile(r"^/api/v1/speech/(?P<clip_id>[^/]+)$")
_API_V1_DICTATION_KEYS = re.compile(r"^/api/v1/dictation-keys$")
_API_V1_VOICE = re.compile(r"^/api/v1/voice$")

ROUTES: tuple[Route, ...] = (
    Route("GET", re.compile(r"^/$"), home),
    Route("GET", re.compile(r"^/archive$"), archive),
    Route("GET", re.compile(r"^/parked$"), parked),
    # Searching is a GET: the query is in the URL, and the view only reads the
    # store.  The page is not polled, so it needs no fragment endpoint.
    Route("GET", re.compile(r"^/search$"), search),
    Route("GET", re.compile(r"^/next$"), next_ticket),
    # The Prometheus exposition.  Always on, including for the Linear and
    # GitHub backends (they record the same metrics, nobody scrapes them);
    # an unauthenticated scrape gets the ordinary Basic auth challenge.
    Route("GET", re.compile(r"^/metrics$"), metrics_page),
    Route("GET", re.compile(r"^/projects$"), repos_page),
    Route("POST", re.compile(r"^/projects$"), post_add_repo),
    Route("POST", re.compile(r"^/projects/remove$"), post_remove_repo),
    Route("POST", re.compile(r"^/projects/restore$"), post_restore_repo),
    Route("POST", re.compile(r"^/projects/update$"), post_update_repo),
    # The per-project secrets page edits one project's stored secrets map.
    # The page never sends a value back, so unlike the settings page it needs
    # no Cache-Control override; the POSTs go through the same Basic auth,
    # same-origin check and body cap as every other write.
    Route("GET", re.compile(r"^/projects/secrets$"), secrets_page),
    Route("POST", re.compile(r"^/projects/secrets$"), post_secret),
    Route("POST", re.compile(r"^/projects/secrets/remove$"), post_remove_secret),
    # The page was called "repositories" before the wording change, so an old
    # bookmark still lands on it.  Only GET is redirected: a POST to the old
    # path must fail rather than perform an action at an address the page no
    # longer advertises.
    Route("GET", re.compile(r"^/repos$"), repos_redirect),
    # The settings page reads and writes config.yaml.  Its POST is the only
    # route that writes a file outside the ticket store; it goes through the
    # same Basic auth, same-origin check and body cap as every other write.
    Route("GET", re.compile(r"^/settings$"), settings_page),
    Route("POST", re.compile(r"^/settings$"), post_settings),
    Route("GET", re.compile(r"^/new$"), new_page),
    Route("GET", _TICKET_EDIT, edit_page),
    Route("GET", re.compile(r"^/tickets/(?P<ticket_id>[^/]+)$"), ticket_page),
    Route("GET", _FILES, serve_file),
    # The document viewer and its plain-text twin.  Both read the same
    # registered files as /files/, only for types the viewer can show.
    Route("GET", _VIEW, serve_viewer),
    Route("GET", _RAW, serve_raw),
    # The Web Push service worker must be at the root for its scope to cover
    # the ticket pages a notification opens; see webui/push.py.
    Route("GET", re.compile(r"^/sw\.js$"), serve_service_worker),
    Route("POST", re.compile(r"^/api/push-subscriptions$"), api_push_subscription),
    Route("POST", re.compile(r"^/new$"), post_create_draft),
    Route("POST", _TICKET_EDIT, post_save_draft),
    Route("POST", re.compile(r"^/new/start$"), post_start_new),
    Route("POST", _TICKET_START, post_start_draft),
    Route("POST", re.compile(r"^/new/discard$"), post_discard_new),
    Route("POST", _TICKET_DISCARD, post_discard_draft),
    Route("POST", re.compile(r"^/tickets/(?P<ticket_id>[^/]+)/reply$"), post_reply),
    Route("POST", _TICKET_RETRY, post_retry),
    Route("POST", re.compile(r"^/tickets/(?P<ticket_id>[^/]+)/state$"), post_state),
    # The agent API.  These are ordinary routes, so the body cap and the
    # security headers still apply; the server authenticates /api/v1 with a
    # bearer token instead of Basic auth, and turns its routing and body
    # errors into the JSON error shape.  The guide lists every one of them.
    # GET/HEAD of the bare /api/v1 is the one route served without the token,
    # so a caller can read the guide before it has the key.
    Route("GET", re.compile(r"^/api/v1$"), guide),
    # MCP over Streamable HTTP: one POST per JSON-RPC message, JSON answers
    # only.  It is an ordinary /api/v1 route, so the bearer token, CORS, the
    # body cap and the security headers apply without the MCP layer holding
    # any of them.  Its tools resolve through this same table.
    Route("POST", re.compile(r"^/api/v1/mcp$"), mcp_endpoint),
    Route("GET", _API_V1_TICKETS, api_tickets),
    Route("POST", _API_V1_TICKETS, api_ticket_create),
    Route("GET", _API_V1_TICKET, api_ticket_detail),
    Route("PATCH", _API_V1_TICKET, api_ticket_edit),
    Route("DELETE", _API_V1_TICKET, api_ticket_delete),
    Route("POST", _API_V1_TICKET_START, api_ticket_start),
    Route("POST", _API_V1_TICKET_ACTIONS, api_ticket_action),
    Route("POST", _API_V1_TICKET_COMMENTS, api_ticket_comment),
    # Always registered, like the speech routes: without the Anthropic key it
    # answers 501 so a client can tell "not configured" from "does not exist".
    Route(
        "POST",
        _API_V1_TICKET_COMMENT_SPOKEN_SUMMARY,
        api_spoken_summary,
    ),
    # Marking a ticket read is a write (the seen marker persists), so it is a
    # POST; it deliberately wakes nothing.
    Route("POST", _API_V1_TICKET_SEEN, api_ticket_seen),
    Route("POST", _API_V1_TICKET_UPLOAD_URLS, api_ticket_upload_urls),
    # A raw-body upload, so it streams like the browser's two upload routes:
    # the cap is checked from Content-Length before any byte is read.
    Route(
        "POST",
        _API_V1_TICKET_FILES,
        api_ticket_upload,
        max_body_bytes=MAX_UPLOAD_BYTES,
        stream_body=True,
    ),
    # The one-time URL the mint route above hands out.  Its token is the
    # credential, so this is the one POST the server lets through without the
    # bearer token; the body handling and the cap are the same as the bearer
    # upload's.
    Route(
        "POST",
        _API_V1_UPLOAD,
        api_upload_token,
        max_body_bytes=MAX_UPLOAD_BYTES,
        stream_body=True,
    ),
    # Any registered file (description, pending reply or a comment's) is
    # downloadable through the bearer token; the browser's /files/ path needs
    # Basic credentials, which this caller does not have.
    Route("GET", _API_V1_TICKET_FILE, api_ticket_file),
    Route("DELETE", _API_V1_TICKET_FILE, api_ticket_delete_file),
    # "projects" is the preferred name for the same list; "repos" is the
    # older alias and stays registered so its callers keep working.  The
    # write handlers are shared, and the GET only changes its top-level key.
    Route("GET", _API_V1_PROJECTS, api_projects),
    Route("POST", _API_V1_PROJECTS, api_repo_add),
    Route("PATCH", _API_V1_PROJECTS, api_repo_rename),
    Route("DELETE", _API_V1_PROJECTS, api_repo_delete),
    Route("GET", _API_V1_REPOS, api_repos),
    Route("POST", _API_V1_REPOS, api_repo_add),
    Route("PATCH", _API_V1_REPOS, api_repo_rename),
    Route("DELETE", _API_V1_REPOS, api_repo_delete),
    # The per-project secrets map the browser secrets page edits, for a bearer
    # caller.  Values are write-only: no response, errors included, carries one.
    Route("GET", _API_V1_PROJECTS_SECRETS, api_secrets_list),
    Route("PUT", _API_V1_PROJECTS_SECRETS, api_secret_set),
    Route("DELETE", _API_V1_PROJECTS_SECRETS, api_secret_delete),
    Route("GET", _API_V1_MODELS, api_models),
    # The voice guide and the speech/dictation routes are part of the namespace
    # whether or not the speech keys are configured: the guide always answers,
    # and the routes answer 501 so a client can tell "not configured" from
    # "does not exist".  A daemon with no api_token still answers 404 for all
    # of them, like the rest of the namespace.
    Route("GET", _API_V1_VOICE, guide_voice),
    Route("POST", _API_V1_SPEECH, api_speech_create),
    Route("GET", _API_V1_SPEECH_CLIP, api_speech_clip),
    Route("POST", _API_V1_DICTATION_KEYS, api_dictation_key),
    # JSON endpoints for the live pages.  They go through the same dispatch
    # pipeline as every page, so the Basic auth, same-origin check, body cap
    # and security headers apply without a second implementation.
    Route("GET", re.compile(r"^/api/home$"), api_home),
    Route("GET", re.compile(r"^/api/archive$"), api_archive),
    Route("GET", re.compile(r"^/api/parked$"), api_parked),
    Route("GET", _API_TICKET, api_ticket),
    Route("POST", re.compile(r"^/api/new$"), api_create_draft),
    Route("POST", re.compile(r"^/api/new/start$"), api_start_new),
    Route("POST", re.compile(r"^/api/new/discard$"), api_discard_new),
    # Uploads are the only routes that stream.  The cap is checked from
    # Content-Length before the view runs, so an oversized upload is refused
    # with 413 without a byte of its body being read.
    Route(
        "POST",
        re.compile(r"^/api/new/files$"),
        api_upload_new_file,
        max_body_bytes=MAX_UPLOAD_BYTES,
        stream_body=True,
    ),
    Route(
        "POST",
        _API_TICKET_FILES,
        api_upload_file,
        max_body_bytes=MAX_UPLOAD_BYTES,
        stream_body=True,
    ),
    Route("DELETE", _API_TICKET_FILE, api_delete_file),
    Route("POST", _API_TICKET_EDIT, api_save_draft),
    Route("POST", _API_TICKET_START, api_start_draft),
    Route("POST", _API_TICKET_DISCARD, api_discard_draft),
    Route("POST", _API_TICKET_DRAFT, api_draft_text),
    Route("POST", _API_TICKET_SEEN, api_seen),
    Route("POST", _API_TICKET_REPLY, api_reply),
    Route("POST", _API_TICKET_QUEUE, api_queue_reply),
    Route("POST", _API_TICKET_QUEUE_CANCEL, api_cancel_queued_reply),
    Route("POST", _API_TICKET_RETRY, api_retry),
    Route("POST", _API_TICKET_STATE, api_state),
    Route("GET", re.compile(r"^/static/(?P<path>.+)$"), serve_static),
)

#: Optional routes are kept out of ``ROUTES`` so a daemon without the feature
#: answers 404 for their paths instead of exposing an endpoint that cannot
#: work.  ``routes_for`` is the whole table for a given config.
SONIOX_KEY_ROUTE: Route = Route(
    "POST", re.compile(r"^/api/soniox-key$"), api_soniox_key
)

#: Reading an agent reply aloud needs both the Anthropic key (the listening
#: script) and the Soniox key (the audio), so it is absent unless both are set.
#: The POST starts generation and costs money; the GET on the same path streams
#: the entry it made, which is why the two are separate routes.  The page shell,
#: the voice queue and the two clips that need no script (the ticket title and a
#: capped read-back) share that gate, so a daemon without the keys answers 404
#: for all of them.
VOICE_PAGE_ROUTE: Route = Route("GET", re.compile(r"^/voice$"), voice_page)
VOICE_QUEUE_ROUTE: Route = Route(
    "GET", re.compile(r"^/api/voice/queue$"), api_voice_queue
)
VOICE_REPLY_ROUTE: Route = Route("POST", _API_TICKET_VOICE_REPLY, api_voice_reply)
SPEECH_ROUTE: Route = Route("POST", _API_TICKET_COMMENT_SPEECH, api_speech)
SPEECH_AUDIO_ROUTE: Route = Route("GET", _API_TICKET_COMMENT_SPEECH, api_speech_audio)
TITLE_SPEECH_ROUTE: Route = Route("POST", _API_TICKET_TITLE_SPEECH, api_title_speech)
TITLE_SPEECH_AUDIO_ROUTE: Route = Route(
    "GET", _API_TICKET_TITLE_SPEECH, api_title_speech_audio
)
SPEECH_TEXT_ROUTE: Route = Route("POST", _API_SPEECH_TEXT, api_speech_text)
SPEECH_TEXT_AUDIO_ROUTE: Route = Route(
    "GET", _API_SPEECH_TEXT_AUDIO, api_speech_text_audio
)

#: The Sentry issue alert webhook.  Its only credential is the HMAC signature
#: of the raw body, so the server exempts a POST whose parsed, still
#: percent-encoded request path equals this path from Basic auth and the
#: same-origin check; see webui/sentry.py.
SENTRY_HOOK_ROUTE: Route = Route(
    "POST", re.compile(f"^{re.escape(SENTRY_HOOK_PATH)}$"), sentry_hook
)


def routes_for(config: AppConfig) -> tuple[Route, ...]:
    """Return the routes enabled by *config*.

    Four routes are conditional today.  Without ``webui.soniox_api_key`` the
    temporary-key route is absent, so ``/api/soniox-key`` is an unknown route
    and the page never renders the microphone button.  The speak routes, the
    voice page and its endpoints are present only when both
    ``webui.anthropic_api_key`` and ``webui.soniox_api_key`` are set, for the
    same reason: a click must not reach an endpoint that cannot produce audio.
    The Sentry hook is registered only when ``webui.sentry`` is configured, so
    an unconfigured daemon keeps answering 404 for its path.
    """
    webui = config.webui
    routes = ROUTES
    if webui is not None and webui.soniox_api_key is not None:
        routes = (*routes, SONIOX_KEY_ROUTE)
    if speech_is_enabled(config):
        routes = (
            *routes,
            VOICE_PAGE_ROUTE,
            VOICE_QUEUE_ROUTE,
            VOICE_REPLY_ROUTE,
            SPEECH_ROUTE,
            SPEECH_AUDIO_ROUTE,
            TITLE_SPEECH_ROUTE,
            TITLE_SPEECH_AUDIO_ROUTE,
            SPEECH_TEXT_ROUTE,
            SPEECH_TEXT_AUDIO_ROUTE,
        )
    if webui is not None and webui.sentry is not None:
        routes = (*routes, SENTRY_HOOK_ROUTE)
    return routes
