"""Tests for the bearer-authenticated /api/v1 agent API.

The server runs for real on an ephemeral port, like the other web UI tests.
The point of these tests is the contract an external agent relies on: the
guide covers every route, the error shape and hints, the state rules the
endpoints reuse from the browser UI, and the mutation side effects (repository
list, wake callback, no state change on a comment).
"""

from __future__ import annotations

import json
import logging
import re
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import Mock
from urllib.parse import urlencode, urlsplit

import httpx
import pytest

from symphony_linear.config import AppConfig
from symphony_linear.db import DATABASE_FILE_NAME, WorkspaceDatabase, database_path
from symphony_linear.local_tracker import (
    MAX_UPLOAD_BYTES,
    STATE_DRAFT,
    STATE_IN_PROGRESS,
    STATE_NEEDS_INPUT,
    STATE_PARKED,
    STATE_QA,
    TARGET_REPLY,
    LocalTicketStore,
    LocalTracker,
)
from symphony_linear.state import StateManager, TicketStatus, load_state
from symphony_linear.webui import agent_api, summary
from symphony_linear.webui.routes import ROUTES
from symphony_linear.webui.server import WebUIServer
from symphony_linear.webui.uploads import UploadShort, UploadStorageFailed
from tests.test_webui_server import (
    _origin,
    _raw_request,
    _request,
    _state_entry,
    _write_ticket,
)
from tests.test_webui_speech import _FakeStream

_TOKEN = "agent-token-123"
_PASSWORD = "secret"
_BOTH_KEYS = {"anthropic_api_key": "sk-ant-test", "soniox_api_key": "soniox-test"}

_GUIDE_PATH = Path(agent_api.__file__).resolve().parent / "agent_api.md"

#: A route pattern's one path parameter, for turning the compiled pattern back
#: into the placeholder form the guide uses.
_PATH_PARAM = re.compile(r"\(\?P<(\w+)>\[\^/\]\+\)")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _config(
    *,
    api_token: str | None = _TOKEN,
    models: dict[str, str] | None = None,
    anthropic_api_key: str | None = None,
    soniox_api_key: str | None = None,
) -> AppConfig:
    block: dict[str, object] = {
        "port": 8080,
        "password": _PASSWORD,
    }
    if api_token is not None:
        block["api_token"] = api_token
    if anthropic_api_key is not None:
        block["anthropic_api_key"] = anthropic_api_key
    if soniox_api_key is not None:
        block["soniox_api_key"] = soniox_api_key
    return AppConfig.model_validate({"webui": block, "models": models or {}})


@contextmanager
def _server(
    tmp_path: Path,
    *,
    api_token: str | None = _TOKEN,
    models: dict[str, str] | None = None,
    anthropic_api_key: str | None = None,
    soniox_api_key: str | None = None,
) -> Iterator[tuple[int, LocalTracker, StateManager, Mock]]:
    tracker = LocalTracker(tmp_path)
    state = load_state(tmp_path)
    wake = Mock()
    server = WebUIServer(
        store=tracker.store,
        state=state,
        config=_config(
            api_token=api_token,
            models=models,
            anthropic_api_key=anthropic_api_key,
            soniox_api_key=soniox_api_key,
        ),
        on_wake=wake,
        port=0,
    )
    server.start()
    try:
        port = server.bound_port
        assert port is not None
        yield port, tracker, state, wake
    finally:
        server.stop()


def _call(
    port: int,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    token: str | None = _TOKEN,
) -> tuple[int, dict[str, Any], dict[str, str]]:
    """Make one API request and decode its JSON (if any) response."""
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    body: bytes | None = None
    if payload is not None:
        body = json.dumps(payload).encode()
    elif method in ("POST", "PATCH"):
        body = b"{}"
    status, response_headers, raw = _request(
        port, method, path, auth=False, headers=headers, body=body
    )
    decoded = json.loads(raw) if raw else {}
    assert isinstance(decoded, dict)
    return status, decoded, response_headers


def _ticket(store: LocalTicketStore, *, state: str = STATE_NEEDS_INPUT) -> str:
    ticket = store.create_draft(
        title="A ticket",
        description="Do the thing.",
        repo="acme/widgets",
    )
    if state != STATE_DRAFT:
        store.set_state(ticket.id, state)
    return ticket.id


def _upload(
    port: int,
    ticket_id: str,
    data: bytes,
    *,
    name: str,
) -> tuple[int, dict[str, Any], dict[str, str]]:
    """POST one raw file body and decode the JSON response."""
    status, headers, body = _request(
        port,
        "POST",
        f"/api/v1/tickets/{ticket_id}/files?{urlencode({'name': name})}",
        auth=False,
        headers={
            "Authorization": f"Bearer {_TOKEN}",
            "Content-Type": "application/octet-stream",
        },
        body=data,
    )
    return status, (json.loads(body) if body else {}), headers


def _download(port: int, url: str) -> tuple[int, dict[str, str], bytes]:
    return _request(
        port,
        "GET",
        url,
        auth=False,
        headers={"Authorization": f"Bearer {_TOKEN}"},
    )


def _reply_ticket(tracker: LocalTracker) -> tuple[str, str]:
    """Create a Needs Input ticket with one agent reply, and return both ids."""
    ticket = tracker.store.create_started_draft(title="A ticket", description="Body")
    tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
    comment = tracker.post_comment(ticket.id, "I fixed the widget.", "final")
    return ticket.id, comment.id


def _fake_clips(
    monkeypatch: pytest.MonkeyPatch, chunks: bytes = b"mp3-bytes"
) -> list[str]:
    """Replace the clip core's two upstream calls and record what it asked for."""
    calls: list[str] = []

    def fake_script(reply: str, *, api_key: str, base_url: str | None = None) -> str:
        calls.append("script")
        return "A spoken script."

    def fake_stream(
        text: str, *, api_key: str, voice: str, speed: float, region: str = "us"
    ) -> _FakeStream:
        calls.append("stream")
        return _FakeStream([chunks])

    monkeypatch.setattr("symphony_linear.webui.summary.script_for_reply", fake_script)
    monkeypatch.setattr("symphony_linear.webui.clips.stream_speech", fake_stream)
    return calls


# ---------------------------------------------------------------------------
# The guide
# ---------------------------------------------------------------------------


class TestGuide:
    def test_every_api_route_is_mentioned_in_the_guide(self) -> None:
        text = _GUIDE_PATH.read_text(encoding="utf-8")
        documented: list[str] = []
        for route in ROUTES:
            pattern = route.pattern.pattern
            if "/api/v1" not in pattern:
                continue
            path = _PATH_PARAM.sub(r"{\1}", pattern.strip("^$"))
            documented.append(f"{route.method} {path}")

        assert documented
        for entry in documented:
            assert entry in text, f"{entry!r} is missing from agent_api.md"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class TestErrors:
    def test_an_unknown_api_path_gets_a_json_hint(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, _t, _s, _wake):
            status, payload, _headers = _call(port, "GET", "/api/v1/nope")

        assert status == 404
        assert set(payload) == {"error", "hint"}
        assert "GET /api/v1" in payload["hint"]

    def test_a_wrong_method_gets_a_json_405_with_allow(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, _t, _s, _wake):
            status, payload, headers = _call(port, "PUT", "/api/v1/tickets")

        assert status == 405
        assert "GET" in headers["Allow"]
        assert "POST" in headers["Allow"]
        assert "hint" in payload

    def test_a_body_over_the_cap_gets_a_json_413(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, _t, _s, _wake):
            status, headers, body = _request(
                port,
                "POST",
                "/api/v1/tickets",
                auth=False,
                headers={"Authorization": f"Bearer {_TOKEN}"},
                body=b"x" * (1024 * 1024 + 1),
            )

        assert status == 413
        assert headers["Content-Type"] == "application/json; charset=utf-8"
        assert set(json.loads(body)) == {"error", "hint"}

    def test_an_unknown_ticket_gets_a_json_404(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, _t, _s, _wake):
            status, payload, _headers = _call(port, "GET", "/api/v1/tickets/SYM-99")

        assert status == 404
        assert "GET /api/v1/tickets" in payload["hint"]


# ---------------------------------------------------------------------------
# Listing and detail
# ---------------------------------------------------------------------------


