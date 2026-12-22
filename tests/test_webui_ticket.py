"""Tests for the ticket page, its reply composer and its state actions.

The server runs for real on an ephemeral port, reusing the fixtures of
``tests.test_webui_server``.  Comments are created through ``LocalTracker`` so
the footer and the stored ``kind`` match what the orchestrator writes.
"""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from html import escape
from pathlib import Path
from typing import Iterator
from unittest.mock import Mock
from urllib.parse import urlencode

import pytest

from symphony_linear.db import WorkspaceDatabase, database_path
from symphony_linear.linear import Comment
from symphony_linear.local_tracker import (
    STATE_DONE,
    STATE_IN_PROGRESS,
    STATE_NEEDS_INPUT,
    STATE_PARKED,
    STATE_QA,
    LocalComment,
    LocalFile,
    LocalTicket,
    LocalTicketStore,
    LocalTracker,
)
from symphony_linear.presence import TicketPresence
from symphony_linear.state import StateManager, TicketStatus, load_state
from symphony_linear.tracker import ReplyMetadata, TransitionTarget
from symphony_linear.turn_activity import TurnActivity
from symphony_linear.webui.server import WebUIServer
from symphony_linear.webui.ticket import _reply_meta, build_entries, entry_for
from tests.test_webui_server import (
    _config,
    _origin,
    _page_body,
    _request,
    _state_entry,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@contextmanager
def _server(
    tmp_path: Path,
    presence: TicketPresence | None = None,
    turn_activity: TurnActivity | None = None,
    models: dict[str, str] | None = None,
) -> Iterator[tuple[int, LocalTracker, StateManager, Mock]]:
    tracker = LocalTracker(tmp_path, presence=presence)
    state = load_state(tmp_path)
    wake = Mock()
    server = WebUIServer(
        store=tracker.store,
        state=state,
        config=_config(models=models),
        on_wake=wake,
        port=0,
        presence=presence,
        turn_activity=turn_activity,
    )
    server.start()
    try:
        port = server.bound_port
        assert port is not None
        yield port, tracker, state, wake
    finally:
        server.stop()


def _ticket(
    store: LocalTicketStore,
    *,
    state: str = STATE_NEEDS_INPUT,
    title: str = "A ticket",
    description: str = "Ticket **text**",
    repo: str = "https://github.com/stavros/symphony.git",
    model: str | None = "sonnet-4.5",
) -> LocalTicket:
    ticket = store.create_draft(
        title=title, description=description, repo=repo, model=model
    )
    store.set_state(ticket.id, state)
    return ticket


def _reply(
    tracker: LocalTracker,
    ticket_id: str,
    body: str,
    *,
    context_tokens: int | None = None,
    requested_model: str | None = None,
    used_model: str | None = None,
) -> Comment:
    """Post an agent reply the way the daemon now does: fields and footer."""
    kind = (
        f"context: {context_tokens:,} tokens" if context_tokens is not None else "final"
    )
    if requested_model:
        kind += f" · model: {requested_model}"
    return tracker.post_comment(
        ticket_id,
        body,
        kind,
        reply_metadata=ReplyMetadata(
            context_tokens=context_tokens,
            requested_model=requested_model,
            used_model=used_model,
        ),
    )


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


def _page(port: int, ticket_id: str) -> str:
    status, _headers, body = _request(port, "GET", f"/tickets/{ticket_id}")
    assert status == 200
    return body.decode()


def _stored_ticket(tmp_path: Path, ticket_id: str) -> str:
    database = WorkspaceDatabase(database_path(tmp_path))
    with database.transaction() as connection:
        row = connection.execute(
            "SELECT payload FROM local_tickets WHERE ticket_id = ?",
            (ticket_id,),
        ).fetchone()
    assert row is not None
    return str(row["payload"])


#: Two aliases, enough to prove the select offers the configured aliases and
#: preselects the stored one.
_MODELS = {
    "sonnet": "anthropic/claude-sonnet-4-5",
    "opus": "anthropic/claude-opus-5",
}


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


class TestTicketPage:
    def test_header_and_details_use_the_state_entry(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, state, _wake):
            ticket = _ticket(tracker.store)
            state.upsert(
                _state_entry(
                    ticket.id,
                    branch="symphony/sym-1",
                    workspace_path="/tmp/workspaces/sym-1",
                    session_id="0f3c9a1e",
                )
            )

            text = _page(port, ticket.id)

        assert "<dt>Ticket</dt><dd>SYM-1</dd>" in text
        assert "A ticket" in text
        assert "stavros/symphony" in text
        assert "state--input" in text
        assert "Needs input" in text
        assert "symphony/sym-1" in text
        assert "sonnet-4.5" in text
        assert "/tmp/workspaces/sym-1" in text
        assert "0f3c9a1e" in text
        assert 'data-copy="/tmp/workspaces/sym-1"' in text
        assert 'data-copy="0f3c9a1e"' in text
        # The compact bar's state tag is a copy with its own id: the poll
        # addresses #state-tag by id, so a second one would be replaced in the
        # wrong place (or not at all).
        assert text.count('id="state-tag"') == 1
        assert text.count('id="compact-state-tag"') == 1

    def test_details_links_to_the_managed_projects_secrets(
        self, tmp_path: Path
    ) -> None:
        secrets = tmp_path / "secrets" / "github.com" / "acme" / "api.env"
        secrets.parent.mkdir(parents=True)
        secrets.write_text("DATABASE_URL=x\nTOKEN=y\n")
        with _server(tmp_path) as (port, tracker, _state, _wake):
            tracker.store.add_repo("acme/api", "API")
            managed = _ticket(tracker.store, repo="acme/api")
            tracker.store.add_repo("https://example.com/team/app.git", "App")
            no_secrets = _ticket(tracker.store, repo="https://example.com/team/app.git")
            unmanaged = _ticket(tracker.store, repo="https://github.com/other/repo.git")

            managed_text = _page(port, managed.id)
            no_secrets_text = _page(port, no_secrets.id)
            unmanaged_text = _page(port, unmanaged.id)

        assert "<dt>Secrets</dt>" in managed_text
        assert 'href="/projects/secrets?url=acme%2Fapi"' in managed_text
        assert "2 · Manage" in managed_text
        assert (
            'href="/projects/secrets?url=https%3A%2F%2Fexample.com%2Fteam%2Fapp.git"'
            in no_secrets_text
        )
        assert ">Manage</a>" in no_secrets_text
        assert "/projects/secrets" not in unmanaged_text

    def test_all_comment_kinds_render_as_their_entry_type(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(
                tracker.store,
                description="The description with a [link](https://example.com).",
            )
            tracker.post_comment(
                ticket.id,
                "**Symphony**\n- workspace: `/tmp/secret-workspace`\n"
                "- session: _pending_",
                "workspace",
            )
            tracker.store.add_human_comment(ticket.id, "A human reply")
            _reply(
                tracker,
                ticket.id,
                "# Summary\n\nThe reply body.",
                context_tokens=37_074,
                requested_model="sonnet-4.5",
                used_model="anthropic/claude-sonnet-4-5",
            )
            tracker.post_comment(
                ticket.id,
                "**Symphony error**: The AI turn failed:\n```\nboom\n```",
                "error",
            )
            tracker.post_comment(
                ticket.id,
                "**Workspace not clean — I did not delete it.**\n\n"
                "This ticket has work:\n\n```\n M uncommitted.txt\n```\n\n"
                "I moved the ticket back to **Needs Input**.",
                "cleanup",
            )
            tracker.post_comment(
                ticket.id,
                "**Symphony**: Restarted — re-running the last turn "
                "(attempt 1 of 3), no reply needed.",
                "restart",
            )
            tracker.post_comment(
                ticket.id,
                "**Restored**\n- workspace: `/tmp/secret-workspace`\n- session: `abc`",
                "workspace",
            )

            text = _page(port, ticket.id)

        # The description is the first user entry and is rendered Markdown.
        assert (
            '<p>The description with a <a href="https://example.com">link</a>.</p>'
            in text
        )
        assert text.index("Ticket text") < text.index("A human reply")
        assert text.index("A human reply") < text.index("The reply body.")

        # Agent reply: sectioned Markdown plus the tokens and model metadata.
        assert "entry--agent" in text
        assert '<details class="sec">' in text
        # The header abbreviates the count; the exact one is the hover text,
        # with the model the harness reported for the turn.
        assert ">37k tok<" in text
        assert 'title="37,074 tokens of context · anthropic/claude-sonnet-4-5"' in text
        assert "sonnet-4.5" in text
        assert "Open all" in text
        assert "Close all" in text
        # The Details panel carries the real model too, which is the only path
        # to it on a phone.
        assert "<dt>Last ran on</dt>" in text
        assert '<dd id="ticket-last-ran-on">anthropic/claude-sonnet-4-5</dd>' in text

        # Error and warning alerts, and the notice variants.
        assert "alert--error" in text
        assert "Symphony error" in text
        assert "boom" in text
        assert "alert--warn" in text
        assert "uncommitted.txt" in text
        assert "Session restored" in text
        assert "Workspace ready" in text
        assert "Restarted — re-running the last turn" in text

        # The workspace metadata comment is a notice, not a printed body, and
        # no footer leaks into the page.
        assert "/tmp/secret-workspace" not in text
        assert "*Symphony ·" not in text
        assert text.count('<p class="notice">') == 3

    @pytest.mark.parametrize(
        ("tokens", "label"),
        [
            pytest.param(0, "0 tok", id="zero"),
            pytest.param(850, "850 tok", id="exact-below-a-thousand"),
            pytest.param(999, "999 tok", id="largest-below-a-thousand"),
            pytest.param(1_499, "1k tok", id="rounds-down"),
            # Half up: 2,500 becomes 3k, whereas Python's round() rounds a
            # half to even and would leave it at 2k.
            pytest.param(2_500, "3k tok", id="half-up"),
            pytest.param(73_968, "74k tok", id="rounds-up"),
        ],
    )
    def test_the_context_label_is_short_and_keeps_the_exact_hover(
        self, tokens: int, label: str
    ) -> None:
        comment = LocalComment(
            id="c1",
            body="reply",
            kind="context: 0 tokens",
            context_tokens=tokens,
        )
        (item,) = _reply_meta(comment)
        assert item.text == label
        assert item.title == f"{tokens:,} tokens of context"

    def test_the_hover_names_the_model_the_turn_used(self) -> None:
        comment = LocalComment(
            id="c1",
            body="reply",
            kind="context: 1,234 tokens",
            context_tokens=1_234,
            used_model="anthropic/claude-opus-5",
        )

        (item,) = _reply_meta(comment)

        assert item.title == ("1,234 tokens of context · anthropic/claude-opus-5")

    def test_a_reply_without_a_stored_count_has_no_header_metadata(self) -> None:
        comment = LocalComment(id="c1", body="reply", kind="final")

        assert _reply_meta(comment) == ()

    @pytest.mark.parametrize(
        ("body", "expected_text", "folded"),
        [
            pytest.param(
                "**Symphony error**: The AI turn failed:\n```\n"
                + "\n".join(f"trace line {n}" for n in range(20))
                + "\n```",
                "trace line 19",
                True,
                id="long",
            ),
            pytest.param(
                "**Symphony error**: The AI turn timed out (idle 1200s).",
                "The AI turn timed out",
                False,
                id="short",
            ),
        ],
    )
    def test_an_error_is_folded_only_when_it_is_long(
        self, tmp_path: Path, body: str, expected_text: str, folded: bool
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store)
            tracker.post_comment(ticket.id, body, "error")
            text = _page(port, ticket.id)

        assert expected_text in text
        assert ("Show details" in text) is folded

    def test_copy_buttons_carry_the_stored_markdown(self, tmp_path: Path) -> None:
        description = "Ticket **text**\n\n```\nfenced\n```"
        human = "A human reply\nline two"
        reply = "# Summary\n\nDone.\n\n```python\nprint(1)\n```"
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store, description=description)
            tracker.store.add_human_comment(ticket.id, human)
            tracker.post_comment(ticket.id, reply, "final")
            tracker.post_comment(
                ticket.id, "**Symphony**\n- workspace: `/tmp/w`", "workspace"
            )

            text = _page(port, ticket.id)

        # The stored body, not the rendered HTML, is what a paste must produce.
        for markdown in (description, human, reply):
            assert f'data-copy="{escape(markdown)}"' in text
        # The stored agent body ends with the bot footer, which is presentation.
        assert "*Symphony" not in text
        # Notices have no stored body of their own, so they get no control.
        assert text.count('aria-label="Copy the Markdown"') == 3

    def test_the_note_script_and_composer_count_load_with_the_composer(
        self, tmp_path: Path
    ) -> None:
        # notes.js must run before ticket.js, which asks SymNotes for the
        # snapshot it autosaves and the blocks it sends.  The count line is
        # only on a page with a composer, because a note can only be written
        # while a reply can be sent.
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store)
            page = _page(port, ticket.id)
            tracker.store.set_state(ticket.id, STATE_DONE)
            finished = _page(port, ticket.id)

        script = re.compile(r'<script src="/static/notes\.js\?v=\d+" defer></script>')
        assert script.search(page) is not None
        assert page.index("notes.js") < page.index("ticket.js")
        assert '<p class="note-count" id="note-count" hidden></p>' in page
        assert script.search(finished) is not None
        assert 'id="note-count"' not in finished

    def test_the_ticket_page_is_not_cached(self, tmp_path: Path) -> None:
        # The page embeds one-time send tokens; a cached copy restored after
        # Back would carry tokens the server has already accepted.
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store)
            status, headers, _body = _request(port, "GET", f"/tickets/{ticket.id}")

        assert status == 200
        assert headers["Cache-Control"] == "no-store"

    def test_draft_redirects_to_the_editor(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = tracker.store.create_draft(description="draft")
            status, headers, _body = _request(port, "GET", f"/tickets/{ticket.id}")

        assert status == 303
        assert headers["Location"] == f"/tickets/{ticket.id}/edit"

    @pytest.mark.parametrize(
        ("state", "class_name", "bar_text"),
        [
            (STATE_DONE, "state--done", "This ticket is done."),
            (STATE_PARKED, "state--parked", "This ticket is parked."),
        ],
    )
    def test_a_finished_page_has_no_composer_and_offers_reopen(
        self, tmp_path: Path, state: str, class_name: str, bar_text: str
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store, state=state)
            text = _page(port, ticket.id)

        assert 'class="composer"' not in text
        assert 'class="readonly"' in text
        assert bar_text in text
        assert 'value="reopen"' in text
        assert "Reopen" in text
        assert class_name in text

    def test_in_progress_page_shows_working_and_stop_in_sends_place(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store, state=STATE_IN_PROGRESS)
            text = _page(port, ticket.id)

        assert 'class="working"' in text
        assert "Working, " in text
        # Send is absent, not disabled: posting a reply mid-turn is a no-op the
        # daemon discards, so there is nothing to disable.
        assert 'id="act-send"' not in text
        assert (
            'class="btn btn--primary" type="submit" form="ticket-state-stop" id="act-stop"'
            in text
        )
        # The status slot stays for the upload warning.
        assert 'id="send-reason"' in text
        assert "The agent is working" not in text
        assert 'value="stop"' in text
        assert "state--progress" in text
        # The Change state menu has nothing to offer while a turn runs.
        assert 'id="state-menu-button"' not in text
        assert 'id="state-menu"' not in text

    def test_working_line_shows_the_age_of_the_last_agent_output(
        self, tmp_path: Path
    ) -> None:
        activity = TurnActivity()
        with _server(tmp_path, turn_activity=activity) as (port, tracker, _s, _w):
            ticket = _ticket(tracker.store, state=STATE_IN_PROGRESS)
            activity.record_output(ticket.id)
            text = _page(port, ticket.id)

        assert re.search(r"Working, [^<]* · last output \d+ s ago</p>", text)

    def test_the_output_age_is_absent_before_the_first_chunk_and_outside_in_progress(
        self, tmp_path: Path
    ) -> None:
        activity = TurnActivity()
        with _server(tmp_path, turn_activity=activity) as (port, tracker, _s, _w):
            # A left-over record must not leak onto a ticket that is not running.
            waiting = _ticket(tracker.store)
            activity.record_output(waiting.id)
            waiting_text = _page(port, waiting.id)

            running = _ticket(tracker.store, state=STATE_IN_PROGRESS)
            running_text = _page(port, running.id)

        assert "last output" not in waiting_text
        assert "Working, " in running_text
        assert "last output" not in running_text

    def test_qa_page_offers_back_to_needs_input(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store, state=STATE_QA)
            text = _page(port, ticket.id)

        assert "state--qa" in text
        assert "Back to Needs Input" in text
        assert "Send to QA" not in _page_body(text)

    def test_projectless_page_does_not_offer_qa(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = tracker.store.create_started_draft(
                title="No project", description="Body", no_project=True
            )
            tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
            text = _page(port, ticket.id)

        body = _page_body(text)
        assert "No project" in text
        assert 'id="act-done"' in body
        assert 'id="act-park"' in body
        assert 'id="act-qa"' not in body
        assert 'id="ticket-state-qa"' not in body
        assert "Send to QA" not in body

    def test_send_moves_the_keyboard_hint_into_its_title(self, tmp_path: Path) -> None:
        """Both reply states hide the visible hint; the title carries it."""
        with _server(tmp_path) as (port, tracker, _state, _wake):
            texts = [
                _page(port, _ticket(tracker.store, state=state).id)
                for state in (STATE_NEEDS_INPUT, STATE_QA)
            ]

        for text in texts:
            assert "kbd-hint" not in text
            assert 'id="act-send" title="Send (Ctrl+Enter)"' in text

    @pytest.mark.parametrize(
        ("state", "buttons"),
        [
            (STATE_IN_PROGRESS, {"act-stop": ("sn", "Stop (s n)")}),
            (
                STATE_NEEDS_INPUT,
                {
                    "act-done": ("sd", "Done (s d)"),
                    "act-park": ("sp", "Park (s p)"),
                    "act-qa": ("sq", "Send to QA (s q)"),
                },
            ),
            (
                STATE_QA,
                {
                    "act-done": ("sd", "Done (s d)"),
                    "act-park": ("sp", "Park (s p)"),
                    "act-needs-input": ("sn", "Back to Needs Input (s n)"),
                },
            ),
            (STATE_DONE, {"act-reopen": ("sn", "Reopen (s n)")}),
            (STATE_PARKED, {"act-reopen": ("sn", "Reopen (s n)")}),
        ],
    )
    def test_each_state_action_carries_its_keyboard_shortcut(
        self, tmp_path: Path, state: str, buttons: dict[str, tuple[str, str]]
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store, state=state)
            text = _page(port, ticket.id)

        for button_id, (shortcut, title) in buttons.items():
            tag = text.split(f'id="{button_id}"', 1)[1].split(">", 1)[0]
            assert f'data-shortcut="{shortcut}"' in tag
            # The badge's letter comes from this attribute, so a button without
            # it would fire but show no key while "s" is armed.
            assert f'data-shortcut-key="{shortcut[-1]}"' in tag
            assert f'title="{title}"' in tag

    def test_unknown_ticket_is_404(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, _tracker, _state, _wake):
            status, _headers, _body = _request(port, "GET", "/tickets/SYM-404")

        assert status == 404


# ---------------------------------------------------------------------------
# Send
# ---------------------------------------------------------------------------


class TestSend:
    def test_send_adds_a_human_comment_without_changing_the_state(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, wake):
            ticket = _ticket(tracker.store)

            status, headers, _body = _post(
                port,
                f"/tickets/{ticket.id}/reply",
                {"body": "  a reply  ", "token": "token-1"},
            )

            stored = tracker.store.get(ticket.id)
            assert stored is not None
            assert status == 303
            assert headers["Location"] == f"/tickets/{ticket.id}"
            assert stored.state == STATE_NEEDS_INPUT
            assert [(c.body, c.kind) for c in stored.comments] == [("a reply", None)]
            assert stored.accepted_send_tokens == ["token-1"]
            wake.assert_called_once()

    def test_a_reused_token_does_not_post_twice(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store)
            path = f"/tickets/{ticket.id}/reply"

            first = _post(port, path, {"body": "hello", "token": "same"})
            second = _post(port, path, {"body": "hello again", "token": "same"})
            third = _post(port, path, {"body": "new", "token": "other"})

            stored = tracker.store.get(ticket.id)

        assert first[0] == second[0] == third[0] == 303
        assert stored is not None
        assert [comment.body for comment in stored.comments] == ["hello", "new"]

    def test_send_is_refused_outside_needs_input_and_qa(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            in_progress = _ticket(tracker.store, state=STATE_IN_PROGRESS)
            done = _ticket(tracker.store, state=STATE_DONE)
            statuses = [
                _post(
                    port,
                    f"/tickets/{ticket.id}/reply",
                    {"body": "hello", "token": f"t-{ticket.id}"},
                )[0]
                for ticket in (in_progress, done)
            ]

        assert statuses == [409, 409]

    def test_send_from_qa_keeps_the_ticket_in_qa(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store, state=STATE_QA)
            status, _headers, _body = _post(
                port,
                f"/tickets/{ticket.id}/reply",
                {"body": "hello", "token": "token-qa"},
            )
            stored = tracker.store.get(ticket.id)

        assert status == 303
        assert stored is not None
        assert stored.state == STATE_QA

    def test_empty_reply_is_a_bad_request(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store)
            status, _headers, _body = _post(
                port,
                f"/tickets/{ticket.id}/reply",
                {"body": "   ", "token": "token"},
            )
            stored = tracker.store.get(ticket.id)

        assert status == 400
        assert stored is not None
        assert stored.comments == []

    def test_missing_token_is_a_bad_request(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store)
            status, _headers, _body = _post(
                port,
                f"/tickets/{ticket.id}/reply",
                {"body": "hello"},
            )
            stored = tracker.store.get(ticket.id)

        assert status == 400
        assert stored is not None
        assert stored.comments == []

    def test_cross_origin_post_is_forbidden(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store)
            status, _headers, _body = _post(
                port,
                f"/tickets/{ticket.id}/reply",
                {"body": "hello", "token": "token"},
                origin=False,
            )
            stored = tracker.store.get(ticket.id)

        assert status == 403
        assert stored is not None
        assert stored.comments == []


# ---------------------------------------------------------------------------
# The composer's Model select
# ---------------------------------------------------------------------------


class TestComposerModel:
    def test_the_select_offers_the_aliases_and_preselects_the_stored_model(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path, models=_MODELS) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store, model="opus")
            text = _page(port, ticket.id)

        assert 'id="composer-model"' in text
        assert 'name="model"' in text
        assert '<option value="">Default</option>' in text
        assert '<option value="sonnet">🔵 sonnet</option>' in text
        assert '<option value="opus" selected>🟣 opus</option>' in text

    def test_the_select_follows_send_and_is_disabled_while_the_agent_works(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path, models=_MODELS) as (port, tracker, _state, _wake):
            working = _ticket(tracker.store, state=STATE_IN_PROGRESS, model="opus")
            waiting = _ticket(tracker.store, model="opus")
            working_text = _page(port, working.id)
            waiting_text = _page(port, waiting.id)

        assert 'id="composer-model" name="model" disabled' in working_text
        assert 'id="composer-model" name="model" disabled' not in waiting_text

    def test_each_option_label_carries_its_colour_emoji_but_the_value_is_bare(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path, models=_MODELS) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store)
            text = _page(port, ticket.id)

        # The emoji is a label only: the value stays the bare alias, so Send
        # and Retry submit what the daemon resolves and the stored model is
        # unchanged.
        assert '<option value="sonnet">🔵 sonnet</option>' in text
        assert '<option value="opus">🟣 opus</option>' in text
        # Default has no model, so it gets no marker.
        assert '<option value="" selected>Default</option>' in text
        # The select shows its own choice now; nothing rides beside it and no
        # script has to keep a dot in step.
        assert "composer-model-dot" not in text
        assert "data-dot" not in text


class TestModelDot:
    """The agent reply header marks the model with a dot, never with its name."""

    def test_the_header_shows_the_configured_alias_as_a_coloured_dot(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path, models=_MODELS) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store)
            _reply(
                tracker,
                ticket.id,
                "Done.",
                context_tokens=1_200,
                requested_model="anthropic/claude-opus-5",
            )
            text = _page(port, ticket.id)

        assert (
            'class="model-dot" data-color="1" '
            'title="opus (anthropic/claude-opus-5)"' in text
        )
        # Hover and screen-reader text are the only copies: the header itself
        # shows no model name at any width.
        assert text.count("anthropic/claude-opus-5") == 2

    def test_an_id_no_alias_maps_to_gets_the_grey_dot_and_its_own_text(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path, models=_MODELS) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store)
            _reply(
                tracker,
                ticket.id,
                "Done.",
                context_tokens=900,
                requested_model="anthropic/claude-opus-9",
            )
            text = _page(port, ticket.id)

        assert (
            'class="model-dot" data-color="unknown" '
            'title="anthropic/claude-opus-9"' in text
        )

    def test_a_reply_without_a_model_segment_gets_no_dot(self, tmp_path: Path) -> None:
        with _server(tmp_path, models=_MODELS) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store)
            _reply(tracker, ticket.id, "Done.", context_tokens=900)
            text = _page(port, ticket.id)

        # Without a model segment the reply header has no dot, and the
        # composer's marker is an emoji in its option label, not a dot.
        assert 'class="model-dot"' not in text
        assert "🔵" in text

    def test_the_first_alias_with_the_id_wins_and_the_palette_wraps(
        self, tmp_path: Path
    ) -> None:
        models = {
            "shared": "provider/same",
            "second": "provider/same",
            **{f"alias{n}": f"provider/model-{n}" for n in range(6)},
        }
        with _server(tmp_path, models=models) as (port, tracker, _state, _wake):
            shared = _ticket(tracker.store)
            _reply(
                tracker,
                shared.id,
                "One.",
                context_tokens=900,
                requested_model="provider/same",
            )
            last = _ticket(tracker.store)
            _reply(
                tracker,
                last.id,
                "Two.",
                context_tokens=900,
                requested_model="provider/model-3",
            )
            shared_text = _page(port, shared.id)
            last_text = _page(port, last.id)

        assert 'data-color="0" title="shared (provider/same)"' in shared_text
        # alias3 is the sixth configured alias, so the five-colour palette
        # wraps to 0.
        assert 'data-color="0" title="alias3 (provider/model-3)"' in last_text

    def test_polled_entries_carry_the_same_dot(self, tmp_path: Path) -> None:
        with _server(tmp_path, models=_MODELS) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store)
            first = _reply(tracker, ticket.id, "One.", context_tokens=900)
            second = _reply(
                tracker,
                ticket.id,
                "Two.",
                context_tokens=900,
                requested_model="anthropic/claude-sonnet-4-5",
            )

            status, _headers, body = _request(
                port, "GET", f"/api/tickets/{ticket.id}?after={first.id}"
            )

        assert status == 200
        html = json.loads(body)["entries_html"]
        assert second.id in html
        assert (
            'class="model-dot" data-color="0" title="sonnet (anthropic/claude-sonnet-4-5)"'
            in html
        )


