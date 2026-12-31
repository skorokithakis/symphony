"""The managed project list page.

The list lives in the workspace database; this page adds projects and archives
existing ones.  Tickets reference projects by id, so archiving an entry never
breaks a ticket; adding the same URL again restores the archived project.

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

import logging
import os
from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode

from symphony_linear.local_tracker import PROJECT_ID_RE, RepoEntry
from symphony_linear.secrets_file import (
    SecretsMoveError,
    SecretsTargetExistsError,
    UnusableSecretsFileError,
    move_secrets_file,
    secrets_lock,
)
from symphony_linear.tracker import TrackerNotFoundError
from symphony_linear.webui.secrets_page import read_names, secrets_path

from symphony_linear.webui.http_types import Request, Response
from symphony_linear.webui.templates import render
from symphony_linear.webui.views import needs_input_count

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RepoRow:
    id: int
    url: str
    name: str
    #: ``/projects/secrets?url=...``, which the row's Secrets link opens.
    secrets_url: str
    #: How many names the project's secrets file defines.
    secret_count: int


@dataclass(frozen=True)
class ReposPage:
    repos: tuple[RepoRow, ...]
    archived_repos: tuple[RepoRow, ...] = ()
    error: str = ""
    new_url: str = ""
    new_name: str = ""
    #: The project whose edit form failed, its submitted name and URL, and the
    #: inline error shown beside that row.
    edit_project_id: int | None = None
    edit_name: str = ""
    edit_value: str = ""
    edit_error: str = ""


def update_project(
    request: Request,
    project_id: int,
    *,
    name: str | None = None,
    new_url: str | None = None,
) -> RepoEntry:
    """Rename a project and/or change its URL, moving its secrets file.

    The project id addresses the row, archived included.  The whole operation
    runs under the process-wide secrets-file lock, so a concurrent URL edit or
    secret write cannot interleave with it.  A URL change validates the
    canonical collision rule, refuses a source file shared with another
    project, refuses an existing target, moves the file, and only then writes
    the database row; if the write fails the move is rolled back.
    """
    store = request.app.store
    with secrets_lock():
        entry = store.get_project(project_id)
        if entry is None:
            raise TrackerNotFoundError(f"Project not found: {project_id}")
        if new_url is not None and new_url == entry.url:
            new_url = None
        if new_url is None:
            return store.rename_project(project_id, name=name)
        store.check_project_url(new_url, exclude_project_id=entry.id)
        old_path = secrets_path(request, entry.url)
        new_path = secrets_path(request, new_url)
        # URL edits hold secrets_lock before the store lock, and every path
        # that creates a project mapping (resolve_project and the Start
        # pipelines) takes secrets_lock too, so no new mapping can appear
        # between these ownership checks and the database write.
        other_paths = {
            os.path.realpath(other_path)
            for other in store.list_projects(include_archived=True)
            if other.id != entry.id
            and (other_path := secrets_path(request, other.url)) is not None
        }
        if new_path is not None and os.path.realpath(new_path) in other_paths:
            raise SecretsMoveError(
                "Another project already maps to the destination secrets file; "
                "move it by hand."
            )
        if old_path is not None and new_path != old_path and os.path.lexists(old_path):
            if os.path.realpath(old_path) in other_paths:
                raise SecretsMoveError(
                    "Another project also uses this secrets file; move it by hand."
                )
        moved = False
        try:
            moved = move_secrets_file(old_path, new_path)
            return store.rename_project(project_id, name=name, new_url=new_url)
        except BaseException:
            if moved:
                try:
                    move_secrets_file(new_path, old_path)
                except Exception:
                    logger.error(
                        "Could not roll back the secrets file for project %s",
                        entry.url,
                        exc_info=True,
                    )
            raise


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


def _project_id_from_form(form: dict[str, list[str]]) -> int | None:
    raw = _field(form, "project_id").strip()
    if PROJECT_ID_RE.fullmatch(raw) is None:
        return None
    return int(raw)


def _page(
    request: Request,
    *,
    error: str = "",
    new_url: str = "",
    new_name: str = "",
    edit_project_id: int | None = None,
    edit_name: str = "",
    edit_value: str = "",
    edit_error: str = "",
) -> ReposPage:
    entries = request.app.store.list_projects(include_archived=True)
    return ReposPage(
        repos=tuple(_row(request, entry) for entry in entries if not entry.archived),
        archived_repos=tuple(
            _row(request, entry) for entry in entries if entry.archived
        ),
        error=error,
        new_url=new_url,
        new_name=new_name,
        edit_project_id=edit_project_id,
        edit_name=edit_name,
        edit_value=edit_value,
        edit_error=edit_error,
    )


def _row(request: Request, entry: RepoEntry) -> RepoRow:
    """Build one row, including the count on its Secrets link.

    The count comes from the file the secrets page will edit, through the
    same path resolution, so the link and the page never disagree.
    """
    names = read_names(secrets_path(request, entry.url))
    return RepoRow(
        id=entry.id,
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
    """Add or restore one active project and return to the list."""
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
    """Archive one project, leaving its tickets working."""
    form = _form(request)
    if form is None:
        return Response.text("Bad Request\n", status=400)
    project_id = _project_id_from_form(form)
    if project_id is None:
        return Response.text("Bad Request\n", status=400)
    try:
        request.app.store.archive_project(project_id)
    except TrackerNotFoundError:
        return Response.text("Not Found\n", status=404)
    return _redirect("/projects")


def post_restore_repo(request: Request) -> Response:
    """Return an archived project to the active list."""
    form = _form(request)
    if form is None:
        return Response.text("Bad Request\n", status=400)
    project_id = _project_id_from_form(form)
    if project_id is None:
        return Response.text("Bad Request\n", status=400)
    try:
        request.app.store.restore_project(project_id)
    except TrackerNotFoundError:
        return Response.text("Not Found\n", status=404)
    return _redirect("/projects")


def post_update_repo(request: Request) -> Response:
    """Change one project's name/URL, moving its secrets file, or show the error."""
    form = _form(request)
    if form is None:
        return Response.text("Bad Request\n", status=400)
    project_id = _project_id_from_form(form)
    if project_id is None:
        return Response.text("Bad Request\n", status=400)
    name = _field(form, "name").strip() if "name" in form else ""
    name_arg = name or None
    new_url = _field(form, "new_url")
    if not new_url.strip():
        return _render(
            request,
            _page(
                request,
                edit_project_id=project_id,
                edit_name=name,
                edit_value=new_url,
                edit_error="Enter a repo URL.",
            ),
            status=400,
        )
    try:
        update_project(request, project_id, name=name_arg, new_url=new_url)
    except TrackerNotFoundError:
        return Response.text("Not Found\n", status=404)
    except UnusableSecretsFileError:
        return _render(
            request,
            _page(
                request,
                edit_project_id=project_id,
                edit_name=name,
                edit_value=new_url,
                edit_error="This project has no usable secrets file.",
            ),
            status=400,
        )
    except (
        ValueError,
        SecretsMoveError,
        SecretsTargetExistsError,
    ) as exc:
        return _render(
            request,
            _page(
                request,
                edit_project_id=project_id,
                edit_name=name,
                edit_value=new_url,
                edit_error=str(exc),
            ),
            status=400,
        )
    return _redirect("/projects")


def _redirect(location: str, *, status: int = 303) -> Response:
    return Response(status=status, headers=(("Location", location),))