class TestTicketsRead:
    def test_list_filters_by_state_and_is_newest_first(self, tmp_path: Path) -> None:
        _write_ticket(
            tmp_path,
            "SYM-1",
            state=STATE_NEEDS_INPUT,
            updated_at="2026-11-20T10:00:00+00:00",
        )
        _write_ticket(
            tmp_path,
            "SYM-2",
            state=STATE_NEEDS_INPUT,
            repo="acme/widgets",
            updated_at="2026-11-20T11:00:00+00:00",
        )
        _write_ticket(
            tmp_path,
            "SYM-3",
            state=STATE_IN_PROGRESS,
            updated_at="2026-11-20T12:00:00+00:00",
        )

        with _server(tmp_path) as (port, _t, _s, _wake):
            status, payload, _headers = _call(
                port, "GET", "/api/v1/tickets?state=Needs%20Input"
            )

        assert status == 200
        assert [ticket["id"] for ticket in payload["tickets"]] == ["SYM-2", "SYM-1"]
        assert payload["tickets"][0]["allowed_actions"] == [
            "qa",
            "done",
            "park",
            "reply",
        ]
        # Both names carry the repository on a summary too.
        assert payload["tickets"][0]["repo_url"] == "acme/widgets"
        assert payload["tickets"][0]["repo"] == "acme/widgets"

    def test_list_accepts_the_parked_state_filter(self, tmp_path: Path) -> None:
        _write_ticket(tmp_path, "SYM-1", state=STATE_PARKED)
        _write_ticket(tmp_path, "SYM-2", state=STATE_PARKED)
        _write_ticket(tmp_path, "SYM-3", state=STATE_NEEDS_INPUT)

        with _server(tmp_path) as (port, _t, _s, _wake):
            status, payload, _headers = _call(
                port, "GET", "/api/v1/tickets?state=Parked"
            )

        assert status == 200
        assert [ticket["id"] for ticket in payload["tickets"]] == ["SYM-1", "SYM-2"]
        assert payload["tickets"][0]["allowed_actions"] == ["reopen"]

    def test_list_q_restricts_to_matching_tickets(self, tmp_path: Path) -> None:
        _write_ticket(
            tmp_path,
            "SYM-1",
            state=STATE_NEEDS_INPUT,
            title="Fix importer",
            updated_at="2026-11-20T10:00:00+00:00",
        )
        _write_ticket(
            tmp_path,
            "SYM-2",
            state=STATE_IN_PROGRESS,
            title="A job",
            description="Add a dry-run importer flag.",
            updated_at="2026-11-20T12:00:00+00:00",
        )
        _write_ticket(
            tmp_path,
            "SYM-3",
            state=STATE_NEEDS_INPUT,
            title="Unrelated",
            description="Something else.",
            updated_at="2026-11-20T11:00:00+00:00",
        )

        with _server(tmp_path) as (port, _t, _s, _wake):
            status, payload, _headers = _call(port, "GET", "/api/v1/tickets?q=importer")
            _status, combined, _headers = _call(
                port, "GET", "/api/v1/tickets?q=importer&state=Needs%20Input"
            )
            _status, blank, _headers = _call(port, "GET", "/api/v1/tickets?q=")

        # Search restricts the list without changing its newest-first order.
        assert status == 200
        assert [ticket["id"] for ticket in payload["tickets"]] == ["SYM-2", "SYM-1"]
        # No excerpt is exposed, only the usual summary, even for a search hit.
        assert "excerpt" not in payload["tickets"][0]
        assert "matches" not in payload["tickets"][0]
        # q combines with the other filters instead of replacing them.
        assert [ticket["id"] for ticket in combined["tickets"]] == ["SYM-1"]
        # A blank q means no search filter, so every ticket is listed.
        assert [ticket["id"] for ticket in blank["tickets"]] == [
            "SYM-2",
            "SYM-3",
            "SYM-1",
        ]

    def test_list_filters_strictly_by_updated_since(self, tmp_path: Path) -> None:
        update = "2026-11-20T10:00:00+00:00"
        _write_ticket(
            tmp_path,
            "SYM-1",
            state=STATE_NEEDS_INPUT,
            updated_at="2026-11-20T10:00:00+00:00",
        )
        _write_ticket(
            tmp_path,
            "SYM-2",
            state=STATE_IN_PROGRESS,
            updated_at="2026-11-20T12:00:00+00:00",
        )

        with _server(tmp_path) as (port, _t, _s, _wake):
            status, payload, _headers = _call(
                port,
                "GET",
                f"/api/v1/tickets?updated_since={update.replace('+', '%2B')}",
            )

        assert status == 200
        assert [ticket["id"] for ticket in payload["tickets"]] == ["SYM-2"]

    def test_unknown_state_and_bad_timestamp_are_400s(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, _t, _s, _wake):
            bad_state = _call(port, "GET", "/api/v1/tickets?state=Nope")
            bad_time = _call(port, "GET", "/api/v1/tickets?updated_since=yesterday")

        assert bad_state[0] == 400
        assert "Needs Input" in bad_state[1]["hint"]
        assert bad_time[0] == 400
        assert "ISO-8601" in bad_time[1]["hint"]

    def test_detail_carries_comments_and_read_only_agent_status(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, state, _wake):
            ticket_id = _ticket(tracker.store)
            tracker.post_comment(ticket_id, "All done.\n", "final")
            tracker.store.add_human_comment(ticket_id, "Thanks.")
            state.upsert(_state_entry(ticket_id, status=TicketStatus.working))

            status, payload, _headers = _call(
                port, "GET", f"/api/v1/tickets/{ticket_id}"
            )

        assert status == 200
        assert payload["description"] == "Do the thing."
        assert payload["agent_status"] == "working"
        assert [comment["author"] for comment in payload["comments"]] == [
            "agent",
            "human",
        ]
        assert payload["comments"][0]["body"].endswith("*")
        assert [comment["kind"] for comment in payload["comments"]] == [
            "final",
            None,
        ]
        # A GET must not advance the seen marker or otherwise write.
        assert state.tickets[0].status == TicketStatus.working

    def test_comment_kind_parses_the_model_and_token_footer(
        self, tmp_path: Path
    ) -> None:
        kind = "context: 1,234 tokens · model: anthropic/claude-x"
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store)
            tracker.post_comment(ticket_id, "Working.\n", kind)
            tracker.store.add_human_comment(ticket_id, "Thanks.")

            status, payload, _headers = _call(
                port, "GET", f"/api/v1/tickets/{ticket_id}"
            )

        assert status == 200
        assert payload["comments"][0]["kind"] == kind
        assert payload["comments"][0]["body"].endswith("*Symphony · " + kind + "*")
        assert payload["comments"][1]["kind"] is None

    def test_detail_carries_the_questions_of_an_agent_reply(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store)
            tracker.post_comment(
                ticket_id,
                "Two choices and a name.\n\n"
                "> [!QUESTION] Which storage should the cache use?\n"
                "> - **Redis (recommended)**: survives a restart.\n"
                "> - In-memory\n"
                "\n"
                "> [!QUESTION] Which should I remove?\n"
                "> - [ ] The retry loop\n"
                "> - [ ] The cron shim\n"
                "\n"
                "> [!QUESTION] What should the new service be called?\n",
                "final",
            )
            # A notice may quote a callout, but the ticket page renders it as a
            # quote, so the API must not advertise it as a question.
            tracker.post_comment(
                ticket_id,
                "Setup failed.\n\n> [!QUESTION] Retry?\n> - yes\n",
                "error",
            )
            tracker.store.add_human_comment(ticket_id, "Thanks.")

            status, payload, _headers = _call(
                port, "GET", f"/api/v1/tickets/{ticket_id}"
            )

        assert status == 200
        assert payload["comments"][0]["questions"] == [
            {
                "kind": "choose-one",
                "question": "Which storage should the cache use?",
                "options": [
                    {
                        "label": "Redis",
                        "detail": "survives a restart.",
                        "recommended": True,
                    },
                    {"label": "In-memory", "detail": "", "recommended": False},
                ],
            },
            {
                "kind": "choose-many",
                "question": "Which should I remove?",
                "options": [
                    {
                        "label": "The retry loop",
                        "detail": "",
                        "recommended": False,
                    },
                    {"label": "The cron shim", "detail": "", "recommended": False},
                ],
            },
            {
                "kind": "free-text",
                "question": "What should the new service be called?",
                "options": [],
            },
        ]
        assert payload["comments"][1]["questions"] == []
        assert payload["comments"][2]["questions"] == []

    def test_comments_carry_stored_summaries_for_agent_replies_only(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = tracker.store.create_started_draft(title="T", description="B")
            reply = tracker.post_comment(ticket.id, "I fixed it.", "final")
            tracker.post_comment(ticket.id, "Older reply.", "final")
            notice = tracker.post_comment(ticket.id, "Cloned.", "workspace")
            tracker.store.add_human_comment(ticket.id, "Thanks.")
            for comment_id in (reply.id, notice.id):
                tracker.store.set_comment_summary(ticket.id, comment_id, "Line")
                tracker.store.get_or_generate_spoken_summary(
                    ticket.id, comment_id, lambda _: "Script"
                )
            status, payload, _headers = _call(
                port, "GET", f"/api/v1/tickets/{ticket.id}"
            )

        assert status == 200
        assert [
            (comment["summary"], comment["spoken_summary"])
            for comment in payload["comments"]
        ] == [("Line", "Script"), (None, None), (None, None), (None, None)]

    def test_a_human_comment_with_footer_like_text_gets_no_questions(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store)
            tracker.store.add_human_comment(
                ticket_id,
                "> [!QUESTION] Which?\n> - a\n\n*Symphony · final*",
            )

            status, payload, _headers = _call(
                port, "GET", f"/api/v1/tickets/{ticket_id}"
            )

        assert status == 200
        # The stored kind, not the footer text, decides this: a human can type
        # a footer, and the ticket page shows that comment without cards.
        assert payload["comments"][0]["questions"] == []


# ---------------------------------------------------------------------------
# Creating and editing tickets
# ---------------------------------------------------------------------------


class TestTicketsWrite:
    def test_create_and_start_projectless_ticket(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, wake):
            created = _call(
                port,
                "POST",
                "/api/v1/tickets",
                {
                    "description": "Work with no repository.",
                    "title": "No project ticket",
                    "no_project": True,
                },
            )
            ticket_id = created[1]["id"]
            before_start = tracker.store.get(ticket_id)
            started = _call(port, "POST", f"/api/v1/tickets/{ticket_id}/start")
            after_start = tracker.store.get(ticket_id)
            repos = tracker.store.list_repos()

        assert created[0] == 201
        assert created[1]["no_project"] is True
        assert created[1]["repo_url"] == created[1]["repo"] == ""
        assert created[1]["allowed_actions"] == ["edit", "upload", "start", "delete"]
        assert before_start is not None and before_start.state == STATE_DRAFT
        assert started[0] == 200
        assert started[1]["state"] == STATE_IN_PROGRESS
        assert started[1]["no_project"] is True
        assert started[1]["repo_url"] == ""
        assert after_start is not None
        assert after_start.no_project is True
        assert after_start.project_id is None and after_start.new_project_url == ""
        assert repos == []
        wake.assert_called_once()

    def test_direct_start_with_no_project(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            created = _call(
                port,
                "POST",
                "/api/v1/tickets",
                {
                    "description": "Work with no repository.",
                    "title": "No project ticket",
                    "no_project": True,
                    "start": True,
                },
            )
            stored = tracker.store.get(created[1]["id"])

        assert created[0] == 201
        assert created[1]["state"] == STATE_IN_PROGRESS
        assert created[1]["allowed_actions"] == ["stop"]
        assert stored is not None
        assert stored.no_project is True
        assert stored.project_id is None and stored.new_project_url == ""
        assert tracker.store.list_repos() == []

    def test_incomplete_selection_is_distinct_from_no_project(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            created = _call(
                port,
                "POST",
                "/api/v1/tickets",
                {"description": "Work.", "title": "Incomplete"},
            )
            ticket_id = created[1]["id"]
            started = _call(port, "POST", f"/api/v1/tickets/{ticket_id}/start")
            stored = tracker.store.get(ticket_id)

        assert created[0] == 201
        assert created[1]["no_project"] is False
        assert created[1]["repo_url"] == ""
        assert created[1]["allowed_actions"] == ["edit", "upload", "delete"]
        assert started[0] == 400
        assert "project" in started[1]["error"].lower()
        assert stored is not None
        assert stored.state == STATE_DRAFT
        assert stored.no_project is False

    def test_patch_switches_between_no_project_and_a_repository(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = tracker.store.create_draft(
                title="T", description="Body", repo="acme/widgets"
            )
            conflict = _call(
                port,
                "PATCH",
                f"/api/v1/tickets/{ticket.id}",
                {"no_project": True},
            )
            projectless = _call(
                port,
                "PATCH",
                f"/api/v1/tickets/{ticket.id}",
                {"no_project": True, "repo_url": ""},
            )
            conflict_back = _call(
                port,
                "PATCH",
                f"/api/v1/tickets/{ticket.id}",
                {"repo_url": "acme/gadgets"},
            )
            project = _call(
                port,
                "PATCH",
                f"/api/v1/tickets/{ticket.id}",
                {"no_project": False, "repo_url": "acme/gadgets"},
            )

        assert conflict[0] == 400
        assert "No project" in conflict[1]["error"]
        assert projectless[0] == 200
        assert projectless[1]["no_project"] is True
        assert projectless[1]["repo_url"] == ""
        assert conflict_back[0] == 400
        assert project[0] == 200
        assert project[1]["no_project"] is False
        assert project[1]["repo_url"] == "acme/gadgets"

    def test_projectless_tickets_do_not_advertise_or_allow_qa(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = tracker.store.create_started_draft(
                title="No project", description="Body", no_project=True
            )
            tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
            detail = _call(port, "GET", f"/api/v1/tickets/{ticket.id}")
            refused = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket.id}/actions",
                {"action": "qa"},
            )
            stored = tracker.store.get(ticket.id)

        assert detail[0] == 200
        assert detail[1]["allowed_actions"] == ["done", "park", "reply"]
        assert "qa" not in detail[1]["allowed_actions"]
        assert refused[0] == 409
        assert "qa" not in refused[1]["hint"]
        assert stored is not None
        assert stored.state == STATE_NEEDS_INPUT

    @pytest.mark.parametrize("value", ["yes", 1, None])
    def test_no_project_must_be_a_boolean(self, tmp_path: Path, value: Any) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            status, payload, _headers = _call(
                port,
                "POST",
                "/api/v1/tickets",
                {"description": "Body", "title": "T", "no_project": value},
            )
            tickets = tracker.store.list_tickets()

        assert status == 400
        assert payload["error"] == "'no_project' is not valid."
        assert tickets == []

    def test_a_repo_named_like_a_marker_is_still_a_project(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            created = _call(
                port,
                "POST",
                "/api/v1/tickets",
                {
                    "description": "Body",
                    "title": "T",
                    "repo_url": "__no_project__",
                },
            )
            stored = tracker.store.get(created[1]["id"])

        assert created[0] == 201
        assert created[1]["repo_url"] == "__no_project__"
        assert created[1]["no_project"] is False
        assert stored is not None
        assert stored.new_project_url == "__no_project__"
        assert stored.no_project is False

    def test_patch_conflict_uses_the_store_state_not_a_stale_snapshot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = tracker.store.create_draft(
                title="T", description="Body", repo="acme/widgets"
            )
            stale = ticket.model_copy(update={"repo": "", "no_project": False})
            original_get = LocalTicketStore.get

            def stale_get(self: LocalTicketStore, ticket_id: str) -> Any:
                if ticket_id == ticket.id:
                    return stale
                return original_get(self, ticket_id)

            monkeypatch.setattr(LocalTicketStore, "get", stale_get)
            status, payload, _headers = _call(
                port,
                "PATCH",
                f"/api/v1/tickets/{ticket.id}",
                {"no_project": True},
            )
            stored = original_get(tracker.store, ticket.id)

        assert status == 400
        assert "No project" in payload["error"]
        assert stored is not None
        assert stored.new_project_url == "acme/widgets"
        assert stored.no_project is False

    def test_patch_state_error_after_a_stale_snapshot_is_409(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = tracker.store.create_draft(
                title="T", description="Body", repo="acme/widgets"
            )
            stale = ticket.model_copy()
            tracker.store.set_state(ticket.id, STATE_IN_PROGRESS)
            original_get = LocalTicketStore.get

            def stale_get(self: LocalTicketStore, ticket_id: str) -> Any:
                if ticket_id == ticket.id:
                    return stale
                return original_get(self, ticket_id)

            monkeypatch.setattr(LocalTicketStore, "get", stale_get)
            status, payload, _headers = _call(
                port,
                "PATCH",
                f"/api/v1/tickets/{ticket.id}",
                {"title": "Changed"},
            )
            stored = original_get(tracker.store, ticket.id)

        assert status == 409
        assert stored is not None
        assert stored.title == "T"

    def test_create_draft_then_patch_then_start(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, wake):
            created = _call(
                port,
                "POST",
                "/api/v1/tickets",
                {
                    "description": "Do the thing.",
                    "repo": "acme/widgets",
                    "title": "A title",
                },
            )
            ticket_id = created[1]["id"]
            # A Draft is not added to the managed repository list.
            assert tracker.store.list_repos() == []
            wake.assert_not_called()

            patched = _call(
                port,
                "PATCH",
                f"/api/v1/tickets/{ticket_id}",
                {"title": "Renamed", "description": "Do the other thing."},
            )
            started = _call(port, "POST", f"/api/v1/tickets/{ticket_id}/start")
            stored = tracker.store.get(ticket_id)
            repos = tracker.store.list_repos()

        assert created[0] == 201
        assert created[1]["state"] == STATE_DRAFT
        assert created[1]["allowed_actions"] == ["edit", "upload", "start", "delete"]
        assert patched[1]["title"] == "Renamed"
        assert patched[1]["description"] == "Do the other thing."
        assert started[0] == 200
        assert started[1]["state"] == STATE_IN_PROGRESS
        assert started[1]["allowed_actions"] == ["stop"]
        assert stored is not None and stored.state == STATE_IN_PROGRESS
        # Start reads the stored fields under the store lock, so the PATCH is
        # what the agent will see rather than an earlier snapshot.
        assert stored.title == "Renamed"
        assert stored.description == "Do the other thing."
        # Start adds the repository to the managed list, exactly like the
        # editor.
        assert [(entry.url, entry.name) for entry in repos] == [
            ("acme/widgets", "acme/widgets")
        ]
        wake.assert_called_once()

    def test_a_draft_url_for_an_archived_project_stays_pending_and_start_restores_it(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            project = tracker.store.resolve_project("acme/widgets", "Widgets")
            tracker.store.archive_project(project.id)
            created = _call(
                port,
                "POST",
                "/api/v1/tickets",
                {
                    "description": "Do the thing.",
                    "title": "A title",
                    "repo_url": "acme/widgets",
                },
            )
            ticket_id = created[1]["id"]
            before = tracker.store.get(ticket_id)
            started = _call(port, "POST", f"/api/v1/tickets/{ticket_id}/start")
            after = tracker.store.get(ticket_id)

        assert created[0] == 201
        assert created[1]["project_id"] is None
        assert before is not None
        assert before.project_id is None
        assert before.new_project_url == "acme/widgets"
        assert started[0] == 200
        assert after is not None and after.project_id == project.id
        restored = tracker.store.get_project(project.id)
        assert restored is not None and restored.archived is False

    def test_repo_url_is_accepted_as_the_repository_field(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            created = _call(
                port,
                "POST",
                "/api/v1/tickets",
                {
                    "description": "Do the thing.",
                    "repo_url": "acme/widgets",
                    "title": "A title",
                },
            )
            ticket_id = created[1]["id"]
            patched = _call(
                port,
                "PATCH",
                f"/api/v1/tickets/{ticket_id}",
                {"repo_url": "acme/gadgets"},
            )
            stored = tracker.store.get(ticket_id)

        assert created[0] == 201
        assert stored is not None and stored.new_project_url == "acme/gadgets"
        # Every ticket object returns both names with the same value while
        # repo is deprecated.
        assert created[1]["repo_url"] == created[1]["repo"] == "acme/widgets"
        assert patched[1]["repo_url"] == patched[1]["repo"] == "acme/gadgets"
        assert created[1]["project_id"] is None

    def test_repo_url_and_repo_must_agree(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            status, payload, _headers = _call(
                port,
                "POST",
                "/api/v1/tickets",
                {
                    "description": "Do the thing.",
                    "repo_url": "acme/widgets",
                    "repo": "acme/gadgets",
                },
            )
            tickets = tracker.store.list_tickets()

        assert status == 400
        assert "repo_url" in payload["hint"]
        assert tickets == []

    def test_create_ignores_a_title_when_automatic_titles_are_on(
        self, tmp_path: Path
    ) -> None:
        # A caller cannot tell that the editor has no title field, so it always
        # sends one; the stored title must stay empty for the automatic title.
        with _server(tmp_path, anthropic_api_key="test-key") as (
            port,
            tracker,
            _state,
            _wake,
        ):
            status, payload, _headers = _call(
                port,
                "POST",
                "/api/v1/tickets",
                {
                    "description": "Do the thing.",
                    "repo": "acme/widgets",
                    "title": "A title",
                },
            )
            stored = tracker.store.get(payload["id"])

        assert status == 201
        assert stored is not None
        assert stored.title == ""

    def test_patch_ignores_the_title_when_automatic_titles_are_on(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path, anthropic_api_key="test-key") as (
            port,
            tracker,
            _state,
            _wake,
        ):
            ticket = tracker.store.create_draft(
                title="A title",
                description="Do the thing.",
                repo="acme/widgets",
            )
            renamed = _call(
                port,
                "PATCH",
                f"/api/v1/tickets/{ticket.id}",
                {"title": "Renamed"},
            )
            cleared = _call(
                port,
                "PATCH",
                f"/api/v1/tickets/{ticket.id}",
                {"title": None},
            )
            stored = tracker.store.get(ticket.id)

        assert renamed[0] == 200
        assert cleared[0] == 200
        assert stored is not None
        assert stored.title == "A title"

    def test_start_is_offered_only_when_the_draft_would_start(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = tracker.store.create_draft(title="Has a title")
            before = _call(port, "GET", f"/api/v1/tickets/{ticket.id}")
            patched = _call(
                port,
                "PATCH",
                f"/api/v1/tickets/{ticket.id}",
                {"description": "Do the thing.", "repo": "acme/widgets"},
            )

        # Without a description or repository, Start would be refused, so it
        # is not advertised.
        assert before[1]["allowed_actions"] == ["edit", "upload", "delete"]
        assert patched[1]["allowed_actions"] == ["edit", "upload", "start", "delete"]

    def test_start_validates_the_stored_ticket_under_the_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = tracker.store.create_draft(
                title="A title",
                description="Do the thing.",
                repo="acme/widgets",
            )
            # The endpoint's read will see this complete snapshot, while the
            # store holds a Draft that lost its repository.
            snapshot = ticket.model_copy(update={"repo": "acme/widgets"})
            tracker.store.update_draft_fields(ticket.id, {"repo": ""})

            original_get = LocalTicketStore.get

            def stale_get(self: LocalTicketStore, ticket_id: str) -> Any:
                if ticket_id == ticket.id:
                    return snapshot
                return original_get(self, ticket_id)

            monkeypatch.setattr(LocalTicketStore, "get", stale_get)
            status, payload, _headers = _call(
                port, "POST", f"/api/v1/tickets/{ticket.id}/start"
            )
            stored = original_get(tracker.store, ticket.id)

        assert status == 400
        assert "project" in payload["error"].lower()
        assert stored is not None and stored.state == STATE_DRAFT

    def test_start_clears_an_alias_that_is_no_longer_configured(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path, models={"strong": "anthropic/claude-opus-5"}) as (
            port,
            tracker,
            _state,
            _wake,
        ):
            ticket = tracker.store.create_draft(
                title="A title",
                description="Do the thing.",
                repo="acme/widgets",
                model="gone",
            )
            status, payload, _headers = _call(
                port, "POST", f"/api/v1/tickets/{ticket.id}/start"
            )
            stored = tracker.store.get(ticket.id)

        assert status == 200
        assert payload["state"] == STATE_IN_PROGRESS
        assert stored is not None
        assert stored.model is None

    def test_create_and_start_in_one_call(self, tmp_path: Path) -> None:
        with _server(
            tmp_path, models={"sonnet-4.5": "anthropic/claude-sonnet-4-5"}
        ) as (port, tracker, _state, wake):
            status, payload, _headers = _call(
                port,
                "POST",
                "/api/v1/tickets",
                {
                    "description": "Do the thing.",
                    "repo": "acme/widgets",
                    "title": "A title",
                    "model": "sonnet-4.5",
                    "start": True,
                },
            )
            stored = tracker.store.get(payload["id"])

        assert status == 201
        assert payload["state"] == STATE_IN_PROGRESS
        assert stored is not None
        assert stored.model == "sonnet-4.5"
        wake.assert_called_once()

    def test_start_requires_a_title_without_automatic_titles(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            status, payload, _headers = _call(
                port,
                "POST",
                "/api/v1/tickets",
                {
                    "description": "Do the thing.",
                    "repo": "acme/widgets",
                    "start": True,
                },
            )
            tickets = tracker.store.list_tickets()

        assert status == 400
        assert "title" in payload["error"].lower()
        assert tickets == []

    def test_an_unknown_model_alias_is_rejected(self, tmp_path: Path) -> None:
        with _server(tmp_path, models={"strong": "anthropic/claude-opus-5"}) as (
            port,
            _t,
            _s,
            _wake,
        ):
            status, payload, _headers = _call(
                port,
                "POST",
                "/api/v1/tickets",
                {"description": "x", "repo": "acme/widgets", "model": "nope"},
            )

        assert status == 400
        assert "strong" in payload["hint"]

    def test_a_non_draft_cannot_be_edited_started_or_deleted(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store, state=STATE_IN_PROGRESS)
            edited = _call(
                port, "PATCH", f"/api/v1/tickets/{ticket_id}", {"title": "x"}
            )
            started = _call(port, "POST", f"/api/v1/tickets/{ticket_id}/start")
            deleted = _call(port, "DELETE", f"/api/v1/tickets/{ticket_id}")

        for status, payload, _headers in (edited, started, deleted):
            assert status == 409
            assert payload["error"]
            assert payload["hint"]

    def test_delete_removes_a_draft(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store, state=STATE_DRAFT)
            status, payload, _headers = _call(
                port, "DELETE", f"/api/v1/tickets/{ticket_id}"
            )
            remaining = tracker.store.list_tickets()

        assert status == 200
        assert payload == {"deleted": ticket_id}
        assert remaining == []


# ---------------------------------------------------------------------------
# Comments and actions
# ---------------------------------------------------------------------------


class TestWorkLoop:
    def test_a_comment_is_refused_while_working_and_accepted_in_needs_input(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, wake):
            ticket_id = _ticket(tracker.store, state=STATE_IN_PROGRESS)
            refused = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/comments",
                {"body": "Please continue."},
            )
            wake.assert_not_called()

            tracker.store.set_state(ticket_id, STATE_NEEDS_INPUT)
            accepted = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/comments",
                {"body": "Please continue."},
            )
            stored = tracker.store.get(ticket_id)

        assert refused[0] == 409
        assert "Needs Input" in refused[1]["hint"]
        assert accepted[0] == 201
        assert accepted[1]["author"] == "human"
        assert accepted[1]["body"] == "Please continue."
        assert stored is not None
        assert [comment.body for comment in stored.comments] == ["Please continue."]
        # Posting a comment never transitions the ticket itself.
        assert stored.state == STATE_NEEDS_INPUT
        wake.assert_called_once()

    def test_an_api_reply_does_not_consume_the_browser_composer(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store, state=STATE_NEEDS_INPUT)
            tracker.store.set_reply_draft(ticket_id, "half-written browser note")
            upload = tracker.store.new_upload(
                ticket_id, "shot.png", target=TARGET_REPLY
            )
            upload.path.write_bytes(b"png")
            tracker.store.register_file(upload, 3)

            status, payload, _headers = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/comments",
                {"body": "API reply."},
            )
            stored = tracker.store.get(ticket_id)

        assert status == 201
        assert payload["body"] == "API reply."
        assert stored is not None
        # The browser's unsent text and attachment are not this caller's to
        # consume; only the browser's Send clears them.
        assert stored.reply_draft == "half-written browser note"
        assert [record.original_name for record in stored.pending_files] == ["shot.png"]
        assert stored.comments[-1].files == []

    def test_an_action_uses_the_ticket_page_transition_table(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, wake):
            ticket_id = _ticket(tracker.store, state=STATE_NEEDS_INPUT)
            status, payload, _headers = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/actions",
                {"action": "qa"},
            )
            stored = tracker.store.get(ticket_id)

        assert status == 200
        assert payload["state"] == STATE_QA
        assert payload["allowed_actions"] == [
            "needs_input",
            "done",
            "park",
            "reply",
        ]
        assert stored is not None and stored.state == STATE_QA
        wake.assert_called_once()

    def test_an_unavailable_action_lists_the_allowed_ones(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store, state=STATE_IN_PROGRESS)
            status, payload, _headers = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/actions",
                {"action": "done"},
            )

        assert status == 409
        assert "stop" in payload["hint"]

    def test_park_then_reopen_round_trips(self, tmp_path: Path) -> None:
        """Parked behaves like Done: no state entry, so Reopen starts over."""
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store, state=STATE_NEEDS_INPUT)

            parked = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/actions",
                {"action": "park"},
            )
            reopened = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/actions",
                {"action": "reopen"},
            )
            stored = tracker.store.get(ticket_id)

        assert parked[0] == 200
        assert parked[1]["state"] == STATE_PARKED
        assert parked[1]["allowed_actions"] == ["reopen"]
        assert reopened[0] == 200
        assert reopened[1]["state"] == STATE_IN_PROGRESS
        assert stored is not None and stored.state == STATE_IN_PROGRESS


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


class TestFiles:
    def test_upload_then_download_then_delete_round_trip(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store, state=STATE_DRAFT)
            status, uploaded, _headers = _upload(
                port, ticket_id, b"\x89PNG\r\n", name="shot (1).PNG"
            )
            downloaded = _download(port, uploaded["url"])
            deleted = _call(
                port,
                "DELETE",
                f"/api/v1/tickets/{ticket_id}/files/{uploaded['name']}",
            )
            after_delete = _download(port, uploaded["url"])
            stored = tracker.store.get(ticket_id)

        assert status == 201
        assert uploaded["original_name"] == "shot (1).PNG"
        assert uploaded["size"] == 6
        assert uploaded["image"] is True
        assert uploaded["url"] == (
            f"/api/v1/tickets/{ticket_id}/files/{uploaded['name']}"
        )
        assert downloaded[0] == 200
        assert downloaded[1]["Content-Type"] == "image/png"
        assert "Content-Disposition" not in downloaded[1]
        assert downloaded[2] == b"\x89PNG\r\n"

        assert deleted[0] == 200
        assert deleted[1] == {"deleted": uploaded["name"]}
        assert after_delete[0] == 404
        assert stored is not None and stored.files == []

    def test_upload_is_refused_on_a_non_draft(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store, state=STATE_IN_PROGRESS)
            status, payload, _headers = _upload(port, ticket_id, b"x", name="a.txt")
            stored = tracker.store.get(ticket_id)

        assert status == 409
        assert payload["error"] and payload["hint"]
        assert stored is not None and stored.files == []

    def test_download_of_an_unregistered_file_is_a_json_404(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store, state=STATE_DRAFT)
            # A file on disk that no ticket metadata refers to, in the exact
            # directory the ticket's registered files live in.
            directory = tmp_path / "tickets" / "files" / ticket_id
            directory.mkdir(parents=True)
            (directory / "deadbeef-orphan.txt").write_bytes(b"orphan")

            status, payload, headers = _call(
                port,
                "GET",
                f"/api/v1/tickets/{ticket_id}/files/deadbeef-orphan.txt",
            )

        assert status == 404
        assert set(payload) == {"error", "hint"}
        assert headers["Content-Type"] == "application/json; charset=utf-8"

    def test_a_percent_encoded_traversal_is_a_json_404(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store, state=STATE_DRAFT)
            status, payload, headers = _call(
                port,
                "GET",
                f"/api/v1/tickets/{ticket_id}/files/..%2f..%2f..%2f{DATABASE_FILE_NAME}",
            )

        assert status == 404
        assert set(payload) == {"error", "hint"}
        assert headers["Content-Type"] == "application/json; charset=utf-8"

    def test_a_registered_name_now_a_symlink_is_a_json_404(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store, state=STATE_DRAFT)
            _status, uploaded, _headers = _upload(
                port, ticket_id, b"secret", name="a.txt"
            )
            path = tmp_path / "tickets" / "files" / ticket_id / uploaded["name"]
            path.unlink()
            path.symlink_to(tmp_path / DATABASE_FILE_NAME)

            status, payload, headers = _call(port, "GET", uploaded["url"])
            deleted = _call(port, "DELETE", uploaded["url"])
            stored = tracker.store.get(ticket_id)

        assert status == 404
        assert set(payload) == {"error", "hint"}
        assert headers["Content-Type"] == "application/json; charset=utf-8"
        # Deleting is refused for the same reason, and the refusal must not
        # have detached the record from the ticket.
        assert deleted[0] == 404
        assert set(deleted[1]) == {"error", "hint"}
        assert stored is not None
        assert [record.name for record in stored.files] == [uploaded["name"]]

    def test_an_html_upload_is_never_served_inline(self, tmp_path: Path) -> None:
        html = b"<html><script>alert(1)</script></html>"
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store, state=STATE_DRAFT)
            _status, uploaded, _headers = _upload(
                port, ticket_id, html, name="page.html"
            )
            downloaded = _download(port, uploaded["url"])

        assert uploaded["image"] is False
        assert downloaded[0] == 200
        assert downloaded[1]["Content-Type"] == "application/octet-stream"
        assert downloaded[1]["Content-Disposition"].startswith("attachment;")
        assert downloaded[2] == html

    def test_files_appear_in_ticket_and_comment_json(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            draft = _ticket(tracker.store, state=STATE_DRAFT)
            _status, uploaded, _headers = _upload(
                port, draft, b"data", name="notes.txt"
            )

            waiting = _ticket(tracker.store, state=STATE_NEEDS_INPUT)
            pending = tracker.store.new_upload(waiting, "shot.png", target=TARGET_REPLY)
            pending.path.write_bytes(b"png")
            tracker.store.register_file(pending, 3)
            tracker.store.add_human_comment_once(
                waiting, "Here it is.", token="tok", consume_composer=True
            )

            draft_status, draft_payload, _h = _call(
                port, "GET", f"/api/v1/tickets/{draft}"
            )
            waiting_status, waiting_payload, _h = _call(
                port, "GET", f"/api/v1/tickets/{waiting}"
            )

        assert draft_status == 200
        [ticket_file] = draft_payload["files"]
        assert ticket_file["name"] == uploaded["name"]
        assert ticket_file["original_name"] == "notes.txt"
        assert ticket_file["size"] == 4
        assert ticket_file["image"] is False
        assert ticket_file["url"] == (
            f"/api/v1/tickets/{draft}/files/{uploaded['name']}"
        )

        assert waiting_status == 200
        assert waiting_payload["files"] == []
        [comment] = waiting_payload["comments"]
        [comment_file] = comment["files"]
        assert comment_file["original_name"] == "shot.png"
        assert comment_file["image"] is True
        assert comment_file["size"] == 3
        assert comment_file["url"] == (
            f"/api/v1/tickets/{waiting}/files/{comment_file['name']}"
        )


# ---------------------------------------------------------------------------
# One-time upload URLs
# ---------------------------------------------------------------------------


def _mint_upload_url(
    port: int, ticket_id: str, name: str = "spec.pdf"
) -> tuple[int, dict[str, Any], dict[str, str]]:
    return _call(
        port, "POST", f"/api/v1/tickets/{ticket_id}/upload-urls", {"name": name}
    )


def _token_path(upload_url: str) -> str:
    path = urlsplit(upload_url).path
    assert path.startswith("/api/v1/uploads/")
    return path


class TestUploadUrls:
    def test_the_minted_url_uploads_without_the_bearer_token(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store, state=STATE_DRAFT)
            status, minted, _headers = _mint_upload_url(port, ticket_id)

            path = _token_path(minted["upload_url"])
            upload_status, upload_headers, body = _request(
                port, "POST", path, auth=False, body=b"%PDF-1.7"
            )
            downloaded = _download(port, json.loads(body)["url"])
            stored = tracker.store.get(ticket_id)

        assert status == 201
        assert minted["upload_url"].startswith(
            f"http://127.0.0.1:{port}/api/v1/uploads/"
        )
        assert datetime.fromisoformat(minted["expires_at"]).tzinfo is not None
        assert minted["command"] == (
            f"curl -sf --data-binary @<path> {minted['upload_url']}"
        )

        assert upload_status == 201
        assert upload_headers["Content-Type"] == "application/json; charset=utf-8"
        entry = json.loads(body)
        assert entry["original_name"] == "spec.pdf"
        assert entry["size"] == 8
        assert downloaded[0] == 200
        assert downloaded[2] == b"%PDF-1.7"
        assert stored is not None
        assert [record.original_name for record in stored.files] == ["spec.pdf"]

    def test_a_used_url_and_an_unknown_token_are_json_404s(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store, state=STATE_DRAFT)
            _status, minted, _headers = _mint_upload_url(port, ticket_id)
            path = _token_path(minted["upload_url"])

            first = _request(port, "POST", path, auth=False, body=b"bytes")
            second = _request(port, "POST", path, auth=False, body=b"bytes")
            unknown = _request(
                port, "POST", "/api/v1/uploads/never-minted", auth=False, body=b"x"
            )
            stored = tracker.store.get(ticket_id)

        assert first[0] == 201
        for status, _headers, body in (second, unknown):
            payload = json.loads(body)
            assert status == 404
            assert set(payload) == {"error", "hint"}
            assert "upload-urls" in payload["hint"]
        assert stored is not None
        assert len(stored.files) == 1

    def test_a_body_refused_before_the_view_leaves_the_token_valid(
        self, tmp_path: Path
    ) -> None:
        # The guide promises this, and moving the consume call after the body
        # check would silently break a caller whose first attempt was oversized.
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store, state=STATE_DRAFT)
            _status, minted, _headers = _mint_upload_url(port, ticket_id)
            path = _token_path(minted["upload_url"])

            refused = _raw_request(
                port,
                "POST",
                path,
                headers={"Content-Length": str(MAX_UPLOAD_BYTES + 1)},
            )
            upload = _request(port, "POST", path, auth=False, body=b"bytes")

        assert refused[0] == 413
        assert upload[0] == 201

    def test_an_upload_that_fails_after_arriving_spends_the_token(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store, state=STATE_DRAFT)
            _status, minted, _headers = _mint_upload_url(port, ticket_id)
            path = _token_path(minted["upload_url"])
            tracker.store.set_state(ticket_id, STATE_IN_PROGRESS)

            stopped_being_a_draft = _request(
                port, "POST", path, auth=False, body=b"bytes"
            )
            again = _request(port, "POST", path, auth=False, body=b"bytes")

        assert stopped_being_a_draft[0] == 409
        assert again[0] == 404

    @pytest.mark.parametrize(
        ("error", "status"),
        [
            pytest.param(UploadShort, 400, id="short-body"),
            pytest.param(UploadStorageFailed, 500, id="storage-failure"),
        ],
    )
    def test_a_failed_token_upload_says_the_url_is_spent(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        error: type[Exception],
        status: int,
    ) -> None:
        # The token is consumed before the body is read, so neither failure may
        # suggest retrying this address: the hint has to point at a fresh URL.
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store, state=STATE_DRAFT)
            _status, minted, _headers = _mint_upload_url(port, ticket_id)
            monkeypatch.setattr(agent_api, "receive_upload", Mock(side_effect=error))
            response = _request(
                port,
                "POST",
                _token_path(minted["upload_url"]),
                auth=False,
                body=b"bytes",
            )

        assert response[0] == status
        payload = json.loads(response[2])
        assert set(payload) == {"error", "hint"}
        assert "spent" in payload["hint"]
        assert "upload-urls" in payload["hint"]

    def test_minting_refuses_anything_but_a_named_draft(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            draft = _ticket(tracker.store, state=STATE_DRAFT)
            started = _ticket(tracker.store, state=STATE_IN_PROGRESS)

            missing_name = _mint_upload_url(port, draft, name="")
            not_a_draft = _mint_upload_url(port, started)
            no_ticket = _call(
                port, "POST", "/api/v1/tickets/SYM-99/upload-urls", {"name": "a.txt"}
            )

        assert missing_name[0] == 400
        assert set(missing_name[1]) == {"error", "hint"}
        assert not_a_draft[0] == 409
        assert set(not_a_draft[1]) == {"error", "hint"}
        assert no_ticket[0] == 404
        assert set(no_ticket[1]) == {"error", "hint"}

    def test_minting_without_a_host_refuses_rather_than_returning_a_relative_url(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store, state=STATE_DRAFT)
            # http.client omits its own Host when the caller supplies one, and
            # an empty Host is what an HTTP/1.0 client without one looks like.
            status, _headers, body = _request(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/upload-urls",
                auth=False,
                headers={
                    "Authorization": f"Bearer {_TOKEN}",
                    "Content-Type": "application/json",
                    "Host": "",
                },
                body=json.dumps({"name": "spec.pdf"}).encode(),
            )

        payload = json.loads(body)
        assert status == 400
        assert set(payload) == {"error", "hint"}
        assert "webui.public_url" in payload["hint"]
        assert "Host" in payload["hint"]

    def test_the_exception_covers_one_exact_post_path(self, tmp_path: Path) -> None:
        # Every other shape still meets the bearer check: a deeper path, a
        # GET, and a path outside the upload prefix.
        with _server(tmp_path) as (port, _tracker, _state, _wake):
            responses = [
                _request(port, "POST", "/api/v1/uploads/a/b", auth=False, body=b"x"),
                _request(port, "GET", "/api/v1/uploads/anything", auth=False),
                _request(port, "POST", "/api/v1/uploads/", auth=False, body=b"x"),
                _request(port, "POST", "/api/v1/tickets", auth=False, body=b"{}"),
            ]

        for status, _headers, body in responses:
            assert status == 401
            assert set(json.loads(body)) == {"error", "hint"}

    def test_an_unconfigured_daemon_still_404s_the_token_path(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path, api_token=None) as (port, _tracker, _state, _wake):
            status, headers, body = _request(
                port, "POST", "/api/v1/uploads/anything", auth=False, body=b"x"
            )

        assert status == 404
        assert headers["Content-Type"] == "text/plain; charset=utf-8"
        assert "Access-Control-Allow-Origin" not in headers

    def test_the_token_never_reaches_the_log(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # A request with no Content-Length hits both log sites a token path can
        # reach: the body refusal's warning and the request line itself.
        with caplog.at_level(logging.DEBUG, logger="symphony_linear.webui.server"):
            with _server(tmp_path) as (port, tracker, _state, _wake):
                ticket_id = _ticket(tracker.store, state=STATE_DRAFT)
                _status, minted, _headers = _mint_upload_url(port, ticket_id)
                token = minted["upload_url"].rsplit("/", 1)[1]
                _raw_request(
                    port,
                    "POST",
                    _token_path(minted["upload_url"]),
                    headers={"Content-Type": "application/octet-stream"},
                )

        assert token not in caplog.text
        assert "/api/v1/uploads/<redacted>" in caplog.text


# ---------------------------------------------------------------------------
# Repositories and models
# ---------------------------------------------------------------------------


class TestReposAndModels:
    def test_repos_add_rename_and_delete_leave_tickets_alone(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = tracker.store.create_draft(
                description="x", repo="acme/widgets"
            ).id

            added = _call(
                port,
                "POST",
                "/api/v1/repos",
                {"url": "acme/widgets", "name": "Widgets"},
            )
            listed = _call(port, "GET", "/api/v1/repos")
            renamed = _call(
                port,
                "PATCH",
                "/api/v1/repos",
                {"url": "acme/widgets", "name": "Widgets monorepo"},
            )
            missing = _call(
                port,
                "PATCH",
                "/api/v1/repos",
                {"url": "acme/nope", "name": "X"},
            )
            deleted = _call(port, "DELETE", "/api/v1/repos?url=acme%2Fwidgets")
            stored = tracker.store.get(ticket_id)

        assert added[0] == 201
        assert added[1] == {
            "repo_url": "acme/widgets",
            "url": "acme/widgets",
            "name": "Widgets",
        }
        assert listed[1] == {
            "repos": [
                {
                    "repo_url": "acme/widgets",
                    "url": "acme/widgets",
                    "name": "Widgets",
                }
            ]
        }
        assert renamed[0] == 200
        assert renamed[1]["name"] == "Widgets monorepo"
        assert missing[0] == 404
        assert deleted[0] == 200
        assert tracker.store.list_repos() == []
        assert stored is not None
        assert stored.new_project_url == "acme/widgets"

    def test_deleting_a_project_archives_it_and_adding_its_url_restores_it(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            added = _call(
                port,
                "POST",
                "/api/v1/projects",
                {"repo_url": "acme/widgets", "name": "Widgets"},
            )
            ticket = _call(
                port,
                "POST",
                "/api/v1/tickets",
                {
                    "description": "Do the thing.",
                    "title": "A title",
                    "repo_url": "acme/widgets",
                    "start": True,
                },
            )
            deleted = _call(port, "DELETE", "/api/v1/projects?repo_url=acme%2Fwidgets")
            listed = _call(port, "GET", "/api/v1/projects")
            ticket_after = _call(port, "GET", f"/api/v1/tickets/{ticket[1]['id']}")
            restored = _call(
                port,
                "POST",
                "/api/v1/projects",
                {"repo_url": "acme/widgets", "name": "Other"},
            )
            listed_after = _call(port, "GET", "/api/v1/projects")
            stored = tracker.store.get(ticket[1]["id"])

        assert added[0] == 201
        assert ticket[0] == 201
        assert deleted[0] == 200
        assert deleted[1] == {
            "deleted": "acme/widgets",
            "archived": "acme/widgets",
        }
        assert listed[1] == {"projects": []}
        # The archived project's ticket still resolves its repo URL.
        assert ticket_after[1]["repo_url"] == "acme/widgets"
        assert restored[0] == 201
        assert restored[1] == {
            "repo_url": "acme/widgets",
            "url": "acme/widgets",
            "name": "Widgets",
        }
        assert listed_after[1] == {
            "projects": [
                {
                    "repo_url": "acme/widgets",
                    "url": "acme/widgets",
                    "name": "Widgets",
                }
            ]
        }
        assert stored is not None and stored.project_id is not None
        project = tracker.store.get_project(stored.project_id)
        assert project is not None and project.archived is False

    def test_project_lookups_prefer_the_exact_stored_url_with_whitespace(
        self, tmp_path: Path
    ) -> None:
        with WorkspaceDatabase(database_path(tmp_path)).transaction() as connection:
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                ("acme/widgets", "Plain"),
            )
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                (" acme/widgets ", "Spaced"),
            )

        with _server(tmp_path) as (port, tracker, _state, _wake):
            renamed = _call(
                port,
                "PATCH",
                "/api/v1/projects",
                {"repo_url": " acme/widgets ", "name": "Spaced renamed"},
            )
            after_rename = {
                entry.url: entry.name for entry in tracker.store.list_projects()
            }
            deleted = _call(
                port, "DELETE", "/api/v1/projects?repo_url=%20acme%2Fwidgets%20"
            )
            active = [entry.url for entry in tracker.store.list_repos()]

        assert renamed[0] == 200
        assert renamed[1]["repo_url"] == " acme/widgets "
        assert after_rename == {
            "acme/widgets": "Plain",
            " acme/widgets ": "Spaced renamed",
        }
        assert deleted[0] == 200
        assert deleted[1] == {
            "deleted": " acme/widgets ",
            "archived": " acme/widgets ",
        }
        assert active == ["acme/widgets"]

    def test_project_lookup_falls_back_to_trimmed_url(self, tmp_path: Path) -> None:
        with WorkspaceDatabase(database_path(tmp_path)).transaction() as connection:
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                (" acme/widgets ", "Spaced"),
            )

        with _server(tmp_path) as (port, _tracker, _state, _wake):
            renamed = _call(
                port,
                "PATCH",
                "/api/v1/projects",
                {"repo_url": "acme/widgets", "name": "Renamed"},
            )

        assert renamed[0] == 200
        assert renamed[1]["repo_url"] == " acme/widgets "
        assert renamed[1]["name"] == "Renamed"

    def test_renaming_a_project_url_moves_the_secrets_file_and_updates_tickets(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            project = tracker.store.resolve_project("acme/widgets", "Widgets")
            ticket_id = tracker.store.create_draft(
                description="x", project_id=project.id
            ).id
            old_file = tmp_path / "secrets" / "github.com" / "acme" / "widgets.env"
            old_file.parent.mkdir(parents=True)
            old_file.write_text("TOKEN='value'\n")
            new_file = tmp_path / "secrets" / "github.com" / "acme" / "gadgets.env"
            renamed = _call(
                port,
                "PATCH",
                "/api/v1/projects",
                {"repo_url": "acme/widgets", "new_repo_url": "acme/gadgets"},
            )
            detail = _call(port, "GET", f"/api/v1/tickets/{ticket_id}")
            stored = tracker.store.get_project(project.id)

        assert renamed[0] == 200
        assert renamed[1] == {
            "repo_url": "acme/gadgets",
            "url": "acme/gadgets",
            "name": "Widgets",
        }
        assert stored is not None and stored.url == "acme/gadgets"
        assert detail[1]["repo_url"] == "acme/gadgets"
        assert detail[1]["project_id"] == project.id
        assert not old_file.exists()
        assert new_file.read_text() == "TOKEN='value'\n"

    def test_renaming_to_a_colliding_url_is_409(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            tracker.store.resolve_project("acme/widgets", "Widgets")
            gadgets = tracker.store.resolve_project("acme/gadgets", "Gadgets")
            refused = _call(
                port,
                "PATCH",
                "/api/v1/projects",
                {
                    "repo_url": "acme/gadgets",
                    "new_repo_url": "git@github.com:acme/widgets.git",
                },
            )
            stored = tracker.store.get_project(gadgets.id)

        assert refused[0] == 409
        assert "already uses the repo URL" in refused[1]["error"]
        assert stored is not None and stored.url == "acme/gadgets"

    def test_renaming_a_project_url_refuses_an_existing_target_secrets_file(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            widgets = tracker.store.resolve_project("acme/widgets", "Widgets")
            old_file = tmp_path / "secrets" / "github.com" / "acme" / "widgets.env"
            target_file = tmp_path / "secrets" / "github.com" / "acme" / "gadgets.env"
            old_file.parent.mkdir(parents=True)
            old_file.write_text("OLD='1'\n")
            target_file.write_text("TARGET='1'\n")
            refused = _call(
                port,
                "PATCH",
                "/api/v1/projects",
                {"repo_url": "acme/widgets", "new_repo_url": "acme/gadgets"},
            )
            stored = tracker.store.get_project(widgets.id)

        assert refused[0] == 409
        assert "already exists" in refused[1]["error"]
        assert stored is not None and stored.url == "acme/widgets"
        assert old_file.read_text() == "OLD='1'\n"
        assert target_file.read_text() == "TARGET='1'\n"

    def test_renaming_an_archived_project_url_works(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            project = tracker.store.resolve_project("acme/widgets", "Widgets")
            tracker.store.archive_project(project.id)
            renamed = _call(
                port,
                "PATCH",
                "/api/v1/projects",
                {
                    "repo_url": "acme/widgets",
                    "name": "Archived Widgets",
                    "new_repo_url": "acme/gadgets",
                },
            )
            stored = tracker.store.get_project(project.id)

        assert renamed[0] == 200
        assert renamed[1] == {
            "repo_url": "acme/gadgets",
            "url": "acme/gadgets",
            "name": "Archived Widgets",
        }
        assert stored is not None
        assert (stored.url, stored.archived) == ("acme/gadgets", True)

    def test_repo_url_is_accepted_as_input_and_url_still_returned(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            added = _call(
                port,
                "POST",
                "/api/v1/projects",
                {"repo_url": "acme/widgets", "name": "Widgets"},
            )
            renamed = _call(
                port,
                "PATCH",
                "/api/v1/projects",
                {"repo_url": "acme/widgets", "name": "Widgets monorepo"},
            )
            listed = _call(port, "GET", "/api/v1/projects")
            deleted = _call(port, "DELETE", "/api/v1/projects?repo_url=acme%2Fwidgets")

        entry = {
            "repo_url": "acme/widgets",
            "url": "acme/widgets",
            "name": "Widgets monorepo",
        }
        assert added[1] == {
            "repo_url": "acme/widgets",
            "url": "acme/widgets",
            "name": "Widgets",
        }
        assert renamed[1] == entry
        assert listed[1] == {"projects": [entry]}
        assert deleted[0] == 200
        assert deleted[1] == {
            "deleted": "acme/widgets",
            "archived": "acme/widgets",
        }
        assert tracker.store.list_repos() == []

    @pytest.mark.parametrize(
        ("method", "path", "payload"),
        [
            (
                "POST",
                "/api/v1/projects",
                {"repo_url": "acme/widgets", "url": "acme/gadgets"},
            ),
            (
                "PATCH",
                "/api/v1/projects",
                {"repo_url": "acme/widgets", "url": "acme/gadgets", "name": "X"},
            ),
            (
                "DELETE",
                "/api/v1/projects?repo_url=acme%2Fwidgets&url=acme%2Fgadgets",
                None,
            ),
        ],
    )
    def test_disagreeing_url_and_repo_url_are_refused(
        self,
        tmp_path: Path,
        method: str,
        path: str,
        payload: dict[str, Any] | None,
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            status, body, _headers = _call(port, method, path, payload)
            stored = tracker.store.list_repos()

        assert status == 400
        assert body["error"] == "'repo_url' and 'url' disagree."
        assert "repo_url" in body["hint"]
        assert stored == []

    def test_projects_path_lists_and_writes_the_same_entries(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            added = _call(
                port,
                "POST",
                "/api/v1/projects",
                {"url": "acme/widgets", "name": "Widgets"},
            )
            listed = _call(port, "GET", "/api/v1/projects")
            aliased = _call(port, "GET", "/api/v1/repos")
            renamed = _call(
                port,
                "PATCH",
                "/api/v1/projects",
                {"url": "acme/widgets", "name": "Widgets monorepo"},
            )
            deleted = _call(port, "DELETE", "/api/v1/projects?url=acme%2Fwidgets")

        assert added[0] == 201
        assert added[1] == {
            "repo_url": "acme/widgets",
            "url": "acme/widgets",
            "name": "Widgets",
        }
        assert listed[1] == {
            "projects": [
                {
                    "repo_url": "acme/widgets",
                    "url": "acme/widgets",
                    "name": "Widgets",
                }
            ]
        }
        assert aliased[1] == {
            "repos": [
                {
                    "repo_url": "acme/widgets",
                    "url": "acme/widgets",
                    "name": "Widgets",
                }
            ]
        }
        assert renamed[1] == {
            "repo_url": "acme/widgets",
            "url": "acme/widgets",
            "name": "Widgets monorepo",
        }
        assert deleted[0] == 200
        assert tracker.store.list_repos() == []

    def test_the_secrets_api_works_for_an_archived_project(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            project = tracker.store.resolve_project("acme/api", "API")
            tracker.store.archive_project(project.id)
            secret_file = tmp_path / "secrets" / "github.com" / "acme" / "api.env"
            secret_file.parent.mkdir(parents=True)
            secret_file.write_text("TOKEN='old'\n")
            listed = _call(port, "GET", "/api/v1/projects/secrets?repo_url=acme%2Fapi")
            updated = _call(
                port,
                "PUT",
                "/api/v1/projects/secrets",
                {"repo_url": "acme/api", "name": "TOKEN", "value": "new"},
            )

        assert listed[0] == 200
        assert listed[1] == {"repo_url": "acme/api", "names": ["TOKEN"]}
        assert updated[0] == 200
        assert updated[1] == {"repo_url": "acme/api", "name": "TOKEN"}
        assert "TOKEN='new'\n" in secret_file.read_text()

    def test_models_lists_the_configured_aliases_in_order(self, tmp_path: Path) -> None:
        models = {
            "strong": "anthropic/claude-opus-5",
            "cheap": "openai/gpt-5-mini",
        }
        with _server(tmp_path, models=models) as (port, _t, _s, _wake):
            status, payload, _headers = _call(port, "GET", "/api/v1/models")

        assert status == 200
        assert payload == {"models": ["strong", "cheap"]}


# ---------------------------------------------------------------------------
# Unread, the seen marker and idempotent replies
# ---------------------------------------------------------------------------


class TestUnreadAndSeen:
    def test_unread_matches_the_badge_rule_and_is_filterable(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            replied = _ticket(tracker.store)
            reply = tracker.post_comment(replied, "All done.\n", "final")
            quiet = _ticket(tracker.store)

            before_list = _call(port, "GET", "/api/v1/tickets?unread=true")
            before_detail = _call(port, "GET", f"/api/v1/tickets/{replied}")
            quiet_detail = _call(port, "GET", f"/api/v1/tickets/{quiet}")
            after = _call(
                port,
                "POST",
                f"/api/v1/tickets/{replied}/seen",
                {"comment_id": reply.id},
            )
            after_list = _call(port, "GET", "/api/v1/tickets?unread=true")
            read_list = _call(port, "GET", "/api/v1/tickets?unread=false")
            bad = _call(port, "GET", "/api/v1/tickets?unread=maybe")
            empty = _call(port, "GET", "/api/v1/tickets?unread=")

        assert [ticket["id"] for ticket in before_list[1]["tickets"]] == [replied]
        assert before_detail[1]["unread"] is True
        assert before_detail[1]["comments"][0]["unread"] is True
        # A ticket with no reply is never unread, whatever its state.
        assert quiet_detail[1]["unread"] is False
        assert after[0] == 200
        assert after[1]["unread"] is False
        assert after[1]["comments"][0]["unread"] is False
        assert after_list[1]["tickets"] == []
        assert read_list[1]["tickets"][0]["id"] == quiet
        assert bad[0] == 400
        assert "unread" in bad[1]["hint"]
        # Only an absent parameter means "no filter"; an explicit empty value
        # is a caller mistake and must not silently list everything.
        assert empty[0] == 400
        assert "unread" in empty[1]["hint"]

    def test_seen_only_moves_forward_and_does_not_wake_or_reorder(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, wake):
            ticket_id = _ticket(tracker.store)
            first = tracker.post_comment(ticket_id, "First.\n", "final")
            second = tracker.post_comment(ticket_id, "Second.\n", "final")
            before = tracker.store.get(ticket_id)

            newer = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/seen",
                {"comment_id": second.id},
            )
            older = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/seen",
                {"comment_id": first.id},
            )
            after = tracker.store.get(ticket_id)

        assert newer[0] == 200
        assert older[0] == 200
        # A stale tab cannot unsee the newer reply.
        assert [comment["unread"] for comment in older[1]["comments"]] == [
            False,
            False,
        ]
        assert before is not None and after is not None
        assert after.seen_comment_id == second.id
        assert after.updated_at == before.updated_at
        wake.assert_not_called()

    def test_seen_refuses_a_missing_or_unknown_comment_and_an_unknown_ticket(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store)
            missing = _call(
                port, "POST", f"/api/v1/tickets/{ticket_id}/seen", {"comment_id": ""}
            )
            unknown = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/seen",
                {"comment_id": "c-nope"},
            )
            no_ticket = _call(
                port, "POST", "/api/v1/tickets/SYM-99/seen", {"comment_id": "c-nope"}
            )

        assert missing[0] == 400
        assert "comment_id" in missing[1]["hint"]
        assert unknown[0] == 400
        assert unknown[1]["error"]
        assert no_ticket[0] == 404


class TestIdempotentComments:
    def test_a_repeat_key_returns_the_first_comment_without_appending(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, wake):
            ticket_id = _ticket(tracker.store)
            first = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/comments",
                {"body": "First body.", "idempotency_key": "reply-1"},
            )
            repeat = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/comments",
                {"body": "Edited body.", "idempotency_key": "reply-1"},
            )
            stored = tracker.store.get(ticket_id)

        assert first[0] == 201
        assert repeat[0] == 200
        assert repeat[1]["id"] == first[1]["id"]
        # The first attempt's body is the one on the ticket; an edit between
        # attempts does not rewrite a comment that was already stored.
        assert repeat[1]["body"] == "First body."
        assert stored is not None
        assert [comment.body for comment in stored.comments] == ["First body."]
        # A repeat is not new input for the agent.
        wake.assert_called_once()

    def test_a_repeat_key_succeeds_after_the_ticket_leaves_reply_states(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store)
            first = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/comments",
                {"body": "Do it.", "idempotency_key": "reply-1"},
            )
            tracker.store.set_state(ticket_id, STATE_IN_PROGRESS)

            repeat = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/comments",
                {"body": "Do it.", "idempotency_key": "reply-1"},
            )
            stored = tracker.store.get(ticket_id)

        assert first[0] == 201
        assert repeat[0] == 200
        assert repeat[1]["id"] == first[1]["id"]
        assert stored is not None and len(stored.comments) == 1

    def test_a_malformed_key_is_refused_and_stores_nothing(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store)
            wrong_type = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/comments",
                {"body": "x", "idempotency_key": 7},
            )
            too_long = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/comments",
                {"body": "x", "idempotency_key": "k" * 201},
            )
            stored = tracker.store.get(ticket_id)

        assert wrong_type[0] == 400
        assert too_long[0] == 400
        assert stored is not None and stored.comments == []

    def test_a_lone_surrogate_is_refused_before_anything_is_written(
        self, tmp_path: Path
    ) -> None:
        # JSON can carry "\ud800", which decodes to a Python string that cannot
        # be encoded as UTF-8.  Without the body check the store would be called
        # with a value its JSON serialisation cannot hold; the refusal must
        # happen before anything is written.
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store)
            status, payload, _headers = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/comments",
                {"body": "x", "idempotency_key": "\ud800"},
            )
            stored = tracker.store.get(ticket_id)
            strays = [path.name for path in tmp_path.rglob("tmp*") if path.is_file()]

        assert status == 400
        assert set(payload) == {"error", "hint"}
        assert stored is not None and stored.comments == []
        assert strays == []


