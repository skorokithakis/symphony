"""The per-project secrets page.

The page edits one repo's secrets file (see :mod:`symphony_linear.secrets_file`
for the file rules).  Two properties shape the handlers:

* Values are write-only from the browser.  The GET lists names, and neither
  a GET nor a re-rendered error page puts a value into the HTML: the page
  could only show a stored value by reading it back, and a submitted value
  is dropped before an error is rendered.  The browser's form state, not the
  server, is where a typed value lives until Save.
* The file is shared with the daemon, which copies it into each ticket's
  sandbox before a launch.  The path is resolved with the same two functions
  the daemon uses, so the page and the sandbox always name the same file.

The project is addressed by its URL as stored in the project list, exactly as
the Projects page renders it.  A URL that is not in that list is a 404, and a
URL with no remote host has no file to map to, so the page says so and shows
no form.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode

from symphony_linear.local_tracker import RepoEntry, _clone_url
from symphony_linear.secrets_file import (
    InvalidSecretError,
    UnusableSecretsFileError,
    remove_secret,
    secret_names,
    secrets_lock,
    set_secret,
)
from symphony_linear.webui.http_types import Request, Response
from symphony_linear.webui.templates import render
from symphony_linear.webui.views import needs_input_count
from symphony_linear.workspace import (
    SecretsError,
    repo_secrets_path,
    resolve_secrets_dir,
)


@dataclass(frozen=True)
class SecretsPage:
    """What the template renders.  ``names`` is empty when ``available`` is false."""

    #: The project's URL as stored, repeated in every form so a POST can find
    #: the project again.
    url: str
    name: str
    available: bool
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
    with secrets_lock():
        entry = find_project(request, url)
        if entry is None:
            return _not_found()
        names = read_names(secrets_path(request, url))
        return _render(request, _page(url, entry.name, names=names))


def post_secret(request: Request) -> Response:
    """Add or replace one secret, then return to the page."""
    form = _form(request)
    if form is None:
        return _bad_request()

    url = _field(form, "url")
    name = _field(form, "name")
    value = _field(form, "value")
    with secrets_lock():
        entry = find_project(request, url)
        if entry is None:
            return _not_found()
        path = secrets_path(request, url)
        names = read_names(path)
        if path is None or names is None:
            # The page shows no form for such a project, so the request did not
            # come from it.  Answer with that page rather than a bare error.
            return _render(request, _page(url, entry.name), status=400)
        try:
            set_secret(path, name, value)
        except InvalidSecretError as exc:
            # The value is deliberately not passed on: an error page must not
            # carry it, not even back into the field it came from.
            return _render(
                request,
                _page(
                    url,
                    entry.name,
                    names=names,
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
    name = _field(form, "name")
    with secrets_lock():
        if find_project(request, url) is None:
            return _not_found()
        path = secrets_path(request, url)
        if path is not None:
            try:
                remove_secret(path, name)
            except UnusableSecretsFileError:
                # Such a project's page lists nothing to remove and says why;
                # sending the browser back to it is the whole answer.
                pass
    return _redirect(url)


def _page(
    url: str,
    name: str,
    *,
    names: tuple[str, ...] | None = None,
    error: str = "",
    bad_field: str = "",
    name_value: str = "",
) -> SecretsPage:
    """Build the page; ``names`` is ``None`` for a project with no usable file."""
    return SecretsPage(
        url=url,
        name=name,
        available=names is not None,
        names=names or (),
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


def secrets_path(request: Request, url: str) -> str | None:
    """Map the project's stored URL to its secrets file, as the daemon does.

    ``owner/name`` is turned into a clone URL first, by the tracker's own
    rule, so a shorthand and the clone URL it stands for edit one file.  The
    containment check inside :func:`repo_secrets_path` is the security
    boundary.  A URL the mapping refuses (a ``..`` path component raises
    ``SecretsError``, a malformed one ``ValueError``) has no file, and the
    Projects page shows a plain Secrets link: raising there would fail the
    whole page, which lists every project.
    """
    secrets_dir = resolve_secrets_dir(
        request.app.config.sandbox.secrets_dir, str(request.app.workspace_dir)
    )
    try:
        return repo_secrets_path(_clone_url(url), secrets_dir)
    except (SecretsError, ValueError):
        return None


def read_names(path: str | None) -> tuple[str, ...] | None:
    """Return the names in *path*, or ``None`` when there is no file to edit.

    ``None`` covers a project with no mapped path and one whose mapped path
    is not a regular file: the page treats both the same, so both callers
    (this page and the Projects page's count) go through here.
    """
    if path is None:
        return None
    try:
        return secret_names(path)
    except UnusableSecretsFileError:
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
