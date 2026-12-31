"""Views for the home, archive and parked pages.

The pages are rendered on the server with Jinja2.  The view models are plain
data in dataclasses here, which keeps the templates free of formatting rules.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone

from symphony_linear import metrics
from symphony_linear.local_tracker import (
    STATE_DONE,
    STATE_DRAFT,
    STATE_IN_PROGRESS,
    STATE_NEEDS_INPUT,
    STATE_PARKED,
    STATE_QA,
    LocalComment,
    LocalTicket,
    RepoEntry,
    SearchSegment,
    display_title as _display_title,
    repo_short_name,
)
from symphony_linear.state import TicketState, TicketStatus
from symphony_linear.tracker import is_agent_kind
from symphony_linear.webui.http_types import Request, Response
from symphony_linear.webui.templates import render

_EPOCH = datetime.min.replace(tzinfo=timezone.utc)

#: Home groups, in the order they are displayed: (state, CSS class, empty text).
_HOME_GROUPS: tuple[tuple[str, str, str], ...] = (
    (STATE_NEEDS_INPUT, "state--input", "Nothing needs your input."),
    (STATE_IN_PROGRESS, "state--progress", "Nothing is in progress."),
    (STATE_QA, "state--qa", "Nothing is in QA."),
    (STATE_DRAFT, "state--draft", "No drafts."),
)

#: The CSS class of each workflow state's tag.  Taken from the home groups so a
#: search result's tag cannot disagree with the home page's heading, plus Done
#: and Parked, which have their own list pages rather than a home group.
_STATE_CLASSES: dict[str, str] = {
    state: state_class for state, state_class, _ in _HOME_GROUPS
}
_STATE_CLASSES[STATE_DONE] = "state--done"
_STATE_CLASSES[STATE_PARKED] = "state--parked"

#: The finished-ticket pages: the state each one lists, its page heading and
#: its empty text.  Done and Parked differ only in these labels; the rows, the
#: poll endpoint shape and the reopen behaviour are identical, so one view and
#: one template render both.  The page key is the route name: it names the
#: poll endpoint and the dock link marked current.
_FINISHED_PAGES: dict[str, tuple[str, str, str]] = {
    STATE_DONE: ("archive", "Archive", "No done tickets."),
    STATE_PARKED: ("parked", "Parked", "No parked tickets."),
}

#: The words a result's match line starts with, keyed by the store's field.
_MATCH_LABELS: dict[str, str] = {
    "title": "Title",
    "description": "Description",
    "comment": "Comment",
}


# ---------------------------------------------------------------------------
# Unread
# ---------------------------------------------------------------------------


def is_unread_comment(kind: str | None) -> bool:
    """True for the comment kinds that make a ticket unread: replies and errors."""
    return is_agent_kind(kind) or kind == "error"


def unread_comments(ticket: LocalTicket) -> list[LocalComment]:
    """Return the agent replies and errors posted after the seen marker.

    The marker is a comment id, so comment order is the list order.  A marker
    that no longer exists (a deleted comment) is treated as "nothing is
    unread" rather than making the ticket permanently unread.
    """
    if ticket.seen_comment_id is None:
        return [c for c in ticket.comments if is_unread_comment(c.kind)]
    index = next(
        (i for i, c in enumerate(ticket.comments) if c.id == ticket.seen_comment_id),
        None,
    )
    if index is None:
        return []
    return [c for c in ticket.comments[index + 1 :] if is_unread_comment(c.kind)]


def is_unread(ticket: LocalTicket) -> bool:
    """True when the ticket has an agent reply or error the user has not seen."""
    return bool(unread_comments(ticket))


# ---------------------------------------------------------------------------
# View models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Row:
    """One ticket row, with all display decisions already made."""

    id: str
    title: str
    summary: str | None
    repo: str
    repo_url: str
    updated_at: str
    updated_text: str
    working: bool
    failed: bool
    unread: bool
    #: The ticket's workflow state, shown as a tag on a search result; ``None``
    #: on every other page, whose rows already sit under a state heading.
    state_class: str | None = None
    state_label: str | None = None
    #: What a search result matched ("Title", "Description" or "Comment") and
    #: the highlighted excerpt, empty for a title hit.  ``None`` outside search.
    match_label: str | None = None
    match_segments: tuple[SearchSegment, ...] = ()


@dataclass(frozen=True)
class Group:
    """A home-page section and its rows."""

    title: str
    state_class: str
    count: int
    rows: tuple[Row, ...]
    empty_text: str


@dataclass(frozen=True)
class HomeList:
    """The parts of a list page the poll re-renders and its fingerprint."""

    groups: tuple[Group, ...]
    open_count: int
    needs_input_count: int
    version: str


@dataclass(frozen=True)
class FinishedList:
    """A finished-ticket list page (Archive or Parked) and its fingerprint.

    Done and Parked behave identically for the daemon and for the ticket page,
    so one view model serves both lists.  Only the labels and the route key
    differ, and both come from ``_FINISHED_PAGES``.
    """

    rows: tuple[Row, ...]
    count: int
    needs_input_count: int
    version: str
    #: The route key: "archive" for Done, "parked" for Parked.
    key: str
    #: The page heading, and the state whose tickets the list holds.
    heading: str
    state: str
    state_class: str
    empty_text: str


@dataclass(frozen=True)
class SearchPage:
    """The search form's state and its result rows."""

    query: str
    #: False for an empty or whitespace-only query, which renders the form
    #: alone rather than an empty "Results" group.
    searched: bool
    rows: tuple[Row, ...]
    count: int
    needs_input_count: int


