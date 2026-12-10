"""Tests for the voice mode endpoints.

The boundaries worth pinning are the gate (every new route is absent without
both keys), the queue's agreement with the home page (same order, the same
unread rule, failures left out), and the read-back cap that keeps the one
text-taking endpoint from becoming a general speech service.  Soniox is always
replaced by a fake stream, so no request leaves the process.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from symphony_linear.local_tracker import (
    STATE_DONE,
    STATE_IN_PROGRESS,
    STATE_NEEDS_INPUT,
    STATE_QA,
)
from symphony_linear.state import TicketState, TicketStatus
from symphony_linear.webui.routes import (
    SPEECH_TEXT_AUDIO_ROUTE,
    SPEECH_TEXT_ROUTE,
    TITLE_SPEECH_AUDIO_ROUTE,
    TITLE_SPEECH_ROUTE,
    VOICE_PAGE_ROUTE,
    VOICE_QUEUE_ROUTE,
    VOICE_REPLY_ROUTE,
    routes_for,
)
from tests.test_webui_server import _config, _origin, _request, _running_server

_ANTHROPIC_KEY = "sk-ant-test"
_SONIOX_KEY = "soniox-test"
_BOTH_KEYS = {
    "anthropic_api_key": _ANTHROPIC_KEY,
    "soniox_api_key": _SONIOX_KEY,
}

_VOICE_ROUTES = (
    VOICE_PAGE_ROUTE,
    VOICE_QUEUE_ROUTE,
    VOICE_REPLY_ROUTE,
    TITLE_SPEECH_ROUTE,
    TITLE_SPEECH_AUDIO_ROUTE,
    SPEECH_TEXT_ROUTE,
    SPEECH_TEXT_AUDIO_ROUTE,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeStream:
    """A stand-in for an open Soniox stream, with no network at all."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    def iter_chunks(self) -> Iterator[bytes]:
        yield from self._chunks

    def close(self) -> None:
        self.closed = True


def _fake_speech(
    monkeypatch: pytest.MonkeyPatch, chunks: list[bytes] | None = None
) -> list[str]:
    """Replace the route's Soniox call and return the texts it was given."""
    spoken: list[str] = []
    audio = chunks if chunks is not None else [b"mp3-bytes"]

    def fake_stream(
        text: str, *, api_key: str, voice: str, speed: float, region: str = "us"
    ) -> _FakeStream:
        spoken.append(text)
        return _FakeStream(audio)

    monkeypatch.setattr("symphony_linear.webui.clips.stream_speech", fake_stream)
    return spoken


def _write_ticket(
    workspace: Path,
    ticket_id: str,
    *,
    state: str,
    updated_at: str,
    title: str,
    comments: list[dict[str, Any]],
    seen: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    directory = workspace / "tickets"
    directory.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "id": ticket_id,
        "title": title,
        "description": "",
        "repo": "",
        "model": None,
        "state": state,
        "comments": comments,
        "seen_comment_id": seen,
        "created_at": updated_at,
        "updated_at": updated_at,
        "state_changed_at": updated_at,
    }
    if extra:
        payload.update(extra)
    (directory / f"{ticket_id}.json").write_text(json.dumps(payload))


def _comment(comment_id: str, body: str, kind: str | None) -> dict[str, Any]:
    return {"id": comment_id, "body": body, "kind": kind}


def _post_text(port: int, text: str) -> tuple[int, dict[str, str], bytes]:
    return _request(
        port,
        "POST",
        "/api/speech/text",
        headers={"Origin": _origin(port)},
        body=json.dumps({"text": text}).encode(),
    )


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


