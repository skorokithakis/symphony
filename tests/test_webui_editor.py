"""Tests for the ticket editor: drafts, Save, Start and Discard.

The server runs for real on an ephemeral port, reusing the fixtures of
``tests.test_webui_server``, in the same style as ``tests.test_webui_ticket``.
The important boundaries here are the read-only GET contract, the
create-on-first-content rule, server-side Start validation and the two title
variants (with and without ``webui.anthropic_api_key``).
"""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from unittest import mock
from unittest.mock import Mock
from urllib.parse import urlencode

import pytest

from symphony_linear.config import AppConfig
from symphony_linear.db import WorkspaceDatabase, database_path
from symphony_linear.local_tracker import (
    STATE_DRAFT,
    STATE_IN_PROGRESS,
    LocalTracker,
)
from symphony_linear.state import load_state
from symphony_linear.tracker import TrackerNotFoundError
from symphony_linear.webui import title
from symphony_linear.webui.server import WebUIServer
from tests.test_webui_server import (
    _PASSWORD,
    _origin,
    _request,
    _write_ticket,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _config(
    *,
    api_key: str | None = None,
    models: dict[str, str] | None = None,
) -> AppConfig:
    webui: dict[str, object] = {
        "port": 8080,
        "password": _PASSWORD,
    }
    if api_key is not None:
        webui["anthropic_api_key"] = api_key
    data: dict[str, object] = {"webui": webui}
    if models is not None:
        data["models"] = models
    return AppConfig.model_validate(data)


_ALIASES = {"sonnet-4.5": "anthropic/claude-sonnet-4.5"}


@pytest.fixture(autouse=True)
def _no_title_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start schedules a background title call; keep the suite off the network.

    Tests that care about the call stub ``title.generate_title`` themselves.
    """
    monkeypatch.setattr(title, "generate_title", lambda *args, **kwargs: None)


@contextmanager
def _server(
    tmp_path: Path,
    *,
    api_key: str | None = None,
    models: dict[str, str] | None = None,
) -> Iterator[tuple[int, LocalTracker, Mock]]:
    tracker = LocalTracker(tmp_path)
    server = WebUIServer(
        store=tracker.store,
        state=load_state(tmp_path),
        config=_config(api_key=api_key, models=models),
        on_wake=(wake := Mock()),
        port=0,
    )
    server.start()
    try:
        port = server.bound_port
        assert port is not None
        yield port, tracker, wake
    finally:
        server.stop()


def _post(
    port: int,
    path: str,
    fields: dict[str, str],
    *,
    origin: bool = True,
) -> tuple[int, dict[str, str], bytes]:
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if origin:
        headers["Origin"] = _origin(port)
    return _request(
        port, "POST", path, headers=headers, body=urlencode(fields).encode()
    )


def _get(port: int, path: str) -> tuple[int, str]:
    status, _headers, body = _request(port, "GET", path)
    return status, body.decode()


def _stored_ticket(tmp_path: Path, ticket_id: str) -> str | None:
    """Return a ticket's stored payload, as its fresh store would read it."""
    database = WorkspaceDatabase(database_path(tmp_path))
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT payload FROM local_tickets WHERE ticket_id = ?",
            (ticket_id,),
        ).fetchone()
    return None if row is None else row["payload"]


def _tickets(tmp_path: Path) -> list[str]:
    database = WorkspaceDatabase(database_path(tmp_path))
    with database.transaction() as connection:
        return [
            row[0]
            for row in connection.execute(
                "SELECT ticket_id FROM local_tickets ORDER BY rowid"
            )
        ]


def _created(tmp_path: Path) -> LocalTracker:
    """Read the rows the server wrote with a fresh store instance."""
    return LocalTracker(tmp_path)


def _ticket_repo_url(store: Any, ticket: Any) -> str:
    """The repository URL a ticket stands for now, through its project."""
    if ticket.project_id is not None:
        project = store.get_project(ticket.project_id)
        assert project is not None
        return project.url
    return ticket.new_project_url


# ---------------------------------------------------------------------------
# GET /new
# ---------------------------------------------------------------------------


