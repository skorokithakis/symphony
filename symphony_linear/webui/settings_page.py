"""The settings page for the built-in web UI.

The page edits the fields in :mod:`symphony_linear.webui.settings`, which owns
every rule about ``config.yaml`` (round-trip edits, the stale fingerprint, the
daemon's own validation).  This module only turns a form into those calls and
back into HTML.

Two properties shape the handlers:

* The GET is read-only: it renders the file and writes nothing, including no
  workspace-database or ticket store traffic.
* A successful POST asks the orchestrator to restart and answers with a
  redirect (POST/redirect/GET), so a reload cannot resubmit the form.  The
  restart call is optional: a server built without it (tests) still renders
  and saves, it just never restarts anything.

The saved file holds live secrets, so every response here carries
``Cache-Control: no-store``: a cached page would keep those values in a
browser's disk cache after the password changes.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from urllib.parse import parse_qs

from symphony_linear.webui.http_types import Request, Response
from symphony_linear.webui.settings import (
    InvalidSettingsError,
    ModelRow,
    SettingField,
    SettingsFileError,
    SettingsForm,
    StaleSettingsError,
    load_settings,
    save_settings,
)
from symphony_linear.webui.templates import render
from symphony_linear.webui.views import needs_input_count

#: The label and one-line help for each editable key.  A key added to the
#: settings core without an entry here still renders, under its dotted name,
#: so a forgotten label cannot hide a field.
_LABELS: dict[str, tuple[str, str]] = {
    "agent": (
        "Agent",
        "The coding-agent CLI the daemon runs for each turn.",
    ),
    "poll_interval_seconds": (
        "Poll interval",
        "Seconds between tracker polls.",
    ),
    "turn_timeout_seconds": (
        "Turn timeout",
        "The longest a single agent turn may run, in seconds.",
    ),
    "turn_idle_timeout_seconds": (
        "Idle timeout",
        "Seconds a turn may go without output before it is killed.",
    ),
    "auto_branch": (
        "Branch per ticket",
        "Switch the checkout to a per-ticket branch before each turn.",
    ),
    "webui.password": (
        "Password",
        "The HTTP Basic password for this web UI.",
    ),
    "webui.anthropic_api_key": (
        "Anthropic API key",
        "Optional. Enables automatic titles and reply summaries, and reading "
        "replies aloud with a Soniox key.",
    ),
    "webui.anthropic_base_url": (
        "Anthropic base URL",
        "Optional. An Anthropic-compatible gateway; empty means api.anthropic.com.",
    ),
    "webui.soniox_api_key": (
        "Soniox API key",
        "Optional. Enables microphone dictation, and reading replies aloud "
        "with an Anthropic key.",
    ),
    "webui.soniox_region": (
        "Soniox region",
        "Must match the key's project region.",
    ),
    "webui.api_token": (
        "API token",
        # The note under this field is the Agent API section's own copy: it
        # depends on whether a token is saved, which the page knows and this
        # static table does not.
        "",
    ),
    "webui.public_url": (
        "Public URL",
        "Optional base URL used as the Web Push contact.",
    ),
    "webui.tts_voice": (
        "Speech voice",
        "The Soniox voice used when reading a reply aloud.",
    ),
    "webui.tts_speed": (
        "Speech speed",
        "The speed of the spoken reply.",
    ),
}


#: The one field the page moves out of the general list, into the Agent API
#: section that shows the URLs the token unlocks.
_TOKEN_KEY = "webui.api_token"


@dataclass(frozen=True)
class SettingsRow:
    """One editable field with the page copy for it."""

    field: SettingField
    label: str
    help: str = ""


@dataclass(frozen=True)
class AgentApiSection:
    """The Agent API section: its token field and the two URLs it enables.

    The field is drawn here rather than in ``SettingsPage.rows`` because it is
    the only setting that sits in a section of its own.  It is still an entry
    in ``_FIELD_SPECS``, so the save path is untouched.
    """

    token: SettingsRow
    enabled: bool
    guide_url: str
    mcp_url: str


@dataclass(frozen=True)
class SettingsPage:
    """What the template renders.  ``form`` is None when the file is unusable."""

    form: SettingsForm | None
    rows: tuple[SettingsRow, ...] = ()
    errors: tuple[str, ...] = ()
    restart_pending: bool = False
    #: ``None`` exactly when ``form`` is, since the section needs a token field
    #: to render and a file that cannot be read has none.
    agent_api: AgentApiSection | None = None


def settings_page(request: Request) -> Response:
    """Render the settings form.  Writes nothing."""
    try:
        form = load_settings(request.app.workspace_dir)
    except SettingsFileError as exc:
        # The daemon started with this file, so this is the file changing
        # under us rather than a normal state; the page says what is wrong
        # instead of returning an empty 500.
        return _render(
            request,
            SettingsPage(form=None, errors=(str(exc),)),
            status=500,
        )
    return _render(request, _page(request, form))


def post_settings(request: Request) -> Response:
    """Save the submitted values, then ask for a restart and redirect."""
    form_data = _form(request)
    if form_data is None:
        return Response.text("Bad Request\n", status=400)

    try:
        current = load_settings(request.app.workspace_dir)
    except SettingsFileError as exc:
        return _render(
            request,
            SettingsPage(form=None, errors=(str(exc),)),
            status=500,
        )

    fingerprint = _field(form_data, "fingerprint")
    if not fingerprint:
        return _render(
            request,
            _page(
                request,
                current,
                errors=("The form was incomplete. Reload the page and try again.",),
            ),
            status=400,
        )

    values = {key: _field(form_data, key) for key in current.fields if key in form_data}
    # An absent models_present means the request did not come from this page's
    # form (or came from an older one), so leave the aliases alone rather than
    # reading the missing rows as "remove them all".
    models = _models(form_data) if "models_present" in form_data else None
    try:
        save_settings(
            request.app.workspace_dir,
            # The fingerprint that was rendered, not the one just read: a file
            # edited in another tab between render and submit must fail the
            # core's check rather than silently overwrite that edit.
            replace(current, fingerprint=fingerprint),
            values,
            models,
        )
    except StaleSettingsError as exc:
        return _render(
            request,
            _page(request, current, errors=(str(exc),)),
            status=409,
        )
    except InvalidSettingsError as exc:
        return _render(
            request,
            _page(request, current.edited(values, models), errors=tuple(exc.errors)),
            status=400,
        )
    except SettingsFileError as exc:
        return _render(
            request,
            SettingsPage(form=None, errors=(str(exc),)),
            status=500,
        )

    if request.app.request_restart is not None:
        request.app.request_restart()
    return _redirect("/settings")


def _page(
    request: Request,
    form: SettingsForm,
    *,
    errors: tuple[str, ...] = (),
) -> SettingsPage:
    rows = tuple(
        _row(key, field) for key, field in form.fields.items() if key != _TOKEN_KEY
    )
    return SettingsPage(
        form=form,
        rows=rows,
        errors=errors,
        restart_pending=bool(
            request.app.is_restart_pending is not None
            and request.app.is_restart_pending()
        ),
        agent_api=_agent_api_section(request, form),
    )


def _row(key: str, field: SettingField) -> SettingsRow:
    label, help_text = _LABELS.get(key, (key, ""))
    return SettingsRow(field=field, label=label, help=help_text)


def _agent_api_section(request: Request, form: SettingsForm) -> AgentApiSection:
    """Build the Agent API section for *form*.

    The URLs appear only when the running daemon has a token, not when the file
    merely holds one: the section exists to give a caller addresses that work,
    and a token saved a moment ago is not live until the daemon restarts.  A
    token the file holds but the daemon does not is the same 404 as no token.
    """
    # The field is in _FIELD_SPECS, so a form built by this module always has
    # it; indexing rather than defaulting keeps a drifting key list loud.
    token = _row(_TOKEN_KEY, form.fields[_TOKEN_KEY])
    webui = request.app.config.webui
    base_url = _base_url(request)
    return AgentApiSection(
        token=token,
        enabled=webui is not None and webui.api_token is not None,
        guide_url=f"{base_url}/api/v1",
        mcp_url=f"{base_url}/api/v1/mcp",
    )


def _base_url(request: Request) -> str:
    """The absolute base URL the Agent API rows show.

    ``webui.public_url`` is the operator's own answer, so it wins.  Otherwise
    the address is built from ``Host`` and ``X-Forwarded-Proto``, the headers
    the same-origin check already reads: the daemon usually sits behind a
    TLS-terminating proxy, and the page is reachable at whatever address that
    proxy published.  A request carrying no Host (HTTP/1.0 without one) leaves
    the rows relative, which is still a working address on this host.
    """
    webui = request.app.config.webui
    public_url = (webui.public_url or "").strip() if webui is not None else ""
    if public_url:
        # Without this, a configured "https://example.com/" would produce
        # "https://example.com//api/v1".
        return public_url.rstrip("/")
    scheme = "https" if _forwarded_https(request) else "http"
    host = request.headers.get("host", "").strip()
    return f"{scheme}://{host}" if host else ""


def _forwarded_https(request: Request) -> bool:
    """Whether a forwarding proxy says the browser reached us over TLS.

    The same-origin check treats any ``https`` value in the header as TLS, and
    a proxy may append its own value to the client's, so every comma-separated
    token counts.
    """
    values = request.headers.get("x-forwarded-proto", "")
    return any(value.strip().lower() == "https" for value in values.split(","))


def _render(request: Request, page: SettingsPage, *, status: int = 200) -> Response:
    return Response.html(
        render(
            "settings.html",
            app_class="app app--home",
            page=page,
            needs_input_count=needs_input_count(request),
            speech_enabled=request.app.speech_enabled,
            push_public_key=request.app.push_public_key,
        ),
        status=status,
        headers=(("Cache-Control", "no-store"),),
    )


def _redirect(location: str) -> Response:
    return Response(status=303, headers=(("Location", location),))


def _form(request: Request) -> dict[str, list[str]] | None:
    try:
        text = request.body.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return parse_qs(text, keep_blank_values=True)


def _field(form: dict[str, list[str]], name: str) -> str:
    values = form.get(name)
    return values[0] if values else ""


def _models(form: dict[str, list[str]]) -> tuple[ModelRow, ...]:
    """Read the parallel alias and id inputs into rows.

    The page renders one alias input and one id input per row, in that order,
    so the two lists line up.  A malformed request with unequal lists is read
    to the shorter one; the core's checks then report any missing alias or id.
    """
    aliases = form.get("model_alias", [])
    ids = form.get("model_id", [])
    return tuple(
        ModelRow(alias=alias, id=model_id) for alias, model_id in zip(aliases, ids)
    )