class TestGate:
    @pytest.mark.parametrize(
        ("anthropic_api_key", "soniox_api_key", "enabled"),
        [
            (None, None, False),
            (_ANTHROPIC_KEY, None, False),
            (None, _SONIOX_KEY, False),
            (_ANTHROPIC_KEY, _SONIOX_KEY, True),
        ],
    )
    def test_every_voice_route_needs_both_keys(
        self,
        anthropic_api_key: str | None,
        soniox_api_key: str | None,
        enabled: bool,
    ) -> None:
        config = _config(
            anthropic_api_key=anthropic_api_key,
            soniox_api_key=soniox_api_key,
        )
        for route in _VOICE_ROUTES:
            assert (route in routes_for(config)) is enabled

    @pytest.mark.parametrize("path", ["/voice", "/api/voice/queue"])
    def test_the_page_and_queue_are_404_without_speech(
        self, tmp_path: Path, path: str
    ) -> None:
        with _running_server(tmp_path) as (port, _tracker, _state):
            status, _headers, _body = _request(port, "GET", path)

        assert status == 404

    def test_every_voice_route_refuses_without_both_keys(self, tmp_path: Path) -> None:
        # A route table that was bypassed (a direct construction, or a later
        # change that forgets the conditional) must still not reach Soniox.
        with _running_server(tmp_path, routes=_VOICE_ROUTES) as (
            port,
            _tracker,
            _state,
        ):
            assert _request(port, "GET", "/voice")[0] == 404
            assert _request(port, "GET", "/api/voice/queue")[0] == 404
            assert _post_text(port, "Hello.")[0] == 404
            status, _headers, _body = _request(
                port,
                "POST",
                "/api/tickets/SYM-1/title-speech",
                headers={"Origin": _origin(port)},
                body=b"{}",
            )
            assert status == 404
            status, _headers, _body = _request(
                port,
                "POST",
                "/api/tickets/SYM-1/voice-reply",
                headers={"Origin": _origin(port)},
                body=b"{}",
            )

        assert status == 404


# ---------------------------------------------------------------------------
# The dock button and the page
# ---------------------------------------------------------------------------


class TestPage:
    def test_the_dock_offers_voice_mode_only_with_speech(self, tmp_path: Path) -> None:
        # The button is a mode beside New ticket, not a rail link or a header
        # icon, and the one element serves both layouts.  It is rendered only
        # when /voice exists, because without it the href would be a 404.
        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            _status, _headers, body = _request(port, "GET", "/")
        text = body.decode()
        assert 'class="btn dock-voice" href="/voice"' in text
        assert 'aria-label="Voice mode"' in text
        assert "dock-link--voice" not in text
        assert "voice-link" not in text

        with _running_server(tmp_path / "bare", **{"soniox_api_key": _SONIOX_KEY}) as (
            port,
            _tracker,
            _state,
        ):
            _status, _headers, body = _request(port, "GET", "/")
        assert 'href="/voice"' not in body.decode()

    def test_the_shell_carries_the_queue_addresses(self, tmp_path: Path) -> None:
        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            status, headers, body = _request(port, "GET", "/voice")

        assert status == 200
        assert headers["Cache-Control"] == "no-store"
        text = body.decode()
        assert 'data-api-queue="/api/voice/queue"' in text
        assert 'data-api-text="/api/speech/text"' in text
        # The page is a dead button without its behaviour script, and that one
        # needs the dictation core for the microphone half.
        assert "/static/voice.js" in text
        assert "/static/dictation.js" in text


# ---------------------------------------------------------------------------
# The queue
# ---------------------------------------------------------------------------