class TestNewPage:
    def test_renders_an_empty_editor_and_creates_nothing(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, _tracker, _wake):
            status, text = _get(port, "/new")
            head_status, _headers, head_body = _request(port, "HEAD", "/new")

        assert status == 200
        assert head_status == 200
        assert head_body == b""
        assert "New ticket" in text
        assert 'id="description"' in text
        assert 'id="repo"' in text
        # Autosave replaces the Save button; Start is the only submit button.
        assert 'id="act-save"' not in text
        assert 'id="act-start"' in text
        assert 'id="act-discard"' in text
        # No project is the Project select's first option.
        assert '<option value=":none">No project</option>' in text
        assert 'id="no_project"' not in text
        assert "data-no-project" not in text
        # An abandoned form leaves no ticket and no id counter behind.
        assert _tickets(tmp_path) == []
        assert not (tmp_path / "tickets" / "counter.json").exists()

    def test_the_title_field_follows_the_anthropic_key(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, _tracker, _wake):
            _status, without_key = _get(port, "/new")

        assert 'id="title"' in without_key

        keyed = tmp_path / "keyed"
        keyed.mkdir()
        with _server(keyed, api_key="sk-test") as (port, _tracker, _wake):
            _status, with_key = _get(port, "/new")

        assert 'id="title"' not in with_key

    def test_model_select_offers_default_then_the_aliases_in_order(
        self, tmp_path: Path
    ) -> None:
        aliases = {
            "sonnet-4.5": "anthropic/claude-sonnet-4.5",
            "opus": "anthropic/claude-opus-5",
        }
        with _server(tmp_path, models=aliases) as (port, _tracker, _wake):
            _status, text = _get(port, "/new")

        assert '<select class="input" id="model" name="model">' in text
        assert '<option value="" selected>Default</option>' in text
        # Configured aliases follow Default, in configuration order.
        assert text.index(">Default</option>") < text.index(">sonnet-4.5</option>")
        assert text.index(">sonnet-4.5</option>") < text.index(">opus</option>")
        assert "checked" not in text
        assert "aria-pressed" not in text

    def test_no_aliases_means_no_model_control(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, _tracker, _wake):
            _status, text = _get(port, "/new")

        assert 'name="model"' not in text
        assert "Model" not in text

    def test_an_empty_model_alias_is_never_an_option(self, tmp_path: Path) -> None:
        models = {"": "anthropic/empty", "opus": "anthropic/claude-opus-5"}
        with _server(tmp_path, models=models) as (port, tracker, _wake):
            _status, text = _get(port, "/new")
            ticket = tracker.store.create_draft(description="x", model="opus")
            _post(
                port,
                f"/tickets/{ticket.id}/edit",
                {"description": "x", "model": ""},
            )
            stored = tracker.store.get(ticket.id)

        assert '<option value=""></option>' not in text
        assert text.count(">Default</option>") == 1
        assert stored is not None
        assert stored.model is None

    def test_repository_select_lists_names_and_add_last(self, tmp_path: Path) -> None:
        _write_ticket(
            tmp_path,
            "SYM-1",
            state=STATE_DRAFT,
            repo="old/repo",
            updated_at="2026-11-19T10:00:00+00:00",
        )
        _write_ticket(
            tmp_path,
            "SYM-2",
            state=STATE_DRAFT,
            repo="new/repo",
            updated_at="2026-11-21T10:00:00+00:00",
        )
        _write_ticket(
            tmp_path,
            "SYM-3",
            state=STATE_DRAFT,
            repo="old/repo",
            updated_at="2026-11-20T10:00:00+00:00",
        )

        with _server(tmp_path) as (port, _tracker, _wake):
            _status, text = _get(port, "/new")

        # Seeded from the tickets, newest first, de-duplicated by URL.  The
        # select's value is the project id; data-url keeps the URL the picker
        # and tests read.
        new_position = text.index('data-url="new/repo"')
        old_position = text.index('data-url="old/repo"')
        assert new_position < old_position
        assert (
            re.search(
                r'<option value="\d+" data-url="new/repo" selected>new/repo</option>',
                text,
            )
            is not None
        )
        assert text.count('data-url="old/repo"') == 1
        # "No project" is first, "Add a project…" is last, and the fields work
        # without JS.
        assert text.index(">No project</option>") < new_position
        assert text.index(">Add a project…</option>") > old_position
        assert '<option value=""' in text
        assert 'name="repo_new_url"' in text
        assert 'name="repo_new_name"' in text
        assert 'href="/projects"' in text

    def test_the_repository_select_sorts_names_and_puts_recent_ones_first(
        self, tmp_path: Path
    ) -> None:
        delta = "https://example.com/delta.git"
        echo = "https://example.com/echo.git"
        beta = "https://example.com/beta.git"
        _write_ticket(
            tmp_path,
            "SYM-1",
            state=STATE_DRAFT,
            repo=delta,
            updated_at="2026-11-19T10:00:00+00:00",
        )
        _write_ticket(
            tmp_path,
            "SYM-2",
            state=STATE_DRAFT,
            repo=echo,
            updated_at="2026-11-21T10:00:00+00:00",
        )
        # Delta's place comes from its newest ticket, not its oldest.
        _write_ticket(
            tmp_path,
            "SYM-3",
            state=STATE_DRAFT,
            repo=delta,
            updated_at="2026-11-22T10:00:00+00:00",
        )
        _write_ticket(
            tmp_path,
            "SYM-4",
            state=STATE_DRAFT,
            repo=beta,
            updated_at="2026-11-20T10:00:00+00:00",
        )

        with _server(tmp_path) as (port, tracker, _wake):
            # The store seeded the list from the tickets: delta, echo, beta.
            beta_project = tracker.store.get_project_by_url(beta)
            assert beta_project is not None
            tracker.store.rename_project(beta_project.id, name="Beta")
            tracker.store.add_repo("https://example.com/zeta.git", "zeta")
            tracker.store.add_repo("https://example.com/alpha.git", "alpha")
            tracker.store.add_repo("https://example.com/foxtrot.git", "foxtrot")
            _status, text = _get(port, "/new")

        select = text.split('id="repo" name="project_id"', 1)[1].split("</select>", 1)[
            0
        ]
        recent = select.split('<optgroup label="Recent">', 1)[1].split("</optgroup>", 1)
        everything = select.split('<optgroup label="All projects">', 1)[1]
        everything = everything.split("</optgroup>", 1)[0]

        def names(group: str) -> list[str]:
            return re.findall(r">([^<]+)</option>", group)

        # Newest first, de-duplicated by URL, only for managed repositories.
        assert names(recent[0]) == ["delta", "echo", "Beta"]
        # A to Z, ignoring case: Beta sorts before delta.
        assert names(everything) == [
            "alpha",
            "Beta",
            "delta",
            "echo",
            "foxtrot",
            "zeta",
        ]
        # Delta is both the newest and the default, so it appears twice.  Only
        # the Recent copy may be selected; two would let the browser pick the
        # last one.
        assert select.count(" selected>") == 1
        assert " selected>" in recent[0]
        assert " selected>" not in everything

        # Five repositories need no shortcut; the whole list is one glance.
        with _server(tmp_path / "short") as (port, tracker, _wake):
            for name in ["alpha", "beta", "delta", "echo", "foxtrot"]:
                tracker.store.add_repo(f"https://example.com/{name}.git", name)
            _status, short = _get(port, "/new")

        assert '<optgroup label="Recent">' not in short
        assert '<optgroup label="All projects">' in short

    def test_new_ticket_falls_back_to_the_first_repo_still_in_the_list(
        self, tmp_path: Path
    ) -> None:
        _write_ticket(
            tmp_path,
            "SYM-1",
            state=STATE_DRAFT,
            repo="old/repo",
            updated_at="2026-11-19T10:00:00+00:00",
        )
        _write_ticket(
            tmp_path,
            "SYM-2",
            state=STATE_DRAFT,
            repo="new/repo",
            updated_at="2026-11-21T10:00:00+00:00",
        )

        with _server(tmp_path) as (port, tracker, _wake):
            removed = tracker.store.get_project_by_url("new/repo")
            assert removed is not None
            tracker.store.archive_project(removed.id)
            _status, text = _get(port, "/new")

        assert (
            re.search(
                r'<option value="\d+" data-url="old/repo" selected>old/repo</option>',
                text,
            )
            is not None
        )
        assert 'data-url="new/repo"' not in text

    def test_the_heading_carries_no_repository_name(self, tmp_path: Path) -> None:
        _write_ticket(
            tmp_path,
            "SYM-1",
            state=STATE_DRAFT,
            repo="old/repo",
            updated_at="2026-11-19T10:00:00+00:00",
        )

        with _server(tmp_path) as (port, tracker, _wake):
            # The Project control is the one place the display name appears, so
            # the managed repository's custom name must reach its label and not
            # the heading.
            renamed = tracker.store.get_project_by_url("old/repo")
            assert renamed is not None
            tracker.store.rename_project(renamed.id, name="Old stuff")
            _status, text = _get(port, "/new")

        assert '<h1 class="ttitle">New ticket</h1>' in text
        assert 'id="repo-button-label">Old stuff</span>' in text
        assert "ttitle-repo" not in text
        assert "editor-repo-name" not in text

    def test_the_repository_picker_is_only_on_the_editor(self, tmp_path: Path) -> None:
        _write_ticket(tmp_path, "SYM-1", state=STATE_IN_PROGRESS, title="Running")

        with _server(tmp_path) as (port, _tracker, _wake):
            _status, _headers, home = _request(port, "GET", "/")
            _status, _headers, ticket = _request(port, "GET", "/tickets/SYM-1")

        # Ctrl+K is bound in editor.js, which only the editor loads.  A page
        # that carried the dialog would advertise a shortcut that does nothing.
        assert b'id="repo-picker"' not in home
        assert b'id="repo-picker"' not in ticket
        editor_script = re.compile(rb'src="/static/editor\.js\?v=\d+"')
        assert editor_script.search(home) is None
        assert editor_script.search(ticket) is None