class TestContextRow:
    """The Details Context row reads the newest agent reply, never an older one."""

    def test_the_row_shows_the_newest_agent_reply_and_updates_in_the_poll(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store)
            _reply(tracker, ticket.id, "One.", context_tokens=1_000)
            initial = _page(port, ticket.id)
            _reply(
                tracker,
                ticket.id,
                "Two.",
                context_tokens=37_074,
                requested_model="some/id",
            )
            status, _headers, body = _request(port, "GET", f"/api/tickets/{ticket.id}")

        assert '<dd id="ticket-context">1,000 tokens</dd>' in initial
        # The poll's key is what lets a new reply update the row without a
        # reload, even while the entries themselves are not re-rendered.
        assert status == 200
        assert json.loads(body)["context"] == "37,074 tokens"

    def test_the_row_does_not_fall_back_past_the_newest_agent_reply(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store)
            _reply(tracker, ticket.id, "One.", context_tokens=900)
            # Comments that are not agent replies are not a newer reply, so the
            # count must still be read from the reply above them.
            tracker.store.add_comment(ticket.id, "A human reply.")
            tracker.post_comment(ticket.id, "The turn failed.", "error")
            status, _headers, body = _request(port, "GET", f"/api/tickets/{ticket.id}")

            # A newer agent reply with no count replaces the figure rather than
            # showing the older one as if it were current.
            tracker.post_comment(ticket.id, "Two.", "final")
            text = _page(port, ticket.id)

        assert status == 200
        assert json.loads(body)["context"] == "900 tokens"
        assert '<dd id="ticket-context">—</dd>' in text
        assert '<dd id="ticket-last-ran-on">—</dd>' in text