class TestTicketLink:
    """The ticket page's Voice mode link, which pins that ticket in the queue."""

    def _ticket(
        self,
        workspace: Path,
        *,
        state: str = STATE_NEEDS_INPUT,
        comments: list[dict[str, Any]] | None = None,
    ) -> None:
        _write_ticket(
            workspace,
            "SYM-1",
            state=state,
            updated_at="2026-11-20T10:00:00+00:00",
            title="Fix the widget",
            comments=(
                comments
                if comments is not None
                else [_comment("c-1", "I fixed it.", "final")]
            ),
        )

    def test_the_page_links_to_voice_mode_pinned_to_itself(
        self, tmp_path: Path
    ) -> None:
        # The reply is already heard, which is the whole point of the link: it
        # plays that reply anyway, so its presence must not depend on unreadness.
        _write_ticket(
            tmp_path,
            "SYM-1",
            state=STATE_NEEDS_INPUT,
            updated_at="2026-11-20T10:00:00+00:00",
            title="Fix the widget",
            comments=[_comment("c-1", "I fixed it.", "final")],
            seen="c-1",
        )
        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            status, _headers, body = _request(port, "GET", "/tickets/SYM-1")

        text = body.decode()
        assert status == 200
        assert (
            'class="btn voice-link" id="voice-link" href="/voice?ticket=SYM-1"' in text
        )
        assert 'aria-label="Voice mode"' in text
        assert 'title="Voice mode"' in text
        assert '<span class="voice-link-label">Voice mode</span>' in text

    def test_a_qa_ticket_gets_the_link(self, tmp_path: Path) -> None:
        self._ticket(tmp_path, state=STATE_QA)
        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            _status, _headers, body = _request(port, "GET", "/tickets/SYM-1")

        assert 'href="/voice?ticket=SYM-1"' in body.decode()

    @pytest.mark.parametrize("state", [STATE_IN_PROGRESS, STATE_DONE])
    def test_the_link_is_absent_outside_the_reply_states(
        self, tmp_path: Path, state: str
    ) -> None:
        # The voice-reply endpoint refuses these states, so a link would open a
        # page that cannot send the answer.
        self._ticket(tmp_path, state=state)
        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            _status, _headers, body = _request(port, "GET", "/tickets/SYM-1")

        assert 'id="voice-link"' not in body.decode()

    def test_a_ticket_with_no_reply_gets_no_link(self, tmp_path: Path) -> None:
        self._ticket(tmp_path, comments=[_comment("h-1", "Please look at this.", None)])
        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            _status, _headers, body = _request(port, "GET", "/tickets/SYM-1")

        assert 'id="voice-link"' not in body.decode()

    def test_the_link_is_absent_without_speech(self, tmp_path: Path) -> None:
        # /voice is not served without both keys, so the page must not link it.
        workspace = tmp_path / "bare"
        self._ticket(workspace)
        with _running_server(workspace, soniox_api_key=_SONIOX_KEY) as (
            port,
            _tracker,
            _state,
        ):
            _status, _headers, body = _request(port, "GET", "/tickets/SYM-1")

        assert 'href="/voice' not in body.decode()

    def test_the_poll_carries_the_link_once_a_reply_lands(self, tmp_path: Path) -> None:
        # A turn that finishes while the page is open must offer the link
        # without a reload, which is why the fragment rides in the poll.
        self._ticket(tmp_path, comments=[_comment("h-1", "Please look at this.", None)])
        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            tracker,
            _state,
        ):
            _status, _headers, body = _request(port, "GET", "/api/tickets/SYM-1")
            assert json.loads(body)["voice_html"] == ""

            tracker.post_comment("SYM-1", "I fixed it.", "final")
            status, _headers, body = _request(port, "GET", "/api/tickets/SYM-1")

        assert status == 200
        assert 'href="/voice?ticket=SYM-1"' in json.loads(body)["voice_html"]