# ---------------------------------------------------------------------------
# GET /tickets/<id>/edit
# ---------------------------------------------------------------------------


class TestEditPage:
    def test_a_draft_is_rendered_with_its_values(self, tmp_path: Path) -> None:
        with _server(tmp_path, models=_ALIASES) as (port, tracker, _wake):
            ticket = tracker.store.create_draft(
                title="A title",
                description="Body **text**",
                repo="owner/name",
                model="sonnet-4.5",
            )
            status, text = _get(port, f"/tickets/{ticket.id}/edit")

        assert status == 200
        assert 'value="A title"' in text
        assert "Body **text**" in text
        assert 'name="project_id"' in text
        assert 'placeholder="owner/name or a clone URL" value="owner/name"' in text
        assert '<option value="sonnet-4.5" selected>sonnet-4.5</option>' in text
        assert '<option value="" selected>Add a project…</option>' in text
        assert f'action="/tickets/{ticket.id}/edit"' in text
        assert f'formaction="/tickets/{ticket.id}/start"' in text
        assert 'id="editor-tid">' + ticket.id + "</span>" in text

    def test_a_stored_model_that_is_no_longer_configured_reads_as_default(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path, models={"opus": "anthropic/claude-opus-5"}) as (
            port,
            tracker,
            _wake,
        ):
            ticket = tracker.store.create_draft(description="x", model="sonnet-4.5")
            _status, text = _get(port, f"/tickets/{ticket.id}/edit")

        assert '<option value="" selected>Default</option>' in text
        assert '<option value="sonnet-4.5"' not in text

    def test_a_no_project_draft_renders_no_project_selected(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _wake):
            ticket = tracker.store.create_draft(
                title="A title", description="Body", no_project=True
            )
            _status, text = _get(port, f"/tickets/{ticket.id}/edit")

        assert '<option value=":none" selected>No project</option>' in text
        assert 'id="repo-button-label">No project</span>' in text
        assert '<option value="" selected>Add a project…</option>' not in text
        assert 'id="no_project"' not in text

    def test_a_draft_repo_not_in_the_list_is_an_extra_option(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _wake):
            project = tracker.store.resolve_project("gone/repo")
            ticket = tracker.store.create_draft(description="x", project_id=project.id)
            tracker.store.archive_project(project.id)
            _status, text = _get(port, f"/tickets/{ticket.id}/edit")

        assert (
            f'<option value="{project.id}" data-url="gone/repo" selected>gone/repo</option>'
            in text
        )
        assert 'id="repo-button-label">gone/repo</span>' in text

    def test_a_started_ticket_redirects_to_its_page(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _wake):
            ticket = tracker.store.create_draft(title="Started", description="x")
            tracker.store.set_state(ticket.id, STATE_IN_PROGRESS)
            status, headers, _body = _request(port, "GET", f"/tickets/{ticket.id}/edit")

        assert status == 303
        assert headers["Location"] == f"/tickets/{ticket.id}"

    def test_untrusted_values_are_escaped(self, tmp_path: Path) -> None:
        title = '<script>alert("x")</script>'
        repo = '"><img src=x onerror=alert(1)>'
        description = "</textarea><script>alert(2)</script>"
        with _server(tmp_path) as (port, tracker, _wake):
            ticket = tracker.store.create_draft(
                title=title, description=description, repo=repo
            )
            _status, text = _get(port, f"/tickets/{ticket.id}/edit")

        assert "<script>alert" not in text
        assert "&lt;script&gt;alert" in text
        assert "<img src=x" not in text
        assert "&lt;/textarea&gt;" in text

    def test_get_does_not_write_to_the_ticket_file(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _wake):
            ticket = tracker.store.create_draft(
                title="Stored", description="Stored body"
            )
            before = _stored_ticket(tmp_path, ticket.id)
            _get(port, f"/tickets/{ticket.id}/edit")
            after = _stored_ticket(tmp_path, ticket.id)

        assert before == after