class TestLastRanOn:
    """The Details Last ran on row shows the newest agent reply's real model."""

    def test_the_row_shows_the_newest_reply_and_updates_in_the_poll(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store)
            _reply(
                tracker,
                ticket.id,
                "One.",
                context_tokens=1_000,
                used_model="anthropic/claude-haiku-4-5",
            )
            initial = _page(port, ticket.id)
            _reply(
                tracker,
                ticket.id,
                "Two.",
                context_tokens=2_000,
                used_model="anthropic/claude-opus-5",
            )
            status, _headers, body = _request(port, "GET", f"/api/tickets/{ticket.id}")

        assert '<dd id="ticket-last-ran-on">anthropic/claude-haiku-4-5</dd>' in initial
        assert status == 200
        assert json.loads(body)["last_ran_on"] == "anthropic/claude-opus-5"

    def test_the_row_is_an_em_dash_until_a_reply_reports_a_model(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store)
            empty = _page(port, ticket.id)
            tracker.post_comment(ticket.id, "One.", "final")
            plain_reply = _page(port, ticket.id)

        assert '<dd id="ticket-last-ran-on">—</dd>' in empty
        assert '<dd id="ticket-last-ran-on">—</dd>' in plain_reply


# ---------------------------------------------------------------------------
# Retry
# ---------------------------------------------------------------------------