class TestQueue:
    def _seed(self, workspace: Path) -> None:
        # Ordered by updated_at: SYM-2 is read, SYM-4 is not Needs Input, SYM-5
        # was read before a human replied, SYM-6 has no agent reply, SYM-7's
        # last turn failed but its reply is unread, SYM-8 failed after its reply
        # had been heard, and SYM-3 and SYM-1 are otherwise left to read.
        _write_ticket(
            workspace,
            "SYM-1",
            state=STATE_NEEDS_INPUT,
            updated_at="2026-11-20T10:00:00+00:00",
            title="First unread",
            comments=[_comment("c-1", "I fixed the first.", "final")],
        )
        _write_ticket(
            workspace,
            "SYM-2",
            state=STATE_NEEDS_INPUT,
            updated_at="2026-11-20T13:00:00+00:00",
            title="Already heard",
            comments=[_comment("c-2", "I fixed the second.", "final")],
            seen="c-2",
        )
        _write_ticket(
            workspace,
            "SYM-3",
            state=STATE_NEEDS_INPUT,
            updated_at="2026-11-20T12:00:00+00:00",
            title="Second unread",
            comments=[_comment("c-3", "I fixed the third.", "final")],
        )
        _write_ticket(
            workspace,
            "SYM-4",
            state=STATE_IN_PROGRESS,
            updated_at="2026-11-20T14:00:00+00:00",
            title="Still working",
            comments=[_comment("c-4", "I am still working.", "final")],
        )
        _write_ticket(
            workspace,
            "SYM-5",
            state=STATE_NEEDS_INPUT,
            updated_at="2026-11-20T11:00:00+00:00",
            title="Heard then answered",
            comments=[
                _comment("c-5", "I fixed the fifth.", "final"),
                _comment("h-5", "Thanks.", None),
            ],
            seen="c-5",
        )
        _write_ticket(
            workspace,
            "SYM-6",
            state=STATE_NEEDS_INPUT,
            updated_at="2026-11-20T09:00:00+00:00",
            title="No reply yet",
            comments=[_comment("h-6", "Please look at this.", None)],
        )
        _write_ticket(
            workspace,
            "SYM-7",
            state=STATE_NEEDS_INPUT,
            updated_at="2026-11-20T08:00:00+00:00",
            title="Failed turn with an unread reply",
            comments=[_comment("c-7", "I fixed it before a later failure.", "final")],
        )
        _write_ticket(
            workspace,
            "SYM-8",
            state=STATE_NEEDS_INPUT,
            updated_at="2026-11-20T07:00:00+00:00",
            title="Failed turn with a heard reply",
            comments=[_comment("c-8", "I fixed it.", "final")],
            seen="c-8",
        )
        # In QA, so the home page never offers it; a ticket page can still pin
        # it, which is why the pinned list accepts QA tickets.
        _write_ticket(
            workspace,
            "SYM-9",
            state=STATE_QA,
            updated_at="2026-11-20T06:00:00+00:00",
            title="Waiting in QA",
            comments=[_comment("c-9", "I fixed it.", "final")],
            seen="c-9",
        )

    def _failed_entry(self, ticket_id: str) -> TicketState:
        return TicketState(
            ticket_id=ticket_id,
            ticket_identifier=ticket_id,
            repo_url="",
            workspace_path="",
            branch="",
            status=TicketStatus.failed,
        )

    def test_lists_the_unread_needs_input_tickets_in_home_order(
        self, tmp_path: Path
    ) -> None:
        self._seed(tmp_path)
        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            tracker,
            state,
        ):
            # A failed turn does not hide an earlier unread reply; a failed
            # turn whose reply was already heard still stays out.
            state.upsert(self._failed_entry("SYM-7"))
            state.upsert(self._failed_entry("SYM-8"))
            status, headers, body = _request(port, "GET", "/api/voice/queue")

            # A queue read must not advance the marker it reads.
            unchanged = tracker.store.get("SYM-1")
            assert unchanged is not None
            assert unchanged.seen_comment_id is None

        assert status == 200
        assert headers["Content-Type"] == "application/json; charset=utf-8"
        assert headers["Cache-Control"] == "no-store"
        assert json.loads(body) == [
            {
                "id": "SYM-3",
                "identifier": "SYM-3",
                "state": STATE_NEEDS_INPUT,
                "title": "Second unread",
                "url": "/tickets/SYM-3",
                "comment_id": "c-3",
                "reply_speech_url": "/api/tickets/SYM-3/comments/c-3/speech",
                "title_speech_url": "/api/tickets/SYM-3/title-speech",
                "seen_url": "/api/tickets/SYM-3/seen",
                "reply_url": "/api/tickets/SYM-3/voice-reply",
                "state_url": "/api/tickets/SYM-3/state",
            },
            {
                "id": "SYM-1",
                "identifier": "SYM-1",
                "state": STATE_NEEDS_INPUT,
                "title": "First unread",
                "url": "/tickets/SYM-1",
                "comment_id": "c-1",
                "reply_speech_url": "/api/tickets/SYM-1/comments/c-1/speech",
                "title_speech_url": "/api/tickets/SYM-1/title-speech",
                "seen_url": "/api/tickets/SYM-1/seen",
                "reply_url": "/api/tickets/SYM-1/voice-reply",
                "state_url": "/api/tickets/SYM-1/state",
            },
            {
                "id": "SYM-7",
                "identifier": "SYM-7",
                "state": STATE_NEEDS_INPUT,
                "title": "Failed turn with an unread reply",
                "url": "/tickets/SYM-7",
                "comment_id": "c-7",
                "reply_speech_url": "/api/tickets/SYM-7/comments/c-7/speech",
                "title_speech_url": "/api/tickets/SYM-7/title-speech",
                "seen_url": "/api/tickets/SYM-7/seen",
                "reply_url": "/api/tickets/SYM-7/voice-reply",
                "state_url": "/api/tickets/SYM-7/state",
            },
        ]

    def test_the_queue_is_empty_when_every_reply_was_heard(
        self, tmp_path: Path
    ) -> None:
        _write_ticket(
            tmp_path,
            "SYM-1",
            state=STATE_NEEDS_INPUT,
            updated_at="2026-11-20T10:00:00+00:00",
            title="Heard",
            comments=[_comment("c-1", "Done.", "final")],
            seen="c-1",
        )
        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            status, _headers, body = _request(port, "GET", "/api/voice/queue")

        assert status == 200
        assert json.loads(body) == []

    def test_a_pinned_ticket_comes_first_even_when_already_heard(
        self, tmp_path: Path
    ) -> None:
        # The ticket page's Voice mode link asks for one ticket by name, so the
        # unread rule does not apply to it; the rest of the queue is unchanged.
        self._seed(tmp_path)
        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            status, _headers, body = _request(
                port, "GET", "/api/voice/queue?ticket=SYM-2"
            )

        assert status == 200
        items = json.loads(body)
        assert [item["id"] for item in items] == ["SYM-2", "SYM-3", "SYM-1", "SYM-7"]
        assert items[0] == {
            "id": "SYM-2",
            "identifier": "SYM-2",
            "state": STATE_NEEDS_INPUT,
            "title": "Already heard",
            "url": "/tickets/SYM-2",
            "comment_id": "c-2",
            "reply_speech_url": "/api/tickets/SYM-2/comments/c-2/speech",
            "title_speech_url": "/api/tickets/SYM-2/title-speech",
            "seen_url": "/api/tickets/SYM-2/seen",
            "reply_url": "/api/tickets/SYM-2/voice-reply",
            "state_url": "/api/tickets/SYM-2/state",
        }

    def test_a_pinned_ticket_is_offered_once(self, tmp_path: Path) -> None:
        # A pinned ticket the normal queue would also offer must not appear
        # twice: the pin takes it out of the rest of the list.
        self._seed(tmp_path)
        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            status, _headers, body = _request(
                port, "GET", "/api/voice/queue?ticket=SYM-3"
            )

        assert status == 200
        assert [item["id"] for item in json.loads(body)] == [
            "SYM-3",
            "SYM-1",
            "SYM-7",
        ]

    def test_a_pinned_qa_ticket_is_readable(self, tmp_path: Path) -> None:
        # QA is one of the states the voice-reply endpoint accepts, and the
        # home list never offers a QA ticket, so the pin is the only way one
        # reaches voice mode.
        self._seed(tmp_path)
        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            status, _headers, body = _request(
                port, "GET", "/api/voice/queue?ticket=SYM-9"
            )

        assert status == 200
        items = json.loads(body)
        assert [item["id"] for item in items] == ["SYM-9", "SYM-3", "SYM-1", "SYM-7"]
        assert items[0]["state"] == STATE_QA

    @pytest.mark.parametrize("ticket_id", ["SYM-4", "SYM-6", "SYM-404", ""])
    def test_an_ineligible_or_unknown_pin_is_ignored(
        self, tmp_path: Path, ticket_id: str
    ) -> None:
        # In Progress, no agent reply yet, unknown id, and an empty value: the
        # queue must answer as it does without the parameter rather than fail.
        self._seed(tmp_path)
        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            status, _headers, body = _request(
                port, "GET", f"/api/voice/queue?ticket={ticket_id}"
            )

        assert status == 200
        assert [item["id"] for item in json.loads(body)] == [
            "SYM-3",
            "SYM-1",
            "SYM-7",
        ]