# ---------------------------------------------------------------------------
# Save
# ---------------------------------------------------------------------------


class TestSave:
    def test_an_empty_new_form_creates_nothing(self, tmp_path: Path) -> None:
        with _server(tmp_path, models=_ALIASES) as (port, _tracker, _wake):
            status, headers, _body = _post(
                port,
                "/new",
                {"title": "   ", "description": " \n ", "repo_new_url": "  "},
            )

        assert status == 303
        assert headers["Location"] == "/new"
        assert _tickets(tmp_path) == []

    @pytest.mark.parametrize("project_id", ["not-a-number", "999", "²", "1" * 19])
    def test_a_malformed_or_unknown_project_id_is_a_field_error(
        self, tmp_path: Path, project_id: str
    ) -> None:
        with _server(tmp_path) as (port, _tracker, wake):
            status, _headers, body = _post(
                port,
                "/new",
                {
                    "title": "A title",
                    "description": "Some text",
                    "project_id": project_id,
                },
            )

        text = body.decode()
        assert status == 400
        assert "That project is not available." in text
        assert 'aria-invalid="true"' in text
        assert _tickets(tmp_path) == []
        wake.assert_not_called()

    @pytest.mark.parametrize("project_id", ["not-a-number", "999", "²", "1" * 19])
    def test_a_malformed_or_unknown_project_id_on_save_leaves_the_draft_unchanged(
        self, tmp_path: Path, project_id: str
    ) -> None:
        with _server(tmp_path) as (port, tracker, _wake):
            ticket = tracker.store.create_draft(
                title="T", description="Body", repo="owner/name"
            )
            status, _headers, body = _post(
                port,
                f"/tickets/{ticket.id}/edit",
                {
                    "title": "T",
                    "description": "Body",
                    "project_id": project_id,
                },
            )
            stored = tracker.store.get(ticket.id)

        assert status == 400
        assert "That project is not available." in body.decode()
        assert stored is not None
        assert stored.project_id is None
        assert stored.new_project_url == "owner/name"

    def test_an_old_style_form_repo_field_keeps_the_selection(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _wake):
            project = tracker.store.resolve_project("owner/name")
            status, headers, _body = _post(
                port,
                "/new",
                {
                    "title": "Old tab",
                    "description": "Some text",
                    "repo": "owner/name",
                },
            )
            linked = tracker.store.get(headers["Location"].split("/")[2])
            status_pending, headers_pending, _body = _post(
                port,
                "/new",
                {
                    "title": "Old tab pending",
                    "description": "Some text",
                    "repo": "new/repo",
                },
            )
            pending = tracker.store.get(headers_pending["Location"].split("/")[2])

        assert status == 303
        assert linked is not None and linked.project_id == project.id
        assert status_pending == 303
        assert pending is not None
        assert pending.project_id is None
        assert pending.new_project_url == "new/repo"

    def test_the_first_content_creates_a_draft_and_redirects_to_it(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, _tracker, _wake):
            status, headers, _body = _post(
                port,
                "/new",
                {
                    "title": "  A title  ",
                    "description": "Some text",
                    "repo_new_url": "  owner/name  ",
                },
            )

        tracker = _created(tmp_path)
        stored = tracker.store.list_tickets()
        assert status == 303
        assert len(stored) == 1
        assert headers["Location"] == f"/tickets/{stored[0].id}/edit"
        assert stored[0].state == STATE_DRAFT
        assert stored[0].title == "A title"
        assert stored[0].description == "Some text"
        assert _ticket_repo_url(tracker.store, stored[0]) == "owner/name"

    def test_first_save_of_a_no_project_draft_stores_no_project(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, _tracker, _wake):
            status, headers, _body = _post(
                port,
                "/new",
                {
                    "title": "No project ticket",
                    "description": "Some text",
                    "repo_new_url": "",
                    "no_project": "1",
                },
            )

        tracker = _created(tmp_path)
        stored = tracker.store.list_tickets()
        assert status == 303
        assert headers["Location"] == f"/tickets/{stored[0].id}/edit"
        assert stored[0].no_project is True
        assert stored[0].project_id is None
        assert stored[0].new_project_url == ""
        assert tracker.store.list_repos() == []

    def test_a_repo_named_like_a_marker_is_still_a_project(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, _tracker, _wake):
            status, headers, _body = _post(
                port,
                "/new",
                {
                    "title": "Marker repo",
                    "description": "Some text",
                    "repo_new_url": "__no_project__",
                },
            )

        tracker = _created(tmp_path)
        stored = tracker.store.list_tickets()
        assert status == 303
        assert headers["Location"] == f"/tickets/{stored[0].id}/edit"
        assert _ticket_repo_url(tracker.store, stored[0]) == "__no_project__"
        assert stored[0].no_project is False

    def test_the_select_no_project_marker_stores_no_project(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, _tracker, _wake):
            status, headers, _body = _post(
                port,
                "/new",
                {
                    "title": "No project ticket",
                    "description": "Some text",
                    "project_id": ":none",
                },
            )

        tracker = _created(tmp_path)
        stored = tracker.store.list_tickets()
        assert status == 303
        assert headers["Location"] == f"/tickets/{stored[0].id}/edit"
        assert stored[0].no_project is True
        assert stored[0].project_id is None
        assert stored[0].new_project_url == ""

    def test_a_new_repo_url_wins_over_the_no_project_marker(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, _tracker, _wake):
            status, _headers, _body = _post(
                port,
                "/new",
                {
                    "title": "Typed repo",
                    "description": "Some text",
                    "project_id": ":none",
                    "repo_new_url": "owner/typed",
                },
            )

        tracker = _created(tmp_path)
        stored = tracker.store.list_tickets()
        assert status == 303
        assert _ticket_repo_url(tracker.store, stored[0]) == "owner/typed"
        assert stored[0].no_project is False

    def test_a_typed_marker_in_repo_new_url_is_an_ordinary_repository(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, _tracker, _wake):
            status, _headers, _body = _post(
                port,
                "/new",
                {
                    "title": "Marker URL",
                    "description": "Some text",
                    "repo_new_url": ":none",
                },
            )

        tracker = _created(tmp_path)
        stored = tracker.store.list_tickets()
        assert status == 303
        assert _ticket_repo_url(tracker.store, stored[0]) == ":none"
        assert stored[0].no_project is False

    def test_a_saved_marker_repo_reopens_as_a_new_repo_and_survives_saving(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _wake):
            _post(
                port,
                "/new",
                {
                    "title": "Marker URL",
                    "description": "Some text",
                    "repo_new_url": ":none",
                },
            )
            ticket = tracker.store.list_tickets()[0]
            _status, text = _get(port, f"/tickets/{ticket.id}/edit")

            assert '<option value="" selected>Add a project…</option>' in text
            assert 'id="repo-button-label">Add a project…</span>' in text
            assert 'placeholder="owner/name or a clone URL" value=":none"' in text

            _post(
                port,
                f"/tickets/{ticket.id}/edit",
                {
                    "title": "Marker URL",
                    "description": "Some text",
                    "repo_new_url": ":none",
                },
            )
            stored = tracker.store.get(ticket.id)

        assert stored is not None
        assert _ticket_repo_url(tracker.store, stored) == ":none"
        assert stored.no_project is False

    def test_saving_a_draft_switches_to_no_project_and_back(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _wake):
            ticket = tracker.store.create_draft(
                title="T", description="Body", repo="old/repo"
            )
            _post(
                port,
                f"/tickets/{ticket.id}/edit",
                {
                    "title": "T",
                    "description": "Body",
                    "repo_new_url": "",
                    "no_project": "1",
                },
            )
            projectless = tracker.store.get(ticket.id)
            _post(
                port,
                f"/tickets/{ticket.id}/edit",
                {
                    "title": "T",
                    "description": "Body",
                    "repo_new_url": "new/repo",
                    "no_project": "",
                },
            )
            project = tracker.store.get(ticket.id)

        assert projectless is not None
        assert projectless.no_project is True
        assert projectless.project_id is None
        assert projectless.new_project_url == ""
        assert project is not None
        assert project.no_project is False
        assert _ticket_repo_url(tracker.store, project) == "new/repo"

    def test_saving_a_repository_and_no_project_together_is_refused(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _wake):
            ticket = tracker.store.create_draft(description="Body")
            status, _headers, body = _post(
                port,
                f"/tickets/{ticket.id}/edit",
                {
                    "title": "T",
                    "description": "Body",
                    "repo_new_url": "owner/name",
                    "no_project": "1",
                },
            )
            stored = tracker.store.get(ticket.id)

        assert status == 400
        assert "Choose a project or No project, not both." in body.decode()
        assert stored is not None
        assert stored.no_project is False
        assert stored.project_id is None and stored.new_project_url == ""

    def test_saving_an_existing_draft_replaces_the_fields(self, tmp_path: Path) -> None:
        with _server(tmp_path, models=_ALIASES) as (port, tracker, _wake):
            ticket = tracker.store.create_draft(
                title="Old", description="Old body", repo="old/repo"
            )
            status, headers, _body = _post(
                port,
                f"/tickets/{ticket.id}/edit",
                {
                    "title": "New",
                    "description": "New body",
                    "repo_new_url": "new/repo",
                    "model": "sonnet-4.5",
                },
            )
            stored = tracker.store.get(ticket.id)

        assert status == 303
        assert headers["Location"] == f"/tickets/{ticket.id}/edit"
        assert stored is not None
        assert stored.title == "New"
        assert stored.description == "New body"
        assert _ticket_repo_url(tracker.store, stored) == "new/repo"
        assert stored.model == "sonnet-4.5"

    @pytest.mark.parametrize(
        "model",
        [
            pytest.param("not-an-alias", id="unknown-alias"),
            pytest.param("", id="default"),
        ],
    )
    def test_a_missing_or_unknown_model_saves_as_none(
        self, tmp_path: Path, model: str
    ) -> None:
        with _server(tmp_path, models=_ALIASES) as (port, tracker, _wake):
            ticket = tracker.store.create_draft(description="x", model="sonnet-4.5")
            _post(
                port,
                f"/tickets/{ticket.id}/edit",
                {"description": "x", "model": model},
            )
            stored = tracker.store.get(ticket.id)

        assert stored is not None
        assert stored.model is None

    def test_saving_a_new_repo_url_only_stores_it_on_the_draft(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _wake):
            ticket = tracker.store.create_draft(description="x", repo="old/repo")
            _post(
                port,
                f"/tickets/{ticket.id}/edit",
                {
                    "description": "x",
                    "repo_new_url": "  new/repo  ",
                    "repo_new_name": "  A name  ",
                },
            )
            stored = tracker.store.get(ticket.id)
            repos = tracker.store.list_repos()

        assert stored is not None
        assert _ticket_repo_url(tracker.store, stored) == "new/repo"
        assert stored.new_project_name == "A name"
        # Save and autosave must not fill the list with typed URLs; Start does.
        assert repos == []

    def test_saving_a_new_url_without_a_name_stores_only_the_url(
        self, tmp_path: Path
    ) -> None:
        url = "https://example.com/team/project.git"
        with _server(tmp_path) as (port, tracker, _wake):
            ticket = tracker.store.create_draft(description="x")
            _post(
                port,
                f"/tickets/{ticket.id}/edit",
                {
                    "description": "x",
                    "repo_new_url": url,
                    "repo_new_name": " ",
                },
            )
            stored = tracker.store.get(ticket.id)
            repos = tracker.store.list_repos()

        assert stored is not None
        assert _ticket_repo_url(tracker.store, stored) == url
        assert repos == []

    def test_starting_the_same_new_url_twice_does_not_duplicate_it(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _wake):
            for description in ("first", "second"):
                _post(
                    port,
                    "/new/start",
                    {
                        "title": "A title",
                        "description": description,
                        "repo_new_url": "owner/name",
                    },
                )
            repos = tracker.store.list_repos()

        assert [entry.url for entry in repos] == ["owner/name"]

    def test_variant_a_save_preserves_a_stored_title(self, tmp_path: Path) -> None:
        # With an API key the title input is absent, so the form cannot carry
        # one.  A title stored earlier (another config, or a later automatic
        # title) must survive a plain Save.
        with _server(tmp_path, api_key="sk-test") as (port, tracker, _wake):
            ticket = tracker.store.create_draft(title="Stored title", description="old")
            _post(
                port,
                f"/tickets/{ticket.id}/edit",
                {"description": "new body", "repo_new_url": "owner/name"},
            )
            stored = tracker.store.get(ticket.id)

        assert stored is not None
        assert stored.title == "Stored title"
        assert stored.description == "new body"

    def test_saving_a_started_ticket_redirects_and_changes_nothing(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _wake):
            ticket = tracker.store.create_draft(
                title="Started", description="fixed text"
            )
            tracker.store.set_state(ticket.id, STATE_IN_PROGRESS)
            status, headers, _body = _post(
                port,
                f"/tickets/{ticket.id}/edit",
                {"title": "Changed", "description": "Changed body"},
            )
            stored = tracker.store.get(ticket.id)

        assert status == 303
        assert headers["Location"] == f"/tickets/{ticket.id}"
        assert stored is not None
        assert stored.title == "Started"
        assert stored.description == "fixed text"

    def test_cross_origin_save_is_forbidden(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, _tracker, _wake):
            status, _headers, _body = _post(
                port,
                "/new",
                {"description": "hello"},
                origin=False,
            )

        assert status == 403
        assert _tickets(tmp_path) == []


