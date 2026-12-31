"""Tests for the managed project list page (``/projects``).

The page is the only place the list is edited by hand.  The important
boundaries are that GET writes nothing (the list is seeded when the store
loads), that add and remove go through the ordinary POST pipeline, and that
removing an entry never changes a ticket.
"""

from __future__ import annotations

import re
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from unittest import mock

from symphony_linear.db import WorkspaceDatabase, database_path
from symphony_linear.local_tracker import STATE_DRAFT, LocalTicketStore, LocalTracker
from symphony_linear.state import load_state
from symphony_linear.webui import repos as repos_module
from symphony_linear.webui import secrets_page as secrets_page_module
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

    def test_editing_a_url_moves_the_secrets_file(self, tmp_path: Path) -> None:
        tracker = LocalTracker(tmp_path)
        project = tracker.store.resolve_project("acme/widgets", "Widgets")
        ticket = tracker.store.create_draft(description="x", project_id=project.id)
        old_file = tmp_path / "secrets" / "github.com" / "acme" / "widgets.env"
        old_file.parent.mkdir(parents=True)
        old_file.write_text("TOKEN='value'\n")
        new_file = tmp_path / "secrets" / "github.com" / "acme" / "gadgets.env"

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
        assert "existing checkouts keep their old remote" in text
        assert status == 303
        assert headers["Location"] == "/projects"
        assert (
            stored is not None and stored.url == "https://github.com/acme/gadgets.git"
        )
        assert not old_file.exists()
        assert new_file.read_text() == "TOKEN='value'\n"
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
        old_file = tmp_path / "secrets" / "github.com" / "acme" / "gadgets.env"
        old_file.parent.mkdir(parents=True)
        old_file.write_text("A='1'\n")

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
        assert old_file.read_text() == "A='1'\n"

    def test_editing_a_url_refuses_an_existing_target_secrets_file(
        self, tmp_path: Path
    ) -> None:
        tracker = LocalTracker(tmp_path)
        widgets = tracker.store.resolve_project("acme/widgets", "Widgets")
        old_file = tmp_path / "secrets" / "github.com" / "acme" / "widgets.env"
        target_file = tmp_path / "secrets" / "github.com" / "acme" / "gadgets.env"
        old_file.parent.mkdir(parents=True)
        old_file.write_text("OLD='1'\n")
        target_file.write_text("TARGET='1'\n")

        with _server(tmp_path) as port:
            status, _headers, body = _post(
                port,
                "/projects/update",
                {"project_id": str(widgets.id), "new_url": "acme/gadgets"},
            )
            stored = LocalTracker(tmp_path).store.get_project(widgets.id)

        assert status == 400
        assert "already exists" in body.decode()
        assert stored is not None and stored.url == "acme/widgets"
        assert old_file.read_text() == "OLD='1'\n"
        assert target_file.read_text() == "TARGET='1'\n"

    def test_a_database_failure_rolls_back_the_secrets_move(
        self, tmp_path: Path
    ) -> None:
        tracker = LocalTracker(tmp_path)
        widgets = tracker.store.resolve_project("acme/widgets", "Widgets")
        old_file = tmp_path / "secrets" / "github.com" / "acme" / "widgets.env"
        old_file.parent.mkdir(parents=True)
        old_file.write_text("OLD='1'\n")
        new_file = tmp_path / "secrets" / "github.com" / "acme" / "gadgets.env"

        with _server(tmp_path) as port:
            with mock.patch.object(
                LocalTicketStore,
                "rename_project",
                side_effect=RuntimeError("db down"),
            ):
                status, _headers, _body = _post(
                    port,
                    "/projects/update",
                    {
                        "project_id": str(widgets.id),
                        "new_url": "acme/gadgets",
                    },
                )
            stored = LocalTracker(tmp_path).store.get_project(widgets.id)

        assert status == 500
        assert old_file.read_text() == "OLD='1'\n"
        assert not new_file.exists()
        assert stored is not None and stored.url == "acme/widgets"

    def test_an_existing_target_refuses_a_url_edit_even_without_a_source_file(
        self, tmp_path: Path
    ) -> None:
        tracker = LocalTracker(tmp_path)
        widgets = tracker.store.resolve_project("acme/widgets", "Widgets")
        target_file = tmp_path / "secrets" / "github.com" / "acme" / "gadgets.env"
        target_file.parent.mkdir(parents=True)
        target_file.write_text("TARGET='1'\n")
        old_file = tmp_path / "secrets" / "github.com" / "acme" / "widgets.env"

        with _server(tmp_path) as port:
            status, _headers, body = _post(
                port,
                "/projects/update",
                {"project_id": str(widgets.id), "new_url": "acme/gadgets"},
            )
            stored = LocalTracker(tmp_path).store.get_project(widgets.id)

        assert status == 400
        assert "already exists" in body.decode()
        assert stored is not None and stored.url == "acme/widgets"
        assert not old_file.exists()
        assert target_file.read_text() == "TARGET='1'\n"

    def test_a_shared_source_secrets_file_refuses_the_move(
        self, tmp_path: Path
    ) -> None:
        tracker = LocalTracker(tmp_path)
        first = tracker.store.resolve_project(
            "ssh://git@example.com:22/team/repo", "First"
        )
        tracker.store.resolve_project("ssh://git@example.com:2222/team/repo", "Second")
        shared = tmp_path / "secrets" / "example.com" / "team" / "repo.env"
        shared.parent.mkdir(parents=True)
        shared.write_text("TOKEN='value'\n")

        with _server(tmp_path) as port:
            status, _headers, body = _post(
                port,
                "/projects/update",
                {"project_id": str(first.id), "new_url": "acme/other"},
            )
            stored = LocalTracker(tmp_path).store.get_project(first.id)

        assert status == 400
        assert "move it by hand" in body.decode()
        assert stored is not None
        assert stored.url == "ssh://git@example.com:22/team/repo"
        assert shared.read_text() == "TOKEN='value'\n"

    def test_a_destination_path_owned_by_another_project_refuses_without_a_file(
        self, tmp_path: Path
    ) -> None:
        tracker = LocalTracker(tmp_path)
        widgets = tracker.store.resolve_project("acme/widgets", "Widgets")
        tracker.store.resolve_project(
            "ssh://git@example.com:2222/team/repo", "Other port"
        )
        destination = tmp_path / "secrets" / "example.com" / "team" / "repo.env"

        with _server(tmp_path) as port:
            status, _headers, body = _post(
                port,
                "/projects/update",
                {
                    "project_id": str(widgets.id),
                    "new_url": "ssh://git@example.com:22/team/repo",
                },
            )
            stored = LocalTracker(tmp_path).store.get_project(widgets.id)

        assert status == 400
        assert "destination secrets file" in body.decode()
        assert stored is not None and stored.url == "acme/widgets"
        assert not destination.exists()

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
        old_file = tmp_path / "secrets" / "github.com" / "owner" / "name.env"
        old_file.parent.mkdir(parents=True)
        old_file.write_text("TOKEN='value'\n")

        with _server(tmp_path) as port:
            with mock.patch.object(repos_module, "move_secrets_file") as m_move:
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
        assert old_file.read_text() == "TOKEN='value'\n"
        m_move.assert_not_called()

    def test_a_url_edit_and_a_secret_write_cannot_interleave(
        self, tmp_path: Path
    ) -> None:
        tracker = LocalTracker(tmp_path)
        project = tracker.store.resolve_project("acme/widgets", "Widgets")
        old_file = tmp_path / "secrets" / "github.com" / "acme" / "widgets.env"
        old_file.parent.mkdir(parents=True)
        old_file.write_text("OLD='1'\n")
        new_file = tmp_path / "secrets" / "github.com" / "acme" / "gadgets.env"

        secret_in_write = threading.Event()
        secret_release = threading.Event()
        edit_attempted = threading.Event()
        edit_acquired = threading.Event()
        real_set_secret = secrets_page_module.set_secret
        real_edit_lock = repos_module.secrets_lock

        def blocking_set_secret(path: str, name: str, value: str) -> None:
            secret_in_write.set()
            assert secret_release.wait(10), "the test never released the secret write"
            real_set_secret(path, name, value)

        @contextmanager
        def tracking_edit_lock() -> Iterator[None]:
            edit_attempted.set()
            with real_edit_lock():
                edit_acquired.set()
                yield

        with _server(tmp_path) as port:
            with (
                mock.patch.object(
                    secrets_page_module, "set_secret", blocking_set_secret
                ),
                mock.patch.object(repos_module, "secrets_lock", tracking_edit_lock),
            ):
                secret_result: list[tuple[int, dict[str, str], bytes]] = []
                edit_result: list[tuple[int, dict[str, str], bytes]] = []

                secret_thread = threading.Thread(
                    target=lambda: secret_result.append(
                        _post(
                            port,
                            "/projects/secrets",
                            {
                                "url": "acme/widgets",
                                "name": "ADDED",
                                "value": "2",
                            },
                        )
                    )
                )
                secret_thread.start()
                assert secret_in_write.wait(10), "the secret write never started"

                edit_thread = threading.Thread(
                    target=lambda: edit_result.append(
                        _post(
                            port,
                            "/projects/update",
                            {
                                "project_id": str(project.id),
                                "new_url": "acme/gadgets",
                            },
                        )
                    )
                )
                edit_thread.start()
                assert edit_attempted.wait(10), "the URL edit never started"
                assert not edit_acquired.is_set()
                secret_release.set()
                secret_thread.join(10)
                edit_thread.join(10)
                assert not secret_thread.is_alive()
                assert not edit_thread.is_alive()

        assert secret_result[0][0] == 303
        assert edit_result[0][0] == 303
        content = new_file.read_text()
        assert "OLD='1'\n" in content
        assert "ADDED='2'\n" in content
        assert not old_file.exists()

    def test_the_secrets_page_works_for_an_archived_project(
        self, tmp_path: Path
    ) -> None:
        tracker = LocalTracker(tmp_path)
        project = tracker.store.resolve_project("acme/api", "API")
        tracker.store.archive_project(project.id)
        secret_file = tmp_path / "secrets" / "github.com" / "acme" / "api.env"
        secret_file.parent.mkdir(parents=True)
        secret_file.write_text("TOKEN='x'\n")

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
        assert "OTHER='y'\n" in secret_file.read_text()