class TestRetry:
    def test_retry_appears_only_for_a_failed_turn_in_needs_input(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, state, _wake):
            failed = _ticket(tracker.store, title="Failed")
            state.upsert(_state_entry(failed.id, status=TicketStatus.failed))
            setup_failed = _ticket(tracker.store, title="Setup failed")
            state.upsert(_state_entry(setup_failed.id, setup_error="clone failed"))
            healthy = _ticket(tracker.store, title="Healthy")
            state.upsert(_state_entry(healthy.id))
            untracked = _ticket(tracker.store, title="Untracked")
            running = _ticket(tracker.store, state=STATE_IN_PROGRESS, title="Running")
            state.upsert(_state_entry(running.id, status=TicketStatus.failed))
            in_qa = _ticket(tracker.store, state=STATE_QA, title="In QA")
            state.upsert(_state_entry(in_qa.id, status=TicketStatus.failed))

            texts = {}
            for name, ticket in (
                ("failed", failed),
                ("setup_failed", setup_failed),
                ("healthy", healthy),
                ("untracked", untracked),
                ("running", running),
                ("in_qa", in_qa),
            ):
                # Every page has an error alert, so presence alone cannot make
                # the test pass: only the flag and the visibility may differ.
                tracker.post_comment(ticket.id, "The turn failed.", "error")
                texts[name] = _page(port, ticket.id)

        for name in ("failed", "setup_failed"):
            assert 'data-retry-flag="1"' in texts[name]
            assert "data-retry>" in texts[name]
        for name in ("healthy", "untracked", "running", "in_qa"):
            assert 'data-retry-flag="0"' in texts[name]
            assert "data-retry>" not in texts[name]
            assert "data-retry hidden>" in texts[name]

    def test_only_the_newest_error_alert_shows_retry(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, state, _wake):
            ticket = _ticket(tracker.store)
            state.upsert(_state_entry(ticket.id, status=TicketStatus.failed))
            tracker.post_comment(ticket.id, "Older failure.", "error")
            tracker.post_comment(ticket.id, "Newest failure.", "error")
            text = _page(port, ticket.id)

        assert text.count("data-retry>") == 1
        assert text.count("data-retry hidden>") == 1

    def test_the_button_submits_the_composer_form_to_the_retry_route(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, state, _wake):
            ticket = _ticket(tracker.store)
            state.upsert(_state_entry(ticket.id, status=TicketStatus.failed))
            tracker.post_comment(ticket.id, "The turn failed.", "error")
            text = _page(port, ticket.id)

        assert f'formaction="/tickets/{ticket.id}/retry"' in text
        # The composer textarea is required; Retry must fire with it empty.
        assert "formnovalidate" in text

    def test_retry_posts_the_fixed_comment_and_keeps_the_draft(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, state, wake):
            ticket = _ticket(tracker.store)
            state.upsert(_state_entry(ticket.id, status=TicketStatus.failed))
            tracker.store.set_reply_draft(ticket.id, "still writing")

            status, headers, _body = _post(
                port,
                f"/tickets/{ticket.id}/retry",
                {"retry_token": "retry-1"},
            )
            stored = tracker.store.get(ticket.id)

        assert status == 303
        assert headers["Location"] == f"/tickets/{ticket.id}"
        assert stored is not None
        assert [comment.body for comment in stored.comments] == ["Retry."]
        assert stored.reply_draft == "still writing"
        assert stored.accepted_send_tokens == ["retry-1"]
        wake.assert_called_once()

    def test_retry_saves_unsaved_composer_text_as_the_draft(
        self, tmp_path: Path
    ) -> None:
        """The no-JS form submits the textarea; the redirect must not lose it."""
        with _server(tmp_path) as (port, tracker, state, _wake):
            ticket = _ticket(tracker.store)
            state.upsert(_state_entry(ticket.id, status=TicketStatus.failed))
            tracker.store.set_reply_draft(ticket.id, "old draft")

            status, _headers, _body = _post(
                port,
                f"/tickets/{ticket.id}/retry",
                {"retry_token": "retry-1", "body": "typed but not saved"},
            )
            stored = tracker.store.get(ticket.id)

        assert status == 303
        assert stored is not None
        assert stored.reply_draft == "typed but not saved"
        # The textarea content is a draft, never part of the Retry comment.
        assert [comment.body for comment in stored.comments] == ["Retry."]

    def test_retry_stores_the_chosen_model(self, tmp_path: Path) -> None:
        with _server(tmp_path, models=_MODELS) as (port, tracker, state, _wake):
            ticket = _ticket(tracker.store, model="sonnet")
            state.upsert(_state_entry(ticket.id, status=TicketStatus.failed))

            _post(
                port,
                f"/tickets/{ticket.id}/retry",
                {"retry_token": "retry-1", "model": "opus"},
            )
            stored = tracker.store.get(ticket.id)

        assert stored is not None
        assert stored.model == "opus"

    @pytest.mark.parametrize(
        "fields",
        [
            pytest.param({"token": "send-token"}, id="send-token"),
            pytest.param({}, id="no-token"),
        ],
    )
    def test_retry_requires_its_own_token(
        self, tmp_path: Path, fields: dict[str, str]
    ) -> None:
        """A Send token, or none at all, must not post anything."""
        with _server(tmp_path) as (port, tracker, state, _wake):
            ticket = _ticket(tracker.store)
            state.upsert(_state_entry(ticket.id, status=TicketStatus.failed))
            status, _headers, _body = _post(port, f"/tickets/{ticket.id}/retry", fields)
            stored = tracker.store.get(ticket.id)

        assert status == 400
        assert stored is not None
        assert stored.comments == []

    def test_retry_on_a_healthy_needs_input_ticket_is_refused(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, state, _wake):
            ticket = _ticket(tracker.store)
            state.upsert(_state_entry(ticket.id))
            status, _headers, _body = _post(
                port, f"/tickets/{ticket.id}/retry", {"retry_token": "retry-1"}
            )
            stored = tracker.store.get(ticket.id)

        assert status == 409
        assert stored is not None
        assert stored.comments == []

    def test_retry_while_the_agent_works_is_refused(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, state, _wake):
            ticket = _ticket(tracker.store, state=STATE_IN_PROGRESS)
            # The failed-turn half passes, so the store's locked state check is
            # what refuses this one.
            state.upsert(_state_entry(ticket.id, status=TicketStatus.failed))
            status, _headers, _body = _post(
                port, f"/tickets/{ticket.id}/retry", {"retry_token": "retry-1"}
            )
            stored = tracker.store.get(ticket.id)

        assert status == 409
        assert stored is not None
        assert stored.comments == []

    def test_a_reused_retry_token_succeeds_after_the_ticket_moves_on(
        self, tmp_path: Path
    ) -> None:
        """The first attempt's comment is the result; a lost response is not an
        error just because the ticket has since left Needs Input."""
        with _server(tmp_path) as (port, tracker, state, _wake):
            ticket = _ticket(tracker.store)
            state.upsert(_state_entry(ticket.id, status=TicketStatus.failed))
            path = f"/tickets/{ticket.id}/retry"

            first, _headers, _body = _post(port, path, {"retry_token": "same"})
            tracker.store.set_state(ticket.id, STATE_QA)
            state.upsert(_state_entry(ticket.id))
            second, _headers, _body = _post(port, path, {"retry_token": "same"})
            stored = tracker.store.get(ticket.id)

        assert first == second == 303
        assert stored is not None
        assert [comment.body for comment in stored.comments] == ["Retry."]