# ---------------------------------------------------------------------------
# Speech, dictation and the voice guide
# ---------------------------------------------------------------------------


class TestSpeechAndDictation:
    def test_the_routes_answer_501_without_their_keys(self, tmp_path: Path) -> None:
        # The routes are part of the namespace and always exist, so an
        # unconfigured daemon says "not configured" rather than "no such
        # endpoint", and it does so before it reads the body: the invalid
        # source below would otherwise be a 400.
        with _server(tmp_path) as (port, _tracker, _state, _wake):
            speech = _call(port, "POST", "/api/v1/speech", {"source": "nope"})
            clip = _call(port, "GET", "/api/v1/speech/deadbeef")
            keys = _call(port, "POST", "/api/v1/dictation-keys")
            status, headers, body = _request(
                port,
                "GET",
                "/api/v1/voice",
                auth=False,
                headers={"Authorization": f"Bearer {_TOKEN}"},
            )

        for response in (speech, clip):
            assert response[0] == 501
            assert "webui.anthropic_api_key" in response[1]["hint"]
            assert "webui.soniox_api_key" in response[1]["hint"]
        assert keys[0] == 501
        assert "webui.soniox_api_key" in keys[1]["hint"]
        # The guide always answers, so a client can learn what to configure.
        assert status == 200
        assert headers["Content-Type"].startswith("text/markdown")
        assert b"POST /api/v1/speech" in body

    def test_a_clip_is_shared_with_the_browser(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = _fake_clips(monkeypatch)
        with _server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            tracker,
            _state,
            _wake,
        ):
            ticket_id, comment_id = _reply_ticket(tracker)
            # The browser's own speak button makes the clip first.
            browser_status, _headers, _body = _request(
                port,
                "POST",
                f"/api/tickets/{ticket_id}/comments/{comment_id}/speech",
                headers={"Origin": _origin(port)},
                body=b"{}",
            )
            status, payload, _headers = _call(
                port,
                "POST",
                "/api/v1/speech",
                {
                    "source": "reply",
                    "ticket_id": ticket_id,
                    "comment_id": comment_id,
                },
            )
            audio = _download(port, payload["url"])

        assert browser_status == 200
        # The API found the browser's entry: 200, not 201, and neither upstream
        # call ran a second time.
        assert status == 200
        assert payload["content_type"] == "audio/mpeg"
        assert payload["url"] == f"/api/v1/speech/{payload['id']}"
        assert audio[0] == 200
        assert audio[1]["Content-Type"] == "audio/mpeg"
        assert audio[1]["Cache-Control"] == "no-store"
        assert audio[2] == b"mp3-bytes"
        assert calls == ["script", "stream"]

    def test_text_and_title_clips_and_a_repeat(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = _fake_clips(monkeypatch)
        with _server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            tracker,
            _state,
            _wake,
        ):
            ticket_id, _comment_id = _reply_ticket(tracker)
            text_body = {"source": "text", "text": "Read this back."}
            first = _call(port, "POST", "/api/v1/speech", text_body)
            repeat = _call(port, "POST", "/api/v1/speech", text_body)
            title = _call(
                port,
                "POST",
                "/api/v1/speech",
                {"source": "title", "ticket_id": ticket_id},
            )
            bad_source = _call(port, "POST", "/api/v1/speech", {"source": "nope"})
            unknown_ticket = _call(
                port,
                "POST",
                "/api/v1/speech",
                {"source": "title", "ticket_id": "SYM-99"},
            )

        assert first[0] == 201
        assert repeat[0] == 200
        assert repeat[1]["id"] == first[1]["id"]
        # A title clip is derived from the ticket and needs no Anthropic call.
        assert title[0] == 201
        assert title[1]["id"] != first[1]["id"]
        assert bad_source[0] == 400
        assert unknown_ticket[0] == 404
        assert calls == ["stream", "stream"]

    def test_an_unknown_clip_is_a_json_404_and_calls_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = _fake_clips(monkeypatch)
        with _server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
            _wake,
        ):
            status, payload, headers = _call(port, "GET", "/api/v1/speech/deadbeef")

        assert status == 404
        assert set(payload) == {"error", "hint"}
        assert headers["Content-Type"] == "application/json; charset=utf-8"
        assert "POST /api/v1/speech" in payload["hint"]
        assert calls == []

    def test_a_temporary_key_that_repeats_the_configured_key_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        long_lived = "soniox-long-lived-secret"

        def mint(url: str, **kwargs: Any) -> httpx.Response:
            return httpx.Response(201, json={"api_key": long_lived})

        monkeypatch.setattr("symphony_linear.webui.dictation.httpx.post", mint)
        with _server(tmp_path, soniox_api_key=long_lived) as (
            port,
            _tracker,
            _state,
            _wake,
        ):
            status, payload, _headers = _call(port, "POST", "/api/v1/dictation-keys")

        # An echo of the long-lived key is not a usable temporary key: it must
        # never reach the caller, who is told to use the key it gets back.
        assert status == 502
        assert payload["error"] == "Soniox returned no temporary key."
        assert long_lived not in json.dumps(payload)

    def test_a_dictation_key_names_its_provider_model_and_expiry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        minted: list[tuple[str, Any]] = []

        def mint(url: str, **kwargs: Any) -> httpx.Response:
            minted.append((url, kwargs))
            return httpx.Response(201, json={"api_key": "snx_temp"})

        monkeypatch.setattr("symphony_linear.webui.dictation.httpx.post", mint)
        with _server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
            _wake,
        ):
            status, payload, _headers = _call(port, "POST", "/api/v1/dictation-keys")

        assert status == 200
        assert payload == {
            "provider": "soniox",
            "api_key": "snx_temp",
            "websocket_url": "wss://stt-rt.soniox.com/transcribe-websocket",
            "expires_in_seconds": 60,
            "model": "stt-rt-v6",
        }
        assert minted[0][0] == ("https://api.soniox.com/v1/auth/temporary-api-key")
        # The long-lived key is only ever the request's bearer header.
        assert minted[0][1]["headers"] == {"Authorization": "Bearer soniox-test"}


