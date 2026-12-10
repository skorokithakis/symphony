"""Tests for the web UI settings page (``/settings``).

The page is the only place the daemon writes ``config.yaml``, so these tests
cover the boundaries a review cannot see by reading one handler: that the GET
is read-only and uncached, that a save asks the orchestrator to restart and
redirects, and that a stale form or an invalid value leaves the file alone.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from unittest.mock import Mock
from urllib.parse import urlencode

import pytest

from symphony_linear.local_tracker import LocalTracker
from symphony_linear.state import load_state
from symphony_linear.webui.server import WebUIServer
from symphony_linear.webui.settings import load_settings
from tests.test_webui_editor import _post
from tests.test_webui_server import _bearer, _config, _request

_CONFIG = """\
agent: omp
webui:
  port: 8080
  password: secret
  soniox_api_key: ${SONIOX_API_KEY}
poll_interval_seconds: 30
turn_timeout_seconds: 1800
turn_idle_timeout_seconds: 1200
auto_branch: true
models:
  Strong: anthropic/claude-opus-5
  Fast: ${FAST_MODEL}
"""

#: The same file with the API token saved, for the Agent API section's URL rows.
_CONFIG_WITH_TOKEN = _CONFIG.replace(
    "  password: secret\n", "  password: secret\n  api_token: agent-token-123\n"
)


@pytest.fixture(autouse=True)
def _save_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the save's checks resolvable on any host.

    Saving expands ``${VAR}`` references from the daemon's environment and
    validates that the configured agent binary exists, so both are stubbed
    here rather than depending on the test host.
    """
    monkeypatch.setenv("SONIOX_API_KEY", "soniox-key")
    monkeypatch.setenv("FAST_MODEL", "anthropic/claude-sonnet-5")
    monkeypatch.setattr(
        "symphony_linear.sandbox_path.shutil.which",
        lambda binary, path=None: f"/usr/bin/{binary}",
    )


@contextmanager
def _server(
    tmp_path: Path,
    *,
    request_restart: Mock | None = None,
    restart_pending: bool | None = None,
    api_token: str | None = "agent-token-123",
    public_url: str | None = None,
) -> Iterator[int]:
    """Run a server over *tmp_path*, which holds config.yaml and the tickets.

    ``workspace_dir`` is deliberately left to the server's own derivation
    from the store, which is what every non-CLI construction uses.
    ``api_token`` is the token the running daemon was started with, which is
    what the Agent API section's URL rows key on; pass None for a daemon with
    the API turned off.
    """
    tracker = LocalTracker(tmp_path)
    server = WebUIServer(
        store=tracker.store,
        state=load_state(tmp_path),
        config=_config(api_token=api_token, public_url=public_url),
        on_wake=lambda: None,
        port=0,
        request_restart=request_restart,
        is_restart_pending=(
            (lambda: restart_pending) if restart_pending is not None else None
        ),
    )
    server.start()
    try:
        port = server.bound_port
        assert port is not None
        yield port
    finally:
        server.stop()


def _write_config(tmp_path: Path, text: str = _CONFIG) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text)
    path.chmod(0o600)


def _get(port: int, path: str = "/settings") -> tuple[int, dict[str, str], str]:
    status, headers, body = _request(port, "GET", path)
    return status, headers, body.decode()


