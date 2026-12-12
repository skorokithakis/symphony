"""Tests for the managed project list page (``/projects``).

The page is the only place the list is edited by hand.  The important
boundaries are that GET writes nothing (the list is seeded when the store
loads), that add and remove go through the ordinary POST pipeline, and that
removing an entry never changes a ticket.
"""

from __future__ import annotations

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
        assert f'<input type="hidden" name="url" value="{url}">' in text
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

    def test_remove_deletes_the_entry_and_leaves_the_ticket(
        self, tmp_path: Path
    ) -> None:
        _write_ticket(tmp_path, "SYM-1", state=STATE_DRAFT, repo="owner/name")

        with _server(tmp_path) as port:
            status, headers, _body = _post(
                port, "/projects/remove", {"url": "owner/name"}
            )
            tracker = LocalTracker(tmp_path)
            ticket = tracker.store.get("SYM-1")

        assert status == 303
        assert headers["Location"] == "/projects"
        assert tracker.store.list_repos() == []
        assert ticket is not None
        assert ticket.repo == "owner/name"
