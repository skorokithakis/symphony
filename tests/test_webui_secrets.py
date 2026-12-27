"""Tests for the per-project secrets page and its agent API.

The page and the API edit the file the daemon copies into every sandbox launch
for that project.  The boundaries worth testing are that a saved value reaches
the file through the same mapping the daemon uses, that no response ever
carries a value, that a refused submission leaves the file alone, and that a
project the page cannot map has no form to post.
"""

from __future__ import annotations

import json
import logging
import os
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
from symphony_linear.webui.server import WebUIServer
from symphony_linear.workspace import ensure_secrets_file
from tests.test_webui_editor import _get, _post
from tests.test_webui_server import (
    _AGENT_TOKEN,
    _PASSWORD,
    _bearer,
    _request,
)

_PROJECT = "acme/api"
_CLONE_URL = "git@github.com:acme/api.git"
_PAGE = f"/projects/secrets?url={quote_plus(_PROJECT)}"
_FILE = Path("secrets") / "github.com" / "acme" / "api.env"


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
    """Call one /api/v1 endpoint with the bearer token and decode JSON."""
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


class TestSecretsPage:
    def test_get_lists_names_and_the_projects_page_counts_them(
        self, tmp_path: Path
    ) -> None:
        LocalTracker(tmp_path).store.add_repo(_PROJECT, "API")
        secrets = tmp_path / _FILE
        secrets.parent.mkdir(parents=True)
        secrets.write_text("# hand written\nDATABASE_URL='x'\n  export TOKEN=y\n")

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

    def test_projects_page_says_secrets_plainly_without_a_file(
        self, tmp_path: Path
    ) -> None:
        LocalTracker(tmp_path).store.add_repo("https://example.com/team/app.git", "App")

        with _server(tmp_path) as port:
            _status, projects = _get(port, "/projects")

        assert ">Secrets</a>" in projects
        assert not (tmp_path / "secrets").exists()

    def test_a_saved_value_reaches_the_file_the_sandbox_launch_copies(
        self, tmp_path: Path
    ) -> None:
        LocalTracker(tmp_path).store.add_repo(_PROJECT, "API")
        value = "postgres://user:it's@host/db"

        with _server(tmp_path) as port:
            status, headers, body = _post(
                port,
                "/projects/secrets",
                {"url": _PROJECT, "name": "DATABASE_URL", "value": value},
            )

        assert status == 303
        assert headers["Location"] == _PAGE
        assert value.encode() not in body

        secrets = tmp_path / _FILE
        assert (
            secrets.read_text() == "DATABASE_URL='postgres://user:it'\\''s@host/db'\n"
        )
        assert stat.S_IMODE(secrets.stat().st_mode) == 0o600
        assert stat.S_IMODE((tmp_path / "secrets").stat().st_mode) == 0o700

        # The daemon's launch path, with the clone URL a ticket carries.
        installed = ensure_secrets_file(_CLONE_URL, "SYM-1", str(tmp_path), None)
        assert installed == str(tmp_path / "SYM-1" / "secrets.env")
        assert Path(installed).read_text() == secrets.read_text()

    def test_hand_written_lines_survive_a_save_from_the_page(
        self, tmp_path: Path
    ) -> None:
        LocalTracker(tmp_path).store.add_repo(_PROJECT, "API")
        secrets = tmp_path / _FILE
        secrets.parent.mkdir(parents=True)
        secrets.write_text("# added by hand\nDATABASE_URL=old\n")

        with _server(tmp_path) as port:
            _status, _headers, _body = _post(
                port,
                "/projects/secrets",
                {"url": _PROJECT, "name": "DATABASE_URL", "value": "new"},
            )
            _status, text = _get(port, _PAGE)

        assert secrets.read_text() == "# added by hand\nDATABASE_URL='new'\n"
        assert ">DATABASE_URL<" in text

    def test_the_page_writes_to_the_configured_secrets_dir(
        self, tmp_path: Path
    ) -> None:
        LocalTracker(tmp_path).store.add_repo(_PROJECT, "API")
        elsewhere = tmp_path / "elsewhere"

        with _server(tmp_path, secrets_dir=str(elsewhere)) as port:
            _status, _headers, _body = _post(
                port,
                "/projects/secrets",
                {"url": _PROJECT, "name": "KEY", "value": "1"},
            )

        assert (
            elsewhere / "github.com" / "acme" / "api.env"
        ).read_text() == "KEY='1'\n"
        assert not (tmp_path / "secrets").exists()

    def test_remove_deletes_the_last_secret(self, tmp_path: Path) -> None:
        LocalTracker(tmp_path).store.add_repo(_PROJECT, "API")
        secrets = tmp_path / _FILE
        secrets.parent.mkdir(parents=True)
        secrets.write_text("KEY='1'\n")

        with _server(tmp_path) as port:
            status, headers, _body = _post(
                port,
                "/projects/secrets/remove",
                {"url": _PROJECT, "name": "KEY"},
            )
            status_page, text = _get(port, _PAGE)

        assert status == 303
        assert headers["Location"] == _PAGE
        assert not secrets.exists()
        assert status_page == 200
        assert "No secrets yet." in text


