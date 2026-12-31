"""Tests for the Sentry issue alert webhook creating built-in tickets.

The server runs for real on an ephemeral port, so these cover the dispatch
exemption alongside the view's signature check and ticket creation.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest

from symphony_linear.config import AppConfig
from symphony_linear.local_tracker import STATE_DRAFT, STATE_IN_PROGRESS, LocalTracker
from symphony_linear.state import load_state
from symphony_linear.webui.server import WebUIServer
from tests.test_webui_server import _origin, _request

_SECRET = "sentry-secret"
_PROJECT_ID = 12345
_REPO = "acme/widgets"


def _sentry_config(start: bool = False) -> dict[str, object]:
    return {
        "client_secret": _SECRET,
        "start": start,
        "projects": {_PROJECT_ID: _REPO},
    }


def _config(
    *,
    sentry: dict[str, object] | None = None,
    anthropic_api_key: str | None = None,
) -> AppConfig:
    block: dict[str, object] = {"port": 8080, "password": "secret"}
    if sentry is not None:
        block["sentry"] = sentry
    if anthropic_api_key is not None:
        block["anthropic_api_key"] = anthropic_api_key
    return AppConfig.model_validate({"webui": block})


@contextmanager
def _server(
    tmp_path: Path,
    *,
    sentry: dict[str, object] | None,
    anthropic_api_key: str | None = None,
) -> Iterator[tuple[int, LocalTracker, Mock]]:
    tracker = LocalTracker(tmp_path)
    state = load_state(tmp_path)
    wake = Mock()
    server = WebUIServer(
        store=tracker.store,
        state=state,
        config=_config(sentry=sentry, anthropic_api_key=anthropic_api_key),
        on_wake=wake,
        port=0,
    )
    server.start()
    try:
        port = server.bound_port
        assert port is not None
        yield port, tracker, wake
    finally:
        server.stop()


def _frames(count: int = 35) -> list[dict[str, object]]:
    return [
        {
            "filename": f"app/frame{index}.py",
            "function": f"function_{index}",
            "lineno": index + 1,
            "context_line": f'raise RuntimeError("boom {index}")',
            "in_app": index == count - 1,
        }
        for index in range(count)
    ]


def _payload(
    *,
    project: int | str = _PROJECT_ID,
    title: str = "TypeError: Cannot read properties of undefined",
    frames: list[dict[str, object]] | None = None,
    exceptions: list[dict[str, object]] | None = None,
    web_url: str = "https://sentry.example.com/organizations/acme/issues/42/",
) -> dict[str, object]:
    if exceptions is None:
        exceptions = [
            {
                "type": "TypeError",
                "value": "Cannot read properties of undefined",
                "stacktrace": {"frames": frames or _frames()},
            }
        ]
    return {
        "action": "triggered",
        "resource": "event_alert",
        "data": {
            "triggered_rule": "The rule 'Notify on errors' was triggered",
            "event": {
                "title": title,
                "web_url": web_url,
                "project": project,
                "level": "error",
                "culprit": "app/checkout.py in submit",
                "tags": [
                    ["environment", "production"],
                    ["release", "checkout@1.2.3"],
                ],
                "exception": {"values": exceptions},
            },
        },
    }


def _signature(body: bytes, secret: str = _SECRET) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _post_hook(
    port: int,
    payload: dict[str, object] | bytes,
    *,
    signature: str | None = None,
    resource: str | None = "event_alert",
) -> tuple[int, dict[str, str], bytes]:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    headers = {
        "Content-Type": "application/json",
        "Sentry-Hook-Signature": (
            signature if signature is not None else _signature(body)
        ),
    }
    if resource is not None:
        headers["Sentry-Hook-Resource"] = resource
    return _request(
        port, "POST", "/hooks/sentry", auth=False, headers=headers, body=body
    )


class TestSentryHook:
    @pytest.mark.parametrize("project", [_PROJECT_ID, str(_PROJECT_ID)])
    def test_a_signed_event_alert_creates_a_draft_with_the_trace(
        self, tmp_path: Path, project: int | str
    ) -> None:
        with _server(tmp_path, sentry=_sentry_config()) as (port, tracker, wake):
            status, _headers, body = _post_hook(port, _payload(project=project))
            payload = json.loads(body)
            stored = tracker.store.get(payload["id"])
            tickets = tracker.store.list_tickets()

        assert status == 201
        assert payload["state"] == STATE_DRAFT
        assert len(tickets) == 1
        assert stored is not None
        assert stored.title == "TypeError: Cannot read properties of undefined"
        assert stored.new_project_url == _REPO
        assert stored.state == STATE_DRAFT
        description = stored.description
        assert "https://sentry.example.com/organizations/acme/issues/42/" in description
        assert "The rule 'Notify on errors' was triggered" in description
        assert "error" in description
        assert "app/checkout.py in submit" in description
        assert "production" in description
        assert "checkout@1.2.3" in description
        assert "TypeError" in description
        assert "Cannot read properties of undefined" in description
        assert "```text\n" in description
        assert "app/frame34.py:35 in function_34 [in_app]" in description
        assert '    raise RuntimeError("boom 34")' in description
        # Only the innermost 30 frames are kept.
        assert "app/frame0.py:1" not in description
        wake.assert_not_called()

    def test_a_bad_or_missing_signature_creates_nothing(self, tmp_path: Path) -> None:
        payload = _payload()
        body = json.dumps(payload).encode()
        with _server(tmp_path, sentry=_sentry_config()) as (port, tracker, _wake):
            wrong = _post_hook(port, payload, signature="0" * 64)
            missing_status, missing_headers, _body = _request(
                port,
                "POST",
                "/hooks/sentry",
                auth=False,
                headers={
                    "Content-Type": "application/json",
                    "Sentry-Hook-Resource": "event_alert",
                },
                body=body,
            )
            tickets = tracker.store.list_tickets()

        assert wrong[0] == 401
        assert missing_status == 401
        assert "WWW-Authenticate" not in missing_headers
        assert tickets == []

    @pytest.mark.parametrize("resource", ["installation", "issue", None])
    def test_a_non_event_alert_resource_is_ignored(
        self, tmp_path: Path, resource: str | None
    ) -> None:
        with _server(tmp_path, sentry=_sentry_config()) as (port, tracker, _wake):
            status, _headers, _body = _post_hook(port, _payload(), resource=resource)
            tickets = tracker.store.list_tickets()

        assert status == 200
        assert tickets == []

    def test_an_unmapped_project_is_ignored(self, tmp_path: Path) -> None:
        with _server(tmp_path, sentry=_sentry_config()) as (port, tracker, _wake):
            status, _headers, _body = _post_hook(port, _payload(project=999))
            tickets = tracker.store.list_tickets()

        assert status == 200
        assert tickets == []

    @pytest.mark.parametrize("project", ["²", "1" * 21])
    def test_an_unusable_project_id_is_a_400(
        self, tmp_path: Path, project: str
    ) -> None:
        with _server(tmp_path, sentry=_sentry_config()) as (port, tracker, _wake):
            status, _headers, _body = _post_hook(port, _payload(project=project))
            tickets = tracker.store.list_tickets()

        assert status == 400
        assert tickets == []

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param(b"not json", id="not-json"),
            pytest.param(b"\xff\xfe", id="non-utf-8"),
            pytest.param(b"[" * 5000 + b"]" * 5000, id="deeply-nested"),
            pytest.param(
                json.dumps(_payload(title="bad \ud800 title")).encode(),
                id="lone-surrogate-title",
            ),
            pytest.param(
                json.dumps(
                    _payload(web_url="https://sentry.example.com/\ud800")
                ).encode(),
                id="lone-surrogate-url",
            ),
            pytest.param(b"{}", id="no-data"),
            pytest.param(json.dumps({"data": {}}).encode(), id="no-event"),
        ],
    )
    def test_a_malformed_payload_is_a_400(self, tmp_path: Path, body: bytes) -> None:
        with _server(tmp_path, sentry=_sentry_config()) as (port, tracker, _wake):
            status, _headers, _response = _post_hook(port, body)
            tickets = tracker.store.list_tickets()

        assert status == 400
        assert tickets == []

    def test_a_title_only_alert_is_a_400_even_when_started(
        self, tmp_path: Path
    ) -> None:
        payload = {
            "action": "triggered",
            "data": {
                "event": {"title": "Only a title", "project": _PROJECT_ID},
            },
        }
        with _server(tmp_path, sentry=_sentry_config(start=True)) as (
            port,
            tracker,
            wake,
        ):
            status, _headers, _body = _post_hook(port, payload)
            tickets = tracker.store.list_tickets()

        assert status == 400
        assert tickets == []
        wake.assert_not_called()

    def test_an_oversized_payload_renders_a_bounded_description(
        self, tmp_path: Path
    ) -> None:
        exceptions = [
            {
                "type": f"Exception{index}",
                "value": "v" * 1000,
                "stacktrace": {
                    "frames": [
                        {
                            "filename": "f" * 800,
                            "function": f"function_{frame}",
                            "lineno": frame,
                            "context_line": "c" * 800,
                            "in_app": frame == 34,
                        }
                        for frame in range(35)
                    ]
                },
            }
            for index in range(6)
        ]
        with _server(tmp_path, sentry=_sentry_config()) as (port, tracker, _wake):
            status, _headers, body = _post_hook(
                port,
                _payload(title="T" * 1000 + "\nsecond line", exceptions=exceptions),
            )
            stored = tracker.store.get(json.loads(body)["id"])

        assert status == 201
        assert stored is not None
        assert stored.title == "T" * 199 + "…"
        assert "Exception0" not in stored.description
        assert "Exception5" in stored.description
        assert "v" * 301 not in stored.description
        assert "f" * 301 not in stored.description
        assert "c" * 301 not in stored.description
        assert ":34 in function_34 [in_app]" in stored.description
        assert len(stored.description) < 100_000

    def test_a_fence_in_the_payload_cannot_close_the_trace_block(
        self, tmp_path: Path
    ) -> None:
        frames = [
            {
                "filename": "app/x.py",
                "function": "run",
                "lineno": 7,
                "context_line": "````",
                "in_app": True,
            }
        ]
        with _server(tmp_path, sentry=_sentry_config()) as (port, tracker, _wake):
            status, _headers, response = _post_hook(port, _payload(frames=frames))
            stored = tracker.store.get(json.loads(response)["id"])

        assert status == 201
        assert stored is not None
        assert "`````text\n" in stored.description
        assert "````\n`````" in stored.description

    def test_start_true_creates_a_started_ticket(self, tmp_path: Path) -> None:
        with _server(tmp_path, sentry=_sentry_config(start=True)) as (
            port,
            tracker,
            wake,
        ):
            status, _headers, body = _post_hook(port, _payload())
            stored = tracker.store.get(json.loads(body)["id"])
            repos = [entry.url for entry in tracker.store.list_repos()]

        assert status == 201
        assert stored is not None
        assert stored.state == STATE_IN_PROGRESS
        assert stored.title == "TypeError: Cannot read properties of undefined"
        assert _REPO in repos
        wake.assert_called_once()

    def test_the_sentry_title_is_kept_with_automatic_titles_on(
        self, tmp_path: Path
    ) -> None:
        with _server(
            tmp_path, sentry=_sentry_config(), anthropic_api_key="test-key"
        ) as (port, tracker, _wake):
            status, _headers, body = _post_hook(port, _payload())
            stored = tracker.store.get(json.loads(body)["id"])

        assert status == 201
        assert stored is not None
        assert stored.title == "TypeError: Cannot read properties of undefined"

    def test_the_route_is_absent_without_config(self, tmp_path: Path) -> None:
        with _server(tmp_path, sentry=None) as (port, tracker, _wake):
            unauthenticated, headers, _body = _request(
                port,
                "POST",
                "/hooks/sentry",
                auth=False,
                headers={"Content-Type": "application/json"},
                body=b"{}",
            )
            authenticated, _headers, _body = _request(
                port,
                "POST",
                "/hooks/sentry",
                headers={"Origin": _origin(port)},
                body=b"{}",
            )
            tickets = tracker.store.list_tickets()

        assert unauthenticated == 401
        assert headers["WWW-Authenticate"].startswith("Basic")
        assert authenticated == 404
        assert tickets == []

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            pytest.param("GET", "/hooks/sentry", id="wrong-method"),
            pytest.param("POST", "/hooks/sentry/", id="trailing-slash"),
            pytest.param("POST", "/%68ooks/sentry", id="percent-encoded"),
        ],
    )
    def test_only_a_post_to_the_exact_path_is_exempt(
        self, tmp_path: Path, method: str, path: str
    ) -> None:
        with _server(tmp_path, sentry=_sentry_config()) as (port, _t, _wake):
            status, headers, _body = _request(
                port, method, path, auth=False, body=b"{}"
            )

        assert status == 401
        assert headers["WWW-Authenticate"].startswith("Basic")

    def test_other_routes_still_need_basic_auth(self, tmp_path: Path) -> None:
        with _server(tmp_path, sentry=_sentry_config()) as (port, _t, _wake):
            unauthenticated, headers, _body = _request(port, "GET", "/", auth=False)
            authenticated, _headers, _body = _request(port, "GET", "/")

        assert unauthenticated == 401
        assert headers["WWW-Authenticate"].startswith("Basic")
        assert authenticated == 200