# ---------------------------------------------------------------------------
# The voice reply
# ---------------------------------------------------------------------------


class TestVoiceReply:
    def test_it_leaves_the_browser_composer_alone(self, tmp_path: Path) -> None:
        answers = {
            "comment_id": "c-1",
            "questions": [
                {
                    "question_index": 0,
                    "selected": [1],
                    "edits": {},
                    "other": "",
                    "other_chosen": False,
                }
            ],
        }
        _write_ticket(
            tmp_path,
            "SYM-1",
            state=STATE_NEEDS_INPUT,
            updated_at="2026-11-20T10:00:00+00:00",
            title="Fix the widget",
            comments=[_comment("c-1", "I fixed it.", "final")],
            extra={
                "reply_draft": "Draft from another tab",
                "reply_answers": answers,
                "pending_files": [
                    {
                        "name": "abc123-screenshot.png",
                        "original_name": "screenshot.png",
                        "size": 4,
                    }
                ],
            },
        )
        path = "/api/tickets/SYM-1/voice-reply"
        payload = json.dumps({"body": "Voice answer.", "token": "voice-token"}).encode()

        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            tracker,
            _state,
        ):
            status, _headers, body = _request(
                port,
                "POST",
                path,
                headers={"Origin": _origin(port)},
                body=payload,
            )
            assert status == 200
            assert json.loads(body)["duplicate"] is False

            ticket = tracker.store.get("SYM-1")
            assert ticket is not None
            assert ticket.comments[-1].body == "Voice answer."
            assert ticket.comments[-1].files == []
            # The browser's work belongs to the browser: a voice reply neither
            # clears the draft nor moves its answers or pending attachments.
            assert ticket.reply_draft == "Draft from another tab"
            assert ticket.reply_answers is not None
            assert ticket.reply_answers.model_dump() == answers
            assert [record.name for record in ticket.pending_files] == [
                "abc123-screenshot.png"
            ]

            # A retry of the same token reports the first commit, not a second
            # comment.
            status, _headers, body = _request(
                port,
                "POST",
                path,
                headers={"Origin": _origin(port)},
                body=payload,
            )
            assert status == 200
            assert json.loads(body)["duplicate"] is True
            stored = tracker.store.get("SYM-1")
            assert stored is not None
            assert len(stored.comments) == 2