# ---------------------------------------------------------------------------
# State actions
# ---------------------------------------------------------------------------


class TestStateActions:
    def test_needs_input_actions(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, wake):
            ticket = _ticket(tracker.store)
            path = f"/tickets/{ticket.id}/state"

            status, _headers, _body = _post(port, path, {"action": "qa"})
            after_qa = tracker.store.get(ticket.id)
            assert status == 303
            assert after_qa is not None
            assert after_qa.state == STATE_QA
            assert after_qa.comments == []

            tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
            status, _headers, _body = _post(port, path, {"action": "done"})
            after_done = tracker.store.get(ticket.id)

        assert status == 303
        assert after_done is not None
        assert after_done.state == STATE_DONE
        assert wake.call_count == 2

    def test_stop_moves_in_progress_to_needs_input(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, wake):
            ticket = _ticket(tracker.store, state=STATE_IN_PROGRESS)

            status, _headers, _body = _post(
                port, f"/tickets/{ticket.id}/state", {"action": "stop"}
            )
            stored = tracker.store.get(ticket.id)

        assert status == 303
        assert stored is not None
        assert stored.state == STATE_NEEDS_INPUT
        wake.assert_called_once()

    def test_qa_is_refused_for_projectless_ticket(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, wake):
            ticket = tracker.store.create_started_draft(
                title="No project", description="Body", no_project=True
            )
            tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
            status, _headers, body = _post(
                port, f"/tickets/{ticket.id}/state", {"action": "qa"}
            )
            stored = tracker.store.get(ticket.id)

        assert status == 409
        assert stored is not None
        assert stored.state == STATE_NEEDS_INPUT
        wake.assert_not_called()

    @pytest.mark.parametrize("state", [STATE_NEEDS_INPUT, STATE_QA])
    def test_park_is_offered_where_done_is_and_moves_to_parked(
        self, tmp_path: Path, state: str
    ) -> None:
        """Parking is Done's sibling: same states, same un-triggering effect."""
        with _server(tmp_path) as (port, tracker, _state, wake):
            ticket = _ticket(tracker.store, state=state)

            status, _headers, _body = _post(
                port, f"/tickets/{ticket.id}/state", {"action": "park"}
            )
            stored = tracker.store.get(ticket.id)

        assert status == 303
        assert stored is not None
        assert stored.state == STATE_PARKED
        wake.assert_called_once()

    @pytest.mark.parametrize("state", [STATE_DONE, STATE_PARKED])
    def test_reopen_without_a_state_entry_moves_a_finished_ticket_to_in_progress(
        self, tmp_path: Path, state: str
    ) -> None:
        """No daemon entry: the new-ticket pipeline must pick the ticket up.

        With Needs Input the composer would accept a reply before the daemon
        has restored or created a session, and the fresh-ticket path would
        never deliver it to the agent.  Done and Parked are both untriggered,
        so Reopen must treat them the same.
        """
        with _server(tmp_path) as (port, tracker, _state, wake):
            ticket = _ticket(tracker.store, state=state)

            status, _headers, _body = _post(
                port, f"/tickets/{ticket.id}/state", {"action": "reopen"}
            )
            stored = tracker.store.get(ticket.id)

        assert status == 303
        assert stored is not None
        assert stored.state == STATE_IN_PROGRESS
        wake.assert_called_once()

    @pytest.mark.parametrize("state", [STATE_DONE, STATE_PARKED])
    def test_reopen_with_a_state_entry_moves_a_finished_ticket_to_needs_input(
        self, tmp_path: Path, state: str
    ) -> None:
        """The daemon still tracks the ticket: do not strand it in In Progress.

        Needs Input lets a reply resume the normal session path.  A second
        Done or Parked/Reopen while the entry still exists therefore must not
        leave the page showing "working" with nothing running.
        """
        with _server(tmp_path) as (port, tracker, state_manager, _wake):
            ticket = _ticket(tracker.store, state=state)
            state_manager.upsert(_state_entry(ticket.id))

            status, _headers, _body = _post(
                port, f"/tickets/{ticket.id}/state", {"action": "reopen"}
            )
            stored = tracker.store.get(ticket.id)

        assert status == 303
        assert stored is not None
        assert stored.state == STATE_NEEDS_INPUT

    @pytest.mark.parametrize(
        ("state", "action"),
        [
            pytest.param(STATE_NEEDS_INPUT, "stop", id="needs-input-stop"),
            pytest.param(STATE_NEEDS_INPUT, "reopen", id="needs-input-reopen"),
            pytest.param(STATE_NEEDS_INPUT, "explode", id="unknown-action"),
            pytest.param(STATE_DONE, "done", id="done-done"),
            pytest.param(STATE_DONE, "stop", id="done-stop"),
            pytest.param(STATE_DONE, "park", id="done-park"),
            pytest.param(STATE_PARKED, "done", id="parked-done"),
            pytest.param(STATE_PARKED, "park", id="parked-park"),
            pytest.param(STATE_IN_PROGRESS, "qa", id="in-progress-qa"),
            pytest.param(STATE_IN_PROGRESS, "done", id="in-progress-done"),
            pytest.param(STATE_IN_PROGRESS, "park", id="in-progress-park"),
        ],
    )
    def test_an_unavailable_or_unknown_action_is_409(
        self, tmp_path: Path, state: str, action: str
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store, state=state)
            status, _headers, _body = _post(
                port, f"/tickets/{ticket.id}/state", {"action": action}
            )
            stored = tracker.store.get(ticket.id)

        assert status == 409
        assert stored is not None
        assert stored.state == state

    def test_state_action_requires_same_origin(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store)
            status, _headers, _body = _post(
                port,
                f"/tickets/{ticket.id}/state",
                {"action": "done"},
                origin=False,
            )
            stored = tracker.store.get(ticket.id)

        assert status == 403
        assert stored is not None
        assert stored.state == STATE_NEEDS_INPUT

    def test_get_does_not_change_the_store(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(tracker.store)
            before = _stored_ticket(tmp_path, ticket.id)

            _page(port, ticket.id)
            _page(port, ticket.id)

            after = _stored_ticket(tmp_path, ticket.id)

        assert before == after
        assert json.loads(before)["state"] == STATE_NEEDS_INPUT


# ---------------------------------------------------------------------------
# Store integration sanity
# ---------------------------------------------------------------------------


def test_a_freshly_reopened_ticket_refuses_a_reply_until_the_daemon_picks_it_up(
    tmp_path: Path,
) -> None:
    """Done -> In Progress leaves Send unavailable, so no reply is stranded."""
    with _server(tmp_path) as (port, tracker, _state, _wake):
        ticket = _ticket(tracker.store, state=STATE_DONE)

        _post(port, f"/tickets/{ticket.id}/state", {"action": "reopen"})
        status, _headers, _body = _post(
            port,
            f"/tickets/{ticket.id}/reply",
            {"body": "please continue", "token": "after-reopen"},
        )

        stored = tracker.store.get(ticket.id)

    assert status == 409
    assert stored is not None
    assert stored.state == STATE_IN_PROGRESS
    assert stored.comments == []


def test_a_reopened_ticket_accepts_a_reply_once_the_daemon_reaches_needs_input(
    tmp_path: Path,
) -> None:
    """The orchestrator's restore/first-turn path ends in Needs Input."""
    with _server(tmp_path) as (port, tracker, _state, _wake):
        ticket = _ticket(tracker.store, state=STATE_DONE)

        _post(port, f"/tickets/{ticket.id}/state", {"action": "reopen"})
        # What _new_ticket_pipeline does at the end of either path.
        tracker.transition_to(ticket.id, TransitionTarget.needs_input)
        status, _headers, _body = _post(
            port,
            f"/tickets/{ticket.id}/reply",
            {"body": "please continue", "token": "after-reopen"},
        )

        stored = tracker.store.get(ticket.id)

    assert status == 303
    assert stored is not None
    assert stored.state == STATE_NEEDS_INPUT
    assert [comment.body for comment in stored.comments] == ["please continue"]


class TestAgentReplyFiles:
    """An agent reply's attachments render inline or as a chip, never both."""

    def test_a_description_linking_a_video_renders_one_player(self) -> None:
        record = LocalFile(name="abc123-clip.mp4", original_name="clip.mp4", size=9)
        ticket = LocalTicket(
            id="SYM-1",
            description="Watch [clip](/files/SYM-1/abc123-clip.mp4)",
            files=[record],
        )

        entries = build_entries(ticket)

        assert len(entries) == 1
        assert entries[0].html.count("<video ") == 1
        assert entries[0].files == ()

    def test_a_linked_image_is_not_repeated_as_a_chip(self) -> None:
        record = LocalFile(name="abc123-chart.png", original_name="chart.png", size=9)
        comment = LocalComment(
            id="c-1",
            body=("![chart](/files/SYM-1/abc123-chart.png)\n\n*Symphony · final*"),
            kind="final",
            files=[record],
        )

        entry = entry_for(comment, ticket_id="SYM-1")

        assert entry.kind == "agent"
        assert entry.files == ()

    def test_a_linked_audio_image_still_gets_its_chip(self) -> None:
        record = LocalFile(name="abc123-take.mp3", original_name="take.mp3", size=9)
        comment = LocalComment(
            id="c-1",
            body=(
                "[![the take](/files/SYM-1/abc123-take.mp3)](/elsewhere)"
                "\n\n*Symphony · final*"
            ),
            kind="final",
            files=[record],
        )

        entry = entry_for(comment, ticket_id="SYM-1")

        # The audio image is wrapped in another link, so the renderer leaves it
        # as an <img> and it has no player; the chip is the only way to hear it.
        assert [chip.name for chip in entry.files] == ["take.mp3"]
        assert entry.files[0].audio

    def test_a_linked_video_is_not_repeated_as_a_chip(self) -> None:
        record = LocalFile(name="abc123-clip.mp4", original_name="clip.mp4", size=9)
        comment = LocalComment(
            id="c-1",
            body=("![clip](/files/SYM-1/abc123-clip.mp4)\n\n*Symphony · final*"),
            kind="final",
            files=[record],
        )

        entry = entry_for(comment, ticket_id="SYM-1")

        assert entry.kind == "agent"
        assert entry.files == ()

    def test_a_linked_video_image_still_gets_its_chip(self) -> None:
        record = LocalFile(name="abc123-clip.mp4", original_name="clip.mp4", size=9)
        comment = LocalComment(
            id="c-1",
            body=(
                "[![clip](/files/SYM-1/abc123-clip.mp4)](/elsewhere)"
                "\n\n*Symphony · final*"
            ),
            kind="final",
            files=[record],
        )

        entry = entry_for(comment, ticket_id="SYM-1")

        # The video image is wrapped in another link, so the renderer leaves it
        # as an <img> and it has no player; the chip is the only way to play it.
        assert [chip.name for chip in entry.files] == ["clip.mp4"]
        assert entry.files[0].video

    def test_an_unmentioned_file_still_gets_a_chip(self) -> None:
        record = LocalFile(name="abc123-notes.zip", original_name="notes.zip", size=9)
        comment = LocalComment(
            id="c-1",
            body="See the archive.\n\n*Symphony · final*",
            kind="final",
            files=[record],
        )

        entry = entry_for(comment, ticket_id="SYM-1")

        assert [chip.name for chip in entry.files] == ["notes.zip"]
        assert [chip.url for chip in entry.files] == ["/files/SYM-1/abc123-notes.zip"]

    def test_a_url_only_inside_a_code_fence_still_gets_a_chip(self) -> None:
        record = LocalFile(name="abc123-chart.png", original_name="chart.png", size=9)
        comment = LocalComment(
            id="c-1",
            body=(
                "Example:\n\n```\n![chart](/files/SYM-1/abc123-chart.png)\n```"
                "\n\n*Symphony · final*"
            ),
            kind="final",
            files=[record],
        )

        entry = entry_for(comment, ticket_id="SYM-1")

        assert [chip.name for chip in entry.files] == ["chart.png"]

    def test_an_image_syntax_link_to_a_download_only_file_keeps_its_chip(
        self,
    ) -> None:
        record = LocalFile(name="abc123-page.html", original_name="page.html", size=9)
        comment = LocalComment(
            id="c-1",
            body=("![page](/files/SYM-1/abc123-page.html)\n\n*Symphony · final*"),
            kind="final",
            files=[record],
        )

        entry = entry_for(comment, ticket_id="SYM-1")

        # The page serves .html as an attachment, so the image tag does not
        # render it inline; the chip is the only way to reach the file.
        assert [chip.name for chip in entry.files] == ["page.html"]


class TestOutlineLabel:
    """A conversation entry carries a one-line label for the page's outline."""

    def test_a_stored_summary_labels_an_agent_reply(self) -> None:
        comment = LocalComment(
            id="c-1",
            body="Opening line of the reply.\n\nMore.\n\n*Symphony · final*",
            kind="final",
            summary="I changed the parser.",
        )

        entry = entry_for(comment, ticket_id="SYM-1")

        # The summary says what the reply did; its opening words do not.
        assert entry.label == "I changed the parser."

    def test_an_agent_reply_without_a_summary_is_labelled_by_its_first_line(
        self,
    ) -> None:
        comment = LocalComment(
            id="c-1",
            body="\n\n**Opening** line.\n\nMore.\n\n*Symphony · final*",
            kind="final",
        )
        empty = LocalComment(id="c-2", body="\n\n*Symphony · final*", kind="final")

        assert entry_for(comment, ticket_id="SYM-1").label == "Opening line."
        assert entry_for(empty, ticket_id="SYM-1").label == ""

    def test_the_ticket_text_and_a_human_message_are_labelled_by_their_first_line(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket = _ticket(
                tracker.store, description="Ticket **text**\n\nThe details."
            )
            tracker.store.add_human_comment(ticket.id, 'Fix the "quote" bug\n\nPlease')

            html = _page(port, ticket.id)

        assert 'data-outline="Ticket text"' in html
        # The label is plain text that Jinja escapes, like every other value.
        assert 'data-outline="Fix the &#34;quote&#34; bug"' in html


class TestQueuedReply:
    def _post_json(
        self, port: int, path: str, payload: dict[str, object]
    ) -> tuple[int, dict[str, object]]:
        status, _headers, body = _request(
            port,
            "POST",
            path,
            headers={"Origin": _origin(port), "Content-Type": "application/json"},
            body=json.dumps(payload).encode(),
        )
        return status, json.loads(body)

    def _get(self, port: int, path: str) -> dict[str, object]:
        status, _headers, body = _request(port, "GET", path)
        assert status == 200
        return json.loads(body)

    def test_queue_cancel_and_delivery_as_the_page_sees_them(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker, _state, _wake):
            ticket_id = _ticket(tracker.store, state=STATE_IN_PROGRESS).id
            api = f"/api/tickets/{ticket_id}"
            turn = self._get(port, api)["turn"]
            payload: dict[str, object] = {
                "body": "> quote\n\n**next**",
                "token": "first",
                "turn": turn,
                "draft": "**next**",
            }

            status, data = self._post_json(port, f"{api}/queue", payload)
            assert (status, data["queued_token"]) == (200, "first")
            assert "<strong>next</strong>" in _page(port, ticket_id)
            status, _data = self._post_json(port, f"{api}/draft", {"text": "stale"})
            assert status == 409

            status, data = self._post_json(
                port, f"{api}/queue/cancel", {"token": "first"}
            )
            assert data == {"cancelled": True}
            data = self._get(port, f"{api}?queued=first")
            assert (data["queued_token"], data["queued_delivered"]) == ("", False)

            payload["token"] = "second"
            self._post_json(port, f"{api}/queue", payload)
            tracker.store.finish_turn(ticket_id, turn=str(turn))
            data = self._get(port, f"{api}?queued=second")
            assert (data["queued_token"], data["queued_delivered"]) == ("", True)

            payload["token"] = "late"
            status, _data = self._post_json(port, f"{api}/queue", payload)
            assert status == 409
