"""Tests for the managed project list page (``/projects``).

The page is the only place the list is edited by hand.  The important
boundaries are that GET writes nothing (the list is seeded when the store
loads), that add and remove go through the ordinary POST pipeline, and that
removing an entry never changes a ticket.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from symphony_linear.db import WorkspaceDatabase, database_path
from symphony_linear.local_tracker import STATE_DRAFT, LocalTracker
from symphony_linear.state import load_state
from symphony_linear.webui.server import WebUIServer
from tests.test_webui_editor import _config, _get, _post
from tests.test_webui_server import _request, _write_ticket


@contextmanager
def _server(tmp_path: Path) -> Iterator[int]:
    tracker = LocalTracker(tmp_path)
    server = WebUIServer(
        store=tracker.store,
        state=load_state(tmp_path),
        config=_config(),
        on_wake=lambda: None,
        port=0,
    )
    server.start()
    try:
        port = server.bound_port
        assert port is not None
        yield port
    finally:
        server.stop()


def _snapshot(workspace: Path) -> dict[str, object]:
    """The store's logical contents, plus the untouched legacy JSON files."""
    database = WorkspaceDatabase(database_path(workspace))
    with database.transaction() as connection:
        return {
            "tickets": [
                tuple(row)
                for row in connection.execute(
                    "SELECT ticket_id, payload FROM local_tickets ORDER BY rowid"
                )
            ],
            "projects": [
                tuple(row)
                for row in connection.execute(
                    "SELECT url, name FROM local_projects ORDER BY rowid"
                )
            ],
            "counter": [
                tuple(row)
                for row in connection.execute(
                    "SELECT singleton, next_id FROM local_counter"
                )
            ],
            "legacy": {
                path.name: path.read_bytes()
                for path in sorted((workspace / "tickets").glob("*.json"))
            },
        }