class TestRefusals:
    def test_a_bad_name_is_refused_and_the_value_is_never_sent_back(
        self, tmp_path: Path
    ) -> None:
        LocalTracker(tmp_path).store.add_repo(_PROJECT, "API")

        with _server(tmp_path) as port:
            status, headers, body = _post(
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
        LocalTracker(tmp_path).store.add_repo(_PROJECT, "API")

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
        assert not (tmp_path / "secrets").exists()

    def test_an_unknown_project_is_not_found(self, tmp_path: Path) -> None:
        LocalTracker(tmp_path).store.add_repo(_PROJECT, "API")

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
        assert not (tmp_path / "secrets").exists()

    def test_a_project_without_a_remote_host_has_no_form(self, tmp_path: Path) -> None:
        local = "/srv/app"
        LocalTracker(tmp_path).store.add_repo(local, "App")
        page = "/projects/secrets?url=%2Fsrv%2Fapp"

        with _server(tmp_path) as port:
            status, text = _get(port, page)
            status_save, _headers, _body = _post(
                port,
                "/projects/secrets",
                {"url": local, "name": "KEY", "value": "1"},
            )
            status_projects, projects = _get(port, "/projects")

        assert status == 200
        assert "Secrets are not available for this project" in text
        assert 'action="/projects/secrets' not in text
        assert status_save == 400
        assert "KEY='1'" not in _body.decode()
        assert not (tmp_path / "secrets").exists()
        assert status_projects == 200
        assert ">Secrets</a>" in projects

    def test_an_unusable_file_does_not_stop_other_projects_rendering(
        self, tmp_path: Path
    ) -> None:
        good = "https://example.com/team/app.git"
        fifo = "https://example.com/team/fifo.git"
        folder = "https://example.com/team/folder.git"
        store = LocalTracker(tmp_path).store
        for url in (good, fifo, folder):
            store.add_repo(url)
        secrets = tmp_path / "secrets"
        (secrets / "example.com" / "team" / "app.env").parent.mkdir(parents=True)
        (secrets / "example.com" / "team" / "app.env").write_text("KEY='1'\n")
        os.mkfifo(secrets / "example.com" / "team" / "fifo.env")
        (secrets / "example.com" / "team" / "folder.env").mkdir()

        with _server(tmp_path) as port:
            status, projects = _get(port, "/projects")
            fifo_status, fifo_text = _get(
                port, f"/projects/secrets?url={quote_plus(fifo)}"
            )
            folder_status, folder_text = _get(
                port, f"/projects/secrets?url={quote_plus(folder)}"
            )

        # The request would hang if anything opened the FIFO.
        assert status == 200
        assert "team/app<" in projects and "Secrets · 1" in projects
        assert "team/fifo<" in projects and "team/folder<" in projects
        assert (fifo_status, folder_status) == (200, 200)
        assert "Secrets are not available for this project" in fifo_text
        assert "Secrets are not available for this project" in folder_text

    def test_a_path_that_escapes_the_secrets_dir_is_not_available(
        self, tmp_path: Path
    ) -> None:
        LocalTracker(tmp_path).store.add_repo("git@github.com:../evil/x.git", "Evil")

        with _server(tmp_path) as port:
            status, text = _get(
                port, "/projects/secrets?url=git@github.com%3A..%2Fevil%2Fx.git"
            )
            status_projects, _projects = _get(port, "/projects")

        assert (status, status_projects) == (200, 200)
        assert "Secrets are not available for this project" in text


class TestTheRemoveConfirm:
    def test_the_page_loads_the_script_that_asks(self, tmp_path: Path) -> None:
        LocalTracker(tmp_path).store.add_repo(_PROJECT, "API")
        (tmp_path / _FILE).parent.mkdir(parents=True)
        (tmp_path / _FILE).write_text("KEY='1'\n")

        with _server(tmp_path) as port:
            _status, text = _get(port, _PAGE)
            script_status, _headers, script = _request(
                port, "GET", "/static/secrets.js"
            )

        assert 'data-secret-name="KEY"' in text
        assert script_status == 200
        assert b"confirm(" in script


class TestSecretsApi:
    def test_a_value_set_through_the_api_reaches_the_page_and_the_sandbox_copy(
        self, tmp_path: Path
    ) -> None:
        LocalTracker(tmp_path).store.add_repo(_PROJECT, "API")
        value = "postgres://user:it's@host/db"

        with _server(tmp_path, api_token=_AGENT_TOKEN) as port:
            put_status, put_body, put_raw = _api(
                port,
                "PUT",
                "/api/v1/projects/secrets",
                {"repo_url": _PROJECT, "name": "DATABASE_URL", "value": value},
            )
            list_status, list_body, list_raw = _api(
                port, "GET", "/api/v1/projects/secrets?repo_url=acme%2Fapi"
            )
            page_status, page_text = _get(port, _PAGE)
            secrets = tmp_path / _FILE
            installed = ensure_secrets_file(_CLONE_URL, "SYM-1", str(tmp_path), None)
            secrets_text = secrets.read_text()
            installed_text = Path(installed).read_text()
            file_mode = stat.S_IMODE(secrets.stat().st_mode)
            dir_mode = stat.S_IMODE((tmp_path / "secrets").stat().st_mode)
            delete_status, delete_body, delete_raw = _api(
                port,
                "DELETE",
                "/api/v1/projects/secrets?repo_url=acme%2Fapi&name=DATABASE_URL",
            )
            after_status, after_body, _after_raw = _api(
                port, "GET", "/api/v1/projects/secrets?repo_url=acme%2Fapi"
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
        assert (
            secrets_text
            == installed_text
            == ("DATABASE_URL='postgres://user:it'\\''s@host/db'\n")
        )
        assert file_mode == 0o600
        assert dir_mode == 0o700
        assert (delete_status, delete_body) == (200, {"deleted": "DATABASE_URL"})
        assert (after_status, after_body) == (
            200,
            {"repo_url": _PROJECT, "names": []},
        )
        assert not secrets.exists()
        assert value.encode() not in put_raw + list_raw + delete_raw

    def test_a_bad_name_or_value_is_400_without_echoing_the_value(
        self, tmp_path: Path
    ) -> None:
        LocalTracker(tmp_path).store.add_repo(_PROJECT, "API")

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

    def test_a_missing_or_null_value_is_400_and_leaves_the_secret_unchanged(
        self, tmp_path: Path
    ) -> None:
        LocalTracker(tmp_path).store.add_repo(_PROJECT, "API")

        with _server(tmp_path, api_token=_AGENT_TOKEN) as port:
            created_status, _created_body, _created_raw = _api(
                port,
                "PUT",
                "/api/v1/projects/secrets",
                {"repo_url": _PROJECT, "name": "KEY", "value": "keep"},
            )
            secrets = tmp_path / _FILE
            before = secrets.read_text()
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
            after_rejected = secrets.read_text()
            empty_status, _empty_body, _empty_raw = _api(
                port,
                "PUT",
                "/api/v1/projects/secrets",
                {"repo_url": _PROJECT, "name": "KEY", "value": ""},
            )
            after_empty = secrets.read_text()

        assert created_status == 200
        assert before == "KEY='keep'\n"
        assert (missing_status, null_status) == (400, 400)
        assert missing_body["error"] == "A secret value is required."
        assert null_body["error"] == "A secret value is required."
        assert b"keep" not in missing_raw + null_raw
        assert after_rejected == before
        assert empty_status == 200
        assert after_empty == "KEY=''\n"

    def test_delete_validates_the_name_and_keeps_an_absent_name_idempotent(
        self, tmp_path: Path
    ) -> None:
        LocalTracker(tmp_path).store.add_repo(_PROJECT, "API")
        secrets = tmp_path / _FILE
        secrets.parent.mkdir(parents=True)
        secrets.write_text("KEY='keep'\n")

        with _server(tmp_path, api_token=_AGENT_TOKEN) as port:
            missing_status, missing_body, _missing_raw = _api(
                port, "DELETE", "/api/v1/projects/secrets?repo_url=acme%2Fapi"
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
            after = secrets.read_text()

        assert missing_status == 400
        assert missing_body["error"] == "A secret name is required."
        assert bad_status == 400
        assert "Name must use letters, digits and underscores" in str(bad_body["error"])
        assert "name" in str(bad_body["hint"])
        assert b"2FA-SECRET" not in bad_raw
        assert absent_status == 200
        assert absent_body == {"deleted": "MISSING"}
        assert after == "KEY='keep'\n"

    def test_an_unknown_project_is_404_for_all_three_calls(
        self, tmp_path: Path
    ) -> None:
        LocalTracker(tmp_path).store.add_repo(_PROJECT, "API")

        with _server(tmp_path, api_token=_AGENT_TOKEN) as port:
            get_status, get_body, _get_raw = _api(
                port, "GET", "/api/v1/projects/secrets?repo_url=other%2Fapp"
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
        assert not (tmp_path / "secrets").exists()

    def test_a_project_with_no_usable_file_is_409_for_all_three_calls(
        self, tmp_path: Path
    ) -> None:
        local = "/srv/app"
        LocalTracker(tmp_path).store.add_repo(local, "App")

        with _server(tmp_path, api_token=_AGENT_TOKEN) as port:
            calls = [
                _api(
                    port,
                    "GET",
                    "/api/v1/projects/secrets?repo_url=%2Fsrv%2Fapp",
                ),
                _api(
                    port,
                    "PUT",
                    "/api/v1/projects/secrets",
                    {"repo_url": local, "name": "KEY", "value": "s3cret"},
                ),
                _api(
                    port,
                    "DELETE",
                    "/api/v1/projects/secrets?repo_url=%2Fsrv%2Fapp&name=KEY",
                ),
            ]

        assert [status for status, _body, _raw in calls] == [409, 409, 409]
        for _status, body, _raw in calls:
            assert set(body) == {"error", "hint"}
        assert b"s3cret" not in calls[1][2]
        assert not (tmp_path / "secrets").exists()

    def test_an_unusable_mapped_file_is_409(self, tmp_path: Path) -> None:
        url = "https://example.com/team/folder.git"
        LocalTracker(tmp_path).store.add_repo(url, "Folder")
        folder = tmp_path / "secrets" / "example.com" / "team" / "folder.env"
        folder.mkdir(parents=True)

        with _server(tmp_path, api_token=_AGENT_TOKEN) as port:
            quoted = quote_plus(url)
            get_status, _get_body, _get_raw = _api(
                port, "GET", f"/api/v1/projects/secrets?repo_url={quoted}"
            )
            put_status, _put_body, put_raw = _api(
                port,
                "PUT",
                "/api/v1/projects/secrets",
                {"repo_url": url, "name": "KEY", "value": "s3cret"},
            )
            delete_status, _delete_body, _delete_raw = _api(
                port,
                "DELETE",
                f"/api/v1/projects/secrets?repo_url={quoted}&name=KEY",
            )

        assert (get_status, put_status, delete_status) == (409, 409, 409)
        assert b"s3cret" not in put_raw
        assert folder.is_dir()

    def test_the_secret_value_never_reaches_the_log(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        LocalTracker(tmp_path).store.add_repo(_PROJECT, "API")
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