# ---------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------


class TestStart:
    @pytest.mark.parametrize(
        "store_method",
        [
            pytest.param("create_started_draft", id="new"),
            pytest.param("start_draft", id="saved"),
        ],
    )
    def test_a_start_racing_a_delete_is_404(
        self, tmp_path: Path, store_method: str
    ) -> None:
        body = {
            "title": "A title",
            "description": "Some text",
            "repo_new_url": "owner/name",
        }
        with _server(tmp_path) as (port, tracker, _wake):
            if store_method == "create_started_draft":
                path = "/new/start"
            else:
                ticket = tracker.store.create_draft(
                    title="A title", description="Some text", repo="owner/name"
                )
                path = f"/tickets/{ticket.id}/start"
            with mock.patch.object(
                tracker.store,
                store_method,
                side_effect=TrackerNotFoundError("gone"),
            ):
                status, _headers, _body = _post(port, path, body)
            if store_method == "create_started_draft":
                # A racing delete on a new start leaves no ticket behind.
                assert _tickets(tmp_path) == []

        assert status == 404

    def test_start_creates_and_moves_the_ticket_to_in_progress(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, _tracker, wake):
            status, headers, _body = _post(
                port,
                "/new/start",
                {
                    "title": "A title",
                    "description": "Some text",
                    "repo_new_url": "owner/name",
                },
            )

        stored = _created(tmp_path).store.list_tickets()
        assert status == 303
        assert len(stored) == 1
        assert headers["Location"] == f"/tickets/{stored[0].id}"
        assert stored[0].state == STATE_IN_PROGRESS
        assert stored[0].title == "A title"
        wake.assert_called_once()

    def test_invalid_start_preserves_the_inline_repository_fields(
        self, tmp_path: Path
    ) -> None:
        fields = {
            "title": "A title",
            "description": "",
            "repo_new_url": "owner/new",
            "repo_new_name": "Widgets",
        }
        with _server(tmp_path) as (port, tracker, _wake):
            status, _headers, body = _post(port, "/new/start", fields)
            text = body.decode()
            repos_after_error = tracker.store.list_repos()

            # Fixing the only error and starting again registers the name.
            fields["description"] = "Body"
            start_status, _h, _b = _post(port, "/new/start", fields)
            repos = tracker.store.list_repos()

        assert status == 400
        assert '<option value="" selected>Add a project…</option>' in text
        assert 'value="owner/new"' in text
        assert 'value="Widgets"' in text
        assert repos_after_error == []
        assert start_status == 303
        assert [(entry.url, entry.name) for entry in repos] == [
            ("owner/new", "Widgets")
        ]

    def test_a_rejected_start_leaves_the_repository_list_unchanged(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _wake):
            ticket = tracker.store.create_draft(description="Body")
            with mock.patch.object(
                tracker.store, "start_draft", side_effect=ValueError("started")
            ):
                status, _headers, _body = _post(
                    port,
                    f"/tickets/{ticket.id}/start",
                    {
                        "title": "A title",
                        "description": "Body",
                        "repo_new_url": "owner/new",
                        "repo_new_name": "Widgets",
                    },
                )
            repos = tracker.store.list_repos()

        assert status == 303
        assert repos == []

    def test_start_adds_the_new_repository_and_stores_it(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, _tracker, wake):
            status, _headers, _body = _post(
                port,
                "/new/start",
                {
                    "title": "A title",
                    "description": "Some text",
                    "repo_new_url": "https://example.com/team/project.git",
                },
            )

        tracker = _created(tmp_path)
        stored = tracker.store.list_tickets()
        repos = tracker.store.list_repos()
        assert status == 303
        assert [(entry.url, entry.name) for entry in repos] == [
            ("https://example.com/team/project.git", "team/project")
        ]
        assert [_ticket_repo_url(tracker.store, ticket) for ticket in stored] == [
            "https://example.com/team/project.git"
        ]
        wake.assert_called_once()

    def test_missing_fields_are_rendered_as_field_errors_without_creating(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, _tracker, wake):
            status, _headers, body = _post(
                port,
                "/new/start",
                {"title": "  ", "description": " ", "repo_new_url": ""},
            )

        text = body.decode()
        assert status == 400
        assert text.count('aria-invalid="true"') == 3
        assert text.count('class="field-err"') == 3
        assert "Write a title." in text
        assert "Describe the task." in text
        assert "Choose a project or enter a repo URL." in text
        assert _tickets(tmp_path) == []
        wake.assert_not_called()

    def test_a_title_is_not_required_with_an_anthropic_key(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path, api_key="sk-test") as (port, _tracker, wake):
            status, headers, _body = _post(
                port,
                "/new/start",
                {
                    "description": "First line\nrest of the text",
                    "repo_new_url": "owner/name",
                },
            )

        stored = _created(tmp_path).store.list_tickets()
        assert status == 303
        assert len(stored) == 1
        assert headers["Location"] == f"/tickets/{stored[0].id}"
        assert stored[0].state == STATE_IN_PROGRESS
        assert stored[0].title == ""
        wake.assert_called_once()

    def test_the_fallback_title_is_displayed_not_stored(self, tmp_path: Path) -> None:
        with _server(tmp_path, api_key="sk-test") as (port, _tracker, _wake):
            _post(
                port,
                "/new/start",
                {
                    "description": "\n  First line  \nsecond",
                    "repo_new_url": "owner/name",
                },
            )
            stored = _created(tmp_path).store.list_tickets()
            _status, text = _get(port, f"/tickets/{stored[0].id}")

        assert stored[0].title == ""
        assert '<h1 class="ttitle" id="ticket-title">First line</h1>' in text

    def test_direct_start_with_no_project_starts_projectless(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, _tracker, wake):
            status, headers, _body = _post(
                port,
                "/new/start",
                {
                    "title": "No project",
                    "description": "Some text",
                    "repo_new_url": "",
                    "no_project": "1",
                },
            )

        stored = _created(tmp_path).store.list_tickets()
        assert status == 303
        assert len(stored) == 1
        assert headers["Location"] == f"/tickets/{stored[0].id}"
        assert stored[0].state == STATE_IN_PROGRESS
        assert stored[0].no_project is True
        assert stored[0].project_id is None and stored[0].new_project_url == ""
        assert _created(tmp_path).store.list_repos() == []
        wake.assert_called_once()

    def test_direct_start_with_the_no_project_marker_starts_projectless(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, _tracker, wake):
            status, headers, _body = _post(
                port,
                "/new/start",
                {
                    "title": "No project",
                    "description": "Some text",
                    "project_id": ":none",
                },
            )

        stored = _created(tmp_path).store.list_tickets()
        assert status == 303
        assert len(stored) == 1
        assert headers["Location"] == f"/tickets/{stored[0].id}"
        assert stored[0].state == STATE_IN_PROGRESS
        assert stored[0].no_project is True
        assert stored[0].project_id is None and stored[0].new_project_url == ""
        assert _created(tmp_path).store.list_repos() == []
        wake.assert_called_once()

    def test_starting_a_draft_with_no_project_starts_projectless(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, wake):
            ticket = tracker.store.create_draft(
                title="No project", description="Body", no_project=True
            )
            status, _headers, _body = _post(
                port,
                f"/tickets/{ticket.id}/start",
                {
                    "title": "No project",
                    "description": "Body",
                    "repo_new_url": "",
                    "no_project": "1",
                },
            )
            stored = tracker.store.get(ticket.id)

        assert status == 303
        assert stored is not None
        assert stored.state == STATE_IN_PROGRESS
        assert stored.no_project is True
        assert stored.project_id is None and stored.new_project_url == ""
        assert tracker.store.list_repos() == []
        wake.assert_called_once()

    def test_incomplete_project_selection_is_refused_at_start(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, _tracker, wake):
            status, _headers, body = _post(
                port,
                "/new/start",
                {
                    "title": "No choice",
                    "description": "Body",
                    "repo_new_url": "",
                },
            )

        text = body.decode()
        assert status == 400
        assert "Choose a project or enter a repo URL." in text
        assert _tickets(tmp_path) == []
        wake.assert_not_called()

    def test_starting_with_repository_and_no_project_is_refused(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, _tracker, wake):
            status, _headers, body = _post(
                port,
                "/new/start",
                {
                    "title": "Both",
                    "description": "Body",
                    "repo_new_url": "owner/name",
                    "no_project": "1",
                },
            )

        assert status == 400
        assert "Choose a project or No project, not both." in body.decode()
        assert _tickets(tmp_path) == []
        wake.assert_not_called()

    def test_a_saved_draft_is_validated_then_persisted_and_started(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, wake):
            ticket = tracker.store.create_draft(
                title="Old", description="Old body", repo=""
            )
            status, headers, _body = _post(
                port,
                f"/tickets/{ticket.id}/start",
                {
                    "title": "New title",
                    "description": "New body",
                    "repo_new_url": "new/repo",
                },
            )
            stored = tracker.store.get(ticket.id)

        assert status == 303
        assert headers["Location"] == f"/tickets/{ticket.id}"
        assert stored is not None
        assert stored.state == STATE_IN_PROGRESS
        assert stored.title == "New title"
        assert stored.description == "New body"
        assert _ticket_repo_url(tracker.store, stored) == "new/repo"
        wake.assert_called_once()

    def test_a_failed_start_leaves_the_saved_draft_untouched(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, wake):
            ticket = tracker.store.create_draft(
                title="Old", description="Old body", repo="old/repo"
            )
            status, _headers, _body = _post(
                port,
                f"/tickets/{ticket.id}/start",
                {"title": "", "description": "Edited body", "repo_new_url": "new/repo"},
            )
            stored = tracker.store.get(ticket.id)

        assert status == 400
        assert stored is not None
        assert stored.state == STATE_DRAFT
        assert stored.title == "Old"
        assert stored.description == "Old body"
        assert _ticket_repo_url(tracker.store, stored) == "old/repo"
        wake.assert_not_called()

    def test_cross_origin_start_is_forbidden(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, _tracker, wake):
            status, _headers, _body = _post(
                port,
                "/new/start",
                {"title": "T", "description": "d", "repo_new_url": "o/n"},
                origin=False,
            )

        assert status == 403
        assert _tickets(tmp_path) == []
        wake.assert_not_called()