class TestReposPage:
    def test_get_lists_names_and_urls_and_does_not_write(self, tmp_path: Path) -> None:
        url = "https://example.com/team/project.git"
        _write_ticket(tmp_path, "SYM-1", state=STATE_DRAFT, repo=url)

        with _server(tmp_path) as port:
            before = _snapshot(tmp_path)
            status, text = _get(port, "/projects")
            after = _snapshot(tmp_path)

        assert status == 200
        assert ">team/project<" in text
        assert f">{url}<" in text
        assert 'action="/projects/remove"' in text
        assert re.search(r'<input type="hidden" name="project_id" value="\d+">', text)
        assert before == after

    def test_the_old_repos_path_redirects_permanently(self, tmp_path: Path) -> None:
        with _server(tmp_path) as port:
            status, headers, body = _request(port, "GET", "/repos")

        assert status == 301
        assert headers["Location"] == "/projects"
        assert body == b""

    def test_the_old_repos_path_takes_no_post(self, tmp_path: Path) -> None:
        with _server(tmp_path) as port:
            status, _headers, _body = _post(
                port, "/repos", {"url": "owner/name", "name": "Widgets"}
            )
            repos = LocalTracker(tmp_path).store.list_repos()

        assert status == 405
        assert repos == []

    def test_add_a_repository(self, tmp_path: Path) -> None:
        with _server(tmp_path) as port:
            status, headers, _body = _post(
                port,
                "/projects",
                {"url": "owner/name", "name": "Widgets"},
            )

        assert status == 303
        assert headers["Location"] == "/projects"
        tracker = LocalTracker(tmp_path)
        assert [(entry.url, entry.name) for entry in tracker.store.list_repos()] == [
            ("owner/name", "Widgets")
        ]

    def test_add_without_a_name_derives_owner_name(self, tmp_path: Path) -> None:
        with _server(tmp_path) as port:
            _status, _headers, _body = _post(
                port,
                "/projects",
                {"url": "https://example.com/team/project.git", "name": ""},
            )

        tracker = LocalTracker(tmp_path)
        assert [entry.name for entry in tracker.store.list_repos()] == ["team/project"]

    def test_add_without_a_url_shows_an_error_and_writes_nothing(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as port:
            before = _snapshot(tmp_path)
            status, _headers, body = _post(
                port, "/projects", {"url": "  ", "name": "x"}
            )
            after = _snapshot(tmp_path)

        assert status == 400
        assert "Enter a repo URL." in body.decode()
        assert before == after

    def test_remove_archives_the_entry_and_leaves_the_ticket(
        self, tmp_path: Path
    ) -> None:
        _write_ticket(tmp_path, "SYM-1", state=STATE_DRAFT, repo="owner/name")
        seeded = LocalTracker(tmp_path).store.list_projects()[0]

        with _server(tmp_path) as port:
            status, headers, _body = _post(
                port, "/projects/remove", {"project_id": str(seeded.id)}
            )
            tracker = LocalTracker(tmp_path)
            ticket = tracker.store.get("SYM-1")

        assert status == 303
        assert headers["Location"] == "/projects"
        assert tracker.store.list_repos() == []
        assert tracker.store.list_projects(include_archived=True) != []
        assert ticket is not None
        assert ticket.project_id is not None
        project = tracker.store.get_project(ticket.project_id)
        assert project is not None
        assert (project.url, project.archived) == ("owner/name", True)

    def test_adding_an_archived_projects_url_restores_it(self, tmp_path: Path) -> None:
        tracker = LocalTracker(tmp_path)
        project = tracker.store.resolve_project("owner/name", "Widgets")
        tracker.store.archive_project(project.id)

        with _server(tmp_path) as port:
            status, headers, _body = _post(
                port,
                "/projects",
                {"url": "git@github.com:owner/name.git", "name": "Other"},
            )
            restored = LocalTracker(tmp_path).store.list_repos()

        assert status == 303
        assert headers["Location"] == "/projects"
        assert [(entry.id, entry.url, entry.name) for entry in restored] == [
            (project.id, "owner/name", "Widgets")
        ]

    def test_archived_projects_are_listed_at_the_bottom_with_restore(
        self, tmp_path: Path
    ) -> None:
        tracker = LocalTracker(tmp_path)
        tracker.store.resolve_project("active/one", "Active")
        archived = tracker.store.resolve_project("archived/two", "Archived")
        tracker.store.archive_project(archived.id)

        with _server(tmp_path) as port:
            _status, text = _get(port, "/projects")
            status, headers, _body = _post(
                port, "/projects/restore", {"project_id": str(archived.id)}
            )
            restored = LocalTracker(tmp_path).store.list_repos()

        assert text.index("Active") < text.index("Archived projects")
        assert text.index("Archived projects") < text.index(
            '<span class="repo-name">Archived</span>'
        )
        assert 'action="/projects/restore"' in text
        assert f'name="project_id" value="{archived.id}"' in text
        assert status == 303
        assert headers["Location"] == "/projects"
        assert sorted(entry.url for entry in restored) == [
            "active/one",
            "archived/two",
        ]

    def test_editing_a_url_keeps_project_secrets_and_legacy_files_alone(
        self, tmp_path: Path
    ) -> None:
        tracker = LocalTracker(tmp_path)
        project = tracker.store.resolve_project("acme/widgets", "Widgets")
        tracker.store.set_project_secret(project.id, "TOKEN", "value")
        ticket = tracker.store.create_draft(description="x", project_id=project.id)
        legacy_file = tmp_path / "secrets" / "github.com" / "acme" / "widgets.env"
        legacy_file.parent.mkdir(parents=True)
        legacy_file.write_text("LEGACY='1'\n")

        with _server(tmp_path) as port:
            _status, text = _get(port, "/projects")
            status, headers, _body = _post(
                port,
                "/projects/update",
                {
                    "project_id": str(project.id),
                    "new_url": "https://github.com/acme/gadgets.git",
                },
            )
            stored = LocalTracker(tmp_path).store.get_project(project.id)
            issue = LocalTracker(tmp_path).get_issue(ticket.id)

        assert 'action="/projects/update"' in text
        assert "existing checkouts" in text
        assert status == 303
        assert headers["Location"] == "/projects"
        assert stored is not None
        assert stored.url == "https://github.com/acme/gadgets.git"
        assert LocalTracker(tmp_path).store.project_secrets(project.id) == {
            "TOKEN": "value"
        }
        assert legacy_file.read_text() == "LEGACY='1'\n"
        assert not (
            tmp_path / "secrets" / "github.com" / "acme" / "gadgets.env"
        ).exists()
        assert (
            LocalTracker(tmp_path).repo_url_for(issue)
            == "https://github.com/acme/gadgets.git"
        )

    def test_editing_a_url_to_a_collision_is_refused_inline(
        self, tmp_path: Path
    ) -> None:
        tracker = LocalTracker(tmp_path)
        tracker.store.resolve_project("acme/widgets", "Widgets")
        gadgets = tracker.store.resolve_project("acme/gadgets", "Gadgets")
        tracker.store.set_project_secret(gadgets.id, "KEEP", "1")

        with _server(tmp_path) as port:
            status, _headers, body = _post(
                port,
                "/projects/update",
                {
                    "project_id": str(gadgets.id),
                    "new_url": "git@github.com:acme/widgets.git",
                },
            )
            stored = LocalTracker(tmp_path).store.get_project(gadgets.id)

        assert status == 400
        assert "already uses the repo URL" in body.decode()
        assert 'class="field-err"' in body.decode()
        assert stored is not None and stored.url == "acme/gadgets"
        assert LocalTracker(tmp_path).store.project_secrets(gadgets.id) == {"KEEP": "1"}

    def test_an_unchanged_url_save_is_a_name_only_edit(self, tmp_path: Path) -> None:
        database = WorkspaceDatabase(database_path(tmp_path))
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                ("owner/name", "One"),
            )
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                ("https://github.com/owner/name.git", "Two"),
            )
        project = LocalTracker(tmp_path).store.get_project_by_url("owner/name")
        assert project is not None
        LocalTracker(tmp_path).store.set_project_secret(project.id, "TOKEN", "value")

        with _server(tmp_path) as port:
            status, headers, _body = _post(
                port,
                "/projects/update",
                {
                    "project_id": str(project.id),
                    "name": "Renamed",
                    "new_url": "owner/name",
                },
            )
            stored = LocalTracker(tmp_path).store.get_project(project.id)

        assert status == 303
        assert headers["Location"] == "/projects"
        assert stored is not None
        assert (stored.url, stored.name) == ("owner/name", "Renamed")
        assert LocalTracker(tmp_path).store.project_secrets(project.id) == {
            "TOKEN": "value"
        }

    def test_the_secrets_page_works_for_an_archived_project(
        self, tmp_path: Path
    ) -> None:
        tracker = LocalTracker(tmp_path)
        project = tracker.store.resolve_project("acme/api", "API")
        tracker.store.archive_project(project.id)
        tracker.store.set_project_secret(project.id, "TOKEN", "x")

        with _server(tmp_path) as port:
            status, text = _get(port, "/projects/secrets?url=acme%2Fapi")
            post_status, headers, _body = _post(
                port,
                "/projects/secrets",
                {"url": "acme/api", "name": "OTHER", "value": "y"},
            )

        assert status == 200
        assert "Secrets for API" in text
        assert ">TOKEN<" in text
        assert post_status == 303
        assert headers["Location"].startswith("/projects/secrets?")
        assert LocalTracker(tmp_path).store.project_secrets(project.id) == {
            "TOKEN": "x",
            "OTHER": "y",
        }