# ---------------------------------------------------------------------------
# Pure formatting helpers
# ---------------------------------------------------------------------------


def repo_names(repos: Iterable[RepoEntry]) -> dict[str, str]:
    """Map each managed project's URL to the name the user saved for it.

    Keys are stripped because the store compares repository URLs after
    stripping, while a legacy value kept whatever string it was created with.
    """
    return {entry.url.strip(): entry.name for entry in repos}


def projects_by_id(repos: Iterable[RepoEntry]) -> dict[int, RepoEntry]:
    """Index managed projects (archived included) by their id."""
    return {entry.id: entry for entry in repos}


def ticket_repo(
    ticket: LocalTicket,
    projects: Mapping[int, RepoEntry],
    names: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Return a ticket's ``(display label, repository URL)``.

    A ticket's URL comes from the project it references, so renaming or
    editing the project changes what every one of its tickets shows.  An
    unstarted Draft may hold an inline new URL instead; a projectless ticket
    has neither.
    """
    project = projects.get(ticket.project_id) if ticket.project_id is not None else None
    url = project.url.strip() if project is not None else ticket.new_project_url.strip()
    label_names = names if names is not None else repo_names(projects.values())
    return short_repo(url, label_names), url


def short_repo(repo: str, names: Mapping[str, str] | None = None) -> str:
    """The project label: its saved name, else ``owner/name``, else "No project".

    *names* is :func:`repo_names` for the current request, so a ticket's
    project shows the same label the projects page lists it under.  The
    ``owner/name`` derivation lives in the store module because the managed
    list seeds its names from it; this is only the page-facing label.
    """
    stripped = repo.strip()
    saved = names.get(stripped) if names and stripped else None
    return saved or repo_short_name(stripped) or "No project"


def display_title(ticket: LocalTicket) -> str:
    """Return the shared display fallback (see ``local_tracker.display_title``).

    Kept as a module-level name because the web modules and their tests import
    it from here; the rule itself lives in one place, next to the store.
    """
    return _display_title(ticket)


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


def _utc_text(value: str) -> str:
    parsed = _parse_datetime(value)
    if parsed is None:
        return value
    return parsed.astimezone(timezone.utc).strftime("%d %b %Y, %H:%M UTC")


# ---------------------------------------------------------------------------
# Row assembly
# ---------------------------------------------------------------------------


def turn_failed(state_entry: TicketState | None) -> bool:
    """True when the ticket's last turn failed.

    Both a failed status and a sticky setup error mean "the agent stopped
    before replying", so the ticket page's Retry button and the home row's
    failed flag share this one rule.
    """
    return state_entry is not None and (
        state_entry.status == TicketStatus.failed or bool(state_entry.setup_error)
    )


def latest_agent_summary(ticket: LocalTicket) -> str | None:
    """Return the summary of the ticket's latest agent reply, or ``None``.

    The *latest* reply decides: an older summary must not outlive a newer reply
    that has none.  Summaries need ``webui.anthropic_api_key`` and arrive
    asynchronously, so the newest turn may legitimately have no summary yet.
    """
    for comment in reversed(ticket.comments):
        if is_agent_kind(comment.kind):
            summary = (comment.summary or "").strip()
            return summary or None
    return None


def _row(
    ticket: LocalTicket,
    state_entry: TicketState | None,
    projects: Mapping[int, RepoEntry],
    names: Mapping[str, str],
) -> Row:
    failed = turn_failed(state_entry)
    working = ticket.state == STATE_IN_PROGRESS and not failed
    # Only a waiting-on-you row shows the summary: In Progress has a live turn,
    # QA is about the serve, and a failed row's flag already says what happened
    # while its last "reply" may be the failure notice rather than an answer.
    summary = (
        latest_agent_summary(ticket)
        if ticket.state == STATE_NEEDS_INPUT and not failed
        else None
    )
    repo, repo_url = ticket_repo(ticket, projects, names)
    return Row(
        id=ticket.id,
        title=display_title(ticket),
        summary=summary,
        repo=repo,
        repo_url=repo_url,
        updated_at=ticket.updated_at,
        updated_text=_utc_text(ticket.updated_at),
        working=working,
        failed=failed,
        unread=is_unread(ticket),
    )


def _state_entries(request: Request) -> dict[str, TicketState]:
    """Snapshot the StateManager's ticket list for read-only lookups.

    The web layer must never write the workspace database's execution state.
    Copying the list once per
    request avoids iterating a list the orchestrator may append to.
    """
    return {entry.ticket_id: entry for entry in list(request.app.state.tickets)}


def needs_input_count(request: Request) -> int:
    """Return the number of tickets waiting on the user, for the tab title."""
    return sum(
        1
        for ticket in request.app.store.list_tickets()
        if ticket.state == STATE_NEEDS_INPUT
    )


def _fingerprint(value: object) -> str:
    """Return a stable digest of what a list fragment renders."""
    payload = json.dumps(value, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def home_list(request: Request) -> HomeList:
    """Build the home page's groups and the fingerprint of their rendering."""
    tickets = request.app.store.list_tickets()
    state_entries = _state_entries(request)
    all_projects = request.app.store.list_projects(include_archived=True)
    names = repo_names(all_projects)
    projects = projects_by_id(all_projects)

    groups: list[Group] = []
    for state, state_class, empty_text in _HOME_GROUPS:
        matching = [ticket for ticket in tickets if ticket.state == state]
        matching.sort(key=lambda ticket: _sort_key(ticket.updated_at), reverse=True)
        rows = tuple(
            _row(ticket, state_entries.get(ticket.id), projects, names)
            for ticket in matching
        )
        groups.append(
            Group(
                title=state,
                state_class=state_class,
                count=len(rows),
                rows=rows,
                empty_text=empty_text,
            )
        )

    return HomeList(
        groups=tuple(groups),
        open_count=sum(group.count for group in groups),
        needs_input_count=needs_input_count(request),
        version=_fingerprint([asdict(group) for group in groups]),
    )


def finished_list(request: Request, state: str) -> FinishedList:
    """Build a finished-ticket list (Done or Parked) and its fingerprint."""
    key, heading, empty_text = _FINISHED_PAGES[state]
    tickets = [
        ticket for ticket in request.app.store.list_tickets() if ticket.state == state
    ]
    tickets.sort(key=lambda ticket: _sort_key(ticket.state_changed_at), reverse=True)
    all_projects = request.app.store.list_projects(include_archived=True)
    names = repo_names(all_projects)
    projects = projects_by_id(all_projects)
    # The working/failed row variants belong to the home page; a finished
    # ticket is shown plainly even if a stale StateManager entry lingers.
    rows = tuple(_row(ticket, None, projects, names) for ticket in tickets)
    return FinishedList(
        rows=rows,
        count=len(rows),
        needs_input_count=needs_input_count(request),
        version=_fingerprint([asdict(row) for row in rows]),
        key=key,
        heading=heading,
        state=state,
        state_class=_STATE_CLASSES[state],
        empty_text=empty_text,
    )


def archive_list(request: Request) -> FinishedList:
    """Build the archive page's Done rows and their fingerprint."""
    return finished_list(request, STATE_DONE)


def parked_list(request: Request) -> FinishedList:
    """Build the parked page's Parked rows and their fingerprint."""
    return finished_list(request, STATE_PARKED)


def search_page(request: Request) -> SearchPage:
    """Build the search page's rows for the query in the URL.

    The store owns the matching rule and the excerpt window; this only turns
    each hit into a row and adds the ticket's state tag and where it matched.
    An empty query renders the form alone rather than an empty result group.
    """
    values = request.query.get("q") or []
    query = values[0] if values else ""
    searched = bool(query.split())
    hits = request.app.store.search(query) if searched else []
    state_entries = _state_entries(request)
    all_projects = request.app.store.list_projects(include_archived=True)
    names = repo_names(all_projects)
    projects = projects_by_id(all_projects)
    rows = tuple(
        replace(
            _row(hit.ticket, state_entries.get(hit.ticket.id), projects, names),
            # A search row shows where the query matched, never the reply
            # summary: the summary answers "what is this waiting on" and would
            # bury the match line, and the match line is what the result is for.
            summary=None,
            state_class=_STATE_CLASSES.get(hit.ticket.state),
            state_label=hit.ticket.state,
            match_label=_MATCH_LABELS.get(hit.field),
            match_segments=tuple(hit.excerpt),
        )
        for hit in hits
    )
    return SearchPage(
        query=query,
        searched=searched,
        rows=rows,
        count=len(rows),
        needs_input_count=needs_input_count(request),
    )


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


def home(request: Request) -> Response:
    """Render the ticket list, grouped by workflow state."""
    page = home_list(request)
    return Response.html(
        render(
            "home.html",
            app_class="app app--home",
            page=page,
            needs_input_count=page.needs_input_count,
            speech_enabled=request.app.speech_enabled,
            push_public_key=request.app.push_public_key,
        )
    )


def archive(request: Request) -> Response:
    """Render Done tickets, newest first."""
    return _finished_page(request, STATE_DONE)


def parked(request: Request) -> Response:
    """Render Parked tickets, newest first."""
    return _finished_page(request, STATE_PARKED)


def _finished_page(request: Request, state: str) -> Response:
    page = finished_list(request, state)
    return Response.html(
        render(
            "finished.html",
            app_class="app app--home",
            page=page,
            needs_input_count=page.needs_input_count,
            speech_enabled=request.app.speech_enabled,
            push_public_key=request.app.push_public_key,
        )
    )


def search(request: Request) -> Response:
    """Render the search form and the tickets matching ``?q=``.

    Read-only: the store's search only copies the tickets it returns, and the
    query comes from the URL, so a GET never writes the store, state or the
    seen marker.
    """
    page = search_page(request)
    return Response.html(
        render(
            "search.html",
            app_class="app app--home",
            page=page,
            needs_input_count=page.needs_input_count,
            speech_enabled=request.app.speech_enabled,
            push_public_key=request.app.push_public_key,
        )
    )


def metrics_page(request: Request) -> Response:
    """Serve the daemon's metrics in the Prometheus text exposition format.

    Read-only: the registry is in memory and every series was populated by the
    orchestrator already, so this never touches the ticket store or state.
    """
    return Response(body=metrics.exposition(), content_type=metrics.CONTENT_TYPE_LATEST)


def next_ticket(request: Request) -> Response:
    """Redirect to the next ticket in Needs Input, wrapping at the end.

    The order is the home page's Needs Input group, taken from
    :func:`home_list` rather than re-sorted here, so the shortcut and the list
    can never disagree.  An absent or unknown ``after`` starts at the first
    ticket; an empty group goes to the list, whose empty state explains that
    nothing is waiting.
    """
    page = home_list(request)
    group = next(group for group in page.groups if group.title == STATE_NEEDS_INPUT)
    ids = [row.id for row in group.rows]
    values = request.query.get("after") or []
    after = values[0] if values else ""
    if not ids:
        target = "/"
    elif after in ids:
        target = f"/tickets/{ids[(ids.index(after) + 1) % len(ids)]}"
    else:
        target = f"/tickets/{ids[0]}"
    return Response(status=303, headers=(("Location", target),))
