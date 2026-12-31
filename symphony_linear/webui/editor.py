"""The ticket editor: create and edit Draft tickets, then start them.

``GET /new`` renders an empty editor and writes nothing, as the server's
safe-method contract requires.  A ticket is created by the first ``POST /new``
that carries some content, so an abandoned empty form leaves nothing behind.
``GET /tickets/<id>/edit`` edits a Draft; a started ticket redirects to its
page.

The page is a plain HTML form, so it works without JavaScript:

* **Save** posts the fields and returns to the editor.
* **Start** posts the fields to a separate route, validates them on the
  server, and moves the Draft to In Progress.  Validation errors are rendered
  back into the page with ``aria-invalid`` and ``.field-err``.
* **Discard** posts without a confirmation; the server re-renders the editor
  with the design's ``<dialog class="confirm">`` already open.  The dialog's
  own form carries ``confirm=1`` and is the request that deletes the Draft.
  With JavaScript, ``app.js`` opens the dialog in place instead of posting.
* The repository control is a ``<select>`` over the managed repository list,
  sorted by display name, with "No project" as its first option (the reserved
  value ``NO_PROJECT_VALUE``) and an "Add a project…" option that reveals two
  text fields.  A repository used by a recent ticket also appears in a
  "Recent" group above the full list, so the usual choice is near the top.
  Without JavaScript both fields stay visible; either way a non-empty new URL
  wins over the select.  Starting the ticket adds it to the managed list;
  saving and autosave only store it on the Draft.  Any stored repository that
  is not in the list is shown as an extra option, so it is never lost.
* The model control is a native ``<select>``, so it works without JavaScript.
  Its first option, Default, stores no model and means the agent's default;
  the rest are the configured aliases in configuration order.

The title field is shown only when ``webui.anthropic_api_key`` is unset, in
which case Start requires a title (the design's variant B).  With a key, the
editor hides the field (variant A) and Start stores an empty title, then asks
``webui.title`` for an automatic one in the background; the stored empty title
marks that the automatic title may still be written, and both the page and the
orchestrator fall back to the first line of the text until it arrives.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import parse_qs

from symphony_linear.local_tracker import (
    PROJECT_ID_RE,
    STATE_DRAFT,
    LocalTicket,
    ProjectConflictError,
    RepoEntry,
    project_selection_error,
    repo_short_name,
    selection_token,
)
from symphony_linear.webui.files import FileChip, chips_for
from symphony_linear.tracker import TrackerNotFoundError
from symphony_linear.webui.http_types import Request, Response
from symphony_linear.webui.templates import render
from symphony_linear.webui.title import schedule_generation
from symphony_linear.webui.views import needs_input_count

#: The states the editor may save, start or discard.  Anything else redirects
#: to the ticket page; a started ticket's description is fixed from then on.
_EDITABLE_STATES = frozenset({STATE_DRAFT})

#: How many repositories the "Recent" group holds, and the managed-list size
#: that makes the group worth showing at all.
_RECENT_REPOS = 5

#: The Project select's value for No project.  A native ``<select>`` posts only
#: its own value and the editor must work without script, so the choice travels
#: in the select itself rather than relying on the ``no_project`` field that
#: the JSON adapter uses.  It means No project only there: a non-empty
#: ``repo_new_url`` still wins, and a typed ``:none`` in that field is an
#: ordinary repository.  Accepted risk: a managed project whose URL is
#: literally ``:none`` reads as No project.
NO_PROJECT_VALUE = ":none"

#: The Project field's error when the posted project id is malformed or names
#: no project at all.  Nothing is written in that case.
PROJECT_UNAVAILABLE_ERROR = "That project is not available."

_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# View models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RepoOption:
    """One project select option: its id, URL and display name."""

    id: int
    url: str
    name: str


@dataclass(frozen=True)
class EditorPage:
    """Everything the editor template needs, already formatted."""

    ticket_id: str | None
    heading: str
    title: str
    description: str
    #: The selected project's id, or ``None`` when no active project is chosen.
    project_id: int | None
    #: True when the No project option is selected.
    no_project: bool
    #: The selected repository's display name, for the Project button's label,
    #: or "" when no repository is chosen (the select's "Add a project…" state).
    repo_name: str
    #: The managed repositories sorted by display name, A to Z.
    repos: tuple[RepoOption, ...]
    #: The most recently used managed repositories, newest first, for the
    #: "Recent" group.  Empty when the list is short enough to scan whole.
    recent_repos: tuple[RepoOption, ...]
    #: The current value when it is not in the list, so an old Draft keeps it.
    repo_extra: RepoOption | None
    #: A submitted inline repository, preserved when Start validation failed.
    #: When set, the select shows "Add a project…" instead of ``repo_extra``.
    repo_new_url: str
    repo_new_name: str
    #: The selected model alias, or "" for Default (no model stored).
    model: str
    #: The selectable aliases, in ``models:`` configuration order.
    models: tuple[str, ...]
    has_title_field: bool
    save_action: str
    start_action: str
    discard_action: str
    keep_action: str
    errors: dict[str, str] = field(default_factory=dict)
    discard_open: bool = False
    #: When the Draft was last written, for the initial "Saved 14:38" label.
    #: ``None`` means nothing has been saved yet.
    saved_at: str | None = None
    #: Files already attached to the Draft's text, for a reload.
    files: tuple[FileChip, ...] = field(default_factory=tuple)
    #: Where this editor uploads once the Draft exists.  Empty on ``/new``;
    #: the first upload there uses the separate create-on-upload endpoint.
    upload_action: str = ""


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def _parse_datetime(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _sort_key(value: str) -> datetime:
    return _parse_datetime(value) or _EPOCH


def default_repo(tickets: list[LocalTicket], repos: list[RepoEntry]) -> int | None:
    """Pick the project a new ticket should start with.

    The most recent ticket's project is preferred, but only while it is still
    in the active list; otherwise the first entry in display order is used,
    and an empty list leaves the select on "Add a project…".
    """
    active_ids = {entry.id for entry in repos}
    ordered = sorted(tickets, key=lambda ticket: _sort_key(ticket.updated_at))
    for ticket in reversed(ordered):
        value = ticket.project_id
        if value is not None and value in active_ids:
            return value
    options = _repo_options(repos)
    return options[0].id if options else None


def _repo_options(repos: list[RepoEntry]) -> tuple[RepoOption, ...]:
    """The managed projects in A-to-Z display-name order, ignoring case."""
    return tuple(
        RepoOption(id=entry.id, url=entry.url, name=entry.name)
        for entry in sorted(repos, key=lambda entry: entry.name.casefold())
    )


def _recent_repo_options(
    tickets: list[LocalTicket], repos: list[RepoEntry]
) -> tuple[RepoOption, ...]:
    """The recently used managed projects, newest first.

    Recency is per project id: the newest ``updated_at`` among the tickets
    that reference it, so a Draft counts.  A short list needs no shortcut, and
    a project no longer in the active list is dropped because the group is a
    way into that list.
    """
    if len(repos) <= _RECENT_REPOS:
        return ()
    by_id = {entry.id: entry for entry in repos}
    newest: dict[int, datetime] = {}
    for ticket in tickets:
        project_id = ticket.project_id
        if project_id is None or project_id not in by_id:
            continue
        stamp = _sort_key(ticket.updated_at)
        if project_id not in newest or stamp > newest[project_id]:
            newest[project_id] = stamp
    ordered = sorted(newest, key=lambda project_id: newest[project_id], reverse=True)
    return tuple(
        RepoOption(
            id=project_id, url=by_id[project_id].url, name=by_id[project_id].name
        )
        for project_id in ordered[:_RECENT_REPOS]
    )


def title_editable(request: Request) -> bool:
    """True when the editor must ask for a title (no automatic-title key)."""
    webui = request.app.config.webui
    if webui is None:  # WebUIServer cannot be built without the block.
        return True
    return not (webui.anthropic_api_key or "").strip()


def action_paths(ticket_id: str | None) -> tuple[str, str, str, str]:
    """Return (save, start, discard, keep) paths for a new or saved editor."""
    if ticket_id is None:
        return "/new", "/new/start", "/new/discard", "/new"
    return (
        f"/tickets/{ticket_id}/edit",
        f"/tickets/{ticket_id}/start",
        f"/tickets/{ticket_id}/discard",
        f"/tickets/{ticket_id}/edit",
    )


def _page(
    request: Request,
    ticket_id: str | None,
    *,
    title: str,
    description: str,
    project_id: int | None,
    model: str | None,
    no_project: bool = False,
    errors: dict[str, str] | None = None,
    discard_open: bool = False,
    saved_at: str | None = None,
    files: tuple[FileChip, ...] = (),
    repo_new_url: str = "",
    repo_new_name: str = "",
) -> EditorPage:
    save_action, start_action, discard_action, keep_action = action_paths(ticket_id)
    # An empty alias is not a selectable choice: "" is the Default option.
    aliases = tuple(alias for alias in request.app.config.models if alias)
    entries = request.app.store.list_repos()
    repos = _repo_options(entries)
    repo_extra = None
    if (
        project_id is not None
        and not repo_new_url
        and all(option.id != project_id for option in repos)
    ):
        project = request.app.store.get_project(project_id)
        if project is not None:
            repo_extra = RepoOption(
                id=project.id,
                url=project.url,
                name=project.name or repo_short_name(project.url) or project.url,
            )
    # The same text the select shows for its selected option: the managed
    # entry's name, or the extra option's name for an archived project.  A
    # typed new URL leaves the select on "Add a project…", whose value is the
    # empty one, and the button reads the same.
    repo_name = ""
    if no_project:
        repo_name = "No project"
    elif project_id is not None and not repo_new_url:
        repo_name = next(
            (option.name for option in repos if option.id == project_id),
            repo_extra.name if repo_extra is not None else "",
        )
    return EditorPage(
        ticket_id=ticket_id,
        heading="New ticket",
        title=title,
        description=description,
        project_id=project_id,
        no_project=no_project,
        repo_name=repo_name,
        repos=repos,
        recent_repos=_recent_repo_options(request.app.store.list_tickets(), entries),
        repo_extra=repo_extra,
        repo_new_url=repo_new_url,
        repo_new_name=repo_new_name,
        # A stored alias the configuration no longer defines reads as Default.
        model=model if model is not None and model in aliases else "",
        models=aliases,
        has_title_field=title_editable(request),
        save_action=save_action,
        start_action=start_action,
        discard_action=discard_action,
        keep_action=keep_action,
        errors=dict(errors or {}),
        discard_open=discard_open,
        saved_at=saved_at,
        files=files,
        upload_action=(
            f"/api/tickets/{ticket_id}/files" if ticket_id is not None else ""
        ),
    )


def _page_for_ticket(
    request: Request,
    ticket: LocalTicket,
    *,
    errors: dict[str, str] | None = None,
    discard_open: bool = False,
    values: tuple[str, str, int | None, bool, str | None, str, str] | None = None,
    repo_new_url: str = "",
    repo_new_name: str = "",
) -> EditorPage:
    if values is None:
        values = (
            *_ticket_values(ticket),
            ticket.new_project_url,
            ticket.new_project_name,
        )
    title, description, project_id, no_project, model, repo, repo_name = values
    if repo:
        repo_new_url = repo
        repo_new_name = repo_name
    return _page(
        request,
        ticket.id,
        title=title,
        description=description,
        project_id=project_id,
        no_project=no_project,
        model=model,
        errors=errors,
        discard_open=discard_open,
        # An autosaved Draft's last write is its "Saved" time on page open.
        saved_at=ticket.updated_at if ticket.state == STATE_DRAFT else None,
        files=chips_for(ticket.id, ticket.files),
        repo_new_url=repo_new_url,
        repo_new_name=repo_new_name,
    )


def _ticket_values(
    ticket: LocalTicket,
) -> tuple[str, str, int | None, bool, str | None]:
    return (
        ticket.title,
        ticket.description,
        ticket.project_id,
        ticket.no_project,
        ticket.model,
    )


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


def project_selection_from_form(
    form: dict[str, list[str]], *, accept_select_marker: bool = True
) -> tuple[int | None, str, str, bool, str]:
    """Read the Project select and inline add fields.

    The select posts a project id, ``NO_PROJECT_VALUE`` for No project (HTML
    form only), or an empty value for "Add a project…".  A non-empty
    ``repo_new_url`` wins over the select and returns the inline URL and name;
    the ``no_project`` marker is only read while no new URL is typed.  A
    project id must be ASCII decimal digits with the store's length bound;
    anything else is a field error rather than a silent empty selection.
    """
    inline_url = _field(form, "repo_new_url").strip()
    inline_name = _field(form, "repo_new_name").strip() if inline_url else ""
    explicit = _field(form, "no_project").strip().lower() in {"1", "true", "on", "yes"}
    project_field_present = "project_id" in form
    raw_project = _field(form, "project_id").strip() if project_field_present else ""
    raw_repo = "" if project_field_present else _field(form, "repo").strip()
    marker = (
        accept_select_marker
        and not inline_url
        and (raw_project == NO_PROJECT_VALUE or raw_repo == NO_PROJECT_VALUE)
    )
    no_project = explicit or marker
    project_id: int | None = None
    repo = ""
    repo_name = ""
    project_error = ""
    if inline_url:
        repo = inline_url
        repo_name = inline_name
    elif raw_project and not marker:
        if PROJECT_ID_RE.fullmatch(raw_project) is not None:
            project_id = int(raw_project)
        else:
            project_error = PROJECT_UNAVAILABLE_ERROR
    elif raw_repo and not marker:
        repo = raw_repo
    return project_id, repo, repo_name, no_project, project_error


def editor_values(
    request: Request,
    form: dict[str, list[str]],
    ticket: LocalTicket | None,
    *,
    accept_select_marker: bool = True,
) -> tuple[str, str, int | None, bool, str | None, str, str, str]:
    """Read the editable values from *form*, applying the variant rules.

    Variant A renders no title input, so a posted form cannot carry one.  The
    stored title is preserved rather than wiped: a later automatic title or a
    configuration change must not be undone by pressing Save.  The last item
    is a Project field error for a malformed or unknown id; callers must
    refuse the write when it is non-empty.
    """
    if title_editable(request):
        title = _field(form, "title").strip()
    else:
        title = ticket.title if ticket is not None else ""

    description = _field(form, "description")
    project_id, repo, repo_name, no_project, project_error = (
        project_selection_from_form(form, accept_select_marker=accept_select_marker)
    )
    if (
        not project_error
        and not repo
        and project_id is not None
        and request.app.store.get_project(project_id) is None
    ):
        project_error = PROJECT_UNAVAILABLE_ERROR
    if project_error:
        project_id = None
    return (
        title,
        description,
        project_id,
        no_project,
        model_from_form(request, form),
        repo,
        repo_name,
        project_error,
    )


def model_from_form(request: Request, form: dict[str, list[str]]) -> str | None:
    """Return the alias chosen in a Model select, or None for Default.

    The composer's select uses this too, so "validated like the editor" stays
    one rule.  An unknown value reads as Default instead of failing: the
    select is the only writer and a page left open across a configuration
    change posts an alias the daemon no longer defines.
    """
    aliases = request.app.config.models
    # Store the alias, not the provider/model id: LocalTracker turns it into
    # the ``Model: <alias>`` label the orchestrator resolves through the same
    # ``models:`` map.  An empty alias is never a choice: it is how the
    # Default option says "no model".
    return next(
        (value for value in form.get("model", []) if value and value in aliases),
        None,
    )


def validation_errors(
    request: Request,
    title: str,
    description: str,
    project_id: int | None,
    no_project: bool = False,
    repo: str = "",
) -> dict[str, str]:
    errors: dict[str, str] = {}
    if title_editable(request) and not title.strip():
        errors["title"] = "Write a title."
    if not description.strip():
        errors["description"] = "Describe the task."
    token = selection_token(project_id, repo)
    project_error = project_selection_error(token, no_project)
    if project_error is not None:
        errors["repo"] = project_error
    return errors


def create_started_ticket(
    request: Request,
    *,
    title: str,
    description: str,
    project_id: int | None = None,
    repo: str = "",
    repo_name: str = "",
    model: str | None = None,
    no_project: bool = False,
) -> LocalTicket:
    """Create a started ticket and run the post-Start side effects.

    Shared by the agent API's ``start: true`` path and the Sentry webhook so
    both resolve the project, schedule the automatic title and wake the
    orchestrator in the same way.  Callers validate the fields first.
    """
    ticket = request.app.store.create_started_draft(
        title=title,
        description=description,
        project_id=project_id,
        repo=repo,
        repo_name=repo_name,
        model=model,
        no_project=no_project,
    )
    schedule_generation(request.app.store, ticket.id, request.app.config)
    request.app.on_wake()
    return ticket


# ---------------------------------------------------------------------------
# Response helpers
# ---------------------------------------------------------------------------


def _render(request: Request, page: EditorPage, *, status: int = 200) -> Response:
    return Response.html(
        render(
            "editor.html",
            app_class="app app--editor",
            page=page,
            no_project_value=NO_PROJECT_VALUE,
            needs_input_count=needs_input_count(request),
            dictation_enabled=request.app.dictation_enabled,
            speech_enabled=request.app.speech_enabled,
            push_public_key=request.app.push_public_key,
        ),
        status=status,
    )


def _redirect(location: str) -> Response:
    return Response(status=303, headers=(("Location", location),))


def _ticket_redirect(ticket_id: str) -> Response:
    return _redirect(f"/tickets/{ticket_id}")


def _not_found() -> Response:
    return Response.text("Not Found\n", status=404)


def _bad_request() -> Response:
    return Response.text("Bad Request\n", status=400)


def _load(request: Request) -> LocalTicket | None:
    match = request.match
    if match is None:
        return None
    return request.app.store.get(match.group("ticket_id"))


# ---------------------------------------------------------------------------
# GET views (read-only)
# ---------------------------------------------------------------------------


def new_page(request: Request) -> Response:
    """Render an empty editor.  Nothing is created until the first Save."""
    return _render(
        request,
        _page(
            request,
            None,
            title="",
            description="",
            project_id=default_repo(
                request.app.store.list_tickets(), request.app.store.list_repos()
            ),
            model=None,
        ),
    )


def edit_page(request: Request) -> Response:
    """Render an existing Draft, or send a started ticket to its page."""
    ticket = _load(request)
    if ticket is None:
        return _not_found()
    if ticket.state not in _EDITABLE_STATES:
        return _ticket_redirect(ticket.id)
    return _render(request, _page_for_ticket(request, ticket))


# ---------------------------------------------------------------------------
# Save
# ---------------------------------------------------------------------------


def post_create_draft(request: Request) -> Response:
    """Create the Draft on the first save that carries any content."""
    form = _form(request)
    if form is None:
        return _bad_request()
    values = editor_values(request, form, None)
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
        return _render(
            request,
            _page(
                request,
                None,
                title=title,
                description=description,
                project_id=project_id,
                no_project=no_project,
                model=model,
                errors={"repo": project_error},
                repo_new_url=_field(form, "repo_new_url").strip(),
                repo_new_name=_field(form, "repo_new_name").strip(),
            ),
            status=400,
        )
    if not (title or description.strip()):
        # A form with no text is not a ticket: go back to the same empty
        # editor.  The repository and model do not count, because /new
        # preselects a repository.
        return _redirect("/new")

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
        return _render(
            request,
            _page(
                request,
                None,
                title=title,
                description=description,
                project_id=project_id,
                no_project=no_project,
                model=model,
                errors={"repo": str(exc)},
                repo_new_url=_field(form, "repo_new_url").strip(),
                repo_new_name=_field(form, "repo_new_name").strip(),
            ),
            status=400,
        )
    return _redirect(f"/tickets/{ticket.id}/edit")


def post_save_draft(request: Request) -> Response:
    """Replace the editable fields of an existing Draft."""
    ticket = _load(request)
    if ticket is None:
        return _not_found()
    if ticket.state not in _EDITABLE_STATES:
        return _ticket_redirect(ticket.id)

    form = _form(request)
    if form is None:
        return _bad_request()
    values = editor_values(request, form, ticket)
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
        return _render(
            request,
            _page_for_ticket(
                request,
                ticket,
                errors={"repo": project_error},
                values=values[:7],
                repo_new_url=_field(form, "repo_new_url").strip(),
                repo_new_name=_field(form, "repo_new_name").strip(),
            ),
            status=400,
        )
    try:
        request.app.store.update_draft(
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
        return _render(
            request,
            _page_for_ticket(
                request,
                ticket,
                errors={"repo": str(exc)},
                values=values[:7],
                repo_new_url=_field(form, "repo_new_url").strip(),
                repo_new_name=_field(form, "repo_new_name").strip(),
            ),
            status=400,
        )
    except ValueError:
        # Another request started the ticket between our read and the write.
        return _ticket_redirect(ticket.id)
    return _redirect(f"/tickets/{ticket.id}/edit")


# ---------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------


def post_start_new(request: Request) -> Response:
    """Validate an unsaved editor, create the Draft and start it."""
    form = _form(request)
    if form is None:
        return _bad_request()
    values = editor_values(request, form, None)
    (
        title,
        description,
        project_id,
        no_project,
        _model,
        repo,
        repo_name,
        project_error,
    ) = values

    errors = validation_errors(
        request, title, description, project_id, no_project, repo
    )
    if project_error:
        errors["repo"] = project_error
    if errors:
        return _render(
            request,
            _page(
                request,
                None,
                title=title,
                description=description,
                project_id=project_id,
                no_project=no_project,
                model=_model,
                errors=errors,
                repo_new_url=_field(form, "repo_new_url").strip(),
                repo_new_name=_field(form, "repo_new_name").strip(),
            ),
            status=400,
        )

    try:
        ticket = request.app.store.create_started_draft(
            title=title,
            description=description,
            project_id=project_id,
            model=_model,
            no_project=no_project,
            repo=repo,
            repo_name=repo_name,
        )
    except TrackerNotFoundError:
        # A Start that races the Draft's deletion is a 404, not a 500.
        return _not_found()
    except ProjectConflictError as exc:
        return _render(
            request,
            _page(
                request,
                None,
                title=title,
                description=description,
                project_id=project_id,
                no_project=no_project,
                model=_model,
                errors={"repo": str(exc)},
                repo_new_url=_field(form, "repo_new_url").strip(),
                repo_new_name=_field(form, "repo_new_name").strip(),
            ),
            status=400,
        )
    schedule_generation(request.app.store, ticket.id, request.app.config)
    request.app.on_wake()
    return _ticket_redirect(ticket.id)


def post_start_draft(request: Request) -> Response:
    """Validate an existing Draft, persist the edits and start it."""
    ticket = _load(request)
    if ticket is None:
        return _not_found()
    if ticket.state not in _EDITABLE_STATES:
        return _ticket_redirect(ticket.id)

    form = _form(request)
    if form is None:
        return _bad_request()
    values = editor_values(request, form, ticket)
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

    errors = validation_errors(
        request, title, description, project_id, no_project, repo
    )
    if project_error:
        errors["repo"] = project_error
    if errors:
        return _render(
            request,
            _page_for_ticket(
                request,
                ticket,
                errors=errors,
                values=values[:7],
                repo_new_url=_field(form, "repo_new_url").strip(),
                repo_new_name=_field(form, "repo_new_name").strip(),
            ),
            status=400,
        )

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
        return _not_found()
    except ProjectConflictError as exc:
        return _render(
            request,
            _page_for_ticket(
                request,
                ticket,
                errors={"repo": str(exc)},
                values=values[:7],
                repo_new_url=_field(form, "repo_new_url").strip(),
                repo_new_name=_field(form, "repo_new_name").strip(),
            ),
            status=400,
        )
    except ValueError:
        # Another tab started the ticket between the read and the write; the
        # ticket page shows the current state.
        return _ticket_redirect(ticket.id)

    schedule_generation(request.app.store, ticket.id, request.app.config)
    request.app.on_wake()
    return _ticket_redirect(ticket.id)


# ---------------------------------------------------------------------------
# Discard
# ---------------------------------------------------------------------------


def post_discard_new(request: Request) -> Response:
    """Discard an unsaved editor; nothing is stored to delete."""
    form = _form(request)
    if form is None:
        return _bad_request()
    if _field(form, "confirm") == "1":
        return _redirect("/")
    # Without JavaScript the first post asks for confirmation by re-rendering
    # the editor with the dialog open.
    return _render(
        request,
        _page(
            request,
            None,
            title="",
            description="",
            project_id=None,
            model=None,
            discard_open=True,
        ),
    )


def post_discard_draft(request: Request) -> Response:
    """Delete a Draft after the confirmation dialog's post."""
    ticket = _load(request)
    if ticket is None:
        return _not_found()
    if ticket.state not in _EDITABLE_STATES:
        return _ticket_redirect(ticket.id)

    form = _form(request)
    if form is None:
        return _bad_request()
    if _field(form, "confirm") == "1":
        try:
            request.app.store.delete_draft(ticket.id)
        except ValueError:
            return _ticket_redirect(ticket.id)
        return _redirect("/")

    return _render(
        request,
        _page_for_ticket(request, ticket, discard_open=True),
    )