# ---------------------------------------------------------------------------
# Discard
# ---------------------------------------------------------------------------


class TestDiscard:
    def test_the_first_post_renders_the_confirmation_dialog(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _wake):
            ticket = tracker.store.create_draft(description="keep me")
            status, _headers, body = _post(port, f"/tickets/{ticket.id}/discard", {})
            stored = tracker.store.get(ticket.id)

        text = body.decode()
        assert status == 200
        assert '<dialog class="confirm" id="discard-dialog"' in text
        assert "open data-auto-open" in text
        assert "Discard this draft?" in text
        assert "Keep the draft" in text
        assert stored is not None
        assert stored.description == "keep me"

    def test_confirm_deletes_the_draft_and_its_file(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _wake):
            ticket = tracker.store.create_draft(description="delete me")
            status, headers, _body = _post(
                port, f"/tickets/{ticket.id}/discard", {"confirm": "1"}
            )
            stored = tracker.store.get(ticket.id)

        assert status == 303
        assert headers["Location"] == "/"
        assert stored is None
        assert _stored_ticket(tmp_path, ticket.id) is None

    def test_discarding_a_started_ticket_does_not_delete_it(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _wake):
            ticket = tracker.store.create_draft(description="fixed")
            tracker.store.set_state(ticket.id, STATE_IN_PROGRESS)
            status, headers, _body = _post(
                port, f"/tickets/{ticket.id}/discard", {"confirm": "1"}
            )
            stored = tracker.store.get(ticket.id)

        assert status == 303
        assert headers["Location"] == f"/tickets/{ticket.id}"
        assert stored is not None
        assert stored.state == STATE_IN_PROGRESS

    def test_discarding_an_unsaved_new_editor_redirects_home(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, _tracker, _wake):
            ask_status, _headers, ask_body = _post(port, "/new/discard", {})
            status, headers, _body = _post(port, "/new/discard", {"confirm": "1"})

        assert ask_status == 200
        assert b"Discard this draft?" in ask_body
        assert status == 303
        assert headers["Location"] == "/"
        assert _tickets(tmp_path) == []

    def test_get_never_deletes_a_draft(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _wake):
            ticket = tracker.store.create_draft(description="safe")
            _get(port, f"/tickets/{ticket.id}/edit")
            stored = tracker.store.get(ticket.id)

        assert stored is not None
        payload = _stored_ticket(tmp_path, ticket.id)
        assert payload is not None
        assert json.loads(payload)["description"] == "safe"


# ---------------------------------------------------------------------------
# Editor-only stylesheet additions
# ---------------------------------------------------------------------------


def test_stylesheet_hides_a_closed_dialog_and_has_no_model_chip_rules(
    tmp_path: Path,
) -> None:
    with _server(tmp_path) as (port, _tracker, _wake):
        status, headers, body = _request(port, "GET", "/static/symphony.css")

    text = body.decode()
    assert status == 200
    assert headers["Content-Type"].startswith("text/css")
    # Section 12 gives .confirm a display value, which would otherwise override
    # the browser's dialog:not([open]) rule.
    assert "dialog.confirm:not([open]) { display: none; }" in text
    # The model control is a native select now, so the chip rules are gone.
    assert ".model-chips" not in text
