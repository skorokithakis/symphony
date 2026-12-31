"""The per-project secrets page.

Built-in projects store secrets as a name-to-value map in the workspace
database.  Values are write-only from the browser: the GET lists names, and
neither a GET nor a re-errored form carries a stored or submitted value.  The
browser's own form state, not the server, is where a typed value lives until
Save.

The project is addressed by its URL as stored in the project list, exactly as
the Projects page renders it.  An archived project's URL also works because
its tickets still run.  The map is rendered into ``$SYMPHONY_SECRETS_FILE``
only when the daemon launches a sandbox.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode

from symphony_linear.local_tracker import RepoEntry
from symphony_linear.secrets_file import InvalidSecretError
from symphony_linear.webui.http_types import Request, Response
from symphony_linear.webui.templates import render
from symphony_linear.webui.views import needs_input_count


@dataclass(frozen=True)
class SecretsPage:
    """What the template renders."""

    #: The project's URL as stored, repeated in every form so a POST can find
    #: the project again.
    url: str
    name: str
    names: tuple[str, ...] = ()
    error: str = ""
    #: ``"name"`` or ``"value"``: the field a refused submission marks as
    #: invalid.  Empty on a page that renders no error.
    bad_field: str = ""
    #: The submitted name of a refused submission, kept because the name is
    #: not secret.  Always empty on a page that renders no error.
    name_value: str = ""


def secrets_page(request: Request) -> Response:
    """List a project's secret names.  Writes nothing."""
    url = _query_url(request)
    entry = find_project(request, url)
    if entry is None:
        return _not_found()
    names = request.app.store.project_secret_names(entry.id)
    return _render(request, _page(url, entry.name, names=names))


def post_secret(request: Request) -> Response:
    """Add or replace one secret, then return to the page."""
    form = _form(request)
    if form is None:
        return _bad_request()

    url = _field(form, "url")
    entry = find_project(request, url)
    if entry is None:
        return _not_found()
    name = _field(form, "name")
    value = _field(form, "value")
    try:
        request.app.store.set_project_secret(entry.id, name, value)
    except InvalidSecretError as exc:
        # The value is deliberately not passed on: an error page must not
        # carry it, not even back into the field it came from.
        return _render(
            request,
            _page(
                url,
                entry.name,
                names=request.app.store.project_secret_names(entry.id),
                error=str(exc),
                bad_field=exc.field,
                name_value=name,
            ),
            status=400,
        )
    return _redirect(url)


def post_remove_secret(request: Request) -> Response:
    """Remove one secret name, then return to the page."""
    form = _form(request)
    if form is None:
        return _bad_request()

    url = _field(form, "url")
    entry = find_project(request, url)
    if entry is None:
        return _not_found()
    request.app.store.remove_project_secret(entry.id, _field(form, "name"))
    return _redirect(url)


def _page(
    url: str,
    name: str,
    *,
    names: tuple[str, ...] = (),
    error: str = "",
    bad_field: str = "",
    name_value: str = "",
) -> SecretsPage:
    return SecretsPage(
        url=url,
        name=name,
        names=names,
        error=error,
        bad_field=bad_field,
        name_value=name_value,
    )


def find_project(request: Request, url: str) -> RepoEntry | None:
    """Return the project stored under *url*, or ``None``.

    The exact stored string wins; a trimmed comparison is a fallback for an
    input with surrounding whitespace.  Archived projects count: their tickets
    still run, so their secrets stay editable.
    """
    projects = request.app.store.list_projects(include_archived=True)
    for entry in projects:
        if entry.url == url:
            return entry
    stripped = url.strip()
    if not stripped:
        return None
    for entry in projects:
        if entry.url.strip() == stripped:
            return entry
    return None


def _query_url(request: Request) -> str:
    values = request.query.get("url") or []
    return values[0] if values else ""


def _form(request: Request) -> dict[str, list[str]] | None:
    try:
        text = request.body.decode("utf-8")
        return parse_qs(text, keep_blank_values=True)
    except UnicodeDecodeError:
        return None


def _field(form: dict[str, list[str]], name: str) -> str:
    values = form.get(name)
    return values[0] if values else ""


def _render(request: Request, page: SecretsPage, *, status: int = 200) -> Response:
    return Response.html(
        render(
            "secrets.html",
            app_class="app app--home",
            page=page,
            needs_input_count=needs_input_count(request),
            speech_enabled=request.app.speech_enabled,
            push_public_key=request.app.push_public_key,
        ),
        status=status,
    )


def _redirect(url: str) -> Response:
    return Response(
        status=303,
        headers=(("Location", f"/projects/secrets?{urlencode({'url': url})}"),),
    )


def _not_found() -> Response:
    return Response.text("Not Found\n", status=404)


def _bad_request() -> Response:
    return Response.text("Bad Request\n", status=400)
