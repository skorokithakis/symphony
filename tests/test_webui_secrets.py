"""Tests for the per-project secrets page and its agent API.

Built-in projects store secrets in the workspace database as a name-to-value
map.  The page and API edit that map transactionally; values are write-only
and reach the sandbox only through the rendered ``secrets.env`` installed at
launch.
"""

from __future__ import annotations

import json
import logging
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from urllib.parse import quote_plus

import pytest

from symphony_linear.config import AppConfig
from symphony_linear.local_tracker import LocalTracker
from symphony_linear.state import load_state
from symphony_linear.workspace import ensure_secrets_map
from symphony_linear.webui.server import WebUIServer
from tests.test_webui_editor import _get, _post
from tests.test_webui_server import (
    _AGENT_TOKEN,
    _PASSWORD,
    _bearer,
    _request,
)

_PROJECT = "acme/api"
_PAGE = f"/projects/secrets?url={quote_plus(_PROJECT)}"


@contextmanager
def _server(
    tmp_path: Path,
    secrets_dir: str | None = None,
    api_token: str | None = None,
) -> Iterator[int]:
    webui: dict[str, object] = {"port": 8080, "password": _PASSWORD}
    if api_token is not None:
        webui["api_token"] = api_token
    data: dict[str, object] = {"webui": webui}
    if secrets_dir is not None:
        data["sandbox"] = {"secrets_dir": secrets_dir}
    tracker = LocalTracker(tmp_path)
    server = WebUIServer(
        store=tracker.store,
        state=load_state(tmp_path),
        config=AppConfig.model_validate(data),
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


def _api(
    port: int,
    method: str,
    path: str,
    payload: dict[str, object] | None = None,
) -> tuple[int, dict[str, object], bytes]:
    headers = {
        "Authorization": _bearer(),
        "Content-Type": "application/json",
    }
    body = None if payload is None else json.dumps(payload).encode()
    status, _headers, raw = _request(
        port, method, path, auth=False, headers=headers, body=body
    )
    decoded = json.loads(raw) if raw else {}
    assert isinstance(decoded, dict)
    return status, decoded, raw


def _project(tmp_path: Path, url: str = _PROJECT, name: str = "API"):
    store = LocalTracker(tmp_path).store
    entry = store.add_repo(url, name)
    return store, entry


class TestSecretsPage:
    def test_get_lists_names_and_the_projects_page_counts_them(
        self, tmp_path: Path
    ) -> None:
        store, entry = _project(tmp_path)
        store.set_project_secret(entry.id, "DATABASE_URL", "x")
        store.set_project_secret(entry.id, "TOKEN", "y")

        with _server(tmp_path) as port:
            before = sorted(path.name for path in tmp_path.iterdir())
            status, text = _get(port, _PAGE)
            status_projects, projects = _get(port, "/projects")
            after = sorted(path.name for path in tmp_path.iterdir())

        assert status == 200
        assert "Secrets for API" in text
        assert ">DATABASE_URL<" in text and ">TOKEN<" in text
        assert 'value="x"' not in text and ">x<" not in text
        assert 'action="/projects/secrets/remove"' in text
        assert f'value="{_PROJECT}"' in text
        assert before == after

        assert status_projects == 200
        assert f'href="{_PAGE}"' in projects
        assert "Secrets · 2" in projects

    def test_projects_page_says_secrets_plainly_without_secrets(
        self, tmp_path: Path
    ) -> None:
        LocalTracker(tmp_path).store.add_repo("https://example.com/team/app.git", "App")

        with _server(tmp_path) as port:
            _status, projects = _get(port, "/projects")

        assert ">Secrets</a>" in projects
        assert not (tmp_path / "secrets").exists()

    def test_a_saved_value_reaches_the_rendered_launch_file(
        self, tmp_path: Path
    ) -> None:
        store, entry = _project(tmp_path)
        value = "postgres://user:it's@host/db"

        with _server(tmp_path) as port:
            status, headers, body = _post(
                port,
                "/projects/secrets",
                {"url": _PROJECT, "name": "DATABASE_URL", "value": value},
            )
            stored = LocalTracker(tmp_path).store.project_secrets(entry.id)

        assert status == 303
        assert headers["Location"] == _PAGE
        assert value.encode() not in body
        assert stored == {"DATABASE_URL": value}
        assert not (tmp_path / "secrets").exists()

        installed = ensure_secrets_map(stored, "SYM-1", str(tmp_path))
        assert installed == str(tmp_path / "SYM-1" / "secrets.env")
        assert Path(installed).read_text() == (
            "export DATABASE_URL='postgres://user:it'\\''s@host/db'\n"
        )
        assert stat.S_IMODE(Path(installed).stat().st_mode) == 0o600

    def test_remove_deletes_the_last_secret_and_removes_a_stale_launch_copy(
        self, tmp_path: Path
    ) -> None:
        store, entry = _project(tmp_path)
        store.set_project_secret(entry.id, "KEY", "1")
        ticket_dir = tmp_path / "SYM-1"
        ticket_dir.mkdir(mode=0o700)
        stale = ticket_dir / "secrets.env"
        stale.write_text("KEY='1'\n")

        with _server(tmp_path) as port:
            status, headers, _body = _post(
                port,
                "/projects/secrets/remove",
                {"url": _PROJECT, "name": "KEY"},
            )
            status_page, text = _get(port, _PAGE)

        assert status == 303
        assert headers["Location"] == _PAGE
        assert LocalTracker(tmp_path).store.project_secret_names(entry.id) == ()
        assert status_page == 200
        assert "No secrets yet." in text
        assert ensure_secrets_map({}, "SYM-1", str(tmp_path)) is None
        assert not stale.exists()


class TestRefusals:
    def test_a_bad_name_is_refused_and_the_value_is_never_sent_back(
        self, tmp_path: Path
    ) -> None:
        _project(tmp_path)

        with _server(tmp_path) as port:
            status, _headers, body = _post(
                port,
                "/projects/secrets",
                {"url": _PROJECT, "name": "2FA-SECRET", "value": "hunter2"},
            )

        text = body.decode()
        assert status == 400
        assert "Name must use letters, digits and underscores" in text
        assert 'value="2FA-SECRET"' in text
        assert re.search('id="secret-name"[^>]* aria-invalid="true"', text)
        assert "hunter2" not in text
        assert not (tmp_path / "secrets").exists()

    def test_a_multiline_value_is_refused_and_its_field_marked(
        self, tmp_path: Path
    ) -> None:
        _project(tmp_path)

        with _server(tmp_path) as port:
            status, _headers, body = _post(
                port,
                "/projects/secrets",
                {"url": _PROJECT, "name": "KEY", "value": "one\ntwo=2"},
            )

        text = body.decode()
        assert status == 400
        assert "Value must be one line" in text
        assert re.search('id="secret-value"[^>]* aria-invalid="true"', text)
        assert 'value="KEY"' in text
        assert "one\ntwo" not in text and "two=2" not in text

    def test_an_unknown_project_is_not_found(self, tmp_path: Path) -> None:
        _project(tmp_path)

        with _server(tmp_path) as port:
            status_page, _headers, _body = _request(
                port, "GET", "/projects/secrets?url=other/app"
            )
            status_save, _headers, _body = _post(
                port,
                "/projects/secrets",
                {"url": "other/app", "name": "KEY", "value": "1"},
            )
            status_remove, _headers, _body = _post(
                port,
                "/projects/secrets/remove",
                {"url": "other/app", "name": "KEY"},
            )

        assert (status_page, status_save, status_remove) == (404, 404, 404)

    def test_a_project_without_a_remote_host_can_store_secrets(
        self, tmp_path: Path
    ) -> None:
        store = LocalTracker(tmp_path).store
        store.add_repo("/srv/app", "App")

        with _server(tmp_path) as port:
            status, text = _get(port, "/projects/secrets?url=%2Fsrv%2Fapp")
            save_status, _headers, _body = _post(
                port,
                "/projects/secrets",
                {"url": "/srv/app", "name": "KEY", "value": "1"},
            )
            status_page, page_text = _get(port, "/projects/secrets?url=%2Fsrv%2Fapp")

        assert status == 200
        assert 'action="/projects/secrets"' in text
        assert save_status == 303
        assert status_page == 200
        assert ">KEY<" in page_text


class TestTheRemoveConfirm:
    def test_the_page_loads_the_script_that_asks(self, tmp_path: Path) -> None:
        store, entry = _project(tmp_path)
        store.set_project_secret(entry.id, "KEY", "1")

        with _server(tmp_path) as port:
            _status, text = _get(port, _PAGE)
            script_status, _headers, script = _request(
                port, "GET", "/static/secrets.js"
            )

        assert 'data-secret-name="KEY"' in text
        assert script_status == 200
        assert b"confirm(" in script


class TestSecretsApi:
    def test_a_value_set_through_the_api_reaches_the_page_and_the_launch_file(
        self, tmp_path: Path
    ) -> None:
        store, entry = _project(tmp_path)
        value = "postgres://user:it's@host/db"

        with _server(tmp_path, api_token=_AGENT_TOKEN) as port:
            put_status, put_body, put_raw = _api(
                port,
                "PUT",
                "/api/v1/projects/secrets",
                {"repo_url": _PROJECT, "name": "DATABASE_URL", "value": value},
            )
            list_status, list_body, list_raw = _api(
                port,
                "GET",
                "/api/v1/projects/secrets?repo_url=acme%2Fapi",
            )
            page_status, page_text = _get(port, _PAGE)
            stored = LocalTracker(tmp_path).store.project_secrets(entry.id)
            delete_status, delete_body, delete_raw = _api(
                port,
                "DELETE",
                "/api/v1/projects/secrets?repo_url=acme%2Fapi&name=DATABASE_URL",
            )
            after_status, after_body, _after_raw = _api(
                port,
                "GET",
                "/api/v1/projects/secrets?repo_url=acme%2Fapi",
            )

        assert (put_status, put_body) == (
            200,
            {"repo_url": _PROJECT, "name": "DATABASE_URL"},
        )
        assert (list_status, list_body) == (
            200,
            {"repo_url": _PROJECT, "names": ["DATABASE_URL"]},
        )
        assert page_status == 200
        assert ">DATABASE_URL<" in page_text
        assert value not in page_text
        assert stored == {"DATABASE_URL": value}
        assert not (tmp_path / "secrets").exists()
        installed = ensure_secrets_map(stored, "SYM-1", str(tmp_path))
        assert installed is not None
        assert Path(installed).read_text() == (
            "export DATABASE_URL='postgres://user:it'\\''s@host/db'\n"
        )
        assert (delete_status, delete_body) == (200, {"deleted": "DATABASE_URL"})
        assert (after_status, after_body) == (
            200,
            {"repo_url": _PROJECT, "names": []},
        )
        assert value.encode() not in put_raw + list_raw + delete_raw

    def test_a_bad_name_or_value_is_400_without_echoing_the_value(
        self, tmp_path: Path
    ) -> None:
        _project(tmp_path)

        with _server(tmp_path, api_token=_AGENT_TOKEN) as port:
            bad_name_status, bad_name_body, bad_name_raw = _api(
                port,
                "PUT",
                "/api/v1/projects/secrets",
                {"repo_url": _PROJECT, "name": "2FA-SECRET", "value": "hunter2"},
            )
            bad_value_status, bad_value_body, bad_value_raw = _api(
                port,
                "PUT",
                "/api/v1/projects/secrets",
                {"repo_url": _PROJECT, "name": "KEY", "value": "one\ntwo=2"},
            )
            non_string_status, non_string_body, _non_string_raw = _api(
                port,
                "PUT",
                "/api/v1/projects/secrets",
                {"repo_url": _PROJECT, "name": "KEY", "value": 7},
            )

        assert bad_name_status == 400
        assert "Name must use letters, digits and underscores" in str(
            bad_name_body["error"]
        )
        assert "name" in str(bad_name_body["hint"])
        assert b"hunter2" not in bad_name_raw
        assert bad_value_status == 400
        assert "Value must be one line" in str(bad_value_body["error"])
        assert "value" in str(bad_value_body["hint"])
        assert b"two=2" not in bad_value_raw
        assert non_string_status == 400
        assert non_string_body["error"] == "'value' is not valid."
        assert not (tmp_path / "secrets").exists()

    def test_an_unpaired_surrogate_is_400_and_leaves_the_secret_unchanged(
        self, tmp_path: Path
    ) -> None:
        store, entry = _project(tmp_path)
        store.set_project_secret(entry.id, "KEY", "keep")

        with _server(tmp_path, api_token=_AGENT_TOKEN) as port:
            status, body, raw = _api(
                port,
                "PUT",
                "/api/v1/projects/secrets",
                {"repo_url": _PROJECT, "name": "KEY", "value": "bad\ud800value"},
            )
            stored = LocalTracker(tmp_path).store.project_secrets(entry.id)

        assert status == 400
        assert set(body) == {"error", "hint"}
        assert b"bad" not in raw
        assert stored == {"KEY": "keep"}

    def test_a_missing_or_null_value_is_400_and_leaves_the_secret_unchanged(
        self, tmp_path: Path
    ) -> None:
        store, entry = _project(tmp_path)

        with _server(tmp_path, api_token=_AGENT_TOKEN) as port:
            created_status, _created_body, _created_raw = _api(
                port,
                "PUT",
                "/api/v1/projects/secrets",
                {"repo_url": _PROJECT, "name": "KEY", "value": "keep"},
            )
            before = LocalTracker(tmp_path).store.project_secrets(entry.id)
            missing_status, missing_body, missing_raw = _api(
                port,
                "PUT",
                "/api/v1/projects/secrets",
                {"repo_url": _PROJECT, "name": "KEY"},
            )
            null_status, null_body, null_raw = _api(
                port,
                "PUT",
                "/api/v1/projects/secrets",
                {"repo_url": _PROJECT, "name": "KEY", "value": None},
            )
            after_rejected = LocalTracker(tmp_path).store.project_secrets(entry.id)
            empty_status, _empty_body, _empty_raw = _api(
                port,
                "PUT",
                "/api/v1/projects/secrets",
                {"repo_url": _PROJECT, "name": "KEY", "value": ""},
            )
            after_empty = LocalTracker(tmp_path).store.project_secrets(entry.id)

        assert created_status == 200
        assert before == {"KEY": "keep"}
        assert (missing_status, null_status) == (400, 400)
        assert missing_body["error"] == "A secret value is required."
        assert null_body["error"] == "A secret value is required."
        assert b"keep" not in missing_raw + null_raw
        assert after_rejected == before
        assert empty_status == 200
        assert after_empty == {"KEY": ""}

    def test_delete_validates_the_name_and_keeps_an_absent_name_idempotent(
        self, tmp_path: Path
    ) -> None:
        store, entry = _project(tmp_path)
        store.set_project_secret(entry.id, "KEY", "keep")

        with _server(tmp_path, api_token=_AGENT_TOKEN) as port:
            missing_status, missing_body, _missing_raw = _api(
                port,
                "DELETE",
                "/api/v1/projects/secrets?repo_url=acme%2Fapi",
            )
            bad_status, bad_body, bad_raw = _api(
                port,
                "DELETE",
                "/api/v1/projects/secrets?repo_url=acme%2Fapi&name=2FA-SECRET",
            )
            absent_status, absent_body, _absent_raw = _api(
                port,
                "DELETE",
                "/api/v1/projects/secrets?repo_url=acme%2Fapi&name=MISSING",
            )
            after = LocalTracker(tmp_path).store.project_secrets(entry.id)

        assert missing_status == 400
        assert missing_body["error"] == "A secret name is required."
        assert bad_status == 400
        assert "Name must use letters, digits and underscores" in str(bad_body["error"])
        assert "name" in str(bad_body["hint"])
        assert b"2FA-SECRET" not in bad_raw
        assert absent_status == 200
        assert absent_body == {"deleted": "MISSING"}
        assert after == {"KEY": "keep"}

    def test_an_unknown_project_is_404_for_all_three_calls(
        self, tmp_path: Path
    ) -> None:
        _project(tmp_path)

        with _server(tmp_path, api_token=_AGENT_TOKEN) as port:
            get_status, get_body, _get_raw = _api(
                port,
                "GET",
                "/api/v1/projects/secrets?repo_url=other%2Fapp",
            )
            put_status, put_body, put_raw = _api(
                port,
                "PUT",
                "/api/v1/projects/secrets",
                {"repo_url": "other/app", "name": "KEY", "value": "s3cret"},
            )
            delete_status, delete_body, _delete_raw = _api(
                port,
                "DELETE",
                "/api/v1/projects/secrets?repo_url=other%2Fapp&name=KEY",
            )

        assert (get_status, put_status, delete_status) == (404, 404, 404)
        for body in (get_body, put_body, delete_body):
            assert set(body) == {"error", "hint"}
        assert b"s3cret" not in put_raw

    def test_the_secret_value_never_reaches_the_log(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _project(tmp_path)
        value = "super-secret-value"

        with caplog.at_level(logging.DEBUG, logger="symphony_linear.webui.server"):
            with _server(tmp_path, api_token=_AGENT_TOKEN) as port:
                _api(
                    port,
                    "PUT",
                    "/api/v1/projects/secrets",
                    {"repo_url": _PROJECT, "name": "KEY", "value": value},
                )
                _api(port, "GET", "/api/v1/projects/secrets?repo_url=acme%2Fapi")

        assert value not in caplog.text
        assert "/api/v1/projects/secrets" in caplog.text