class TestSettingsPage:
    def test_get_renders_the_file_and_writes_nothing(self, tmp_path: Path) -> None:
        _write_config(tmp_path)
        before = (tmp_path / "config.yaml").read_bytes()

        with _server(tmp_path) as port:
            status, headers, text = _get(port)

        assert status == 200
        assert headers["Cache-Control"] == "no-store"
        assert 'action="/settings"' in text
        assert 'name="fingerprint"' in text
        # A secret is an input, not visible copy, and the reference is shown as
        # a variable name with no input at all (so it cannot be submitted).
        assert 'name="webui.password"' in text
        assert 'type="password"' in text
        # A checked box must submit "on" before the hidden empty value, since
        # the first value wins; the template's order is load-bearing.
        assert text.index('name="auto_branch" value="on"') < text.index(
            '<input type="hidden" name="auto_branch"'
        )
        assert "Set from environment variable" in text
        assert "<code>SONIOX_API_KEY</code>" in text
        assert 'name="webui.soniox_api_key"' not in text
        # The alias rows render, with the reference id read-only but enabled so
        # a submit still carries it.
        assert 'name="model_alias"' in text
        assert 'value="anthropic/claude-opus-5"' in text
        assert 'value="${FAST_MODEL}" readonly' in text
        # No restart callbacks: the page still renders and shows no banner.
        assert "Restart pending" not in text
        # Both settings links are rendered and the page marks its own, so the
        # stylesheet can hide the duplicate on the phone and highlight the dock
        # link on the desktop.
        assert 'class="icon-btn settings-gear" href="/settings"' in text
        assert 'class="dock-link dock-link--settings"' in text
        assert 'href="/settings" aria-current="page">Settings</a>' in text
        assert (tmp_path / "config.yaml").read_bytes() == before

    def test_get_shows_a_quoted_boolean_as_checked(self, tmp_path: Path) -> None:
        """The page renders the value the daemon reads: pyyaml sees the string
        "yes", pydantic turns it into True, so the box is checked."""
        _write_config(
            tmp_path, _CONFIG.replace("auto_branch: true", 'auto_branch: "yes"')
        )

        with _server(tmp_path) as port:
            status, _headers, text = _get(port)

        assert status == 200
        assert 'name="auto_branch" value="on" checked' in text

    def test_get_shows_the_restart_banner_while_one_is_pending(
        self, tmp_path: Path
    ) -> None:
        _write_config(tmp_path)

        with _server(tmp_path, restart_pending=True) as port:
            _status, _headers, text = _get(port)

        assert "Restart pending" in text

    def test_post_saves_requests_a_restart_and_redirects(self, tmp_path: Path) -> None:
        _write_config(tmp_path)
        fingerprint = load_settings(tmp_path).fingerprint
        restart = Mock()

        with _server(tmp_path, request_restart=restart) as port:
            status, headers, _body = _post(
                port,
                "/settings",
                {
                    "fingerprint": fingerprint,
                    "poll_interval_seconds": "60",
                    # The page always submits every non-reference field, and an
                    # unchecked box still sends the hidden empty value.
                    "auto_branch": "",
                },
            )

        assert status == 303
        assert headers["Location"] == "/settings"
        restart.assert_called_once_with()
        text = (tmp_path / "config.yaml").read_text()
        assert "poll_interval_seconds: 60" in text
        assert "auto_branch: false" in text

    def test_a_stale_form_is_refused_and_the_file_is_left_alone(
        self, tmp_path: Path
    ) -> None:
        _write_config(tmp_path)
        fingerprint = load_settings(tmp_path).fingerprint
        (tmp_path / "config.yaml").write_text(
            _CONFIG.replace("poll_interval_seconds: 30", "poll_interval_seconds: 45")
        )
        restart = Mock()

        with _server(tmp_path, request_restart=restart) as port:
            status, _headers, body = _post(
                port,
                "/settings",
                {"fingerprint": fingerprint, "poll_interval_seconds": "60"},
            )

        assert status == 409
        assert "changed on disk" in body.decode()
        restart.assert_not_called()
        assert "poll_interval_seconds: 45" in (tmp_path / "config.yaml").read_text()

    def test_an_invalid_value_rerenders_without_writing(self, tmp_path: Path) -> None:
        _write_config(tmp_path)
        fingerprint = load_settings(tmp_path).fingerprint
        before = (tmp_path / "config.yaml").read_bytes()
        restart = Mock()

        with _server(tmp_path, request_restart=restart) as port:
            status, _headers, body = _post(
                port,
                "/settings",
                {"fingerprint": fingerprint, "poll_interval_seconds": "soon"},
            )

        assert status == 400
        assert "must be a whole number" in body.decode()
        assert 'value="soon"' in body.decode()
        restart.assert_not_called()
        assert (tmp_path / "config.yaml").read_bytes() == before

    def test_post_keeps_a_reference_model_row_verbatim(self, tmp_path: Path) -> None:
        """A ``${VAR}`` id is read-only, not disabled, so the form submits it.

        A disabled input is not submitted at all, and the core would then read
        the row as an alias with no id and refuse the save.
        """
        _write_config(tmp_path)
        fingerprint = load_settings(tmp_path).fingerprint
        body = urlencode(
            [
                ("fingerprint", fingerprint),
                ("poll_interval_seconds", "60"),
                ("models_present", "1"),
                ("model_alias", "Strong"),
                ("model_id", "anthropic/claude-opus-5"),
                ("model_alias", "Fast"),
                ("model_id", "${FAST_MODEL}"),
            ]
        )

        with _server(tmp_path) as port:
            status, _headers, response = _request(
                port,
                "POST",
                "/settings",
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": f"http://127.0.0.1:{port}",
                },
                body=body.encode(),
            )

        assert status == 303, response.decode()
        text = (tmp_path / "config.yaml").read_text()
        assert "Strong: anthropic/claude-opus-5" in text
        assert "Fast: ${FAST_MODEL}" in text

    def test_a_reference_model_row_survives_a_post_that_removes_it(
        self, tmp_path: Path
    ) -> None:
        """The page cannot edit a ``${VAR}`` id, so the server keeps its row.

        Removing the row in the browser must not delete the alias: only an
        edit to the file itself may change a value the daemon expands from its
        own environment.  A POST that carries a blank id for it is ignored for
        the same reason rather than refused.
        """
        _write_config(tmp_path)
        fingerprint = load_settings(tmp_path).fingerprint
        body = urlencode(
            [
                ("fingerprint", fingerprint),
                ("poll_interval_seconds", "60"),
                ("models_present", "1"),
                ("model_alias", "Strong"),
                ("model_id", "anthropic/claude-opus-5"),
            ]
        )

        with _server(tmp_path) as port:
            status, _headers, response = _request(
                port,
                "POST",
                "/settings",
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": f"http://127.0.0.1:{port}",
                },
                body=body.encode(),
            )

        assert status == 303, response.decode()
        text = (tmp_path / "config.yaml").read_text()
        assert "Strong: anthropic/claude-opus-5" in text
        assert "Fast: ${FAST_MODEL}" in text

    def test_the_agent_api_has_no_settings_route(self, tmp_path: Path) -> None:
        _write_config(tmp_path)

        with _server(tmp_path) as port:
            status, _headers, _body = _request(
                port,
                "GET",
                "/api/v1/settings",
                headers={"Authorization": _bearer()},
            )
            guide_status, _guide_headers, guide = _request(
                port, "GET", "/api/v1", auth=False
            )

        assert status == 404
        assert guide_status == 200
        assert b"settings" not in guide.lower()

    def test_the_post_is_same_origin_checked(self, tmp_path: Path) -> None:
        _write_config(tmp_path)
        fingerprint = load_settings(tmp_path).fingerprint
        before = (tmp_path / "config.yaml").read_bytes()

        with _server(tmp_path) as port:
            status, _headers, _body = _request(
                port,
                "POST",
                "/settings",
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    # Another origin stands in for a cross-site form, which is
                    # the CSRF case Basic auth alone does not stop.
                    "Origin": "http://evil.example",
                },
                body=f"fingerprint={fingerprint}&poll_interval_seconds=60".encode(),
            )

        assert status == 403
        assert (tmp_path / "config.yaml").read_bytes() == before