# ---------------------------------------------------------------------------
# The title clip
# ---------------------------------------------------------------------------


class TestTitleSpeech:
    def _ticket(self, workspace: Path) -> None:
        _write_ticket(
            workspace,
            "SYM-1",
            state=STATE_NEEDS_INPUT,
            updated_at="2026-11-20T10:00:00+00:00",
            title="Fix the widget",
            comments=[_comment("c-1", "I fixed it.", "final")],
        )

    def test_speaks_the_heading_and_a_repeat_costs_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spoken = _fake_speech(monkeypatch)
        self._ticket(tmp_path)

        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            path = "/api/tickets/SYM-1/title-speech"
            for _ in range(2):
                status, _headers, body = _request(
                    port,
                    "POST",
                    path,
                    headers={"Origin": _origin(port)},
                    body=b"{}",
                )
                assert status == 200
                assert json.loads(body) == {"url": path}

            status, headers, audio = _request(port, "GET", path)

        # One Soniox call for the pair, and the title was not sent through
        # Anthropic at all.
        assert spoken == ["Ticket: Fix the widget"]
        assert status == 200
        assert headers["Content-Type"] == "audio/mpeg"
        assert headers["Cache-Control"] == "no-store"
        assert audio == b"mp3-bytes"

    def test_a_long_title_is_capped_at_a_word_boundary(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spoken = _fake_speech(monkeypatch)
        _write_ticket(
            tmp_path,
            "SYM-1",
            state=STATE_NEEDS_INPUT,
            updated_at="2026-11-20T10:00:00+00:00",
            title="word " * 80,
            comments=[_comment("c-1", "I fixed it.", "final")],
        )
        path = "/api/tickets/SYM-1/title-speech"

        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            for _ in range(2):
                status, _headers, _body = _request(
                    port,
                    "POST",
                    path,
                    headers={"Origin": _origin(port)},
                    body=b"{}",
                )
                assert status == 200

        # One Soniox call: the repeat is served from the cache.
        assert len(spoken) == 1
        cap = 200
        assert len(spoken[0]) <= cap
        assert spoken[0].startswith("Ticket: word")
        assert not spoken[0].endswith(" ")
        assert spoken[0].split()[-1] == "word"

    def test_the_project_name_comes_first_and_survives_a_long_title(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spoken = _fake_speech(monkeypatch)
        _write_ticket(
            tmp_path,
            "SYM-1",
            state=STATE_NEEDS_INPUT,
            updated_at="2026-11-20T10:00:00+00:00",
            title="word " * 80,
            comments=[_comment("c-1", "I fixed it.", "final")],
            extra={"repo": "https://github.com/owner/widgets.git"},
        )

        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            # The derived owner/name label: the owner is not spoken.
            status, _headers, _body = _request(
                port,
                "POST",
                "/api/tickets/SYM-1/title-speech",
                headers={"Origin": _origin(port)},
                body=b"{}",
            )
            assert status == 200

        assert spoken[0].startswith("Project: widgets. Ticket: word")
        assert len(spoken[0]) <= 200

    def test_an_unknown_ticket_is_a_404(self, tmp_path: Path) -> None:
        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            status, _headers, body = _request(
                port,
                "POST",
                "/api/tickets/SYM-404/title-speech",
                headers={"Origin": _origin(port)},
                body=b"{}",
            )

        assert status == 404
        assert json.loads(body) == {"error": "Ticket not found."}

    def test_the_get_is_a_404_before_the_post(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spoken = _fake_speech(monkeypatch)
        self._ticket(tmp_path)

        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            status, _headers, body = _request(
                port, "GET", "/api/tickets/SYM-1/title-speech"
            )

        assert status == 404
        assert json.loads(body) == {"error": "No audio for that title."}
        assert spoken == []


# ---------------------------------------------------------------------------
# Reading text back
# ---------------------------------------------------------------------------


class TestReadBack:
    def test_rejects_empty_and_overlong_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spoken = _fake_speech(monkeypatch)
        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            for text in ("", "   ", "x" * 2001):
                status, _headers, body = _post_text(port, text)
                assert status == 400, text[:10]
                assert "error" in json.loads(body)

        assert spoken == []

    def test_text_that_cannot_be_utf8_is_a_400(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spoken = _fake_speech(monkeypatch)
        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            status, _headers, body = _post_text(port, "\ud800")

        assert status == 400
        assert "error" in json.loads(body)
        assert spoken == []

    def test_the_limit_is_inclusive_and_the_url_carries_the_hash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spoken = _fake_speech(monkeypatch)
        text = "x" * 2000
        digest = hashlib.sha256(text.encode()).hexdigest()
        path = f"/api/speech/text/{digest}"

        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            status, _headers, body = _post_text(port, text)
            assert status == 200
            assert json.loads(body) == {"url": path}

            # A second POST of the same text answers from the cache.
            status, _headers, body = _post_text(port, text)
            assert status == 200
            assert json.loads(body) == {"url": path}

            status, headers, audio = _request(port, "GET", path)

        assert spoken == [text]
        assert status == 200
        assert headers["Content-Type"] == "audio/mpeg"
        assert audio == b"mp3-bytes"

    def test_a_get_for_text_that_was_never_spoken_is_a_404(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spoken = _fake_speech(monkeypatch)
        path = "/api/speech/text/" + hashlib.sha256(b"never").hexdigest()

        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            status, _headers, body = _request(port, "GET", path)

        assert status == 404
        assert json.loads(body) == {"error": "No audio for that text."}
        assert spoken == []

    def test_the_post_is_same_origin_guarded(self, tmp_path: Path) -> None:
        with _running_server(tmp_path, **dict(_BOTH_KEYS)) as (
            port,
            _tracker,
            _state,
        ):
            status, _headers, _body = _request(
                port,
                "POST",
                "/api/speech/text",
                body=json.dumps({"text": "Hello."}).encode(),
            )

        assert status == 403
