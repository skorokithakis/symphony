"""The managed project list page.

The list lives in the ticket store's ``repos.json``; this page only adds and
removes entries.  Tickets keep the repository string they were created with,
so removing an entry never changes a ticket.

The add form posts to ``/projects`` and each Remove button posts to
``/projects/remove``; both are ordinary POSTs through the server's dispatch, so
they get the Basic auth and same-origin checks like every other write.  The
GET view is read-only: seeding the list happens when the store loads at
startup, never here.  ``/repos`` is kept as a permanent redirect to ``/projects``
for old bookmarks.
"""

# "Project" is the UI wording; the /api/v1 collection paths and their entries
# keep it, with "repos"/"repo"/"url" kept as aliases until the end of January
# 2027.  The per-ticket field is "repo_url", with "repo" as its alias until the
# same date.  Storage and code identifiers keep "repo" to avoid a data
# migration, and "project" already means a Linear project or a GitHub Project.

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode

from symphony_linear.local_tracker import RepoEntry
from symphony_linear.webui.secrets_page import read_names, secrets_path

from symphony_linear.webui.http_types import Request, Response
from symphony_linear.webui.templates import render
from symphony_linear.webui.views import needs_input_count


@dataclass(frozen=True)
class RepoRow:
    url: str
    name: str
    #: ``/projects/secrets?url=...``, which the row's Secrets link opens.
    secrets_url: str
    #: How many names the project's secrets file defines.
    secret_count: int


@dataclass(frozen=True)
class ReposPage:
    repos: tuple[RepoRow, ...]
    error: str = ""
    new_url: str = ""
    new_name: str = ""


def _form(request: Request) -> dict[str, list[str]] | None:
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


def _page(
    request: Request,
    *,
    error: str = "",
    new_url: str = "",
    new_name: str = "",
) -> ReposPage:
    return ReposPage(
        repos=tuple(_row(request, entry) for entry in request.app.store.list_repos()),
        error=error,
        new_url=new_url,
        new_name=new_name,
    )


def _row(request: Request, entry: RepoEntry) -> RepoRow:
    """Build one row, including the count on its Secrets link.

    The count comes from the file the secrets page will edit, through the
    same path resolution, so the link and the page never disagree.
    """
    names = read_names(secrets_path(request, entry.url))
    return RepoRow(
        url=entry.url,
        name=entry.name,
        secrets_url=f"/projects/secrets?{urlencode({'url': entry.url})}",
        secret_count=len(names) if names is not None else 0,
    )


def _render(request: Request, page: ReposPage, *, status: int = 200) -> Response:
    return Response.html(
        render(
            "repos.html",
            app_class="app app--home",
            page=page,
            needs_input_count=needs_input_count(request),
            speech_enabled=request.app.speech_enabled,
            push_public_key=request.app.push_public_key,
        ),
        status=status,
    )


def repos_page(request: Request) -> Response:
    """List the managed projects.  Writes nothing."""
    return _render(request, _page(request))


def repos_redirect(request: Request) -> Response:
    """Send the old ``/repos`` path to ``/projects`` permanently.

    A GET view must not write, and a redirect does not: it only tells the
    browser where the page moved, so an old bookmark or link keeps working.
    """
    return _redirect("/projects", status=301)


def post_add_repo(request: Request) -> Response:
    """Add one project and return to the list."""
    form = _form(request)
    if form is None:
        return Response.text("Bad Request\n", status=400)
    url = _field(form, "url").strip()
    name = _field(form, "name")
    if not url:
        return _render(
            request,
            _page(request, error="Enter a repo URL.", new_url=url, new_name=name),
            status=400,
        )
    request.app.store.add_repo(url, name)
    return _redirect("/projects")


def post_remove_repo(request: Request) -> Response:
    """Remove one project from the list, leaving tickets untouched."""
    form = _form(request)
    if form is None:
        return Response.text("Bad Request\n", status=400)
    request.app.store.remove_repo(_field(form, "url"))
    return _redirect("/projects")


def _redirect(location: str, *, status: int = 303) -> Response:
    return Response(status=status, headers=(("Location", location),))