class TestAgentApiSection:
    """The Agent API group that holds the token field and its two URLs.

    The URLs are the only part of the page that depends on how the daemon is
    reached, and the rows must vanish when the running daemon has no token
    (its /api/v1 answers 404 then), so both rules are pinned here.
    """

    def test_the_urls_are_the_address_the_page_was_reached_at(
        self, tmp_path: Path
    ) -> None:
        _write_config(tmp_path, _CONFIG_WITH_TOKEN)

        with _server(tmp_path) as port:
            status, _headers, text = _get(port)

        assert status == 200
        assert "Lets an agent outside Symphony create tickets" in text
        assert f'value="http://127.0.0.1:{port}/api/v1"' in text
        assert f'value="http://127.0.0.1:{port}/api/v1/mcp"' in text
        assert "<code>Authorization: Bearer &lt;token&gt;</code>" in text
        assert "Point the agent here first. It needs no token." in text
        assert "Streamable HTTP. Send the token in the same header." in text
        assert 'data-copy-input="setting-api-guide"' in text
        assert 'data-copy-input="setting-api-mcp"' in text
        # The token is still the form's own secret input, moved into the new
        # section: a save must submit exactly what it submitted before.
        assert text.index('name="webui.api_token"') > text.index(
            '<span class="page-sub">Agent API</span>'
        )

    def test_a_proxy_scheme_and_the_public_url_are_honoured(
        self, tmp_path: Path
    ) -> None:
        _write_config(tmp_path, _CONFIG_WITH_TOKEN)

        with _server(tmp_path) as port:
            _status, _headers, body = _request(
                port, "GET", "/settings", headers={"X-Forwarded-Proto": "https"}
            )
        assert f'value="https://127.0.0.1:{port}/api/v1"' in body.decode()

        with _server(tmp_path, public_url="https://symphony.example/") as port:
            _status, _headers, text = _get(port)
        # The configured URL wins over the request's own Host, and its trailing
        # slash must not double the one before the path.
        assert 'value="https://symphony.example/api/v1"' in text
        assert 'value="https://symphony.example/api/v1/mcp"' in text

    def test_without_a_token_the_section_is_the_field_and_one_note(
        self, tmp_path: Path
    ) -> None:
        _write_config(tmp_path)

        with _server(tmp_path, api_token=None) as port:
            status, _headers, text = _get(port)

        assert status == 200
        assert 'name="webui.api_token"' in text
        assert "Set a token to turn on the API." in text
        assert "Lets an agent outside Symphony" not in text
        assert "API guide" not in text
        assert "MCP server" not in text

    def test_a_reference_token_keeps_its_read_only_rendering(
        self, tmp_path: Path
    ) -> None:
        _write_config(
            tmp_path, _CONFIG_WITH_TOKEN.replace("agent-token-123", "${AGENT_TOKEN}")
        )

        with _server(tmp_path) as port:
            _status, _headers, text = _get(port)

        assert 'name="webui.api_token"' not in text
        assert "<code>AGENT_TOKEN</code>" in text
        assert "Set from environment variable" in text

    def test_the_token_still_saves(self, tmp_path: Path) -> None:
        _write_config(tmp_path)
        fingerprint = load_settings(tmp_path).fingerprint

        with _server(tmp_path, api_token=None) as port:
            status, _headers, _body = _post(
                port,
                "/settings",
                {"fingerprint": fingerprint, "webui.api_token": "agent-token-999"},
            )

        assert status == 303
        assert "api_token: agent-token-999" in (tmp_path / "config.yaml").read_text()