class TestSpokenSummary:
    def test_the_route_answers_501_without_the_anthropic_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []

        def fake_script(
            reply: str, *, api_key: str, base_url: str | None = None
        ) -> str:
            calls.append(reply)
            return "A spoken script."

        monkeypatch.setattr(
            "symphony_linear.webui.summary.script_for_reply", fake_script
        )
        with _server(tmp_path, soniox_api_key="soniox-test") as (
            port,
            tracker,
            _state,
            _wake,
        ):
            ticket_id, comment_id = _reply_ticket(tracker)
            status, payload, headers = _call(
                port,
                "POST",
                f"/api/v1/tickets/{ticket_id}/comments/{comment_id}/spoken-summary",
            )
            stored = tracker.store.get(ticket_id)

        assert status == 501
        assert set(payload) == {"error", "hint"}
        assert headers["Content-Type"] == "application/json; charset=utf-8"
        assert "webui.anthropic_api_key" in payload["hint"]
        assert calls == []
        assert stored is not None and stored.comments[0].spoken_summary is None

    def test_it_returns_a_stored_summary_or_generates_and_stores_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        replies: list[str] = []

        def fake_script(
            reply: str, *, api_key: str, base_url: str | None = None
        ) -> str:
            replies.append(reply)
            return "A spoken script."

        monkeypatch.setattr(
            "symphony_linear.webui.summary.script_for_reply", fake_script
        )
        with _server(tmp_path, anthropic_api_key="sk-ant-test") as (
            port,
            tracker,
            _state,
            _wake,
        ):
            ticket_id, comment_id = _reply_ticket(tracker)
            path = f"/api/v1/tickets/{ticket_id}/comments/{comment_id}/spoken-summary"
            # No request body: Content-Length 0 is enough.
            first_status, _headers, raw = _request(
                port,
                "POST",
                path,
                auth=False,
                headers={"Authorization": f"Bearer {_TOKEN}"},
                body=b"",
            )
            second = _call(port, "POST", path)
            stored = tracker.store.get(ticket_id)

        assert first_status == 200
        first = json.loads(raw)
        assert first == {"spoken_summary": "A spoken script."}
        assert second[0] == 200
        assert second[1] == first
        assert replies == ["I fixed the widget."]
        assert stored is not None
        assert stored.comments[0].spoken_summary == "A spoken script."

    def test_it_answers_404_for_an_unknown_ticket_or_a_non_reply_comment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []

        def fake_script(
            reply: str, *, api_key: str, base_url: str | None = None
        ) -> str:
            calls.append(reply)
            return "A spoken script."

        monkeypatch.setattr(
            "symphony_linear.webui.summary.script_for_reply", fake_script
        )
        with _server(tmp_path, anthropic_api_key="sk-ant-test") as (
            port,
            tracker,
            _state,
            _wake,
        ):
            ticket_id, _reply_id = _reply_ticket(tracker)
            human = tracker.store.add_human_comment(ticket_id, "Thanks.")
            empty = tracker.post_comment(ticket_id, "", "final")
            paths = [
                "/api/v1/tickets/SYM-99/comments/c-1/spoken-summary",
                f"/api/v1/tickets/{ticket_id}/comments/missing/spoken-summary",
                f"/api/v1/tickets/{ticket_id}/comments/{human.id}/spoken-summary",
                f"/api/v1/tickets/{ticket_id}/comments/{empty.id}/spoken-summary",
            ]
            responses = [_call(port, "POST", path) for path in paths]

        for status, payload, _headers in responses:
            assert status == 404
            assert set(payload) == {"error", "hint"}
        assert calls == []

    def test_failed_generation_answers_502_stores_nothing_and_retries(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        outcomes: list[str | Exception | None] = [
            None,
            httpx.ConnectError("down"),
            "Recovered script.",
        ]
        calls: list[str] = []

        def fake_script(
            reply: str, *, api_key: str, base_url: str | None = None
        ) -> str | None:
            calls.append(reply)
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(
            "symphony_linear.webui.summary.script_for_reply", fake_script
        )
        with _server(tmp_path, anthropic_api_key="sk-ant-test") as (
            port,
            tracker,
            _state,
            _wake,
        ):
            ticket_id, comment_id = _reply_ticket(tracker)
            path = f"/api/v1/tickets/{ticket_id}/comments/{comment_id}/spoken-summary"
            failed = [_call(port, "POST", path), _call(port, "POST", path)]
            stored_after_failures = tracker.store.get(ticket_id)
            recovered = _call(port, "POST", path)
            stored_after_recovery = tracker.store.get(ticket_id)

        for status, payload, _headers in failed:
            assert status == 502
            assert set(payload) == {"error", "hint"}
        assert stored_after_failures is not None
        assert stored_after_failures.comments[0].spoken_summary is None
        assert recovered[0] == 200
        assert recovered[1] == {"spoken_summary": "Recovered script."}
        assert stored_after_recovery is not None
        assert stored_after_recovery.comments[0].spoken_summary == "Recovered script."
        assert calls == ["I fixed the widget."] * 3

    def test_a_post_waits_for_a_background_request_in_flight(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        started = threading.Event()
        release = threading.Event()
        post_entered = threading.Event()
        calls: list[str] = []

        def fake_script(
            reply: str, *, api_key: str, base_url: str | None = None
        ) -> str:
            calls.append(reply)
            started.set()
            assert release.wait(timeout=5)
            return "A spoken script."

        monkeypatch.setattr(
            "symphony_linear.webui.summary.script_for_reply", fake_script
        )
        original = summary.get_or_generate_spoken_summary

        def observe(*args: Any, **kwargs: Any) -> str | None:
            post_entered.set()
            return original(*args, **kwargs)

        monkeypatch.setattr(agent_api, "get_or_generate_spoken_summary", observe)
        with _server(tmp_path, anthropic_api_key="sk-ant-test") as (
            port,
            tracker,
            _state,
            _wake,
        ):
            ticket_id, comment_id = _reply_ticket(tracker)
            path = f"/api/v1/tickets/{ticket_id}/comments/{comment_id}/spoken-summary"
            background: list[str | None] = []
            background_errors: list[BaseException] = []

            def first() -> None:
                try:
                    background.append(
                        summary.get_or_generate_spoken_summary(
                            tracker.store,
                            ticket_id,
                            comment_id,
                            api_key="sk-ant-test",
                        )
                    )
                except BaseException as exc:
                    background_errors.append(exc)

            first_thread = threading.Thread(target=first)
            first_thread.start()
            assert started.wait(timeout=5)
            post_result: list[tuple[int, dict[str, Any], dict[str, str]]] = []

            def post() -> None:
                post_result.append(_call(port, "POST", path))

            post_thread = threading.Thread(target=post)
            post_thread.start()
            try:
                assert post_entered.wait(timeout=5)
            finally:
                release.set()
                post_thread.join(timeout=5)
                first_thread.join(timeout=5)
            stored = tracker.store.get(ticket_id)

        assert background_errors == []
        assert background == ["A spoken script."]
        assert post_result[0][0] == 200
        assert post_result[0][1] == {"spoken_summary": "A spoken script."}
        assert calls == ["I fixed the widget."]
        assert stored is not None
        assert stored.comments[0].spoken_summary == "A spoken script."


# ---------------------------------------------------------------------------
# The bearer exception still holds for every new route
# ---------------------------------------------------------------------------


class TestAuthOnEveryRoute:
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/api/v1/tickets"),
            ("POST", "/api/v1/tickets"),
            ("GET", "/api/v1/tickets/SYM-1"),
            ("PATCH", "/api/v1/tickets/SYM-1"),
            ("DELETE", "/api/v1/tickets/SYM-1"),
            ("POST", "/api/v1/tickets/SYM-1/start"),
            ("POST", "/api/v1/tickets/SYM-1/actions"),
            ("POST", "/api/v1/tickets/SYM-1/comments"),
            ("POST", "/api/v1/tickets/SYM-1/comments/c-1/spoken-summary"),
            ("POST", "/api/v1/tickets/SYM-1/seen"),
            ("POST", "/api/v1/tickets/SYM-1/files?name=a.txt"),
            ("POST", "/api/v1/tickets/SYM-1/upload-urls"),
            ("GET", "/api/v1/tickets/SYM-1/files/deadbeef-a.txt"),
            ("DELETE", "/api/v1/tickets/SYM-1/files/deadbeef-a.txt"),
            ("GET", "/api/v1/repos"),
            ("POST", "/api/v1/repos"),
            ("PATCH", "/api/v1/repos"),
            ("DELETE", "/api/v1/repos?url=x"),
            ("GET", "/api/v1/projects"),
            ("POST", "/api/v1/projects"),
            ("PATCH", "/api/v1/projects"),
            ("DELETE", "/api/v1/projects?url=x"),
            ("GET", "/api/v1/models"),
            ("GET", "/api/v1/voice"),
            ("POST", "/api/v1/speech"),
            ("GET", "/api/v1/speech/deadbeef"),
            ("POST", "/api/v1/dictation-keys"),
        ],
    )
    def test_every_route_needs_the_bearer_token(
        self, tmp_path: Path, method: str, path: str
    ) -> None:
        with _server(tmp_path) as (port, _t, _s, _wake):
            status, payload, _headers = _call(port, method, path, token=None)

        assert status == 401
        assert set(payload) == {"error", "hint"}
        assert "GET /api/v1" in payload["hint"]
