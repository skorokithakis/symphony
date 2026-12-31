"""Unit tests for the daemon orchestrator."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import Future
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Literal
from unittest import mock

import pytest

from symphony_linear.attachments import AttachmentResult
from symphony_linear.checkout import CheckoutWatcher
from symphony_linear.config import AppConfig
from symphony_linear.linear import (
    Comment,
    Issue,
    LinearError,
    LinearNotFoundError,
    Project,
    ProjectLink,
)
from symphony_linear.linear_tracker import LinearTracker
from symphony_linear.local_tracker import (
    QUESTION_FORMAT_NOTE,
    REPLY_FILES_NOTE,
    STATE_DONE,
    STATE_NEEDS_INPUT,
    STATE_PARKED,
    STATE_QA,
    LocalTracker,
)
from symphony_linear.opencode import (
    OpenCodeCancelled,
    OpenCodeError,
    OpenCodeTimeout,
)
from symphony_linear.orchestrator import (
    PREVIOUS_TURN_STOPPED_NOTE,
    PROJECTLESS_WORKSPACE_NOTE,
    QA_SCRIPTS_NOTE,
    SECRETS_FILE_NOTE,
    Orchestrator,
    _ActiveServe,
    _IGNORED_COMMENT_BODY,
    _build_initial_prompt,
    _format_comments_message,
    _tidy_setup_failure,
    _agent_callables,
)
from symphony_linear.project_config import (
    ProjectConfig,
    ProjectConfigError,
)
from symphony_linear.sandbox import run_in_sandbox
from symphony_linear.state import (
    REPLAY_FROM_START,
    SessionRecord,
    StateManager,
    TicketState,
    TicketStatus,
)
from symphony_linear.tracker import (
    TrackerError,
    TrackerTransientError,
    TransitionTarget,
    TurnEnd,
)
from symphony_linear.turn_activity import AgentStep, TurnActivity
from symphony_linear.webhook import WebhookServer
from symphony_linear.workspace import (
    SecretsError,
    ServeScriptMissing,
    SetupFailed,
    WorkspaceError,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_config(tmp_path: Path, **overrides: Any) -> AppConfig:
    cfg_dict: dict[str, Any] = {
        "linear": {
            "api_key": "test-api-key",
            "trigger_label": "Agent",
            "in_progress_state": "In Progress",
            "needs_input_state": "Needs Input",
        },
        "sandbox": {"hide_paths": ["/fake/secret"], "extra_rw_paths": ["/fake/rw"]},
        "poll_interval_seconds": 1,
        "turn_timeout_seconds": 30,
    }
    for k, v in overrides.items():
        if isinstance(v, dict):
            cfg_dict[k].update(v)  # type: ignore[union-attr]
        else:
            cfg_dict[k] = v
    return AppConfig.model_validate(cfg_dict)


def _make_issue(**overrides: Any) -> Issue:
    defaults: dict[str, Any] = {
        "id": "ticket-1",
        "identifier": "TEAM-1",
        "title": "Test ticket",
        "state": "In Progress",
        "labels": ["Agent"],
        "branchName": "feature/test",
        "project": Project(id="proj-1", name="Test Project"),
        "comments": [],
        "updatedAt": "2025-06-01T00:00:00Z",
    }
    defaults.update(overrides)
    return Issue(**defaults)


def _make_comment(id_: str, body: str, user_id: str = "usr-human") -> Comment:
    return Comment(id=id_, body=body, createdAt="2025-06-01T00:00:00Z", user_id=user_id)


class FakeLinearClient:
    def __init__(self, api_key: str = "test-key") -> None:
        self.api_key = api_key
        self.calls: dict[str, list[tuple]] = {}
        self._responses: dict[str, Any] = {}

    def _record(self, method: str, args: tuple) -> None:
        self.calls.setdefault(method, []).append(args)

    def list_triggered_issues(
        self, label: str, active_states: list[str]
    ) -> list[Issue]:
        self._record("list_triggered_issues", (label, active_states))
        return self._responses.get("list_triggered_issues", [])

    def get_issue(self, issue_id: str) -> Issue:
        self._record("get_issue", (issue_id,))
        result = self._responses.get("get_issue")
        if result is None:
            raise ValueError(f"No get_issue response for {issue_id}")
        if isinstance(result, Exception):
            raise result
        return result

    def get_project(self, project_id: str) -> Project:
        self._record("get_project", (project_id,))
        result = self._responses.get("get_project")
        if result is None:
            raise ValueError(f"No get_project response for {project_id}")
        if isinstance(result, Exception):
            raise result
        return result

    def list_comments_since(
        self, issue_id: str, comment_id: str | None
    ) -> list[Comment]:
        self._record("list_comments_since", (issue_id, comment_id))
        comments = self._responses.get("list_comments_since", [])
        if comment_id is None:
            return comments
        for index, comment in enumerate(comments):
            if comment.id == comment_id:
                # Anchor-aware like the real tracker: only comments after the
                # anchor are "new".
                return comments[index + 1 :]
        # Unknown anchor (e.g. a seeded cursor that predates this fixture's
        # timeline): treat every configured comment as newer.
        return comments

    def post_comment(self, issue_id: str, body: str) -> Comment:
        self._record("post_comment", (issue_id, body))
        resp = self._responses.get("post_comment")
        if isinstance(resp, Exception):
            raise resp
        count = len([c for c in self.calls.get("post_comment", []) if c[0] == issue_id])
        cid = f"cmt-{issue_id}-{count + 1}"
        return Comment(
            id=cid,
            body=body,
            createdAt="2025-06-01T00:00:00Z",
            user_id="usr-bot",
        )

    def edit_comment(self, comment_id: str, body: str) -> None:
        self._record("edit_comment", (comment_id, body))
        resp = self._responses.get("edit_comment")
        if isinstance(resp, Exception):
            raise resp

    def transition_to_state(self, issue_id: str, state_name: str) -> None:
        self._record("transition_to_state", (issue_id, state_name))
        resp = self._responses.get("transition_to_state")
        if isinstance(resp, Exception):
            raise resp

    def set_response(self, method: str, value: Any) -> None:
        self._responses[method] = value


class _FakeCheckoutWatcher(CheckoutWatcher):
    """Test double for `CheckoutWatcher` with a settable current HEAD."""

    def __init__(
        self, baseline: str | None, current: str | None, *, disabled: bool = False
    ) -> None:
        # Deliberately skip CheckoutWatcher.__init__: it shells out to git.
        self.head = baseline
        self.current = current
        self.disabled = disabled
        self.read_calls = 0

    def read_head(self) -> str | None:
        self.read_calls += 1
        return self.current


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _disable_real_checkout_watcher(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ``run()`` in this module from shelling out to git.

    Tests of the watcher itself inject their own double; the real git path is
    covered only by ``tests/test_checkout.py``.
    """
    monkeypatch.setattr(
        "symphony_linear.orchestrator.CheckoutWatcher",
        lambda *args, **kwargs: _FakeCheckoutWatcher(None, None, disabled=True),
    )


@pytest.fixture
def tmp_config(tmp_path: Path) -> AppConfig:
    return _make_config(tmp_path)


@pytest.fixture
def state_mgr(tmp_path: Path) -> StateManager:
    mgr = StateManager(tmp_path / "state.json")
    mgr.load()
    return mgr


@pytest.fixture
def linear() -> FakeLinearClient:
    return FakeLinearClient()


@pytest.fixture
def tracker(linear: FakeLinearClient, tmp_config: AppConfig) -> LinearTracker:
    return LinearTracker(linear=linear, config=tmp_config.linear)  # type: ignore[arg-type]


@pytest.fixture
def orchestrator(
    tmp_config: AppConfig,
    state_mgr: StateManager,
    tracker: LinearTracker,
    tmp_path: Path,
) -> Orchestrator:
    return Orchestrator(
        config=tmp_config,
        state=state_mgr,
        tracker=tracker,
        workspace=tmp_path / "workspaces",
    )


# ---------------------------------------------------------------------------
# _format_comments_message
# ---------------------------------------------------------------------------


class TestFormatCommentsMessage:
    @pytest.mark.parametrize(
        ("comments", "expected"),
        [
            (
                [_make_comment("1", "Hello")],
                "[usr-human at 2025-06-01T00:00:00Z]\nHello",
            ),
            (
                [_make_comment("1", "A"), _make_comment("2", "B")],
                "[usr-human at 2025-06-01T00:00:00Z]\nA\n\n"
                "[usr-human at 2025-06-01T00:00:00Z]\nB",
            ),
        ],
        ids=["single", "multiple"],
    )
    def test_comments_are_formatted_in_order(
        self, comments: list[Comment], expected: str
    ) -> None:
        assert _format_comments_message(comments) == expected


# ---------------------------------------------------------------------------
# Agent dispatch
# ---------------------------------------------------------------------------


class TestTidySetupFailure:
    def test_nuls_are_stripped_and_long_text_keeps_its_tail(self) -> None:
        assert _tidy_setup_failure("bad\x00setup") == "badsetup"
        tidied = _tidy_setup_failure("x" * 5000)
        assert len(tidied) == 4001
        assert tidied.startswith("…")
        assert tidied.endswith("x" * 100)


class TestAgentCallables:
    def test_unknown_agent_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="Unsupported coding agent"):
            _agent_callables("other")


class TestBuildInitialPrompt:
    def test_opencode_is_told_each_reply_is_posted_without_repeating(self) -> None:
        prompt = _build_initial_prompt("Title", "Desc", "opencode")
        assert (
            "Text between tool calls is dropped, but each reply you finish is "
            "posted. If you are woken again in the same turn, for example by a "
            "finished subagent or background job, your new reply is posted after "
            "the earlier one, so do not repeat it; say only what is new."
        ) in prompt
        assert "Only your last message is posted." not in prompt

    @pytest.mark.parametrize("agent", ["omp", "pi", "claude"])
    def test_other_agents_keep_the_single_message_rule(self, agent: str) -> None:
        prompt = _build_initial_prompt("Title", "Desc", agent)
        assert (
            "Only your last message is posted. Anything you say between tool "
            "calls is dropped, so put the whole answer in your final message — "
            "do not spread it across the turn."
        ) in prompt
        assert "each reply you finish is posted" not in prompt


# ---------------------------------------------------------------------------
# Transition retry
# ---------------------------------------------------------------------------


class TestTransitionWithRetry:
    def test_transient_error_retried_then_succeeds(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        attempts = 0
        original = linear.transition_to_state

        def flaky(issue_id: str, state_name: str) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TrackerTransientError("503 Service Unavailable")
            original(issue_id, state_name)

        with (
            mock.patch.object(linear, "transition_to_state", side_effect=flaky),
            mock.patch("symphony_linear.orchestrator.time.sleep") as mock_sleep,
        ):
            orchestrator._transition_with_retry(
                "ticket-1", TransitionTarget.needs_input
            )

        # The retried attempt reached the tracker; nothing raised.
        assert attempts == 2
        assert linear.calls.get("transition_to_state") == [("ticket-1", "Needs Input")]
        mock_sleep.assert_called_once_with(2.0)

    def test_transient_errors_exhaust_three_attempts_and_reraise(
        self, orchestrator: Orchestrator
    ) -> None:
        transitions = mock.Mock(side_effect=TrackerTransientError("503"))
        with (
            mock.patch.object(orchestrator._tracker, "transition_to", transitions),
            mock.patch("symphony_linear.orchestrator.time.sleep") as mock_sleep,
        ):
            with pytest.raises(TrackerTransientError):
                orchestrator._transition_with_retry(
                    "ticket-1", TransitionTarget.in_progress
                )

        assert transitions.call_count == 3
        assert [call.args[0] for call in mock_sleep.call_args_list] == [2.0, 5.0]

    @pytest.mark.parametrize("error", [ValueError("no mapping"), TrackerError("boom")])
    def test_non_transient_error_fails_immediately(
        self, orchestrator: Orchestrator, error: Exception
    ) -> None:
        transitions = mock.Mock(side_effect=error)
        with (
            mock.patch.object(orchestrator._tracker, "transition_to", transitions),
            mock.patch("symphony_linear.orchestrator.time.sleep") as mock_sleep,
        ):
            with pytest.raises(type(error)):
                orchestrator._transition_with_retry(
                    "ticket-1", TransitionTarget.in_progress
                )

        assert transitions.call_count == 1
        mock_sleep.assert_not_called()

    def test_cancelled_during_retry_sleep_stops_retrying(
        self, orchestrator: Orchestrator
    ) -> None:
        transitions = mock.Mock(side_effect=TrackerTransientError("503"))

        def cancel_on_sleep(_delay: float) -> None:
            orchestrator._cancel_ticket("ticket-1")

        with (
            mock.patch.object(orchestrator._tracker, "transition_to", transitions),
            mock.patch(
                "symphony_linear.orchestrator.time.sleep", side_effect=cancel_on_sleep
            ) as mock_sleep,
        ):
            with pytest.raises(TrackerTransientError):
                orchestrator._transition_with_retry(
                    "ticket-1", TransitionTarget.needs_input
                )

        # The cancellation check after the sleep re-raises instead of making
        # the second attempt.
        assert transitions.call_count == 1
        mock_sleep.assert_called_once_with(2.0)


# ---------------------------------------------------------------------------
# Final reply retry
# ---------------------------------------------------------------------------


class TestPostFinalMessageRetry:
    def test_transient_failure_then_success_posts_reply_once(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        original = linear.post_comment
        attempts = 0

        def flaky(issue_id: str, body: str) -> Comment:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TrackerTransientError("503 Service Unavailable")
            return original(issue_id, body)

        with (
            mock.patch.object(linear, "post_comment", side_effect=flaky),
            mock.patch("symphony_linear.orchestrator.time.sleep") as mock_sleep,
        ):
            comment = orchestrator._post_final_message("ticket-1", "The answer", None)

        assert comment is not None
        # One failed attempt, one successful post — the reply lands once.
        assert attempts == 2
        assert len(linear.calls.get("post_comment", [])) == 1
        assert linear.calls["post_comment"][0][1].startswith("The answer")
        mock_sleep.assert_called_once_with(2.0)

    def test_a_backend_that_stores_nothing_gets_the_plain_call(
        self, orchestrator: Orchestrator
    ) -> None:
        posts = mock.Mock(
            return_value=Comment(
                id="c1", body="posted", createdAt="2025-01-01T00:00:00Z"
            )
        )
        with mock.patch.object(orchestrator._tracker, "post_comment", posts):
            comment = orchestrator._post_final_message(
                "ticket-1", "The answer", 37_074, "provider/asked"
            )

        assert comment is not None
        # Linear's contract is the plain three-argument call: no reply-files
        # keyword and no structured-metadata keyword at all.
        posts.assert_called_once_with(
            "ticket-1",
            "The answer",
            "context: 37,074 tokens · model: provider/asked",
        )

    def test_exhausted_retries_fail_without_comment_and_move_to_needs_input(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        ts = TicketState(
            ticket_id="ticket-1",
            ticket_identifier="TEAM-1",
            repo_url="https://github.com/org/repo.git",
            workspace_path="/tmp/ws/TEAM-1",
            branch="feature/test",
            status=TicketStatus.working,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
        )
        orchestrator._state.upsert(ts)
        posts = mock.Mock(side_effect=TrackerTransientError("503"))

        with (
            mock.patch.object(linear, "post_comment", posts),
            mock.patch("symphony_linear.orchestrator.time.sleep") as mock_sleep,
        ):
            comment = orchestrator._post_final_message("ticket-1", "The answer", None)

        assert comment is None
        assert posts.call_count == 3
        assert [call.args[0] for call in mock_sleep.call_args_list] == [2.0, 5.0]
        # No comment posted, last_seen untouched, status failed, ticket in Needs Input.
        assert linear.calls.get("post_comment") is None
        saved = orchestrator._state.get("ticket-1")
        assert saved is not None
        assert saved.status == TicketStatus.failed
        assert saved.last_seen_comment_id == "cmt-seen-1"
        assert ("ticket-1", "Needs Input") in linear.calls.get(
            "transition_to_state", []
        )

    def test_cancel_during_retry_sleep_leaves_state_unchanged(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        ts = TicketState(
            ticket_id="ticket-1",
            ticket_identifier="TEAM-1",
            repo_url="https://github.com/org/repo.git",
            workspace_path="/tmp/ws/TEAM-1",
            branch="feature/test",
            status=TicketStatus.working,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
        )
        orchestrator._state.upsert(ts)
        posts = mock.Mock(side_effect=TrackerTransientError("503"))

        def cancel_on_sleep(_delay: float) -> None:
            orchestrator._cancel_ticket("ticket-1")

        with (
            mock.patch.object(linear, "post_comment", posts),
            mock.patch(
                "symphony_linear.orchestrator.time.sleep", side_effect=cancel_on_sleep
            ) as mock_sleep,
        ):
            comment = orchestrator._post_final_message("ticket-1", "The answer", None)

        assert comment is None
        # One attempt, one sleep, then the cancellation check aborts the retry.
        assert posts.call_count == 1
        mock_sleep.assert_called_once_with(2.0)
        # The cancelling path owns the state now; the failed post must not
        # overwrite it or park the ticket in Needs Input.
        saved = orchestrator._state.get("ticket-1")
        assert saved is not None
        assert saved.status == TicketStatus.working
        assert saved.last_seen_comment_id == "cmt-seen-1"
        assert ("ticket-1", "Needs Input") not in linear.calls.get(
            "transition_to_state", []
        )


# ---------------------------------------------------------------------------
# New ticket pipeline
# ---------------------------------------------------------------------------


class TestNewTicketPipeline:
    def _setup_mocks(
        self,
        mock_clone: Any,
        mock_finalize: Any,
        mock_load_config: Any,
        mock_run_initial: Any,
        linear: FakeLinearClient,
    ) -> Issue:
        mock_clone.return_value = "/tmp/workspaces/TEAM-1"
        mock_finalize.return_value = None
        mock_load_config.return_value = ProjectConfig()
        mock_run_initial.return_value = ("ses-abc", "I have done the work.", None)
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix the bug"))
        return _make_issue()

    def test_full_happy_path(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as mock_clone,
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace"
            ) as mock_finalize,
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as mock_load_config,
            mock.patch("symphony_linear.orchestrator.run_initial") as mock_run_initial,
        ):
            issue = self._setup_mocks(
                mock_clone, mock_finalize, mock_load_config, mock_run_initial, linear
            )
            orchestrator._new_ticket_pipeline(issue)

        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.needs_input
        assert ts.session_id == "ses-abc"
        assert ts.agent == "opencode"
        assert ts.last_seen_comment_id is not None
        assert ts.metadata_comment_id is not None

        # B3: verify hide_paths passed to run_initial
        mock_run_initial.assert_called_once()
        _, kwargs = mock_run_initial.call_args
        assert kwargs.get("hide_paths") == [
            "/fake/secret",
            str(orchestrator._workspace),
        ]

        # Verify timeout_seconds defaults to global when project config has no override.
        assert kwargs.get("timeout_seconds") == 30

        # B2: verify on_subprocess passed to finalize_workspace
        mock_finalize.assert_called_once()
        _, kw = mock_finalize.call_args
        assert kw.get("on_subprocess") is not None
        assert kw.get("auto_branch") is True  # global default

    def test_previous_turn_unfinished_is_marked_while_running_and_cleared_on_return(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        seen: list[bool] = []

        def run_initial(**_kwargs: Any) -> tuple[str, str, None]:
            current = orchestrator._state.get("ticket-1")
            assert current is not None
            seen.append(current.previous_turn_unfinished)
            return ("ses-abc", "Done!", None)

        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as mock_clone,
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace"
            ) as mock_finalize,
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as mock_load_config,
            mock.patch("symphony_linear.orchestrator.run_initial") as mock_run_initial,
        ):
            issue = self._setup_mocks(
                mock_clone, mock_finalize, mock_load_config, mock_run_initial, linear
            )
            mock_run_initial.side_effect = run_initial
            orchestrator._new_ticket_pipeline(issue)

        assert seen == [True]
        prompt = mock_run_initial.call_args.kwargs["prompt"]
        assert PREVIOUS_TURN_STOPPED_NOTE not in prompt
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.previous_turn_unfinished is False

    def test_failed_setup_runs_first_turn_with_error_in_prompt(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A failed .symphony/setup posts a notice and lets the agent fix it."""
        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as mock_clone,
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace",
                side_effect=SetupFailed("exit 1: missing toolchain"),
            ) as mock_finalize,
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as mock_load_config,
            mock.patch("symphony_linear.orchestrator.run_initial") as mock_run_initial,
        ):
            issue = self._setup_mocks(
                mock_clone, mock_finalize, mock_load_config, mock_run_initial, linear
            )
            orchestrator._new_ticket_pipeline(issue)

        mock_run_initial.assert_called_once()
        _, kwargs = mock_run_initial.call_args
        prompt = kwargs["prompt"]
        assert "`.symphony/setup` failed" in prompt
        assert "missing toolchain" in prompt

        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.setup_error is None
        assert ts.status == TicketStatus.needs_input

        post_calls = linear.calls.get("post_comment", [])
        assert any("missing toolchain" in body for _, body in post_calls)
        assert not any("Symphony error" in body for _, body in post_calls)

    def test_prepare_stops_this_tickets_qa_serve_before_cloning(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A QA serve running in the checkout is stopped before it is re-cloned.

        Leaving it running would let it lose its files under the replacement
        clone and then report a self-exit as "serve died", moving the ticket
        under the new turn.
        """
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        proc = _make_fake_proc(returncode=None)
        active = _make_active_serve(ticket_id="ticket-1", proc=proc)
        orchestrator._active_serve = active

        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
        ):
            prepared = orchestrator._prepare_workspace(_make_issue())

        assert prepared is not None
        assert active.intentional_kill.is_set()
        proc.kill.assert_called_once()
        assert orchestrator._active_serve is None

    def test_turn_activity_is_cleared_before_the_task_slot_is_released(
        self, orchestrator: Orchestrator
    ) -> None:
        """A finishing task must not wipe the next turn's fresh output age.

        A new task can only be submitted for the ticket after the slot is
        released, so clearing the record while the slot is still held is what
        makes that race impossible.
        """
        activity = TurnActivity()
        seen_in_flight: list[bool] = []

        def clear(ticket_id: str) -> None:
            # The wrapper holds _task_lock here; read the map directly rather
            # than trying to re-acquire the non-reentrant lock.
            seen_in_flight.append(ticket_id in orchestrator._active_tasks)

        with mock.patch.object(activity, "clear", side_effect=clear):
            orchestrator._turn_activity = activity
            orchestrator._active_tasks["ticket-1"] = Future()
            orchestrator._task_wrapper("ticket-1", lambda: None)

        assert seen_in_flight == [True]

    def test_in_progress_transition_precedes_workspace_prep(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """The In Progress transition runs before clone/setup.

        Clone + ``.symphony/setup`` can take minutes; the ticket should leave
        its starting state (usually Needs Input) immediately instead of
        sitting there until prep finishes.
        """
        events: list[str] = []
        orig_transition = linear.transition_to_state

        def record_transition(iid: str, state: str) -> None:
            events.append(f"transition:{state}")
            orig_transition(iid, state)

        def record_clone(*a: Any, **kw: Any) -> str:
            events.append("clone")
            return "/tmp/ws/TEAM-1"

        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                side_effect=record_clone,
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                return_value=("ses-abc", "Done!", None),
            ),
            mock.patch.object(
                linear, "transition_to_state", side_effect=record_transition
            ),
        ):
            orchestrator._new_ticket_pipeline(_make_issue())

        assert events.index("transition:In Progress") < events.index("clone")

    def test_transient_in_progress_failure_is_retried(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        attempts = 0
        original = linear.transition_to_state

        def flaky(issue_id: str, state_name: str) -> None:
            nonlocal attempts
            if state_name == "In Progress" and attempts == 0:
                attempts += 1
                raise TrackerTransientError("503 Service Unavailable")
            original(issue_id, state_name)

        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as mock_clone,
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace"
            ) as mock_finalize,
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as mock_load_config,
            mock.patch("symphony_linear.orchestrator.run_initial") as mock_run_initial,
            mock.patch.object(linear, "transition_to_state", side_effect=flaky),
            mock.patch("symphony_linear.orchestrator.time.sleep") as mock_sleep,
        ):
            issue = self._setup_mocks(
                mock_clone, mock_finalize, mock_load_config, mock_run_initial, linear
            )
            orchestrator._new_ticket_pipeline(issue)

        # The retried in_progress transition landed and the turn still ran.
        mock_run_initial.assert_called_once()
        assert ("ticket-1", "In Progress") in linear.calls["transition_to_state"]
        assert ("ticket-1", "Needs Input") in linear.calls["transition_to_state"]
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.needs_input
        mock_sleep.assert_called_once_with(2.0)

    @pytest.mark.parametrize(
        ("agent", "patch_target"),
        [
            ("omp", "symphony_linear.orchestrator.omp.run_initial"),
            ("pi", "symphony_linear.orchestrator.pi.run_initial"),
            ("claude", "symphony_linear.orchestrator.claude.run_initial"),
        ],
    )
    def test_agent_dispatches_initial_and_tags_session(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        agent: Literal["omp", "pi", "claude"],
        patch_target: str,
    ) -> None:
        orchestrator._config.agent = agent
        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as mock_clone,
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace"
            ) as mock_finalize,
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as mock_load_config,
            mock.patch("symphony_linear.orchestrator.run_initial") as mock_opencode,
            mock.patch(patch_target) as mock_agent,
        ):
            issue = self._setup_mocks(
                mock_clone,
                mock_finalize,
                mock_load_config,
                mock_agent,
                linear,
            )
            orchestrator._new_ticket_pipeline(issue)

        mock_opencode.assert_not_called()
        mock_agent.assert_called_once()
        ticket_state = orchestrator._state.get("ticket-1")
        assert ticket_state is not None
        assert ticket_state.agent == agent

    def test_turn_input_marker_set_to_baseline(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """The initial pipeline fixes its input against the newest comment id
        at that moment (the baseline), so mid-turn warnings never accuse
        comments that predate or triggered the turn."""
        linear.set_response(
            "list_comments_since", [_make_comment("cmt-existing", "hello")]
        )
        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as mock_clone,
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace"
            ) as mock_finalize,
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as mock_load_config,
            mock.patch("symphony_linear.orchestrator.run_initial") as mock_run_initial,
        ):
            issue = self._setup_mocks(
                mock_clone, mock_finalize, mock_load_config, mock_run_initial, linear
            )
            orchestrator._new_ticket_pipeline(issue)
        assert orchestrator._turn_input_marker.get("ticket-1") == "cmt-existing"

    def test_model_label_reaches_run_initial_and_footer(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A Model: label on the issue is resolved via the models alias map,
        passed to run_initial, and named in the final-comment footer."""
        orchestrator._config.models["strong"] = "anthropic/claude-opus-5"
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix the bug"))
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                return_value=("ses-abc", "Done!", 37074),
            ) as mock_run_initial,
        ):
            orchestrator._new_ticket_pipeline(
                _make_issue(labels=["Agent", "Model: strong"])
            )

        assert mock_run_initial.call_args.kwargs["model"] == "anthropic/claude-opus-5"
        post_calls = linear.calls.get("post_comment", [])
        final_bodies = [body for tid, body in post_calls if "Done!" in body]
        assert len(final_bodies) == 1
        expected = (
            "Done!\n\n*Symphony · context: 37,074 tokens · model: "
            "anthropic/claude-opus-5*"
        )
        assert final_bodies[0] == expected

    def test_project_model_label_reaches_run_initial_and_footer(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A Model: label on the issue's project is the default when the issue
        carries none: it reaches run_initial and the footer names it without
        hinting at which tier it came from."""
        orchestrator._config.models["cheap"] = "openai/gpt-5-mini"
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix the bug"))
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                return_value=("ses-abc", "Done!", 37074),
            ) as mock_run_initial,
        ):
            orchestrator._new_ticket_pipeline(
                _make_issue(
                    labels=["Agent"],
                    project=Project(
                        id="proj-1", name="Test Project", labels=["Model: cheap"]
                    ),
                )
            )

        assert mock_run_initial.call_args.kwargs["model"] == "openai/gpt-5-mini"
        post_calls = linear.calls.get("post_comment", [])
        final_bodies = [body for _tid, body in post_calls if "Done!" in body]
        assert final_bodies == [
            "Done!\n\n*Symphony · context: 37,074 tokens · model: openai/gpt-5-mini*"
        ]

    def test_issue_model_label_beats_project_model_label(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """With both tiers labelled, the issue's own label is the one used."""
        orchestrator._config.models.update(
            {"strong": "anthropic/claude-opus-5", "cheap": "openai/gpt-5-mini"}
        )
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix the bug"))
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                return_value=("ses-abc", "Done!", 37074),
            ) as mock_run_initial,
        ):
            orchestrator._new_ticket_pipeline(
                _make_issue(
                    labels=["Agent", "Model: strong"],
                    project=Project(
                        id="proj-1", name="Test Project", labels=["Model: cheap"]
                    ),
                )
            )

        assert mock_run_initial.call_args.kwargs["model"] == "anthropic/claude-opus-5"

    @pytest.mark.parametrize(
        "project",
        [Project(id="proj-1", name="Test", links=[]), None],
        ids=["no-repo-link", "no-project"],
    )
    def test_unusable_project_saves_setup_error(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        project: Project | None,
    ) -> None:
        linear.set_response("get_project", project)
        orchestrator._new_ticket_pipeline(_make_issue(project=project))
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.failed
        assert ts.setup_error is not None
        assert ts.last_seen_comment_id is not None  # S3

    def test_clone_failure_saves_setup_error(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        from symphony_linear.workspace import CloneFailed

        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        with mock.patch(
            "symphony_linear.orchestrator.clone_workspace",
            side_effect=CloneFailed("fail"),
        ):
            orchestrator._new_ticket_pipeline(_make_issue())
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.failed
        assert ts.setup_error is not None
        assert ts.last_seen_comment_id is not None

    def test_rerun_preserves_existing_last_seen_comment_id(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A re-run of _new_ticket_pipeline keeps the existing last_seen_comment_id.

        The bootstrapping upsert must not wipe the pointer: if it did, a
        failed retry turn whose error comment also failed to post would leave
        last_seen_comment_id None, and the next tick would treat the whole
        comment history as pending and re-run the initial pipeline every tick.
        """
        from symphony_linear.workspace import CloneFailed

        # Pre-existing state entry with a known comment pointer (retry route).
        existing = TicketState(
            ticket_id="ticket-1",
            ticket_identifier="TEAM-1",
            project_id="proj-1",
            repo_url="https://github.com/org/repo.git",
            workspace_path="/tmp/ws/TEAM-1",
            branch="feature/test",
            status=TicketStatus.failed,
            last_seen_comment_id="cmt-prior",
        )
        orchestrator._state.upsert(existing)
        orchestrator._state.save()

        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        # If the pointer were wiped, baselining would pick this up instead.
        linear.set_response(
            "list_comments_since", [_make_comment("cmt-history-1", "Hello")]
        )
        # Error-comment post fails, so _save_setup_error must reuse the
        # existing pointer rather than fall back to baselining.
        linear.set_response("post_comment", LinearError("api down"))

        with mock.patch(
            "symphony_linear.orchestrator.clone_workspace",
            side_effect=CloneFailed("fail"),
        ):
            orchestrator._new_ticket_pipeline(_make_issue())

        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.failed
        assert ts.setup_error is not None
        # Pointer survived the bootstrapping upsert — not the baselined fallback.
        assert ts.last_seen_comment_id == "cmt-prior"
        assert linear.calls.get("list_comments_since") is None

    def test_opencode_timeout_persists_salvaged_session_id(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """Initial timeout with a salvaged session_id persists it to state."""
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace",
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                side_effect=OpenCodeTimeout(
                    "timeout",
                    partial_message="Partial work done.",
                    session_id="ses_salvaged",
                    reason="produced no output for 1200s",
                ),
            ),
        ):
            orchestrator._new_ticket_pipeline(_make_issue())
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.failed
        assert ts.session_id == "ses_salvaged"
        assert ts.agent == "opencode"
        assert ts.previous_turn_unfinished is True

    def test_cancelled_turn_persists_salvaged_session_id(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        state_mgr: StateManager,
    ) -> None:
        """Cancellation saves the parsed session without changing state status."""
        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as mock_clone,
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace"
            ) as mock_finalize,
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as mock_load_config,
            mock.patch("symphony_linear.orchestrator.run_initial") as mock_run_initial,
        ):
            issue = self._setup_mocks(
                mock_clone, mock_finalize, mock_load_config, mock_run_initial, linear
            )
            mock_run_initial.side_effect = OpenCodeCancelled(
                "cancelled", session_id="ses-cancelled"
            )

            orchestrator._new_ticket_pipeline(issue)

        state_mgr.load()
        state_entry = state_mgr.get("ticket-1")
        assert state_entry is not None
        assert state_entry.session_id == "ses-cancelled"
        assert state_entry.agent == "opencode"
        assert state_entry.status == TicketStatus.working
        assert state_entry.previous_turn_unfinished is True
        assert ("ticket-1", "Needs Input") not in linear.calls.get(
            "transition_to_state", []
        )

    @pytest.mark.parametrize(
        "removal", ["before-salvage", "during-salvage"], ids=lambda value: value
    )
    def test_cancelled_turn_does_not_resurrect_removed_state(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        state_mgr: StateManager,
        removal: Literal["before-salvage", "during-salvage"],
    ) -> None:
        """A cleanup interleave cannot reinsert the detached state entry."""

        def remove_state_then_cancel(
            *args: Any, **kwargs: Any
        ) -> tuple[str, str, int | None]:
            orchestrator._cancel_ticket("ticket-1")
            assert orchestrator._state.remove("ticket-1")
            orchestrator._state.save()
            raise OpenCodeCancelled("cancelled", session_id="ses-cancelled")

        def remove_state_during_timestamp() -> str:
            assert orchestrator._state.remove("ticket-1")
            return "2025-06-01T00:00:00+00:00"

        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as mock_clone,
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace"
            ) as mock_finalize,
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as mock_load_config,
            mock.patch("symphony_linear.orchestrator.run_initial") as mock_run_initial,
            mock.patch(
                "symphony_linear.orchestrator._iso_now",
                side_effect=remove_state_during_timestamp,
            ) as mock_iso_now,
        ):
            issue = self._setup_mocks(
                mock_clone, mock_finalize, mock_load_config, mock_run_initial, linear
            )
            if removal == "before-salvage":
                mock_run_initial.side_effect = remove_state_then_cancel
            else:
                mock_run_initial.side_effect = OpenCodeCancelled(
                    "cancelled", session_id="ses-cancelled"
                )
            orchestrator._new_ticket_pipeline(issue)

        if removal == "during-salvage":
            mock_iso_now.assert_called_once()
        state_mgr.load()
        assert state_mgr.get("ticket-1") is None

    def test_opencode_error_advances_last_seen(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """B1: OpenCode error sets last_seen_comment_id and clears session_id."""
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace",
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                side_effect=OpenCodeError("fail"),
            ),
        ):
            orchestrator._new_ticket_pipeline(_make_issue())
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.failed
        assert ts.last_seen_comment_id is not None
        assert ts.session_id is None

    def test_setup_error_transitions_to_needs_input_before_comment(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """Clone failure parks the tracker ticket in Needs Input before the error comment."""
        from symphony_linear.workspace import CloneFailed

        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )

        events: list[str] = []
        orig_transition = linear.transition_to_state
        orig_comment = linear.post_comment

        def record_transition(iid: str, state: str) -> None:
            events.append(f"transition:{state}")
            orig_transition(iid, state)

        def record_comment(iid: str, body: str) -> Comment:
            events.append(f"comment:{body}")
            return orig_comment(iid, body)

        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                side_effect=CloneFailed("fail"),
            ),
            mock.patch.object(
                linear, "transition_to_state", side_effect=record_transition
            ),
            mock.patch.object(linear, "post_comment", side_effect=record_comment),
        ):
            orchestrator._new_ticket_pipeline(_make_issue())

        assert ("ticket-1", "Needs Input") in linear.calls.get(
            "transition_to_state", []
        )
        needs_input_idx = events.index("transition:Needs Input")
        error_idx = next(i for i, e in enumerate(events) if "clone failed" in e)
        assert needs_input_idx < error_idx

        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.failed
        assert ts.setup_error is not None

    def test_failure_transition_skipped_when_cancelled(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A cancelled ticket's failure path skips the Needs Input transition.

        A human may have moved the ticket to QA mid-turn; the failure handler
        must not drag it back or overwrite the entry a stop will park.  The
        error comment still posts.
        """
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))

        def cancel_then_timeout(*a: Any, **kw: Any) -> tuple[str, str, int | None]:
            orchestrator._cancel_ticket("ticket-1")
            raise OpenCodeTimeout("t", reason="exceeded 30s in total")

        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                side_effect=cancel_then_timeout,
            ),
        ):
            orchestrator._new_ticket_pipeline(_make_issue())

        # The early in-progress transition may have run; the failure
        # transition to Needs Input must be skipped.
        transitions = linear.calls.get("transition_to_state", [])
        assert ("ticket-1", "Needs Input") not in transitions

        # The error comment is still posted, but the stopped write changes nothing.
        post_calls = linear.calls.get("post_comment", [])
        assert any("timed out" in body for _, body in post_calls)
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.working
        assert ts.last_seen_comment_id is None

    def test_failed_transition_saves_failed(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        linear.set_response("transition_to_state", LinearError("nope"))
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace",
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                return_value=("ses-abc", "done", None),
            ),
        ):
            orchestrator._new_ticket_pipeline(_make_issue())
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.failed
        assert ts.session_id == "ses-abc"

    def test_cancelled_after_prepare_stops(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """B2: cancellation checked after finalize returns."""
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))

        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace",
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
        ):
            with mock.patch("symphony_linear.orchestrator.run_initial") as mock_oc:
                # Cancel after clone/finalize/config are mocked to return.
                orchestrator._cancel_ticket("ticket-1")
                orchestrator._new_ticket_pipeline(_make_issue())
        mock_oc.assert_not_called()  # B2: OpenCode never launched

    def test_finalize_failure_preserves_workspace_and_branch(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """_save_setup_error preserves workspace_path and effective branch from prior
        successful clone + load_project_config steps."""
        from symphony_linear.workspace import WorkspaceError

        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        # Simulate clone succeeding with a custom workspace path and project
        # config overriding auto_branch to False (so branch stays empty).
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace",
                side_effect=WorkspaceError("finalize boom"),
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(auto_branch=False),
            ),
        ):
            orchestrator._new_ticket_pipeline(_make_issue())

        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.setup_error is not None  # error saved
        # Workspace path and branch must reflect the successful clone+config steps,
        # NOT be clobbered to "" or re-derived from global auto_branch.
        assert ts.workspace_path == "/tmp/ws/TEAM-1"
        assert ts.branch == ""  # auto_branch=False override preserved
        assert ts.status == TicketStatus.failed

    def test_a_no_override_initial_turn_learns_the_default_and_clears_the_mark(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        orchestrator._state.upsert(
            TicketState(
                ticket_id="ticket-1",
                ticket_identifier="TEAM-1",
                repo_url="https://github.com/org/repo.git",
                workspace_path="/tmp/ws/TEAM-1",
                branch="feature/test",
                model_override=True,
            )
        )
        marks_when_started: list[bool] = []

        def report_model(**kwargs: Any) -> tuple[str, str, None]:
            current = orchestrator._state.get("ticket-1")
            marks_when_started.append(current is not None and current.model_override)
            kwargs["on_model"]("anthropic/claude-opus-5-5")
            return ("ses-abc", "Done!", None)

        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as mock_clone,
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace"
            ) as mock_finalize,
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as mock_load_config,
            mock.patch("symphony_linear.orchestrator.run_initial") as mock_run_initial,
        ):
            issue = self._setup_mocks(
                mock_clone, mock_finalize, mock_load_config, mock_run_initial, linear
            )
            mock_run_initial.side_effect = report_model
            orchestrator._new_ticket_pipeline(issue)

        assert marks_when_started == [False]
        learned = orchestrator._state.learned_default
        assert learned is not None
        assert learned.model == "anthropic/claude-opus-5-5"
        assert learned.agent == "opencode"
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.model_override is False

    def test_a_fell_back_initial_turn_keeps_the_used_model_but_learns_nothing(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A Claude Code fallback is the reply's used model, not the configured
        default, so learning it would send it to every ticket without an
        override."""

        def report_fallback(**kwargs: Any) -> tuple[str, str, None]:
            kwargs["on_model"]("claude-sonnet-5", fell_back=True)
            return ("ses-abc", "Done!", None)

        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as mock_clone,
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace"
            ) as mock_finalize,
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as mock_load_config,
            mock.patch("symphony_linear.orchestrator.run_initial") as mock_run_initial,
            mock.patch.object(
                orchestrator,
                "_post_final_message",
                wraps=orchestrator._post_final_message,
            ) as post,
        ):
            issue = self._setup_mocks(
                mock_clone, mock_finalize, mock_load_config, mock_run_initial, linear
            )
            mock_run_initial.side_effect = report_fallback
            orchestrator._new_ticket_pipeline(issue)

        assert orchestrator._state.learned_default is None
        assert post.call_args.kwargs["used_model"] == "claude-sonnet-5"

    def test_a_cancel_landing_after_the_post_turn_check_stores_no_default(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """The cancel is re-checked under the state lock, because a cancel
        between the check outside it and the write would otherwise be stored."""

        turn_finished = threading.Event()
        post_turn_checks = 0

        def report_model(**kwargs: Any) -> tuple[str, str, None]:
            kwargs["on_model"]("anthropic/claude-opus-5-5")
            turn_finished.set()
            return ("ses-abc", "Done!", None)

        def is_cancelled(ticket_id: str) -> bool:
            nonlocal post_turn_checks
            if not turn_finished.is_set():
                return False
            post_turn_checks += 1
            # The first check after the turn is the one outside the lock: the
            # cancel lands just after it, and the in-lock re-check sees it.
            return post_turn_checks > 1

        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as mock_clone,
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace"
            ) as mock_finalize,
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as mock_load_config,
            mock.patch("symphony_linear.orchestrator.run_initial") as mock_run_initial,
            mock.patch.object(orchestrator, "_is_cancelled", side_effect=is_cancelled),
        ):
            issue = self._setup_mocks(
                mock_clone, mock_finalize, mock_load_config, mock_run_initial, linear
            )
            mock_run_initial.side_effect = report_model
            orchestrator._new_ticket_pipeline(issue)

        assert orchestrator._state.learned_default is None
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.session_id == "ses-abc"

    def test_an_override_initial_turn_marks_the_ticket_before_the_turn(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        orchestrator._config.models["strong"] = "anthropic/claude-opus-5"
        marks_when_started: list[bool] = []

        def observe_mark(**kwargs: Any) -> tuple[str, str, None]:
            current = orchestrator._state.get("ticket-1")
            marks_when_started.append(current is not None and current.model_override)
            return ("ses-abc", "Done!", None)

        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as mock_clone,
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace"
            ) as mock_finalize,
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as mock_load_config,
            mock.patch("symphony_linear.orchestrator.run_initial") as mock_run_initial,
        ):
            self._setup_mocks(
                mock_clone, mock_finalize, mock_load_config, mock_run_initial, linear
            )
            mock_run_initial.side_effect = observe_mark
            orchestrator._new_ticket_pipeline(
                _make_issue(labels=["Agent", "Model: strong"])
            )

        assert marks_when_started == [True]
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.model_override is True
        assert orchestrator._state.learned_default is None

    def test_a_cancel_after_the_turn_keeps_the_session_and_learns_nothing(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A cancel between the harness returning and the session write must
        salvage the session id, and the finished turn must not teach a model."""

        def run_and_cancel(**kwargs: Any) -> tuple[str, str, None]:
            kwargs["on_model"]("anthropic/claude-opus-5-5")
            orchestrator._cancel_ticket("ticket-1")
            return ("ses-finished", "Done!", None)

        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as mock_clone,
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace"
            ) as mock_finalize,
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as mock_load_config,
            mock.patch("symphony_linear.orchestrator.run_initial") as mock_run_initial,
        ):
            issue = self._setup_mocks(
                mock_clone, mock_finalize, mock_load_config, mock_run_initial, linear
            )
            mock_run_initial.side_effect = run_and_cancel
            orchestrator._new_ticket_pipeline(issue)

        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.session_id == "ses-finished"
        assert ts.agent == "opencode"
        assert orchestrator._state.learned_default is None

    @pytest.mark.parametrize(
        "error",
        [OpenCodeError("boom"), OpenCodeCancelled("killed")],
        ids=["failed", "cancelled"],
    )
    def test_a_failed_or_cancelled_initial_turn_stores_no_default(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        error: Exception,
    ) -> None:
        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as mock_clone,
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace"
            ) as mock_finalize,
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as mock_load_config,
            mock.patch("symphony_linear.orchestrator.run_initial") as mock_run_initial,
        ):
            issue = self._setup_mocks(
                mock_clone, mock_finalize, mock_load_config, mock_run_initial, linear
            )
            mock_run_initial.side_effect = error
            orchestrator._new_ticket_pipeline(issue)

        assert orchestrator._state.learned_default is None

    @pytest.mark.parametrize("pipeline", ["initial", "resume"])
    def test_stop_park_between_cancel_check_and_working_write_wins(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        pipeline: Literal["initial", "resume"],
    ) -> None:
        """A stop that parks after the cancel check cannot be overwritten."""
        armed = False
        original_qnote = orchestrator._with_question_format_note
        original_is_cancelled = orchestrator._is_cancelled

        def arm_on_qnote(text: str) -> str:
            nonlocal armed
            armed = True
            return original_qnote(text)

        def is_cancelled(tid: str) -> bool:
            nonlocal armed
            if armed:
                armed = False
                assert not original_is_cancelled(tid)
                # Simulate a stop landing after the check saw "not cancelled":
                # it sets the cancel flag and parks the entry before the
                # pipeline's working write.
                orchestrator._cancel_ticket(tid)
                assert orchestrator._park_stopped_turn(tid)
                return False
            return original_is_cancelled(tid)

        with (
            mock.patch.object(
                orchestrator, "_with_question_format_note", side_effect=arm_on_qnote
            ),
            mock.patch.object(orchestrator, "_is_cancelled", side_effect=is_cancelled),
            mock.patch("symphony_linear.orchestrator.run_initial") as m_run_initial,
            mock.patch("symphony_linear.orchestrator.run_resume") as m_run_resume,
        ):
            if pipeline == "initial":
                with (
                    mock.patch(
                        "symphony_linear.orchestrator.clone_workspace"
                    ) as mock_clone,
                    mock.patch(
                        "symphony_linear.orchestrator.finalize_workspace"
                    ) as mock_finalize,
                    mock.patch(
                        "symphony_linear.orchestrator.load_project_config"
                    ) as mock_load_config,
                ):
                    issue = self._setup_mocks(
                        mock_clone,
                        mock_finalize,
                        mock_load_config,
                        m_run_initial,
                        linear,
                    )
                    orchestrator._new_ticket_pipeline(issue)
            else:
                ts = _add_ticket_state(orchestrator, status=TicketStatus.working)
                orchestrator._state.save()
                orchestrator._resume_pipeline(ts, replay_message="Work")

        m_run_initial.assert_not_called()
        m_run_resume.assert_not_called()
        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.needs_input
        assert orchestrator._is_cancelled("ticket-1")


# ---------------------------------------------------------------------------
# Project config integration in new-ticket pipeline
# ---------------------------------------------------------------------------


class TestNewTicketProjectConfig:
    @pytest.mark.parametrize("auto_branch", [False, True])
    def test_auto_branch_override(
        self, orchestrator: Orchestrator, linear: FakeLinearClient, auto_branch: bool
    ) -> None:
        """A project config auto_branch value overrides the global default."""
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace",
            ) as mock_finalize,
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(auto_branch=auto_branch),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                return_value=("ses-abc", "done", None),
            ),
        ):
            orchestrator._new_ticket_pipeline(_make_issue())

        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.branch == ("feature/test" if auto_branch else "")

        mock_finalize.assert_called_once()
        _, kw = mock_finalize.call_args
        assert kw.get("auto_branch") is auto_branch

    def test_save_setup_error_baseline_comment_id_fallback(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """When error comment post fails AND list_comments_since also fails, fall back to None."""
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        # list_comments_since also raises → baselining fails too.
        linear.set_response("list_comments_since", LinearError("api down"))
        # Make post_comment fail so error_comment is None.
        linear.set_response("post_comment", LinearError("api down"))
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                side_effect=ProjectConfigError("invalid YAML"),
            ),
            mock.patch("symphony_linear.orchestrator.run_initial"),
        ):
            orchestrator._new_ticket_pipeline(_make_issue())

        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.failed
        assert ts.setup_error == "project_config_invalid"
        # Both the post and baseline fetch failed → last_seen remains None.
        assert ts.last_seen_comment_id is None


# ---------------------------------------------------------------------------
# Session rehydration in new-ticket pipeline
# ---------------------------------------------------------------------------


class TestNewTicketRehydrate:
    def test_rehydrate_restores_session_and_skips_run_initial(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """When a session mapping exists, _new_ticket_pipeline rehydrates and returns early."""
        from symphony_linear.state import SessionRecord

        # Pre-populate a session mapping.
        orchestrator._state.set_session(
            "ticket-1",
            SessionRecord(
                session_id="ses-rehydrated",
                workspace_path="/tmp/ws/TEAM-1",
                last_seen_comment_id="cmt-prior",
            ),
        )

        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace",
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
            ) as mock_run_initial,
            mock.patch(
                "symphony_linear.orchestrator.process_attachments",
            ) as mock_process,
        ):
            orchestrator._new_ticket_pipeline(_make_issue())

        # run_initial must NOT have been called.
        mock_run_initial.assert_not_called()
        # process_attachments must NOT have been called.
        mock_process.assert_not_called()

        # State should be in needs_input with rehydrated session.
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.needs_input
        assert ts.session_id == "ses-rehydrated"
        assert ts.agent == "opencode"
        assert ts.last_seen_comment_id == "cmt-prior"
        assert ts.workspace_path == "/tmp/ws/TEAM-1"

        # Tracker transition to needs_input was called.
        transition_calls = linear.calls.get("transition_to_state", [])
        assert any(
            tid == "ticket-1" and state == "Needs Input"
            for tid, state in transition_calls
        )

        # Exactly one comment was posted: the standalone "Restored" comment
        # carrying the workspace path and session id.  No placeholder metadata
        # comment (which would never be edited) is posted on restore.
        post_calls = linear.calls.get("post_comment", [])
        assert len(post_calls) == 1
        restored_body = post_calls[0][1]
        assert "**Restored**" in restored_body
        assert "/tmp/ws/TEAM-1" in restored_body
        assert "ses-rehydrated" in restored_body
        assert "session: _pending_" not in restored_body
        assert "*Symphony · workspace*" in restored_body

        # Session mapping is NOT deleted on use (durable).
        assert orchestrator._state.get_session("ticket-1") is not None

    def test_rehydrate_discards_session_from_other_agent(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A durable session from another agent starts a fresh matching session."""
        from symphony_linear.state import SessionRecord

        orchestrator._config.agent = "omp"
        orchestrator._state.set_session(
            "ticket-1",
            SessionRecord(
                session_id="ses-opencode",
                agent="opencode",
                workspace_path="/tmp/ws/TEAM-1",
                last_seen_comment_id="cmt-prior",
            ),
        )
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch("symphony_linear.orchestrator.run_initial") as mock_opencode,
            mock.patch(
                "symphony_linear.orchestrator.omp.run_initial",
                return_value=("omp-session", "Done.", None),
            ) as mock_omp,
        ):
            orchestrator._new_ticket_pipeline(_make_issue())

        mock_opencode.assert_not_called()
        mock_omp.assert_called_once()
        ticket_state = orchestrator._state.get("ticket-1")
        assert ticket_state is not None
        assert ticket_state.session_id == "omp-session"
        assert ticket_state.agent == "omp"
        assert orchestrator._state.get_session("ticket-1") is None

        # A discarded snapshot keeps the fresh-ticket behaviour: the
        # placeholder metadata comment is posted (and edited after the turn),
        # never a "Restored" comment.
        post_calls = linear.calls.get("post_comment", [])
        assert any("session: _pending_" in body for _, body in post_calls)
        assert not any("**Restored**" in body for _, body in post_calls)

    @pytest.mark.parametrize(
        "recorded_workspace_path",
        [None, "/tmp/ws/my-org-my-repo-42/repo"],
    )
    def test_rehydrate_discards_snapshot_from_other_workspace(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        recorded_workspace_path: str | None,
    ) -> None:
        """A snapshot recorded against another checkout — including a
        pre-upgrade snapshot that has no recorded path — is discarded and a
        fresh session runs, because agent sessions are keyed by checkout path."""
        from symphony_linear.state import SessionRecord

        orchestrator._state.set_session(
            "ticket-1",
            SessionRecord(
                session_id="ses-old",
                workspace_path=recorded_workspace_path,
                last_seen_comment_id="cmt-prior",
            ),
        )
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                return_value=("ses-fresh", "Done.", None),
            ) as mock_run_initial,
        ):
            orchestrator._new_ticket_pipeline(_make_issue())

        mock_run_initial.assert_called_once()
        assert orchestrator._state.get_session("ticket-1") is None
        ticket_state = orchestrator._state.get("ticket-1")
        assert ticket_state is not None
        assert ticket_state.session_id == "ses-fresh"

        # A discarded snapshot keeps the fresh-ticket behaviour: the
        # placeholder metadata comment is posted (and edited after the turn),
        # never a "Restored" comment.
        post_calls = linear.calls.get("post_comment", [])
        assert any("session: _pending_" in body for _, body in post_calls)
        assert not any("**Restored**" in body for _, body in post_calls)

    def test_rehydrate_transition_failure_does_not_crash(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """When tracker transition fails during rehydrate, the pipeline still returns."""
        from symphony_linear.state import SessionRecord

        orchestrator._state.set_session(
            "ticket-1",
            SessionRecord(session_id="ses-rehydrated", workspace_path="/tmp/ws/TEAM-1"),
        )
        # Make transition_to_state fail.
        linear.set_response("transition_to_state", LinearError("nope"))

        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace",
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
            ) as mock_run_initial,
        ):
            orchestrator._new_ticket_pipeline(_make_issue())

        # Must not have crashed; run_initial not called.
        mock_run_initial.assert_not_called()
        # State still saved in needs_input.
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.needs_input
        assert ts.session_id == "ses-rehydrated"

    def test_rehydrate_with_pending_comment_posts_resuming_message_and_skips_transition(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A pending human comment skips the needs_input transition; the next
        tick's _resume_pipeline picks up the pending comment (state stays
        needs_input, so step 4 schedules it)."""
        from symphony_linear.state import SessionRecord

        orchestrator._state.set_session(
            "ticket-1",
            SessionRecord(
                session_id="ses-rehydrated",
                workspace_path="/tmp/ws/TEAM-1",
                last_seen_comment_id="cmt-prior",
            ),
        )
        # A human commented while the ticket was untriggered.
        linear.set_response(
            "list_comments_since", [_make_comment("cmt-new", "Please continue")]
        )

        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace",
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
            ) as mock_run_initial,
        ):
            orchestrator._new_ticket_pipeline(_make_issue())

        mock_run_initial.assert_not_called()

        # State stays needs_input with the rehydrated session so the next tick
        # schedules _resume_pipeline.
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.needs_input
        assert ts.session_id == "ses-rehydrated"
        assert ts.last_seen_comment_id == "cmt-prior"

        # Tracker must NOT be transitioned back to Needs Input (the resume
        # pipeline transitions it to In Progress itself).
        transition_calls = linear.calls.get("transition_to_state", [])
        assert not any(
            tid == "ticket-1" and state == "Needs Input"
            for tid, state in transition_calls
        )

        # One "Restored" comment was posted with the "resuming" tail and the
        # path/session; no placeholder metadata comment is posted.
        post_calls = linear.calls.get("post_comment", [])
        assert len(post_calls) == 1
        body = post_calls[0][1]
        assert "**Restored**" in body
        assert "/tmp/ws/TEAM-1" in body
        assert "ses-rehydrated" in body
        assert "Resuming the previous session with your comment." in body
        assert "session: _pending_" not in body

    @pytest.mark.parametrize(
        "pending_check_fails", [False, True], ids=["no-pending", "fetch-error"]
    )
    def test_rehydrate_without_pending_input_parks_for_next_comment(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        pending_check_fails: bool,
    ) -> None:
        """No pending human comment, or a failed check, parks the ticket."""
        from symphony_linear.state import SessionRecord

        orchestrator._state.set_session(
            "ticket-1",
            SessionRecord(
                session_id="ses-rehydrated",
                workspace_path="/tmp/ws/TEAM-1",
                last_seen_comment_id="cmt-prior",
            ),
        )

        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        list_comments_kwargs: dict[str, Any] = (
            {"side_effect": LinearError("boom")}
            if pending_check_fails
            else {"return_value": []}
        )
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace",
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
            ) as mock_run_initial,
            mock.patch.object(
                orchestrator._tracker,
                "list_comments_since",
                **list_comments_kwargs,
            ),
        ):
            orchestrator._new_ticket_pipeline(_make_issue())

        mock_run_initial.assert_not_called()

        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.needs_input
        assert ts.session_id == "ses-rehydrated"

        # Tracker IS transitioned to Needs Input (fallback path).
        transition_calls = linear.calls.get("transition_to_state", [])
        assert any(
            tid == "ticket-1" and state == "Needs Input"
            for tid, state in transition_calls
        )

        # The "next comment" tail was posted, the "resuming" tail was not, and
        # no placeholder metadata comment is posted.
        post_calls = linear.calls.get("post_comment", [])
        assert len(post_calls) == 1
        body = post_calls[0][1]
        assert "**Restored**" in body
        assert "/tmp/ws/TEAM-1" in body
        assert "ses-rehydrated" in body
        assert "The previous session will resume on your next comment." in body
        assert "session: _pending_" not in body


# ---------------------------------------------------------------------------
# Resume pipeline
# ---------------------------------------------------------------------------


class TestResumePipeline:
    def _make_ts(self, **overrides: Any) -> TicketState:
        defaults: dict[str, Any] = {
            "ticket_id": "ticket-1",
            "ticket_identifier": "TEAM-1",
            "repo_url": "https://github.com/org/repo.git",
            "workspace_path": "/tmp/ws/TEAM-1",
            "branch": "feature/test",
            "status": TicketStatus.needs_input,
            "session_id": "ses-abc",
            "last_seen_comment_id": "cmt-seen-1",
            "metadata_comment_id": "cmt-meta-1",
        }
        defaults.update(overrides)
        return TicketState(**defaults)

    def test_happy_path(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        ts = self._make_ts()
        orchestrator._state.upsert(ts)
        linear.set_response("list_comments_since", [_make_comment("c1", "Fix please")])
        with mock.patch(
            "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
        ):
            orchestrator._resume_pipeline(ts)
        updated = orchestrator._state.get("ticket-1")
        assert updated is not None and updated.status == TicketStatus.needs_input

    def test_workspace_prep_failure_transitions_to_needs_input(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A resume whose workspace prep raises parks the ticket in Needs Input.

        Regression: ensure_attachments_dir / ensure_tmp_dir / ensure_dir_map used
        to sit outside any try, so a mkdir failure only got logged and left the
        ticket in In Progress with no turn running.
        """
        ts = self._make_ts()
        orchestrator._state.upsert(ts)
        linear.set_response("list_comments_since", [_make_comment("c1", "Go")])

        events: list[str] = []
        orig_transition = linear.transition_to_state
        orig_comment = linear.post_comment

        def record_transition(iid: str, state: str) -> None:
            events.append(f"transition:{state}")
            orig_transition(iid, state)

        def record_comment(iid: str, body: str) -> Comment:
            events.append(f"comment:{body}")
            return orig_comment(iid, body)

        with (
            mock.patch(
                "symphony_linear.orchestrator.ensure_attachments_dir",
                return_value="/tmp/ws/TEAM-1/attachments",
            ),
            mock.patch(
                "symphony_linear.orchestrator.ensure_tmp_dir",
                side_effect=WorkspaceError("tmp boom"),
            ),
            mock.patch.object(
                linear, "transition_to_state", side_effect=record_transition
            ),
            mock.patch.object(linear, "post_comment", side_effect=record_comment),
        ):
            orchestrator._resume_pipeline(ts)

        transitions = linear.calls.get("transition_to_state", [])
        assert ("ticket-1", "In Progress") in transitions
        assert ("ticket-1", "Needs Input") in transitions
        assert transitions.index(("ticket-1", "In Progress")) < transitions.index(
            ("ticket-1", "Needs Input")
        )

        needs_input_idx = events.index("transition:Needs Input")
        error_idx = next(
            i for i, e in enumerate(events) if "Workspace preparation failed" in e
        )
        assert needs_input_idx < error_idx

        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.failed

    @pytest.mark.parametrize(
        ("agent", "patch_target"),
        [
            ("omp", "symphony_linear.orchestrator.omp.run_resume"),
            ("pi", "symphony_linear.orchestrator.pi.run_resume"),
            ("claude", "symphony_linear.orchestrator.claude.run_resume"),
        ],
    )
    def test_agent_dispatches_resume(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        agent: Literal["omp", "pi", "claude"],
        patch_target: str,
    ) -> None:
        orchestrator._config.agent = agent
        ts = self._make_ts(agent=agent)
        orchestrator._state.upsert(ts)
        linear.set_response("list_comments_since", [_make_comment("c1", "Fix please")])
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch("symphony_linear.orchestrator.run_resume") as mock_opencode,
            mock.patch(patch_target, return_value=("Done!", None)) as mock_agent,
        ):
            orchestrator._resume_pipeline(ts)

        mock_opencode.assert_not_called()
        mock_agent.assert_called_once()

    @pytest.mark.parametrize(
        ("configured_agent", "module"),
        [("omp", "omp"), ("pi", "pi")],
        ids=["opencode-to-omp", "omp-to-pi"],
    )
    def test_agent_mismatch_starts_initial_pipeline(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        configured_agent: Literal["omp", "pi"],
        module: Literal["omp", "pi"],
    ) -> None:
        """A comment after an agent switch starts a fresh session, not a resume."""
        from symphony_linear.state import SessionRecord

        orchestrator._config.agent = configured_agent
        recorded_agent = "omp" if configured_agent == "pi" else "opencode"
        ts = self._make_ts(agent=recorded_agent)
        orchestrator._state.upsert(ts)
        orchestrator._state.set_session(
            "ticket-1",
            SessionRecord(session_id="ses-old", agent=recorded_agent),
        )
        linear.set_response("list_comments_since", [_make_comment("c1", "Fix please")])
        linear.set_response("get_issue", _make_issue(description="Fix the bug"))
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                f"symphony_linear.orchestrator.{module}.run_initial",
                return_value=("new-session", "Done.", None),
            ) as mock_initial,
            mock.patch(
                f"symphony_linear.orchestrator.{module}.run_resume"
            ) as mock_resume,
        ):
            orchestrator._resume_pipeline(ts)

        mock_resume.assert_not_called()
        mock_initial.assert_called_once()
        prompt = mock_initial.call_args.kwargs["prompt"]
        assert "Fix the bug" in prompt
        assert "Fix please" in prompt
        ticket_state = orchestrator._state.get("ticket-1")
        assert ticket_state is not None
        assert ticket_state.session_id == "new-session"
        assert ticket_state.agent == configured_agent
        assert orchestrator._state.get_session("ticket-1") is None

    def test_resume_turn_clears_cleanup_refused_state(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """cleanup_refused_state is cleared when the agent takes a turn (status → working)."""
        ts = self._make_ts(cleanup_refused_state="Needs Input")
        orchestrator._state.upsert(ts)
        linear.set_response("list_comments_since", [_make_comment("c1", "Fix please")])
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ),
        ):
            orchestrator._resume_pipeline(ts)
        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.cleanup_refused_state is None

    def test_bot_comments_filtered(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        ts = self._make_ts()
        orchestrator._state.upsert(ts)
        linear.set_response(
            "list_comments_since",
            [
                _make_comment("c1", "Bot\n\n*Symphony · error*", "usr-bot"),
                _make_comment("c2", "Human", "usr-human"),
            ],
        )
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ) as m,
        ):
            orchestrator._resume_pipeline(ts)
        m.assert_called_once()
        msg = m.call_args.kwargs.get("message") or (
            m.call_args.args[2]
            if len(m.call_args.args) > 2
            else m.call_args.kwargs["message"]
        )
        assert "Bot" not in msg  # filtered because body contains sentinel
        assert "Human" in msg

    def test_cancelled_resume_does_not_overwrite_existing_session(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        state_mgr: StateManager,
    ) -> None:
        """A cancelled resume keeps an existing session and its legacy agent tag."""
        ticket_state = self._make_ts(session_id="ses-existing", agent=None)
        orchestrator._state.upsert(ticket_state)
        linear.set_response("list_comments_since", [_make_comment("c1", "Continue")])

        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume",
                side_effect=OpenCodeCancelled(
                    "cancelled", session_id="ses-replacement"
                ),
            ),
        ):
            orchestrator._resume_pipeline(ticket_state)

        state_mgr.load()
        state_entry = state_mgr.get("ticket-1")
        assert state_entry is not None
        assert state_entry.session_id == "ses-existing"
        assert state_entry.agent is None
        assert state_entry.status == TicketStatus.working

    def test_no_retry_without_new_comment(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        ts = self._make_ts()
        orchestrator._state.upsert(ts)
        linear.set_response("list_comments_since", [_make_comment("c1", "Go")])
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume",
                side_effect=OpenCodeError("e"),
            ),
        ):
            orchestrator._resume_pipeline(ts)
        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.failed
        linear.set_response("list_comments_since", [])
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch("symphony_linear.orchestrator.run_resume") as m,
        ):
            orchestrator._resume_pipeline(updated)
        m.assert_not_called()

    # --- Per-issue model override (resume pipeline) ---

    def test_resume_turn_does_not_warn_about_triggering_comment(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A running resume turn never gets an 'ignored' notice for the comment
        that triggered it, on any tick while it runs.

        The turn-input marker is set to the triggering comment's id, so the
        warning pass (since=marker) sees nothing pending; last_seen is also
        untouched mid-turn, keeping restart recovery able to replay.
        """
        ts = self._make_ts()
        orchestrator._state.upsert(ts)
        trig = _make_comment("cmt-trigger", "please fix")
        # Emulate the tracker's positional semantics: the comment is only
        # returned while the since point sits before it.
        linear.list_comments_since = mock.Mock(  # type: ignore[method-assign]
            side_effect=lambda _issue_id, since: [trig] if since != trig.id else []
        )
        entered = threading.Event()
        release = threading.Event()

        def blocking_run_resume(**kwargs: Any) -> tuple[str, None]:
            entered.set()
            release.wait(5)
            return ("Done!", None)

        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume",
                side_effect=blocking_run_resume,
            ),
        ):
            thread = threading.Thread(target=orchestrator._resume_pipeline, args=(ts,))
            thread.start()
            assert entered.wait(5)
            # Input fixed: the marker is the triggering comment's id.
            with orchestrator._task_lock:
                marker = orchestrator._turn_input_marker["ticket-1"]
            assert marker == "cmt-trigger"
            # The tick's warning pass while the turn runs must stay silent.
            orchestrator._warn_ignored_comments(orchestrator._state.get("ticket-1"))
            ts_after = orchestrator._state.get("ticket-1")
            assert ts_after is not None
            assert ts_after.last_seen_comment_id == "cmt-seen-1"
            release.set()
            thread.join(5)
        assert not thread.is_alive()
        posted = [body for _tid, body in linear.calls.get("post_comment", [])]
        assert not any("I did not read this" in b for b in posted)
        # The turn itself completed normally.
        assert any("Done!" in b for b in posted)

    # --- The learned default on a ticket that had an override ---

    def test_a_marked_ticket_without_an_override_sends_the_learned_default(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        ts = self._make_ts(model_override=True)
        orchestrator._state.upsert(ts)
        orchestrator._state.set_learned_default(
            model="anthropic/claude-opus-5-5", agent="opencode"
        )
        linear.set_response("list_comments_since", [_make_comment("c1", "Go")])
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume",
                return_value=("Done!", None),
            ) as resume,
            caplog.at_level(logging.INFO),
        ):
            orchestrator._resume_pipeline(ts)

        assert resume.call_args.kwargs["model"] == "anthropic/claude-opus-5-5"
        # Rule 6: the learned default is sent, never named in the footer.
        posted = [body for _tid, body in linear.calls.get("post_comment", [])]
        final = [body for body in posted if "Done!" in body]
        assert len(final) == 1
        assert "model:" not in final[0]
        messages = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.INFO
        ]
        assert sum("Sending the learned default model" in m for m in messages) == 1

    def test_an_agent_mismatch_sends_no_model_and_says_so(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        ts = self._make_ts(model_override=True)
        orchestrator._state.upsert(ts)
        orchestrator._state.set_learned_default(
            model="deepseek/deepseek-v4-pro", agent="omp"
        )
        linear.set_response("list_comments_since", [_make_comment("c1", "Go")])
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume",
                return_value=("Done!", None),
            ) as resume,
            caplog.at_level(logging.INFO),
        ):
            orchestrator._resume_pipeline(ts)

        assert resume.call_args.kwargs["model"] is None
        messages = [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.INFO
        ]
        assert sum("no usable learned default" in m for m in messages) == 1

    def test_an_unmarked_ticket_sends_no_model_even_with_a_learned_default(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        ts = self._make_ts()
        orchestrator._state.upsert(ts)
        orchestrator._state.set_learned_default(
            model="anthropic/claude-opus-5-5", agent="opencode"
        )
        linear.set_response("list_comments_since", [_make_comment("c1", "Go")])
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume",
                return_value=("Done!", None),
            ) as resume,
        ):
            orchestrator._resume_pipeline(ts)

        assert resume.call_args.kwargs["model"] is None

    def test_an_override_resume_marks_the_ticket_before_the_turn(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        ts = self._make_ts()
        orchestrator._state.upsert(ts)
        linear.set_response("list_comments_since", [_make_comment("c1", "Go")])
        marks_when_started: list[bool] = []

        def observe_mark(**kwargs: Any) -> tuple[str, None]:
            current = orchestrator._state.get("ticket-1")
            marks_when_started.append(current is not None and current.model_override)
            return ("Done!", None)

        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume",
                side_effect=observe_mark,
            ),
        ):
            orchestrator._resume_pipeline(ts, "openai/gpt-5-mini")

        assert marks_when_started == [True]
        posted = [body for _tid, body in linear.calls.get("post_comment", [])]
        final = [body for body in posted if "Done!" in body]
        assert len(final) == 1
        assert "model: openai/gpt-5-mini" in final[0]

    def test_a_fresh_initial_turn_after_a_discarded_session_clears_the_mark(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        ts = self._make_ts(agent="omp", model_override=True)
        orchestrator._state.upsert(ts)
        orchestrator._state.set_session(
            "ticket-1", SessionRecord(session_id="ses-old", agent="omp")
        )
        linear.set_response("list_comments_since", [_make_comment("c1", "Fix please")])
        linear.set_response("get_issue", _make_issue(description="Fix the bug"))
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                return_value=("new-session", "Done.", None),
            ),
            mock.patch("symphony_linear.orchestrator.run_resume") as mock_resume,
        ):
            orchestrator._resume_pipeline(ts)

        mock_resume.assert_not_called()
        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.model_override is False

    def test_previous_turn_unfinished_is_marked_while_running_and_cleared_on_return(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        state_mgr: StateManager,
    ) -> None:
        ts = self._make_ts()
        orchestrator._state.upsert(ts)
        linear.set_response("list_comments_since", [_make_comment("c1", "Fix please")])
        seen: list[bool] = []

        def run_resume(**_kwargs: Any) -> tuple[str, None]:
            current = orchestrator._state.get("ticket-1")
            assert current is not None
            seen.append(current.previous_turn_unfinished)
            return ("Done!", None)

        with mock.patch(
            "symphony_linear.orchestrator.run_resume", side_effect=run_resume
        ):
            orchestrator._resume_pipeline(ts)

        assert seen == [True]
        state_mgr.load()
        updated = state_mgr.get("ticket-1")
        assert updated is not None
        assert updated.previous_turn_unfinished is False

    @pytest.mark.parametrize("stop", ["cancelled", "timed-out", "failed"])
    def test_next_resume_reports_the_previous_stopped_turn(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        state_mgr: StateManager,
        stop: str,
    ) -> None:
        error: Exception = {
            "cancelled": OpenCodeCancelled("cancelled", session_id="ses-abc"),
            "timed-out": OpenCodeTimeout(
                "timeout", reason="produced no output for 1200s"
            ),
            "failed": OpenCodeError("failed"),
        }[stop]
        ts = self._make_ts()
        orchestrator._state.upsert(ts)
        linear.set_response("list_comments_since", [_make_comment("c1", "Go")])
        with mock.patch("symphony_linear.orchestrator.run_resume", side_effect=error):
            orchestrator._resume_pipeline(ts)

        stopped = orchestrator._state.get("ticket-1")
        assert stopped is not None
        assert stopped.previous_turn_unfinished is True
        state_mgr.load()
        stopped = state_mgr.get("ticket-1")
        assert stopped is not None
        assert stopped.previous_turn_unfinished is True

        linear.set_response("list_comments_since", [_make_comment("c2", "Again")])
        with (
            mock.patch.object(
                LinearTracker, "question_format_note", QUESTION_FORMAT_NOTE
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ) as next_run,
        ):
            orchestrator._resume_pipeline(stopped)
        message = next_run.call_args.kwargs["message"]
        assert PREVIOUS_TURN_STOPPED_NOTE in message
        assert message.endswith(f"\n\n{QUESTION_FORMAT_NOTE}")
        state_mgr.load()
        cleared = state_mgr.get("ticket-1")
        assert cleared is not None
        assert cleared.previous_turn_unfinished is False

    def test_previous_turn_stopped_note_is_sent_once(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        ts = self._make_ts(previous_turn_unfinished=True)
        orchestrator._state.upsert(ts)
        linear.set_response("list_comments_since", [_make_comment("c1", "First")])
        with mock.patch(
            "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
        ) as first:
            orchestrator._resume_pipeline(ts)
        assert PREVIOUS_TURN_STOPPED_NOTE in first.call_args.kwargs["message"]

        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.previous_turn_unfinished is False
        linear.set_response("list_comments_since", [_make_comment("c2", "Second")])
        with mock.patch(
            "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
        ) as second:
            orchestrator._resume_pipeline(updated)
        assert PREVIOUS_TURN_STOPPED_NOTE not in second.call_args.kwargs["message"]


# ---------------------------------------------------------------------------
# Shared pipeline behaviour
# ---------------------------------------------------------------------------


class TestPipelineTwins:
    """Behaviour shared by the initial and resume pipelines.

    The two entry points call different adapters but must produce the same
    comment, state and cancellation outcomes; parametrizing keeps those
    contracts from drifting apart.
    """

    @staticmethod
    def _resume_state() -> TicketState:
        return TicketState(
            ticket_id="ticket-1",
            ticket_identifier="TEAM-1",
            repo_url="https://github.com/org/repo.git",
            workspace_path="/tmp/ws/TEAM-1",
            branch="feature/test",
            status=TicketStatus.needs_input,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
            metadata_comment_id="cmt-meta-1",
        )

    def _run_pipeline(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        pipeline: Literal["initial", "resume"],
        *,
        initial_run: dict[str, Any] | None = None,
        resume_run: dict[str, Any] | None = None,
        extra_context: str | None = None,
        model: str | None = None,
        issue_description: str = "Fix",
        comment_body: str = "Go",
        project_config: ProjectConfig | None = None,
        project_config_error: bool = False,
    ) -> mock.MagicMock:
        config_kwargs: dict[str, Any] = (
            {"side_effect": ProjectConfigError("invalid YAML")}
            if project_config_error
            else {"return_value": project_config or ProjectConfig()}
        )
        if pipeline == "initial":
            linear.set_response(
                "get_project",
                Project(
                    id="proj-1",
                    name="Test",
                    links=[
                        ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                    ],
                ),
            )
            linear.set_response("get_issue", _make_issue(description=issue_description))
            run_kwargs: dict[str, Any] = initial_run or {
                "return_value": ("ses-abc", "Done!", None)
            }
            with (
                mock.patch(
                    "symphony_linear.orchestrator.clone_workspace",
                    return_value="/tmp/ws/TEAM-1",
                ),
                mock.patch("symphony_linear.orchestrator.finalize_workspace"),
                mock.patch(
                    "symphony_linear.orchestrator.load_project_config",
                    **config_kwargs,
                ),
                mock.patch(
                    "symphony_linear.orchestrator.run_initial", **run_kwargs
                ) as launch,
            ):
                orchestrator._new_ticket_pipeline(
                    _make_issue(), extra_context=extra_context
                )
            return launch

        ts = self._resume_state()
        orchestrator._state.upsert(ts)
        linear.set_response("list_comments_since", [_make_comment("c1", comment_body)])
        resume_kwargs: dict[str, Any] = resume_run or {"return_value": ("Done!", None)}
        with mock.patch(
            "symphony_linear.orchestrator.run_resume", **resume_kwargs
        ) as launch:
            orchestrator._resume_pipeline(ts, model)
        return launch

    @pytest.mark.parametrize("pipeline", ["initial", "resume"])
    @pytest.mark.parametrize(
        ("tokens", "footer"),
        [(37074, "context: 37,074 tokens"), (None, "final")],
        ids=["tokens", "none"],
    )
    def test_context_tokens_footer(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        pipeline: Literal["initial", "resume"],
        tokens: int | None,
        footer: str,
    ) -> None:
        if pipeline == "initial":
            self._run_pipeline(
                orchestrator,
                linear,
                pipeline,
                initial_run={"return_value": ("ses-abc", "Done!", tokens)},
            )
        else:
            self._run_pipeline(
                orchestrator,
                linear,
                pipeline,
                resume_run={"return_value": ("Done!", tokens)},
            )
        final_bodies = [
            body
            for _tid, body in linear.calls.get("post_comment", [])
            if "Done!" in body
        ]
        assert final_bodies == [f"Done!\n\n*Symphony · {footer}*"]

    @pytest.mark.parametrize("pipeline", ["initial", "resume"])
    def test_the_reported_model_reaches_the_final_post(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        pipeline: Literal["initial", "resume"],
    ) -> None:
        def report(**kwargs: Any) -> tuple[Any, ...]:
            kwargs["on_model"]("provider/real")
            if pipeline == "initial":
                return ("ses-abc", "Done!", 37_074)
            return ("Done!", 37_074)

        runs: dict[str, Any] = {f"{pipeline}_run": {"side_effect": report}}
        with mock.patch.object(
            orchestrator,
            "_post_final_message",
            wraps=orchestrator._post_final_message,
        ) as post:
            self._run_pipeline(orchestrator, linear, pipeline, **runs)

        # The harness's reported model travels beside the requested override;
        # the footer (asserted elsewhere) still names only the override.
        assert post.call_args.kwargs["used_model"] == "provider/real"

    @pytest.mark.parametrize("pipeline", ["initial", "resume"])
    @pytest.mark.parametrize(
        "partial", ["I was working on...", ""], ids=["partial", "empty"]
    )
    def test_timeout_comment_reports_partial_output(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        pipeline: Literal["initial", "resume"],
        partial: str,
    ) -> None:
        error = OpenCodeTimeout(
            "timeout",
            partial_message=partial,
            reason="produced no output for 1200s",
        )
        if pipeline == "initial":
            self._run_pipeline(
                orchestrator, linear, pipeline, initial_run={"side_effect": error}
            )
        else:
            self._run_pipeline(
                orchestrator, linear, pipeline, resume_run={"side_effect": error}
            )
        timeout_comments = [
            body
            for _tid, body in linear.calls.get("post_comment", [])
            if "timed out" in body
        ]
        assert len(timeout_comments) == 1
        assert "produced no output for 1200s" in timeout_comments[0]
        assert "after 30s" not in timeout_comments[0]
        if partial:
            assert "Partial output before the timeout" in timeout_comments[0]
            assert partial in timeout_comments[0]
        else:
            assert "Partial output before the timeout" not in timeout_comments[0]

    @pytest.mark.parametrize("pipeline", ["initial", "resume"])
    def test_timeout_advances_last_seen(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        pipeline: Literal["initial", "resume"],
    ) -> None:
        error = OpenCodeTimeout("timeout", reason="produced no output for 1200s")
        if pipeline == "initial":
            self._run_pipeline(
                orchestrator, linear, pipeline, initial_run={"side_effect": error}
            )
        else:
            self._run_pipeline(
                orchestrator, linear, pipeline, resume_run={"side_effect": error}
            )
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.failed
        assert ts.last_seen_comment_id not in (None, "cmt-seen-1")

    @pytest.mark.parametrize("pipeline", ["initial", "resume"])
    def test_turn_failure_transitions_before_comment(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        pipeline: Literal["initial", "resume"],
    ) -> None:
        events: list[str] = []
        orig_transition = linear.transition_to_state
        orig_comment = linear.post_comment

        def record_transition(issue_id: str, state: str) -> None:
            events.append(f"transition:{state}")
            orig_transition(issue_id, state)

        def record_comment(issue_id: str, body: str) -> Comment:
            events.append(f"comment:{body}")
            return orig_comment(issue_id, body)

        error = OpenCodeTimeout("t", reason="exceeded 30s in total")
        with (
            mock.patch.object(
                linear, "transition_to_state", side_effect=record_transition
            ),
            mock.patch.object(linear, "post_comment", side_effect=record_comment),
        ):
            if pipeline == "initial":
                self._run_pipeline(
                    orchestrator, linear, pipeline, initial_run={"side_effect": error}
                )
            else:
                self._run_pipeline(
                    orchestrator, linear, pipeline, resume_run={"side_effect": error}
                )

        needs_input_idx = events.index("transition:Needs Input")
        error_idx = next(i for i, event in enumerate(events) if "timed out" in event)
        assert needs_input_idx < error_idx
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.failed

    @pytest.mark.parametrize("pipeline", ["initial", "resume"])
    def test_end_of_turn_transition_cancelled_leaves_state_unchanged(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        pipeline: Literal["initial", "resume"],
    ) -> None:
        original = linear.transition_to_state

        def flaky(issue_id: str, state_name: str) -> None:
            if state_name == "Needs Input":
                raise TrackerTransientError("503 Service Unavailable")
            original(issue_id, state_name)

        def cancel_on_sleep(_delay: float) -> None:
            orchestrator._cancel_ticket("ticket-1")

        with (
            mock.patch.object(linear, "transition_to_state", side_effect=flaky),
            mock.patch(
                "symphony_linear.orchestrator.time.sleep", side_effect=cancel_on_sleep
            ),
        ):
            self._run_pipeline(orchestrator, linear, pipeline)

        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        # The cancelling path owns the state now; the failed end-of-turn
        # transition must not overwrite the working status.
        assert updated.status == TicketStatus.working

    @pytest.mark.parametrize("pipeline", ["initial", "resume"])
    def test_question_format_note_ends_the_prompt(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        pipeline: Literal["initial", "resume"],
    ) -> None:
        with mock.patch.object(
            LinearTracker, "question_format_note", QUESTION_FORMAT_NOTE
        ):
            launch = self._run_pipeline(
                orchestrator,
                linear,
                pipeline,
                extra_context="HUMAN CONTEXT" if pipeline == "initial" else None,
            )
        text = launch.call_args.kwargs["prompt" if pipeline == "initial" else "message"]
        assert text.endswith(f"\n\n{QUESTION_FORMAT_NOTE}")
        if pipeline == "initial":
            assert text.index("HUMAN CONTEXT") < text.index(QUESTION_FORMAT_NOTE)

    @pytest.mark.parametrize("has_secrets", [True, False])
    @pytest.mark.parametrize("pipeline", ["initial", "resume"])
    def test_secrets_note_only_when_secrets_file_installed(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        pipeline: Literal["initial", "resume"],
        has_secrets: bool,
    ) -> None:
        with (
            mock.patch(
                "symphony_linear.orchestrator.ensure_secrets_file",
                return_value="/tmp/ws/TEAM-1/secrets.env" if has_secrets else None,
            ),
            mock.patch.object(
                LinearTracker, "question_format_note", QUESTION_FORMAT_NOTE
            ),
        ):
            launch = self._run_pipeline(orchestrator, linear, pipeline)
        text = launch.call_args.kwargs["prompt" if pipeline == "initial" else "message"]
        assert (SECRETS_FILE_NOTE in text) is has_secrets
        # The question-format note must stay the last text of the message.
        assert text.endswith(f"\n\n{QUESTION_FORMAT_NOTE}")

    @pytest.mark.parametrize("pipeline", ["initial", "resume"])
    def test_turn_output_activity_is_recorded_and_cleared(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        pipeline: Literal["initial", "resume"],
    ) -> None:
        # Without a record (Linear and GitHub deployments) adapters get None.
        assert orchestrator._output_callback("ticket-1") is None
        activity = TurnActivity()
        orchestrator._turn_activity = activity

        launch = self._run_pipeline(orchestrator, linear, pipeline)

        on_output = launch.call_args.kwargs["on_output"]
        assert on_output is not None
        on_output()
        assert activity.output_age("ticket-1") is not None
        orchestrator._task_wrapper("ticket-1", lambda: None)
        assert activity.output_age("ticket-1") is None

    @pytest.mark.parametrize("pipeline", ["initial", "resume"])
    def test_turn_steps_are_recorded_and_cleared(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        pipeline: Literal["initial", "resume"],
    ) -> None:
        # Without a record (Linear and GitHub deployments) adapters get None.
        assert orchestrator._step_callback("ticket-1") is None
        activity = TurnActivity()
        orchestrator._turn_activity = activity

        launch = self._run_pipeline(orchestrator, linear, pipeline)

        on_step = launch.call_args.kwargs["on_step"]
        assert on_step is not None
        on_step(AgentStep(kind="text", text="Working."))
        page = activity.read_steps("ticket-1", None)
        assert [step.text for step in page.steps] == ["Working."]
        orchestrator._task_wrapper("ticket-1", lambda: None)
        assert activity.read_steps("ticket-1", None).steps == ()

    @pytest.mark.parametrize(
        ("model", "footer"),
        [
            (
                "anthropic/claude-opus-5",
                "context: 37,074 tokens · model: anthropic/claude-opus-5",
            ),
            (None, "context: 37,074 tokens"),
        ],
        ids=["model", "none"],
    )
    def test_model_reaches_resume_and_footer(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        model: str | None,
        footer: str,
    ) -> None:
        launch = self._run_pipeline(
            orchestrator,
            linear,
            "resume",
            resume_run={"return_value": ("Done!", 37074)},
            model=model,
        )
        assert launch.call_args.kwargs["model"] == model
        final_bodies = [
            body
            for _tid, body in linear.calls.get("post_comment", [])
            if "Done!" in body
        ]
        assert final_bodies == [f"Done!\n\n*Symphony · {footer}*"]

    @pytest.mark.parametrize("pipeline", ["initial", "resume"])
    def test_cancelled_turn_does_not_post_final_message(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        pipeline: Literal["initial", "resume"],
    ) -> None:
        def cancel_then_return(*args: Any, **kwargs: Any) -> Any:
            orchestrator._cancel_ticket("ticket-1")
            return ("ses-abc", "Done!", None)

        def cancel_then_return_resume(*args: Any, **kwargs: Any) -> Any:
            orchestrator._cancel_ticket("ticket-1")
            return ("Done!", None)

        if pipeline == "initial":
            self._run_pipeline(
                orchestrator,
                linear,
                pipeline,
                initial_run={"side_effect": cancel_then_return},
            )
        else:
            self._run_pipeline(
                orchestrator,
                linear,
                pipeline,
                resume_run={"side_effect": cancel_then_return_resume},
            )
        post_calls = linear.calls.get("post_comment", [])
        assert not any("Done!" in body for _tid, body in post_calls)

    @pytest.mark.parametrize("pipeline", ["initial", "resume"])
    def test_cancelled_turn_skips_needs_input_transition(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        pipeline: Literal["initial", "resume"],
    ) -> None:
        def cancel_then_return(*args: Any, **kwargs: Any) -> Any:
            orchestrator._cancel_ticket("ticket-1")
            return ("ses-abc", "Done!", None)

        def cancel_then_return_resume(*args: Any, **kwargs: Any) -> Any:
            orchestrator._cancel_ticket("ticket-1")
            return ("Done!", None)

        if pipeline == "initial":
            self._run_pipeline(
                orchestrator,
                linear,
                pipeline,
                initial_run={"side_effect": cancel_then_return},
            )
        else:
            self._run_pipeline(
                orchestrator,
                linear,
                pipeline,
                resume_run={"side_effect": cancel_then_return_resume},
            )
        needs_input_name = orchestrator._tracker.transition_name_for(
            TransitionTarget.needs_input
        )
        needs_input_transitions = [
            (tid, state)
            for tid, state in linear.calls.get("transition_to_state", [])
            if state == needs_input_name
        ]
        assert needs_input_transitions == []

    def test_project_turn_timeout_reaches_turn(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        launch = self._run_pipeline(
            orchestrator,
            linear,
            "initial",
            project_config=ProjectConfig(turn_timeout_seconds=120),
        )
        kwargs = launch.call_args.kwargs
        assert kwargs.get("timeout_seconds") == 120
        # Idle watchdog is global-only: always the global config value.
        assert kwargs.get("idle_timeout_seconds") == 1200

    def test_project_config_error_reports_setup_error(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        launch = self._run_pipeline(
            orchestrator, linear, "initial", project_config_error=True
        )
        launch.assert_not_called()
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.failed
        assert ts.setup_error == "project_config_invalid"
        assert ts.last_seen_comment_id is not None

    @pytest.mark.parametrize(
        ("prior_last_seen", "expected"),
        [(None, "cmt-latest"), ("cmt-prior", "cmt-prior")],
        ids=["baseline", "preserve"],
    )
    def test_project_config_error_baselines_when_post_fails(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        prior_last_seen: str | None,
        expected: str,
    ) -> None:
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        linear.set_response("list_comments_since", [_make_comment("cmt-latest", "hi")])
        linear.set_response("post_comment", LinearError("api down"))
        error = ProjectConfigError("invalid YAML")
        if prior_last_seen is not None:
            orchestrator._state.upsert(
                TicketState(
                    ticket_id="ticket-1",
                    ticket_identifier="TEAM-1",
                    project_id="proj-1",
                    repo_url="https://github.com/org/repo.git",
                    workspace_path="/tmp/ws/TEAM-1",
                    branch="feature/test",
                    status=TicketStatus.bootstrapping,
                    last_seen_comment_id=prior_last_seen,
                )
            )
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                side_effect=error,
            ),
            mock.patch("symphony_linear.orchestrator.run_initial") as launch,
        ):
            orchestrator._new_ticket_pipeline(_make_issue())
        launch.assert_not_called()
        saved = orchestrator._state.get("ticket-1")
        assert saved is not None
        assert saved.status == TicketStatus.failed
        assert saved.setup_error == "project_config_invalid"
        assert saved.last_seen_comment_id == expected

    @pytest.mark.parametrize("pipeline", ["initial", "resume"])
    def test_attachment_plumbing_failure_does_not_break_turn(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        pipeline: Literal["initial", "resume"],
    ) -> None:
        image = "![img](http://ex.com/pic.png)"
        error = RuntimeError("attachment plumbing bug")
        with mock.patch(
            "symphony_linear.orchestrator.process_attachments", side_effect=error
        ):
            if pipeline == "initial":
                launch = self._run_pipeline(
                    orchestrator, linear, pipeline, issue_description=f"Fix {image}"
                )
                kwargs = launch.call_args.kwargs
                assert image in kwargs["prompt"]
            else:
                launch = self._run_pipeline(
                    orchestrator, linear, pipeline, comment_body=f"Fix {image}"
                )
                kwargs = launch.call_args.kwargs
                assert image in kwargs["message"]
        assert launch.call_count == 1
        assert kwargs.get("files") == []


class TestResumeProjectConfig:
    def _make_ts(self, **overrides: Any) -> TicketState:
        defaults: dict[str, Any] = {
            "ticket_id": "ticket-1",
            "ticket_identifier": "TEAM-1",
            "repo_url": "https://github.com/org/repo.git",
            "workspace_path": "/tmp/ws/TEAM-1",
            "branch": "feature/test",
            "status": TicketStatus.needs_input,
            "session_id": "ses-abc",
            "last_seen_comment_id": "cmt-seen-1",
            "metadata_comment_id": "cmt-meta-1",
        }
        defaults.update(overrides)
        return TicketState(**defaults)

    def test_stored_turn_timeout_reaches_resume_turn(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A resume uses the override stored at preparation, never a re-read.

        The checkout is agent-writable, so reading the file again on resume
        would let the agent change its own limit (and a file it broke would
        block the ticket).  Assert both the stored value and the absence of a
        read.
        """
        ts = self._make_ts(turn_timeout_seconds=120)
        orchestrator._state.upsert(ts)
        linear.set_response("list_comments_since", [_make_comment("c1", "Go")])
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as load_config,
            mock.patch(
                "symphony_linear.orchestrator.run_resume",
                return_value=("Done!", None),
            ) as launch,
        ):
            orchestrator._resume_pipeline(ts)

        load_config.assert_not_called()
        assert launch.call_args.kwargs["timeout_seconds"] == 120


# ---------------------------------------------------------------------------
# Attachment wiring
# ---------------------------------------------------------------------------


class TestAttachmentWiringInitial:
    """Attachment processing in the initial (new-ticket) pipeline."""

    def _setup_mocks_for_attachments(
        self,
        linear: FakeLinearClient,
        mock_clone: Any,
        mock_finalize: Any,
        mock_load_config: Any,
    ) -> Issue:
        mock_clone.return_value = "/tmp/workspaces/TEAM-1"
        mock_finalize.return_value = None
        mock_load_config.return_value = ProjectConfig()
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response(
            "get_issue", _make_issue(description="Fix ![img](http://ex.com/pic.png)")
        )
        return _make_issue()

    def test_files_passed_to_run_initial(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """run_initial receives files and attachments_path from process_attachments."""
        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as mock_clone,
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace"
            ) as mock_finalize,
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as mock_load_config,
            mock.patch("symphony_linear.orchestrator.run_initial") as mock_run_initial,
            mock.patch(
                "symphony_linear.orchestrator.process_attachments"
            ) as mock_process,
        ):
            issue = self._setup_mocks_for_attachments(
                linear, mock_clone, mock_finalize, mock_load_config
            )
            mock_run_initial.return_value = ("ses-abc", "I have done the work.", None)
            mock_process.return_value = AttachmentResult(
                rewritten_body="Rewritten desc",
                file_paths=["/tmp/symphony-attachments/img-0001.png"],
                skipped=[],
                next_index=1,
            )

            orchestrator._new_ticket_pipeline(issue)

        _, kwargs = mock_run_initial.call_args
        assert kwargs.get("files") == ["/tmp/symphony-attachments/img-0001.png"]
        assert kwargs.get("attachments_path") is not None
        assert "Rewritten desc" in kwargs["prompt"]

    def test_skipped_comment_posted(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """When process_attachments returns skipped entries, a comment is posted."""
        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as mock_clone,
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace"
            ) as mock_finalize,
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as mock_load_config,
            mock.patch("symphony_linear.orchestrator.run_initial") as mock_run_initial,
            mock.patch(
                "symphony_linear.orchestrator.process_attachments"
            ) as mock_process,
        ):
            issue = self._setup_mocks_for_attachments(
                linear, mock_clone, mock_finalize, mock_load_config
            )
            mock_run_initial.return_value = ("ses-abc", "Done.", None)
            mock_process.return_value = AttachmentResult(
                rewritten_body="Body",
                file_paths=[],
                skipped=[("http://bad.com/pic.png", "download failed")],
                next_index=1,
            )

            orchestrator._new_ticket_pipeline(issue)

        post_calls = linear.calls.get("post_comment", [])
        skipped_bodies = [
            body for _, body in post_calls if "skipped attachments" in body
        ]
        assert len(skipped_bodies) == 1
        assert "http://bad.com/pic.png: download failed" in skipped_bodies[0]
        # Footer should be "attachments"
        assert "*Symphony · attachments*" in skipped_bodies[0]

    def test_attachment_count_persisted(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """attachment_count is persisted to state.json."""
        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as mock_clone,
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace"
            ) as mock_finalize,
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as mock_load_config,
            mock.patch("symphony_linear.orchestrator.run_initial") as mock_run_initial,
            mock.patch(
                "symphony_linear.orchestrator.process_attachments"
            ) as mock_process,
        ):
            issue = self._setup_mocks_for_attachments(
                linear, mock_clone, mock_finalize, mock_load_config
            )
            mock_run_initial.return_value = ("ses-abc", "Done.", None)
            mock_process.return_value = AttachmentResult(
                rewritten_body="Body",
                file_paths=["/tmp/symphony-attachments/img-0001.png"],
                skipped=[],
                next_index=1,
            )

            orchestrator._new_ticket_pipeline(issue)

        # Re-load state from disk to verify persistence.
        mgr2 = StateManager(orchestrator._state._path)  # type: ignore[attr-defined]
        mgr2.load()
        ts = mgr2.get("ticket-1")
        assert ts is not None
        assert ts.attachment_count == 1


class TestAttachmentWiringResume:
    """Attachment processing in the resume pipeline."""

    def _make_ts(self, **overrides: Any) -> TicketState:
        defaults: dict[str, Any] = {
            "ticket_id": "ticket-1",
            "ticket_identifier": "TEAM-1",
            "repo_url": "https://github.com/org/repo.git",
            "workspace_path": "/tmp/ws/TEAM-1",
            "branch": "feature/test",
            "status": TicketStatus.needs_input,
            "session_id": "ses-abc",
            "last_seen_comment_id": "cmt-seen-1",
        }
        defaults.update(overrides)
        return TicketState(**defaults)

    def test_files_passed_to_run_resume(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """run_resume receives files and attachments_path from process_attachments."""
        ts = self._make_ts()
        orchestrator._state.upsert(ts)
        linear.set_response(
            "list_comments_since",
            [_make_comment("c1", "Fix please ![img](http://ex.com/pic.png)")],
        )
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch("symphony_linear.orchestrator.run_resume") as mock_run_resume,
            mock.patch(
                "symphony_linear.orchestrator.process_attachments"
            ) as mock_process,
        ):
            mock_run_resume.return_value = ("Done!", None)
            mock_process.return_value = AttachmentResult(
                rewritten_body="Rewritten message",
                file_paths=["/tmp/symphony-attachments/img-0001.png"],
                skipped=[],
                next_index=1,
            )

            orchestrator._resume_pipeline(ts)

        _, kwargs = mock_run_resume.call_args
        assert kwargs.get("files") == ["/tmp/symphony-attachments/img-0001.png"]
        assert kwargs.get("attachments_path") is not None
        assert kwargs.get("message") == "Rewritten message"

    def test_attachment_count_and_existing_count_propagated(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """The existing count reaches process_attachments and the new files add to it."""
        ts = self._make_ts(attachment_count=5)
        orchestrator._state.upsert(ts)
        linear.set_response(
            "list_comments_since",
            [_make_comment("c1", "Check attachment")],
        )
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch("symphony_linear.orchestrator.run_resume") as mock_run_resume,
            mock.patch(
                "symphony_linear.orchestrator.process_attachments"
            ) as mock_process,
        ):
            mock_run_resume.return_value = ("Done!", None)
            mock_process.return_value = AttachmentResult(
                rewritten_body="Check attachment",
                file_paths=[
                    "/tmp/symphony-attachments/img-0006.png",
                    "/tmp/symphony-attachments/img-0007.png",
                ],
                skipped=[],
                next_index=7,
            )

            orchestrator._resume_pipeline(ts)

        assert mock_process.call_args.kwargs.get("existing_count") == 5
        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.attachment_count == 7


# ---------------------------------------------------------------------------
# Tick
# ---------------------------------------------------------------------------


class TestTick:
    @pytest.fixture(autouse=True)
    def dirty_summary(self) -> Iterator[mock.MagicMock]:
        """Default all step-3 cleanup to 'clean' unless a test overrides this.

        The real dirty_summary runs git commands, which fail (and report
        'dirty') on the plain directories these tests create.  Tests exercising
        the dirty-refusal logic set ``dirty_summary.return_value`` explicitly.
        """
        with mock.patch(
            "symphony_linear.orchestrator.dirty_summary", return_value=None
        ) as m:
            yield m

    def _add_state(self, orchestrator: Orchestrator, **overrides: Any) -> TicketState:
        defaults: dict[str, Any] = {
            "ticket_id": "ticket-1",
            "ticket_identifier": "TEAM-1",
            "repo_url": "https://github.com/org/repo.git",
            "workspace_path": "/tmp/ws/TEAM-1",
            "branch": "feature/test",
            "status": TicketStatus.needs_input,
            "session_id": "ses-abc",
            "last_seen_comment_id": "cmt-seen-1",
            "metadata_comment_id": "cmt-meta-1",
        }
        defaults.update(overrides)
        ts = TicketState(**defaults)
        orchestrator._state.upsert(ts)
        return ts

    def test_setup_error_skipped(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        self._add_state(
            orchestrator, status=TicketStatus.failed, setup_error="clone_failed"
        )
        linear.set_response("list_triggered_issues", [_make_issue()])
        linear.set_response("list_comments_since", [])
        with (
            mock.patch.object(orchestrator, "_new_ticket_pipeline") as m_new,
            mock.patch.object(orchestrator, "_resume_pipeline") as m_resume,
        ):
            orchestrator._tick()
            time.sleep(0.2)
        m_new.assert_not_called()
        m_resume.assert_not_called()

    @pytest.mark.parametrize("setup_error", [None, "clone_failed"])
    def test_failed_no_session_retried_on_comment(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        setup_error: str | None,
    ) -> None:
        """A failed ticket without a session starts a fresh turn on a human comment."""
        self._add_state(
            orchestrator,
            status=TicketStatus.failed,
            setup_error=setup_error,
            session_id=None,
            last_seen_comment_id="cmt-old",
        )
        linear.set_response("list_triggered_issues", [_make_issue()])
        linear.set_response("list_comments_since", [_make_comment("c1", "try again")])
        with mock.patch.object(orchestrator, "_new_ticket_pipeline") as m:
            orchestrator._tick()
            time.sleep(0.2)
        m.assert_called_once()
        # The pending human comment must reach the pipeline so it lands in the
        # initial prompt.
        pending = m.call_args[0][1]
        assert "try again" in pending

    def test_setup_error_with_session_retried_to_resume(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """setup_error + session_id + human comment → _resume_pipeline, session preserved."""
        self._add_state(
            orchestrator,
            status=TicketStatus.failed,
            setup_error="project_config_invalid",
            session_id="ses-abc",
            last_seen_comment_id="cmt-old",
            workspace_path="/tmp/ws/TEAM-1",
        )
        linear.set_response("list_triggered_issues", [_make_issue()])
        linear.set_response("list_comments_since", [_make_comment("c1", "fix config")])
        with (
            mock.patch.object(orchestrator, "_new_ticket_pipeline") as m_new,
            mock.patch.object(orchestrator, "_resume_pipeline") as m_resume,
        ):
            orchestrator._tick()
            time.sleep(0.2)
        m_new.assert_not_called()
        # Step 2 retries the setup error and records the ticket, so step 4 must
        # not schedule a second resume for the same ticket in the same tick.
        m_resume.assert_called_once()
        # The state passed to _resume_pipeline must have session_id preserved.
        ts_passed = m_resume.call_args[0][0]
        assert ts_passed.session_id == "ses-abc"

    def test_setup_error_retry_resume_passes_model(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """Step-2 setup-error retry with a session resolves the per-issue model
        from the freshly fetched issue and passes it to _resume_pipeline."""
        orchestrator._config.models["strong"] = "anthropic/claude-opus-5"
        self._add_state(
            orchestrator,
            status=TicketStatus.failed,
            setup_error="project_config_invalid",
            session_id="ses-abc",
            last_seen_comment_id="cmt-old",
            workspace_path="/tmp/ws/TEAM-1",
        )
        linear.set_response(
            "list_triggered_issues", [_make_issue(labels=["Agent", "Model: strong"])]
        )
        linear.set_response("list_comments_since", [_make_comment("c1", "fix config")])
        with mock.patch.object(orchestrator, "_resume_pipeline") as m_resume:
            orchestrator._tick()
            time.sleep(0.2)
        m_resume.assert_called_once()
        model_passed = m_resume.call_args[0][1]
        assert model_passed == "anthropic/claude-opus-5"

    def test_failed_with_session_schedules_resume(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        self._add_state(orchestrator, status=TicketStatus.failed, session_id="ses-abc")
        linear.set_response("list_triggered_issues", [_make_issue()])
        with mock.patch.object(orchestrator, "_resume_pipeline") as m:
            orchestrator._tick()
            time.sleep(0.2)
        m.assert_called_once()

    def test_step4_resume_passes_model_from_issue(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """Step 4 schedules _resume_pipeline with the model resolved from the
        freshly fetched issue's labels."""
        orchestrator._config.models["strong"] = "anthropic/claude-opus-5"
        self._add_state(orchestrator)
        linear.set_response(
            "list_triggered_issues", [_make_issue(labels=["Agent", "Model: strong"])]
        )
        with mock.patch.object(orchestrator, "_resume_pipeline") as m:
            orchestrator._tick()
            time.sleep(0.2)
        m.assert_called_once()
        model_passed = m.call_args[0][1]
        assert model_passed == "anthropic/claude-opus-5"

    # --- Step-4 routing: no session id ⟹ initial turn, never resume ---

    def test_needs_input_no_session_reruns_initial_with_comment(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """needs_input + session_id None + new human comment → full initial turn
        whose prompt includes the ticket and the pending comment; no resume."""
        self._add_state(
            orchestrator,
            status=TicketStatus.needs_input,
            session_id=None,
            last_seen_comment_id="cmt-old",
        )
        issue = _make_issue(description="Fix the bug")
        linear.set_response("list_triggered_issues", [issue])
        linear.set_response(
            "list_comments_since", [_make_comment("c1", "please continue")]
        )
        linear.set_response("get_issue", issue)  # description fetch
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                return_value=("ses-new", "Done.", None),
            ) as m_initial,
            mock.patch("symphony_linear.orchestrator.run_resume") as m_resume,
        ):
            orchestrator._tick()
            deadline = time.monotonic() + 5
            while not m_initial.called and time.monotonic() < deadline:
                time.sleep(0.01)
        m_resume.assert_not_called()
        m_initial.assert_called_once()
        prompt = m_initial.call_args.kwargs["prompt"]
        assert "Fix the bug" in prompt  # ticket description
        assert "please continue" in prompt  # pending human comment

    def test_needs_input_with_session_schedules_resume(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """needs_input + session_id set → resume as before (no initial rerun)."""
        self._add_state(orchestrator, status=TicketStatus.needs_input)
        linear.set_response("list_triggered_issues", [_make_issue()])
        with (
            mock.patch.object(orchestrator, "_new_ticket_pipeline") as m_new,
            mock.patch.object(orchestrator, "_resume_pipeline") as m_resume,
        ):
            orchestrator._tick()
            time.sleep(0.2)
        m_new.assert_not_called()
        m_resume.assert_called_once()

    @pytest.mark.parametrize("status", [TicketStatus.failed, TicketStatus.needs_input])
    def test_no_session_without_comment_no_turn(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        status: TicketStatus,
    ) -> None:
        """A sessionless ticket with no new human comment does not run."""
        self._add_state(
            orchestrator,
            status=status,
            session_id=None,
            last_seen_comment_id="cmt-old",
        )
        linear.set_response("list_triggered_issues", [_make_issue()])
        linear.set_response("list_comments_since", [])
        with (
            mock.patch.object(orchestrator, "_new_ticket_pipeline") as m_new,
            mock.patch.object(orchestrator, "_resume_pipeline") as m_resume,
        ):
            orchestrator._tick()
            time.sleep(0.2)
        m_new.assert_not_called()
        m_resume.assert_not_called()

    @pytest.mark.parametrize(
        "issue",
        [
            _make_issue(labels=[]),
            _make_issue(archivedAt=datetime(2025, 1, 1, tzinfo=timezone.utc)),
            _make_issue(state="Backlog", labels=["Agent"]),
            _make_issue(state="Done", labels=["Agent"]),
        ],
        ids=["label-removed", "archived", "non-active-state", "terminal-state"],
    )
    def test_untriggered_ticket_removes_workspace_and_state(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
        issue: Issue,
    ) -> None:
        """Every untriggered ticket drops its state entry and workspace."""
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        self._add_state(orchestrator, workspace_path=str(ws_dir))
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", issue)

        orchestrator._tick()
        time.sleep(0.2)

        assert orchestrator._state.get("ticket-1") is None
        assert not ws_dir.exists()

    # --- Dirty-workspace cleanup refusal ---

    def test_dirty_workspace_first_cleanup_refuses(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
        dirty_summary: mock.MagicMock,
    ) -> None:
        """Dirty workspace + first cleanup → no rmtree, comment posted, transitioned, state recorded."""
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        self._add_state(orchestrator, workspace_path=str(ws_dir))
        dirty_summary.return_value = "2 uncommitted files, 1 commit not on any remote."
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", _make_issue(state="Done"))

        orchestrator._tick()
        time.sleep(0.2)

        # State entry kept, workspace kept, refusal state recorded, status untouched.
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.cleanup_refused_state == "Needs Input"
        assert ts.status == TicketStatus.needs_input
        assert ws_dir.exists()
        # One comment with kind="cleanup", containing summary and needs-input name.
        post_calls = linear.calls.get("post_comment", [])
        assert len(post_calls) == 1
        _, body = post_calls[0]
        assert "**Workspace not clean — I did not delete it.**" in body
        assert "2 uncommitted files, 1 commit not on any remote." in body
        assert "**Needs Input**" in body
        assert "*Symphony · cleanup*" in body
        assert "I also stopped the running agent turn." not in body
        # Best-effort transition back to needs_input.
        assert ("ticket-1", "Needs Input") in linear.calls.get(
            "transition_to_state", []
        )

    def test_dirty_workspace_refused_still_in_needs_input_drops_state(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
        dirty_summary: mock.MagicMock,
    ) -> None:
        """Dirty + refusal recorded + issue still in needs_input → state dropped, dir kept, notice posted."""
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        self._add_state(
            orchestrator,
            workspace_path=str(ws_dir),
            cleanup_refused_state="Needs Input",
        )
        dirty_summary.return_value = "2 uncommitted files."
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", _make_issue(state="Needs Input", labels=[]))

        orchestrator._tick()
        time.sleep(0.2)

        assert orchestrator._state.get("ticket-1") is None
        assert ws_dir.exists()
        # Stop-tracking notice posted, carrying the workspace path.
        post_calls = linear.calls.get("post_comment", [])
        assert len(post_calls) == 1
        _, body = post_calls[0]
        assert "**Stopped tracking this ticket.**" in body
        assert f"`{ws_dir}`" in body
        assert "*Symphony · cleanup*" in body
        assert "I also stopped the running agent turn." not in body

    def test_dirty_workspace_refusal_transition_failure_keeps_directory(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
        dirty_summary: mock.MagicMock,
    ) -> None:
        """Refusal transition fails → state records the current state; second pass keeps dir."""
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        self._add_state(orchestrator, workspace_path=str(ws_dir))
        dirty_summary.return_value = "2 uncommitted files."
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", _make_issue(state="Done"))
        linear.set_response("transition_to_state", LinearError("transition failed"))

        # First tick: refusal, transition fails, records the state we saw (Done).
        orchestrator._tick()
        time.sleep(0.2)
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.cleanup_refused_state == "Done"
        assert ws_dir.exists()

        # Second tick: ticket still in Done (== recorded state) → stop tracking,
        # keep the dirty directory — no rmtree.
        orchestrator._tick()
        time.sleep(0.2)
        assert orchestrator._state.get("ticket-1") is None
        assert ws_dir.exists()

    def test_dirty_workspace_empty_state_path_not_deleted(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
        dirty_summary: mock.MagicMock,
    ) -> None:
        """State entry with workspace_path='' → dirtiness is checked on the
        identifier-derived directory, which then refuses deletion."""
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        # workspace_path="" mirrors a bootstrapping entry whose clone/setup
        # failed before the path was persisted.
        self._add_state(orchestrator, workspace_path="")
        dirty_summary.return_value = "2 uncommitted files."
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", _make_issue(state="Done"))

        orchestrator._tick()
        time.sleep(0.2)

        # The dirty check ran against the identifier-derived directory (not "").
        dirty_summary.assert_called_once()
        call_args = dirty_summary.call_args
        assert call_args.args == (
            str(ws_dir),
            ["/fake/secret", str(orchestrator._workspace)],
        )
        assert call_args.kwargs["tmp_path"] == str(ws_root / "TEAM-1" / "tmp")
        # First cleanup refused: state entry kept, dirty directory kept.
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.cleanup_refused_state == "Needs Input"
        assert ws_dir.exists()

    def test_dirty_workspace_refused_moved_again_removes(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
        dirty_summary: mock.MagicMock,
    ) -> None:
        """Dirty + refusal recorded + issue moved elsewhere → full cleanup with rmtree."""
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        self._add_state(
            orchestrator,
            workspace_path=str(ws_dir),
            cleanup_refused_state="Needs Input",
        )
        dirty_summary.return_value = "2 uncommitted files."
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", _make_issue(state="Done"))

        orchestrator._tick()
        time.sleep(0.2)

        assert orchestrator._state.get("ticket-1") is None
        assert not ws_dir.exists()
        # Delete receipt posted before the rmtree, carrying the dirty summary.
        post_calls = linear.calls.get("post_comment", [])
        assert len(post_calls) == 1
        _, body = post_calls[0]
        assert "**Workspace deleted.**" in body
        assert "2 uncommitted files." in body
        assert "*Symphony · cleanup*" in body
        assert "I also stopped the running agent turn." not in body

    @pytest.mark.parametrize(
        ("path", "keeps_directory"),
        [("delete", False), ("stop-tracking", True)],
        ids=["delete", "stop-tracking"],
    )
    def test_cleanup_receipt_failure_does_not_block(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
        dirty_summary: mock.MagicMock,
        path: Literal["delete", "stop-tracking"],
        keeps_directory: bool,
    ) -> None:
        """A failed delete receipt or stop-tracking notice never blocks cleanup."""
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        self._add_state(
            orchestrator,
            workspace_path=str(ws_dir),
            cleanup_refused_state="Needs Input",
        )
        dirty_summary.return_value = "2 uncommitted files."
        linear.set_response("list_triggered_issues", [])
        if path == "delete":
            linear.set_response("get_issue", _make_issue(state="Done"))
        else:
            linear.set_response(
                "get_issue", _make_issue(state="Needs Input", labels=[])
            )
        linear.set_response("post_comment", LinearError("post failed"))

        orchestrator._tick()
        time.sleep(0.2)

        assert orchestrator._state.get("ticket-1") is None
        assert ws_dir.exists() is keeps_directory

    def test_clean_workspace_cleanup_unchanged(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
        dirty_summary: mock.MagicMock,
    ) -> None:
        """Clean workspace → state entry and workspace removed, even with refusal recorded."""
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        self._add_state(
            orchestrator,
            workspace_path=str(ws_dir),
            cleanup_refused_state="Needs Input",
        )
        dirty_summary.return_value = None
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", _make_issue(state="Done"))

        orchestrator._tick()
        time.sleep(0.2)

        assert orchestrator._state.get("ticket-1") is None
        assert not ws_dir.exists()
        # No in-flight turn → cleanup stays silent.
        assert linear.calls.get("post_comment", []) == []

    # --- Step-3 in-flight turn stop ---

    def test_clean_workspace_in_flight_stops_turn_and_comments(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
        dirty_summary: mock.MagicMock,
    ) -> None:
        """Clean workspace + in-flight turn → killed, comment names the state."""
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        self._add_state(
            orchestrator, workspace_path=str(ws_dir), status=TicketStatus.working
        )
        dirty_summary.return_value = None
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", _make_issue(state="Done"))
        orchestrator._active_tasks["ticket-1"] = Future()

        with mock.patch.object(orchestrator, "_cancel_ticket") as m_cancel:
            orchestrator._tick()
            time.sleep(0.2)

        m_cancel.assert_called_once_with("ticket-1")
        posts = linear.calls.get("post_comment", [])
        assert len(posts) == 1
        _, body = posts[0]
        assert "**Stopped the running agent turn.**" in body
        assert "**Done**" in body
        assert "*Symphony · cleanup*" in body
        assert orchestrator._state.get("ticket-1") is None
        assert not ws_dir.exists()

    def test_dirty_workspace_moved_again_in_flight_adds_stop_line(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
        dirty_summary: mock.MagicMock,
    ) -> None:
        """Moved-again delete receipt gains one stop line when a turn was running."""
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        self._add_state(
            orchestrator,
            workspace_path=str(ws_dir),
            cleanup_refused_state="Needs Input",
            status=TicketStatus.working,
        )
        dirty_summary.return_value = "2 uncommitted files."
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", _make_issue(state="Done"))
        orchestrator._active_tasks["ticket-1"] = Future()

        with mock.patch.object(orchestrator, "_cancel_ticket") as m_cancel:
            orchestrator._tick()
            time.sleep(0.2)

        m_cancel.assert_called_once_with("ticket-1")
        posts = linear.calls.get("post_comment", [])
        assert len(posts) == 1
        _, body = posts[0]
        assert "**Workspace deleted.**" in body
        assert "I also stopped the running agent turn." in body
        assert "*Symphony · cleanup*" in body

    def test_dirty_workspace_still_refused_in_flight_adds_stop_line(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
        dirty_summary: mock.MagicMock,
    ) -> None:
        """Stop-tracking notice gains one stop line when a turn was running."""
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        self._add_state(
            orchestrator,
            workspace_path=str(ws_dir),
            cleanup_refused_state="Needs Input",
            status=TicketStatus.working,
        )
        dirty_summary.return_value = "2 uncommitted files."
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", _make_issue(state="Needs Input", labels=[]))
        orchestrator._active_tasks["ticket-1"] = Future()

        with mock.patch.object(orchestrator, "_cancel_ticket") as m_cancel:
            orchestrator._tick()
            time.sleep(0.2)

        m_cancel.assert_called_once_with("ticket-1")
        posts = linear.calls.get("post_comment", [])
        assert len(posts) == 1
        _, body = posts[0]
        assert "**Stopped tracking this ticket.**" in body
        assert "I also stopped the running agent turn." in body
        assert "*Symphony · cleanup*" in body

    def test_dirty_workspace_first_cleanup_in_flight_kills_and_parks(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
        dirty_summary: mock.MagicMock,
    ) -> None:
        """First refusal + in-flight turn → killed before the transition, parked
        at needs_input, refusal comment anchors last_seen."""
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        self._add_state(
            orchestrator,
            workspace_path=str(ws_dir),
            status=TicketStatus.working,
        )
        dirty_summary.return_value = "2 uncommitted files."
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", _make_issue(state="Done"))
        orchestrator._active_tasks["ticket-1"] = Future()

        with mock.patch.object(orchestrator, "_cancel_ticket") as m_cancel:
            orchestrator._tick()
            time.sleep(0.2)

        m_cancel.assert_called_once_with("ticket-1")
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.needs_input
        assert ts.cleanup_refused_state == "Needs Input"
        # Anchored to the refusal comment (the fake client's first post).
        assert ts.last_seen_comment_id == "cmt-ticket-1-2"
        assert ts.replay_from_comment_id == "cmt-seen-1"
        assert ws_dir.exists()
        posts = linear.calls.get("post_comment", [])
        assert len(posts) == 1
        _, body = posts[0]
        assert "**Workspace not clean — I did not delete it.**" in body
        assert "I also stopped the running agent turn." in body
        assert "*Symphony · cleanup*" in body

    def test_dirty_workspace_first_cleanup_no_in_flight_keeps_status(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
        dirty_summary: mock.MagicMock,
    ) -> None:
        """Without a task in flight the refusal leaves status alone (no stop line).

        The entry is an interrupted turn, not a running one; recovery is
        deliberately skipped while cleanup_refused_state is set.
        """
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        self._add_state(
            orchestrator,
            workspace_path=str(ws_dir),
            status=TicketStatus.working,
        )
        dirty_summary.return_value = "2 uncommitted files."
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", _make_issue(state="Done"))

        orchestrator._tick()
        time.sleep(0.2)

        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.working
        assert ts.cleanup_refused_state == "Needs Input"
        posts = linear.calls.get("post_comment", [])
        assert len(posts) == 1
        _, body = posts[0]
        assert "I also stopped the running agent turn." not in body

    def test_human_comment_after_refusal_kill_resumes_on_later_tick(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
        dirty_summary: mock.MagicMock,
    ) -> None:
        """After a refusal-kill parks the entry, a human reply resumes the session."""
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        self._add_state(
            orchestrator,
            workspace_path=str(ws_dir),
            status=TicketStatus.working,
            session_id="ses-abc",
        )
        dirty_summary.return_value = "2 uncommitted files."
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", _make_issue(state="Done"))
        orchestrator._active_tasks["ticket-1"] = Future()

        # Tick 1: refusal kills the turn and parks the entry.
        orchestrator._tick()
        time.sleep(0.2)

        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.needs_input
        assert ts.last_seen_comment_id == "cmt-ticket-1-2"
        # Simulate the killed task's wrapper finishing so the dedup slot and the
        # cancellation flag are cleared for the next tick.
        with orchestrator._task_lock:
            orchestrator._active_tasks.pop("ticket-1", None)
        orchestrator._cancelled.discard("ticket-1")

        # Tick 2: the trigger comes back and a human replies after the notice.
        linear.set_response("list_triggered_issues", [_make_issue()])
        linear.set_response(
            "list_comments_since",
            [
                _make_comment(
                    "cmt-ticket-1-2",
                    "refusal\n\n*Symphony · cleanup*",
                    user_id="usr-bot",
                ),
                _make_comment("cmt-human-2", "please continue"),
            ],
        )
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume",
                return_value=("Done!", None),
            ) as m_run_resume,
        ):
            orchestrator._tick()
            time.sleep(0.2)

        m_run_resume.assert_called_once()
        assert ("ticket-1", "In Progress") in linear.calls.get(
            "transition_to_state", []
        )

    @pytest.mark.parametrize("dirty", [False, True])
    def test_deleted_ticket_removes_workspace(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
        dirty_summary: mock.MagicMock,
        dirty: bool,
    ) -> None:
        """A deleted ticket removes its workspace even when it is dirty."""
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        self._add_state(orchestrator, workspace_path=str(ws_dir))
        if dirty:
            dirty_summary.return_value = "2 uncommitted files."
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", LinearNotFoundError("gone"))

        orchestrator._tick()
        time.sleep(0.2)

        assert orchestrator._state.get("ticket-1") is None
        assert not ws_dir.exists()

    def test_deleted_ticket_in_flight_no_comment(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
        dirty_summary: mock.MagicMock,
    ) -> None:
        """Deleted ticket stays silent even with a task in flight."""
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        self._add_state(
            orchestrator, workspace_path=str(ws_dir), status=TicketStatus.working
        )
        dirty_summary.return_value = "2 uncommitted files."
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", LinearNotFoundError("gone"))
        orchestrator._active_tasks["ticket-1"] = Future()

        orchestrator._tick()
        time.sleep(0.2)

        assert orchestrator._state.get("ticket-1") is None
        assert not ws_dir.exists()
        assert linear.calls.get("post_comment", []) == []

    @pytest.mark.parametrize(
        ("qa_state", "expected_states"),
        [
            ("In Review", ["In Progress", "Needs Input", "In Review"]),
            (None, ["In Progress", "Needs Input"]),
        ],
        ids=["qa-configured", "qa-unset"],
    )
    def test_fetch_triggered_issues_polls_qa_state_only_when_set(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        qa_state: str | None,
        expected_states: list[str],
    ) -> None:
        config = _make_config(tmp_path, linear={"qa_state": qa_state})
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        linear.set_response("list_triggered_issues", [])
        orch._fetch_triggered_issues()
        calls = linear.calls.get("list_triggered_issues", [])
        assert len(calls) == 1
        _, active_states = calls[0]
        assert active_states == expected_states

    @pytest.mark.parametrize(
        ("qa_state", "expected"),
        [("In Review", True), (None, False)],
        ids=["qa-configured", "qa-unset"],
    )
    def test_is_still_triggered_follows_qa_state_config(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        qa_state: str | None,
        expected: bool,
    ) -> None:
        config = _make_config(tmp_path, linear={"qa_state": qa_state})
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        issue = _make_issue(state="In Review", labels=["Agent"])
        assert orch._is_still_triggered(issue) is expected

    def test_qa_state_ticket_not_cleaned_up(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """Ticket in qa_state is tracked and not cleaned up when qa_state is configured."""
        config = _make_config(tmp_path, linear={"qa_state": "In Review"})
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=ws_root,
        )  # type: ignore[arg-type]
        ts = TicketState(
            ticket_id="ticket-1",
            ticket_identifier="TEAM-1",
            repo_url="https://github.com/org/repo.git",
            workspace_path=str(ws_dir),
            branch="feature/test",
            status=TicketStatus.needs_input,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
        )
        orch._state.upsert(ts)

        # The issue is in "In Review" state — not in the triggered poll list,
        # but _is_still_triggered should keep it alive.
        linear.set_response("list_triggered_issues", [])
        linear.set_response(
            "get_issue", _make_issue(state="In Review", labels=["Agent"])
        )

        orch._tick()
        time.sleep(0.2)

        assert orch._state.get("ticket-1") is not None
        assert ws_dir.exists()

    # --- Correction 4: broad QA gate in step 2 only ---
    # Step 4 no longer has a broad QA gate; _resume_pipeline falls through
    # and handles its own early-return. _rerun_interrupted_turn is still
    # skipped for QA tickets (it has no comment gating).

    def test_stale_working_qa_ticket_waits_for_human_reply(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """A repaired stale QA ticket stays parked until a new human comment."""
        config = _make_config(tmp_path, linear={"qa_state": "In Review"})
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

        ts = TicketState(
            ticket_id="ticket-1",
            ticket_identifier="TEAM-1",
            repo_url="https://x",
            workspace_path="/tmp/ws/TEAM-1",
            branch="main",
            status=TicketStatus.working,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
        )
        orch._state.upsert(ts)

        qa_issue = _make_issue(id="ticket-1", state="In Review", labels=["Agent"])
        linear.set_response("list_triggered_issues", [qa_issue])
        # Timeline: an earlier human comment, then the repair notice.  The fake
        # is anchor-aware, so only the notice anchor yields "nothing new" — a
        # stale anchor ("cmt-seen-1") still surfaces the earlier human comment.
        linear.set_response(
            "list_comments_since",
            [
                _make_comment("cmt-human-1", "Started this work"),
                _make_comment(
                    "cmt-ticket-1-2",
                    "stopped\n\n*Symphony · qa*",
                    user_id="usr-bot",
                ),
            ],
        )

        with (
            mock.patch.object(orch, "_reconcile_serve"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch("symphony_linear.orchestrator.run_resume") as m_run_resume,
        ):
            # First tick repairs the stale working entry and posts the notice.
            orch._tick()

            # The notice anchor means nothing is new on the following tick.
            orch._tick()
            time.sleep(0.2)

        m_run_resume.assert_not_called()
        assert ("ticket-1", "In Progress") not in linear.calls.get(
            "transition_to_state", []
        )
        updated = orch._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.needs_input
        assert updated.last_seen_comment_id == "cmt-ticket-1-2"
        assert updated.replay_from_comment_id == "cmt-seen-1"
        posted = [
            body
            for ticket_id, body in linear.calls.get("post_comment", [])
            if ticket_id == "ticket-1"
        ]
        assert len(posted) == 1
        assert (
            "The daemon restarted during a turn, and this ticket is now in QA"
            in posted[0]
        )
        assert "*Symphony · qa*" in posted[0]

    def test_stale_working_qa_ticket_human_reply_resumes(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """After the repair notice, a new human comment resumes the ticket."""
        config = _make_config(tmp_path, linear={"qa_state": "In Review"})
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

        ts = TicketState(
            ticket_id="ticket-1",
            ticket_identifier="TEAM-1",
            repo_url="https://x",
            workspace_path="/tmp/ws/TEAM-1",
            branch="main",
            status=TicketStatus.working,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
        )
        orch._state.upsert(ts)

        qa_issue = _make_issue(id="ticket-1", state="In Review", labels=["Agent"])
        linear.set_response("list_triggered_issues", [qa_issue])

        with (
            mock.patch.object(orch, "_reconcile_serve"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ) as m_run_resume,
        ):
            # First tick repairs the stale working entry and posts the notice.
            orch._tick()

            # A human replies after the notice.
            linear.set_response(
                "list_comments_since", [_make_comment("cmt-human-2", "Continue")]
            )
            orch._tick()
            time.sleep(0.2)

        m_run_resume.assert_called_once()
        assert ("ticket-1", "In Progress") in linear.calls.get(
            "transition_to_state", []
        )

    def test_failed_with_session_in_qa_state_resume_scheduled(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """status=failed+session_id + linear_state=qa_state → _resume_pipeline IS scheduled."""
        config = _make_config(tmp_path, linear={"qa_state": "In Review"})
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

        ts = TicketState(
            ticket_id="ticket-1",
            ticket_identifier="TEAM-1",
            repo_url="https://x",
            workspace_path="/tmp/ws/TEAM-1",
            branch="main",
            status=TicketStatus.failed,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
        )
        orch._state.upsert(ts)

        qa_issue = _make_issue(id="ticket-1", state="In Review", labels=["Agent"])
        linear.set_response("list_triggered_issues", [qa_issue])

        with mock.patch(
            "symphony_linear.orchestrator.start_serve", return_value=_make_fake_proc()
        ):
            with mock.patch.object(orch, "_resume_pipeline") as m_resume:
                orch._tick()
                time.sleep(0.2)

        m_resume.assert_called_once()

    @pytest.mark.parametrize(
        "comments",
        [
            [],
            [
                _make_comment(
                    "c1", "Bot message\n\n*Symphony · error*", user_id="usr-bot"
                )
            ],
        ],
        ids=["no-comments", "bot-only"],
    )
    def test_qa_ticket_without_human_comment_does_not_resume(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        comments: list[Comment],
    ) -> None:
        """A QA ticket resumes only for a new human comment."""
        config = _make_config(tmp_path, linear={"qa_state": "In Review"})
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

        ts = TicketState(
            ticket_id="ticket-1",
            ticket_identifier="TEAM-1",
            repo_url="https://x",
            workspace_path="/tmp/ws/TEAM-1",
            branch="main",
            status=TicketStatus.needs_input,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
        )
        orch._state.upsert(ts)

        qa_issue = _make_issue(id="ticket-1", state="In Review", labels=["Agent"])
        linear.set_response("list_triggered_issues", [qa_issue])
        linear.set_response("list_comments_since", comments)

        with mock.patch(
            "symphony_linear.orchestrator.start_serve", return_value=_make_fake_proc()
        ):
            with mock.patch("symphony_linear.orchestrator.run_resume") as m_run_resume:
                orch._tick()
                time.sleep(0.2)

        m_run_resume.assert_not_called()

    def test_new_issue_in_qa_state_not_scheduled(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """New issue arriving in qa_state with trigger label → _new_ticket_pipeline NOT scheduled."""
        config = _make_config(tmp_path, linear={"qa_state": "In Review"})
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

        # No existing state entry — this is a brand-new ticket landing directly in QA.
        qa_issue = _make_issue(id="ticket-1", state="In Review", labels=["Agent"])
        linear.set_response("list_triggered_issues", [qa_issue])

        with mock.patch(
            "symphony_linear.orchestrator.start_serve", return_value=_make_fake_proc()
        ):
            with mock.patch.object(orch, "_new_ticket_pipeline") as m_new:
                orch._tick()
                time.sleep(0.2)

        m_new.assert_not_called()

    # --- Session snapshotting during cleanup ---

    @pytest.mark.parametrize("has_prior_snapshot", [False, True])
    def test_cleanup_snapshots_session_on_untrigger(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
        has_prior_snapshot: bool,
    ) -> None:
        """An untriggered ticket snapshots its live session, replacing an older one."""
        from symphony_linear.state import SessionRecord

        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        if has_prior_snapshot:
            orchestrator._state.set_session(
                "ticket-1",
                SessionRecord(session_id="ses-old", last_seen_comment_id="cmt-old"),
            )
        self._add_state(
            orchestrator,
            workspace_path=str(ws_dir),
            session_id="ses-abc",
            last_seen_comment_id="cmt-42",
        )
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", _make_issue(labels=[]))

        orchestrator._tick()
        time.sleep(0.2)

        assert orchestrator._state.get("ticket-1") is None
        sr = orchestrator._state.get_session("ticket-1")
        assert sr is not None
        assert sr.session_id == "ses-abc"
        assert sr.agent == "opencode"
        assert sr.last_seen_comment_id == "cmt-42"

    def test_a_restored_session_keeps_the_override_mark(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
    ) -> None:
        """A snapshot carries the override mark, so a restored ticket still
        sends the learned default when a later turn has no override."""
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")
        orchestrator._state.set_learned_default(
            model="anthropic/claude-opus-5-5", agent="opencode"
        )
        self._add_state(
            orchestrator,
            workspace_path=str(ws_dir),
            session_id="ses-pinned",
            model_override=True,
        )
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", _make_issue(labels=[]))

        orchestrator._tick()
        time.sleep(0.2)

        snapshot = orchestrator._state.get_session("ticket-1")
        assert snapshot is not None
        assert snapshot.session_id == "ses-pinned"
        assert snapshot.model_override is True

        # Re-trigger after a restart: a fresh orchestrator has no stale cancel
        # flag, and the new-ticket pipeline restores the session snapshot rather
        # than starting a fresh one.
        restarted = Orchestrator(
            config=orchestrator._config,
            state=orchestrator._state,
            tracker=orchestrator._tracker,
            workspace=orchestrator._workspace,
        )
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        linear.set_response("list_comments_since", [])
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value=str(ws_dir),
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch("symphony_linear.orchestrator.run_initial") as initial,
        ):
            restarted._new_ticket_pipeline(_make_issue())
        initial.assert_not_called()

        restored = orchestrator._state.get("ticket-1")
        assert restored is not None
        assert restored.session_id == "ses-pinned"
        assert restored.model_override is True

        # With no Model override the resume still sends the learned default,
        # because the restored session is the one the override pinned.
        linear.set_response("list_comments_since", [_make_comment("c1", "Go")])
        with mock.patch(
            "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
        ) as resume:
            restarted._resume_pipeline(restored)

        assert resume.call_args.kwargs["model"] == "anthropic/claude-opus-5-5"

    def test_cleanup_no_session_does_not_snapshot(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
    ) -> None:
        """Untriggered ticket without session_id → no session snapshot created."""
        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        self._add_state(
            orchestrator,
            workspace_path=str(ws_dir),
            session_id=None,
        )
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", _make_issue(labels=[]))

        orchestrator._tick()
        time.sleep(0.2)

        assert orchestrator._state.get("ticket-1") is None
        assert orchestrator._state.get_session("ticket-1") is None

    def test_cleanup_deleted_ticket_removes_session(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
    ) -> None:
        """TrackerNotFoundError → session mapping is pruned."""
        from symphony_linear.state import SessionRecord

        ws_root = tmp_path / "workspaces"
        ws_dir = ws_root / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        self._add_state(
            orchestrator,
            workspace_path=str(ws_dir),
            session_id="ses-abc",
        )
        # Pre-populate a session mapping that should be removed.
        orchestrator._state.set_session(
            "ticket-1",
            SessionRecord(session_id="ses-old", last_seen_comment_id="cmt-1"),
        )

        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", LinearNotFoundError("gone"))

        orchestrator._tick()
        time.sleep(0.2)

        assert orchestrator._state.get("ticket-1") is None
        assert orchestrator._state.get_session("ticket-1") is None

    # --- Mid-turn comment warnings (step-4 working branch) ---

    def _simulate_in_flight(
        self,
        orchestrator: Orchestrator,
        tid: str = "ticket-1",
        marker: str | None = "cmt-trigger",
    ) -> None:
        """Plant a not-done future and a turn-input marker, as a pipeline that
        already fixed its input would leave them."""
        orchestrator._active_tasks[tid] = Future()
        orchestrator._turn_input_marker[tid] = marker

    def _posted_bodies(self, linear: FakeLinearClient) -> list[str]:
        return [body for _issue_id, body in linear.calls.get("post_comment", [])]

    def test_working_in_flight_warns_once_and_advances(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """Mid-turn human comment + task in flight → one 'ignored' comment, marker advanced.

        The warning is read-only with respect to persisted state:
        last_seen_comment_id stays untouched, so restart recovery can still
        replay the comments that started the turn.
        """
        self._add_state(
            orchestrator,
            status=TicketStatus.working,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
        )
        linear.set_response("list_triggered_issues", [_make_issue()])
        linear.set_response(
            "list_comments_since",
            [
                _make_comment("cmt-human-1", "first mid-turn comment"),
                _make_comment("cmt-human-2", "second mid-turn comment"),
            ],
        )
        self._simulate_in_flight(orchestrator)

        with mock.patch.object(orchestrator, "_rerun_interrupted_turn") as m_rerun:
            # The marker advance must silence the following tick for the same input.
            orchestrator._tick()
            time.sleep(0.2)
            orchestrator._tick()
            time.sleep(0.2)

        m_rerun.assert_not_called()
        # Exactly one warning across both ticks, verbatim body with the
        # 'ignored' footer kind.
        posts = self._posted_bodies(linear)
        assert posts == [_IGNORED_COMMENT_BODY + "\n\n*Symphony · ignored*"]
        # Only the in-memory turn marker advances to the *newest* human
        # comment; last_seen stays untouched (read-only warning).
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.last_seen_comment_id == "cmt-seen-1"
        assert orchestrator._turn_input_marker["ticket-1"] == "cmt-human-2"

    def test_warned_comment_survives_restart_for_replay(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A mid-turn warning must not eat restart recovery's replay input.

        The sequence from code review: a resume turn consumes H1, a human
        posts H2 mid-turn, the tick warns about H2 (the turn marker
        advances, but last_seen_comment_id stays put), then the daemon
        restarts.  The ticket is stuck in working with no task in flight,
        so the next tick must reach _rerun_interrupted_turn, which fetches
        pending comments from last_seen (before H1) and replays both H1
        and H2 — not a 'nothing to re-run' park.
        """
        self._add_state(
            orchestrator,
            status=TicketStatus.working,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
        )
        linear.set_response("list_triggered_issues", [_make_issue()])
        h1 = _make_comment("cmt-h1", "please fix")
        h2 = _make_comment("cmt-h2", "also this")
        # The resume turn consumed H1 and fixed its input at H1; H2 is the
        # mid-turn comment.  Once the warning advances the marker to H2,
        # the fetch sees nothing new.
        linear.list_comments_since = mock.Mock(  # type: ignore[method-assign]
            side_effect=lambda _issue_id, since: [h2] if since == "cmt-h1" else [h1, h2]
        )
        self._simulate_in_flight(orchestrator, marker="cmt-h1")

        # Tick 1: turn in flight, H2 warned about; last_seen untouched.
        with mock.patch.object(orchestrator, "_rerun_interrupted_turn") as m_rerun:
            orchestrator._tick()
            time.sleep(0.2)
        m_rerun.assert_not_called()
        assert self._posted_bodies(linear) == [
            _IGNORED_COMMENT_BODY + "\n\n*Symphony · ignored*"
        ]
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.last_seen_comment_id == "cmt-seen-1"

        # Restart: the task and the in-memory marker are gone; the ticket
        # stays working.  Recovery must replay H1 (the comment that started
        # the turn) and H2 (the one warned about) — both are pending since
        # last_seen was never advanced past them.
        orchestrator._active_tasks.clear()
        orchestrator._turn_input_marker.clear()
        with mock.patch.object(orchestrator, "_resume_pipeline") as m_resume:
            orchestrator._tick()
            time.sleep(0.2)
        m_resume.assert_called_once()
        assert m_resume.call_args.kwargs["replay_message"] == _format_comments_message(
            [h1, h2]
        )

    def test_task_finishes_while_fetch_blocks_no_warn(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """The turn completes while the comment fetch is blocked → no notice.

        A 'I'm mid-turn' comment posted after the turn's final reply already
        went out would be confusing, so the warning is dropped when the
        in-flight check fails after the fetch.
        """
        ts = self._add_state(
            orchestrator,
            status=TicketStatus.working,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
        )
        fut: Future[None] = Future()
        entered = threading.Event()
        release = threading.Event()
        orchestrator._active_tasks["ticket-1"] = fut
        orchestrator._turn_input_marker["ticket-1"] = "cmt-trigger"

        def blocking_fetch(_issue_id: str, _since: str | None) -> list[Comment]:
            entered.set()
            release.wait(5)
            return [_make_comment("cmt-human", "mid-turn comment")]

        linear.list_comments_since = mock.Mock(  # type: ignore[method-assign]
            side_effect=blocking_fetch
        )

        thread = threading.Thread(
            target=orchestrator._warn_ignored_comments, args=(ts,)
        )
        thread.start()
        assert entered.wait(5)
        # The turn finishes while the fetch is still blocked; _task_wrapper
        # pops the marker with the task.
        fut.set_result(None)
        with orchestrator._task_lock:
            orchestrator._turn_input_marker.pop("ticket-1", None)
        release.set()
        thread.join(5)
        assert not thread.is_alive()
        assert self._posted_bodies(linear) == []
        assert "ticket-1" not in orchestrator._turn_input_marker

    def test_working_in_flight_no_pending_comments_no_warn(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """Task in flight but no new human comments (bot-only) → no warning, no advance."""
        self._add_state(
            orchestrator,
            status=TicketStatus.working,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
        )
        linear.set_response("list_triggered_issues", [_make_issue()])
        linear.set_response(
            "list_comments_since",
            [
                _make_comment(
                    "cmt-bot", "Bot message\n\n*Symphony · final*", user_id="usr-bot"
                )
            ],
        )
        self._simulate_in_flight(orchestrator)

        with mock.patch.object(orchestrator, "_rerun_interrupted_turn") as m_rerun:
            orchestrator._tick()
            time.sleep(0.2)

        m_rerun.assert_not_called()
        assert self._posted_bodies(linear) == []
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.last_seen_comment_id == "cmt-seen-1"

    def test_working_no_task_in_flight_no_warn(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """Working with pending comments but NO task in flight → recovery scheduled,
        no warning, marker untouched (pending comments stay intact for the replay)."""
        self._add_state(
            orchestrator,
            status=TicketStatus.working,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
        )
        linear.set_response("list_triggered_issues", [_make_issue()])
        linear.set_response(
            "list_comments_since", [_make_comment("cmt-human", "hello")]
        )

        with mock.patch.object(orchestrator, "_rerun_interrupted_turn") as m_rerun:
            orchestrator._tick()
            time.sleep(0.2)

        m_rerun.assert_called_once()
        assert self._posted_bodies(linear) == []
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.last_seen_comment_id == "cmt-seen-1"

    def test_working_in_flight_warn_post_failure_still_advances(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A failing warning post must not cause per-tick spam: markers still advance."""
        self._add_state(
            orchestrator,
            status=TicketStatus.working,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
        )
        linear.set_response("list_triggered_issues", [_make_issue()])
        human = _make_comment("cmt-human", "mid-turn comment")
        linear.list_comments_since = mock.Mock(  # type: ignore[method-assign]
            side_effect=lambda _issue_id, comment_id: (
                [human] if comment_id == "cmt-trigger" else []
            )
        )
        linear.set_response("post_comment", LinearError("boom"))
        self._simulate_in_flight(orchestrator)

        orchestrator._tick()
        time.sleep(0.2)
        orchestrator._tick()
        time.sleep(0.2)

        # One failed post attempt, never retried on the next tick.
        assert len(linear.calls.get("post_comment", [])) == 1
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        # Read-only warning: last_seen untouched; the turn marker advances
        # so the failed post is never retried.
        assert ts.last_seen_comment_id == "cmt-seen-1"
        assert orchestrator._turn_input_marker["ticket-1"] == "cmt-human"

    def test_working_in_flight_fetch_failure_does_not_advance(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A failed comment fetch leaves the marker untouched (next tick retries)."""
        self._add_state(
            orchestrator,
            status=TicketStatus.working,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
        )
        linear.set_response("list_triggered_issues", [_make_issue()])
        linear.list_comments_since = mock.Mock(  # type: ignore[method-assign]
            side_effect=LinearError("boom")
        )
        self._simulate_in_flight(orchestrator)

        with mock.patch.object(orchestrator, "_rerun_interrupted_turn") as m_rerun:
            orchestrator._tick()
            time.sleep(0.2)

        m_rerun.assert_not_called()
        assert self._posted_bodies(linear) == []
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.last_seen_comment_id == "cmt-seen-1"
        assert orchestrator._turn_input_marker["ticket-1"] == "cmt-trigger"

    def test_working_in_flight_untriggered_no_warn(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """In-flight task + not in the trigger list → the untriggered guard wins, no warn."""
        config = _make_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        ts = TicketState(
            ticket_id="ticket-1",
            ticket_identifier="TEAM-1",
            repo_url="https://x",
            workspace_path="/tmp/ws/TEAM-1",
            branch="main",
            status=TicketStatus.working,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
        )
        orch._state.upsert(ts)
        # Missing from the poll list, but still triggered per get_issue, so
        # step-3 cleanup leaves the entry alone.
        linear.set_response("list_triggered_issues", [])
        linear.set_response(
            "get_issue", _make_issue(state="In Progress", labels=["Agent"])
        )
        orch._active_tasks["ticket-1"] = Future()

        with (
            mock.patch.object(orch, "_warn_ignored_comments") as m_warn,
            mock.patch.object(orch, "_rerun_interrupted_turn") as m_rerun,
        ):
            orch._tick()
            time.sleep(0.2)

        m_warn.assert_not_called()
        m_rerun.assert_not_called()
        assert self._posted_bodies(linear) == []

    def test_working_in_flight_cleanup_refused_no_warn(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """In-flight task + cleanup-refused → the refusal guard wins, no warn."""
        config = _make_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        ts = TicketState(
            ticket_id="ticket-1",
            ticket_identifier="TEAM-1",
            repo_url="https://x",
            workspace_path="/tmp/ws/TEAM-1",
            branch="main",
            status=TicketStatus.working,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
            cleanup_refused_state="Needs Input",
        )
        orch._state.upsert(ts)
        linear.set_response("list_triggered_issues", [_make_issue()])
        orch._active_tasks["ticket-1"] = Future()

        with (
            mock.patch.object(orch, "_warn_ignored_comments") as m_warn,
            mock.patch.object(orch, "_rerun_interrupted_turn") as m_rerun,
        ):
            orch._tick()
            time.sleep(0.2)

        m_warn.assert_not_called()
        m_rerun.assert_not_called()
        assert self._posted_bodies(linear) == []

    def test_working_in_flight_in_qa_is_left_alone(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """Tick step 4 does not repair or comment on a genuinely running QA turn."""
        config = _make_config(tmp_path, linear={"qa_state": "In Review"})
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        ts = TicketState(
            ticket_id="ticket-1",
            ticket_identifier="TEAM-1",
            repo_url="https://x",
            workspace_path="/tmp/ws/TEAM-1",
            branch="main",
            status=TicketStatus.working,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
        )
        orch._state.upsert(ts)
        linear.set_response("list_triggered_issues", [_make_issue(state="In Review")])
        orch._active_tasks["ticket-1"] = Future()

        with (
            mock.patch.object(orch, "_reconcile_serve"),
            mock.patch.object(orch, "_warn_ignored_comments") as m_warn,
            mock.patch.object(orch, "_schedule_task") as m_schedule,
        ):
            orch._tick()

        m_warn.assert_not_called()
        m_schedule.assert_not_called()
        updated = orch._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.working
        assert updated.last_seen_comment_id == "cmt-seen-1"
        assert self._posted_bodies(linear) == []

    def test_working_in_flight_input_not_fixed_no_warn(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """Task in flight but the turn's input is not fixed yet (no marker) →
        no warning: a pending comment cannot be told apart from the comment
        that triggered the turn."""
        self._add_state(
            orchestrator,
            status=TicketStatus.working,
            session_id="ses-abc",
            last_seen_comment_id="cmt-seen-1",
        )
        linear.set_response("list_triggered_issues", [_make_issue()])
        linear.set_response(
            "list_comments_since", [_make_comment("cmt-human-1", "mid-turn comment")]
        )
        # Task in flight, but no turn marker: the pipeline is still preparing
        # its input (e.g. cloning), so nothing has been fixed yet.
        orchestrator._active_tasks["ticket-1"] = Future()

        with mock.patch.object(orchestrator, "_rerun_interrupted_turn") as m_rerun:
            orchestrator._tick()
            time.sleep(0.2)

        m_rerun.assert_not_called()
        assert self._posted_bodies(linear) == []
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.last_seen_comment_id == "cmt-seen-1"
        assert "ticket-1" not in orchestrator._turn_input_marker


# ---------------------------------------------------------------------------
# Startup recovery
# ---------------------------------------------------------------------------


class TestStartupRecovery:
    def _add_working(self, orchestrator: Orchestrator, **overrides: Any) -> TicketState:
        defaults: dict[str, Any] = {
            "ticket_id": "ticket-1",
            "ticket_identifier": "TEAM-1",
            "repo_url": "https://github.com/org/repo.git",
            "workspace_path": "/tmp/ws/TEAM-1",
            "branch": "feature/test",
            "status": TicketStatus.working,
            "session_id": "ses-abc",
            "last_seen_comment_id": "cmt-seen-1",
            "metadata_comment_id": "cmt-meta-1",
        }
        defaults.update(overrides)
        ts = TicketState(**defaults)
        orchestrator._state.upsert(ts)
        return ts

    def test_working_left_alone_by_recover_state(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """_recover_state only drops bootstrapping; working tickets are left alone.

        Interrupted working turns are re-run by tick step 4, where the issue
        list and the QA/cleanup gates are available.
        """
        self._add_working(orchestrator)
        orchestrator._recover_state()
        assert "post_comment" not in linear.calls
        assert "transition_to_state" not in linear.calls
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.working

    def test_bootstrapping_with_metadata_edits_comment(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        """Bootstrapping + metadata_comment_id → edit_comment called, state removed."""
        ts = TicketState(
            ticket_id="ticket-1",
            ticket_identifier="TEAM-1",
            repo_url="https://x",
            workspace_path="/tmp/x",
            branch="main",
            status=TicketStatus.bootstrapping,
            metadata_comment_id="cmt-meta-1",
        )
        orchestrator._state.upsert(ts)
        orchestrator._recover_state()
        assert orchestrator._state.get("ticket-1") is None
        edit_calls = linear.calls.get("edit_comment", [])
        assert len(edit_calls) == 1
        assert edit_calls[0] == (
            "cmt-meta-1",
            "**Symphony**: Restarted before setup completed. "
            "Picking this ticket up again on the next poll.\n\n*Symphony · restart*",
        )

    def test_bootstrapping_without_metadata_no_linear_call(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        """Bootstrapping without metadata_comment_id → no Linear call, state removed."""
        ts = TicketState(
            ticket_id="ticket-1",
            ticket_identifier="TEAM-1",
            repo_url="https://x",
            workspace_path="/tmp/x",
            branch="main",
            status=TicketStatus.bootstrapping,
            metadata_comment_id=None,
        )
        orchestrator._state.upsert(ts)
        orchestrator._recover_state()
        assert orchestrator._state.get("ticket-1") is None
        assert "edit_comment" not in linear.calls

    def test_bootstrapping_edit_comment_failure_handled(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        """edit_comment failure during bootstrapping recovery is logged but does not crash."""
        ts = TicketState(
            ticket_id="ticket-1",
            ticket_identifier="TEAM-1",
            repo_url="https://x",
            workspace_path="/tmp/x",
            branch="main",
            status=TicketStatus.bootstrapping,
            metadata_comment_id="cmt-meta-1",
        )
        orchestrator._state.upsert(ts)
        linear.set_response("edit_comment", LinearError("edit failed"))
        orchestrator._recover_state()
        # Must not have crashed, and state must still be removed.
        assert orchestrator._state.get("ticket-1") is None


# ---------------------------------------------------------------------------
# Interrupted-turn re-run (restart recovery)
# ---------------------------------------------------------------------------


class TestRerunInterruptedTurn:
    def _add_working(self, orchestrator: Orchestrator, **overrides: Any) -> TicketState:
        defaults: dict[str, Any] = {
            "ticket_id": "ticket-1",
            "ticket_identifier": "TEAM-1",
            "repo_url": "https://github.com/org/repo.git",
            "workspace_path": "/tmp/ws/TEAM-1",
            "branch": "feature/test",
            "status": TicketStatus.working,
            "session_id": "ses-abc",
            "last_seen_comment_id": "cmt-seen-1",
        }
        defaults.update(overrides)
        ts = TicketState(**defaults)
        orchestrator._state.upsert(ts)
        return ts

    def test_resume_rerun_with_pending_comments(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """status=working + session + pending comments → counter++, resume re-run.

        The re-run goes through the real _resume_pipeline with a replay
        message: the new-comment gate is skipped and run_resume receives the
        pending comment text.
        """
        self._add_working(orchestrator)
        linear.set_response(
            "list_comments_since",
            [_make_comment("cmt-new", "please continue")],
        )
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ) as m_run_resume,
        ):
            orchestrator._rerun_interrupted_turn(
                orchestrator._state.get("ticket-1"), _make_issue()
            )
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.interrupted_turns == 1
        assert ts.status == TicketStatus.needs_input  # re-run completed
        m_run_resume.assert_called_once()
        msg = (
            m_run_resume.call_args.kwargs.get("message") or m_run_resume.call_args[0][2]
        )
        assert "please continue" in msg
        posted = [b for _, b in linear.calls.get("post_comment", [])]
        assert any(
            "re-running the last turn" in b and "attempt 1 of 3" in b for b in posted
        )
        assert not any("Reply to continue" in b for b in posted)
        # The replay path fixed its input via a fresh baseline fetch: the
        # turn marker is the newest comment id at that moment.
        assert orchestrator._turn_input_marker.get("ticket-1") == "cmt-new"

    def test_rerun_replays_comments_kept_across_a_stop(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A restart mid-turn replays from the stop's saved anchor, not last_seen."""
        self._add_working(
            orchestrator,
            last_seen_comment_id="cmt-notice",
            replay_from_comment_id="cmt-seen-1",
        )
        linear.set_response(
            "list_comments_since",
            [
                _make_comment("cmt-seen-1", "previous answer", user_id="usr-bot"),
                _make_comment("cmt-human-1", "first instruction"),
                _make_comment(
                    "cmt-notice",
                    "stopped\n\n*Symphony · cleanup*",
                    user_id="usr-bot",
                ),
                _make_comment("cmt-human-2", "second instruction"),
            ],
        )
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ) as m_run_resume,
        ):
            orchestrator._rerun_interrupted_turn(
                orchestrator._state.get("ticket-1"), _make_issue()
            )
        m_run_resume.assert_called_once()
        msg = m_run_resume.call_args.kwargs["message"]
        assert "first instruction" in msg
        assert "second instruction" in msg
        assert msg.index("first instruction") < msg.index("second instruction")
        assert "previous answer" not in msg
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.replay_from_comment_id is None

    def test_replay_includes_previous_turn_stopped_note(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        self._add_working(orchestrator, previous_turn_unfinished=True)
        linear.set_response(
            "list_comments_since", [_make_comment("cmt-new", "please continue")]
        )
        with mock.patch(
            "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
        ) as m_run_resume:
            orchestrator._rerun_interrupted_turn(
                orchestrator._state.get("ticket-1"), _make_issue()
            )
        msg = m_run_resume.call_args.kwargs["message"]
        assert PREVIOUS_TURN_STOPPED_NOTE in msg
        assert msg.index("please continue") < msg.index(PREVIOUS_TURN_STOPPED_NOTE)

    def test_resume_rerun_resolves_model_from_labels(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A Model: label on the fetched issue is resolved and passed to
        _resume_pipeline on the recovery re-run."""
        orchestrator._config.models["strong"] = "anthropic/claude-opus-5"
        self._add_working(orchestrator)
        linear.set_response(
            "list_comments_since", [_make_comment("cmt-new", "please continue")]
        )
        with mock.patch.object(orchestrator, "_resume_pipeline") as m_resume:
            orchestrator._rerun_interrupted_turn(
                orchestrator._state.get("ticket-1"),
                _make_issue(labels=["Agent", "Model: strong"]),
            )
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.interrupted_turns == 1
        m_resume.assert_called_once_with(
            ts, "anthropic/claude-opus-5", replay_message=mock.ANY
        )

    def test_recovery_fetch_failure_leaves_ticket_working(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A flaky comment fetch must not be mistaken for 'nothing to re-run'.

        The ticket stays working with no comment, no counter increment, and
        no transition; the next tick retries.
        """
        self._add_working(orchestrator)
        with (
            mock.patch.object(
                linear, "list_comments_since", side_effect=LinearError("api down")
            ),
            mock.patch.object(orchestrator, "_resume_pipeline") as m_resume,
            mock.patch.object(orchestrator, "_new_ticket_pipeline") as m_new,
        ):
            orchestrator._rerun_interrupted_turn(
                orchestrator._state.get("ticket-1"), _make_issue()
            )
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.working
        assert ts.interrupted_turns == 0
        assert ts.last_seen_comment_id == "cmt-seen-1"
        assert "post_comment" not in linear.calls
        assert "transition_to_state" not in linear.calls
        m_resume.assert_not_called()
        m_new.assert_not_called()

    def test_initial_rerun_without_session(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """status=working + no session → counter++, initial pipeline re-run."""
        self._add_working(orchestrator, session_id=None)
        issue = _make_issue()
        pending_comment = _make_comment("cmt-new", "please continue")
        linear.set_response("list_comments_since", [pending_comment])
        with mock.patch.object(orchestrator, "_new_ticket_pipeline") as m_new:
            orchestrator._rerun_interrupted_turn(
                orchestrator._state.get("ticket-1"), issue
            )
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.interrupted_turns == 1
        pending = _format_comments_message([pending_comment])
        m_new.assert_called_once_with(issue, pending, recovering=True)
        posted = [b for _, b in linear.calls.get("post_comment", [])]
        assert any("starting it again" in b and "attempt 1 of 3" in b for b in posted)
        assert not any("Reply to continue" in b for b in posted)

    def test_agent_mismatch_reruns_initial_during_recovery(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """Restart recovery must not hand a stale session to the new agent."""
        from symphony_linear.state import SessionRecord

        orchestrator._config.agent = "omp"
        ticket_state = self._add_working(orchestrator, agent="opencode")
        orchestrator._state.set_session(
            "ticket-1", SessionRecord(session_id="ses-abc", agent="opencode")
        )
        issue = _make_issue()
        pending_comment = _make_comment("cmt-new", "please continue")
        linear.set_response("list_comments_since", [pending_comment])
        with (
            mock.patch.object(orchestrator, "_resume_pipeline") as mock_resume,
            mock.patch.object(orchestrator, "_new_ticket_pipeline") as mock_initial,
        ):
            orchestrator._rerun_interrupted_turn(ticket_state, issue)

        mock_resume.assert_not_called()
        mock_initial.assert_called_once_with(
            issue,
            _format_comments_message([pending_comment]),
            recovering=True,
        )
        assert ticket_state.session_id is None
        assert ticket_state.agent is None
        assert ticket_state.interrupted_turns == 1
        assert orchestrator._state.get_session("ticket-1") is None

    def test_nothing_to_replay_parks(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """status=working + session + nothing pending → parked, counter not touched."""
        self._add_working(orchestrator)
        linear.set_response("list_comments_since", [])  # nothing new
        with (
            mock.patch.object(orchestrator, "_resume_pipeline") as m_resume,
            mock.patch.object(orchestrator, "_new_ticket_pipeline") as m_new,
        ):
            orchestrator._rerun_interrupted_turn(
                orchestrator._state.get("ticket-1"), _make_issue()
            )
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.needs_input
        assert ts.interrupted_turns == 0
        m_resume.assert_not_called()
        m_new.assert_not_called()
        posted = [b for _, b in linear.calls.get("post_comment", [])]
        assert any(
            "Daemon restarted while I was working on this, but I have "
            "nothing to re-run" in b
            for b in posted
        )
        assert any("Reply to continue" in b for b in posted)
        assert ("ticket-1", "Needs Input") in linear.calls.get(
            "transition_to_state", []
        )
        # last_seen advanced to the parked comment so nothing replays.
        assert ts.last_seen_comment_id == "cmt-ticket-1-2"

    def test_give_up_at_max_interruptions(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """counter at the cap → give-up comment, parked, counter deliberately kept."""
        self._add_working(
            orchestrator,
            interrupted_turns=3,
            replay_from_comment_id="cmt-seen-0",
        )
        linear.set_response(
            "list_comments_since",
            [_make_comment("cmt-new", "please continue")],
        )
        with (
            mock.patch.object(orchestrator, "_resume_pipeline") as m_resume,
            mock.patch.object(orchestrator, "_new_ticket_pipeline") as m_new,
        ):
            orchestrator._rerun_interrupted_turn(
                orchestrator._state.get("ticket-1"), _make_issue()
            )
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.needs_input
        assert ts.interrupted_turns == 3  # not reset on purpose
        m_resume.assert_not_called()
        m_new.assert_not_called()
        posted = [b for _, b in linear.calls.get("post_comment", [])]
        assert any("I re-ran the last turn 3 times" in b for b in posted)
        assert any("Reply to continue" in b for b in posted)
        assert ("ticket-1", "Needs Input") in linear.calls.get(
            "transition_to_state", []
        )
        assert ts.last_seen_comment_id == "cmt-ticket-1-2"
        assert ts.replay_from_comment_id is None

    def test_give_up_advances_last_seen_when_comment_post_fails(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """Give-up with a failed comment post still advances last_seen via baseline.

        Otherwise the triggering comment replays on the next tick, the replay
        is a non-recovery turn, and it resets the interruption counter —
        defeating the cap.
        """
        self._add_working(orchestrator, interrupted_turns=3)
        linear.set_response("post_comment", LinearError("api down"))
        linear.set_response(
            "list_comments_since",
            [_make_comment("cmt-latest", "newest")],
        )
        with (
            mock.patch.object(orchestrator, "_resume_pipeline") as m_resume,
            mock.patch.object(orchestrator, "_new_ticket_pipeline") as m_new,
        ):
            orchestrator._rerun_interrupted_turn(
                orchestrator._state.get("ticket-1"), _make_issue()
            )
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.needs_input
        assert ts.interrupted_turns == 3
        # Comment post failed, so the baseline (newest comment) was used.
        assert ts.last_seen_comment_id == "cmt-latest"
        assert ("ticket-1", "Needs Input") in linear.calls.get(
            "transition_to_state", []
        )
        m_resume.assert_not_called()
        m_new.assert_not_called()

    def test_interruption_streak_increments_to_cap(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """Repeated deaths increment the counter up to the cap, then give up."""
        self._add_working(orchestrator)
        linear.set_response(
            "list_comments_since",
            [_make_comment("cmt-new", "please continue")],
        )
        with mock.patch.object(orchestrator, "_resume_pipeline"):
            for _ in range(3):
                orchestrator._rerun_interrupted_turn(
                    orchestrator._state.get("ticket-1"), _make_issue()
                )
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.interrupted_turns == 3
        assert ts.status == TicketStatus.working  # still mid-turn
        # The next interruption gives up.
        orchestrator._rerun_interrupted_turn(
            orchestrator._state.get("ticket-1"), _make_issue()
        )
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.needs_input
        assert ts.interrupted_turns == 3

    def test_non_recovery_resume_resets_counter(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A resume started by a genuine human comment resets the streak to 0."""
        self._add_working(
            orchestrator,
            status=TicketStatus.needs_input,
            interrupted_turns=2,
        )
        linear.set_response("list_comments_since", [_make_comment("c1", "Go")])
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ),
        ):
            orchestrator._resume_pipeline(orchestrator._state.get("ticket-1"))
        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.needs_input
        assert updated.interrupted_turns == 0

    def test_new_ticket_recovery_carries_counter(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A recovery re-run of the initial pipeline keeps the streak across the fresh state."""
        self._add_working(orchestrator, session_id=None, interrupted_turns=1)
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                return_value=("ses-x", "out", None),
            ),
        ):
            orchestrator._new_ticket_pipeline(_make_issue(), recovering=True)
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.needs_input
        assert ts.interrupted_turns == 1

    def test_new_ticket_from_new_input_resets_counter(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A fresh (non-recovery) initial turn starts the streak at 0."""
        self._add_working(orchestrator, session_id=None, interrupted_turns=2)
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                return_value=("ses-x", "out", None),
            ),
        ):
            orchestrator._new_ticket_pipeline(_make_issue())
        ts = orchestrator._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.needs_input
        assert ts.interrupted_turns == 0

    # --- Step-4 gates ---

    def test_working_not_triggered_not_scheduled(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """status=working + not in the trigger list → recovery NOT scheduled."""
        config = _make_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

        ts = TicketState(
            ticket_id="ticket-1",
            ticket_identifier="TEAM-1",
            repo_url="https://x",
            workspace_path="/tmp/ws/TEAM-1",
            branch="main",
            status=TicketStatus.working,
            session_id="ses-abc",
        )
        orch._state.upsert(ts)

        # Missing from the poll list, but still triggered per get_issue, so
        # step-3 cleanup leaves the entry alone.
        linear.set_response("list_triggered_issues", [])
        linear.set_response(
            "get_issue", _make_issue(state="In Progress", labels=["Agent"])
        )

        with mock.patch.object(orch, "_rerun_interrupted_turn") as m_rerun:
            orch._tick()
            time.sleep(0.2)

        m_rerun.assert_not_called()
        assert orch._state.get("ticket-1") is not None

    def test_working_cleanup_refused_not_scheduled(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """status=working + cleanup_refused_state set → recovery NOT scheduled."""
        config = _make_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

        ts = TicketState(
            ticket_id="ticket-1",
            ticket_identifier="TEAM-1",
            repo_url="https://x",
            workspace_path="/tmp/ws/TEAM-1",
            branch="main",
            status=TicketStatus.working,
            session_id="ses-abc",
            cleanup_refused_state="Needs Input",
        )
        orch._state.upsert(ts)

        linear.set_response("list_triggered_issues", [_make_issue()])

        with mock.patch.object(orch, "_rerun_interrupted_turn") as m_rerun:
            orch._tick()
            time.sleep(0.2)

        m_rerun.assert_not_called()

    def test_working_triggered_schedules_rerun(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """status=working + triggered + no refusal → recovery scheduled with the issue."""
        config = _make_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

        ts = TicketState(
            ticket_id="ticket-1",
            ticket_identifier="TEAM-1",
            repo_url="https://x",
            workspace_path="/tmp/ws/TEAM-1",
            branch="main",
            status=TicketStatus.working,
            session_id="ses-abc",
        )
        orch._state.upsert(ts)

        issue = _make_issue()
        linear.set_response("list_triggered_issues", [issue])

        with mock.patch.object(orch, "_rerun_interrupted_turn") as m_rerun:
            orch._tick()
            time.sleep(0.2)

        m_rerun.assert_called_once()
        assert m_rerun.call_args.args[1].id == "ticket-1"


# ---------------------------------------------------------------------------
# Cancellation (B1 race protection + S1 registration race)
# ---------------------------------------------------------------------------


class TestCancellation:
    def test_cancel_stops_worker(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))

        done = threading.Event()

        def slow_run_initial(*a: Any, **kw: Any) -> tuple[str, str, int | None]:
            done.set()
            time.sleep(0.3)
            return ("ses-x", "out", None)

        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace",
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                side_effect=slow_run_initial,
            ),
        ):
            orchestrator._schedule_task(
                "ticket-1", orchestrator._new_ticket_pipeline, _make_issue()
            )
            done.wait()
            orchestrator._cancel_ticket("ticket-1")
        time.sleep(0.5)
        post_calls = linear.calls.get("post_comment", [])
        assert not any("out" in body for _, body in post_calls)

    def test_register_rejects_cancelled(self, orchestrator: Orchestrator) -> None:
        """S1: registering a process after cancellation kills it and returns False."""
        orchestrator._cancel_ticket("ticket-1")
        proc = subprocess.Popen(["sleep", "60"])
        ok = orchestrator._register_subprocess("ticket-1", proc)
        assert not ok
        assert proc.returncode is not None  # killed

    def test_register_after_cancel_keeps_handle_when_kill_wait_fails(
        self, orchestrator: Orchestrator
    ) -> None:
        orchestrator._cancel_ticket("ticket-1")
        proc = mock.Mock()
        proc.returncode = None
        proc.wait = mock.Mock(side_effect=subprocess.TimeoutExpired("agent", 5))

        ok = orchestrator._register_subprocess("ticket-1", proc)

        assert not ok
        proc.kill.assert_called_once()
        proc.wait.assert_called_once_with(timeout=5)
        assert orchestrator._subprocesses["ticket-1"] is proc
        assert orchestrator._live_subprocess("ticket-1") is proc

        proc.returncode = 0
        assert orchestrator._live_subprocess("ticket-1") is None
        assert "ticket-1" not in orchestrator._subprocesses

    def test_task_wrapper_keeps_live_process_until_exit_confirmed(
        self, orchestrator: Orchestrator
    ) -> None:
        proc = mock.Mock()
        proc.returncode = None
        proc.poll.return_value = None
        orchestrator._subprocesses["ticket-1"] = proc
        orchestrator._cancelled.add("ticket-1")

        orchestrator._task_wrapper("ticket-1", lambda: None)

        assert orchestrator._subprocesses["ticket-1"] is proc
        assert orchestrator._is_cancelled("ticket-1")

        proc.returncode = 0
        orchestrator._task_wrapper("ticket-1", lambda: None)

        assert "ticket-1" not in orchestrator._subprocesses
        assert not orchestrator._is_cancelled("ticket-1")

    def test_second_registration_stays_cancelled_with_exited_first_handle(
        self, orchestrator: Orchestrator
    ) -> None:
        orchestrator._cancel_ticket("ticket-1")
        first = subprocess.Popen(["true"])
        first.wait()
        assert first.returncode == 0
        with orchestrator._subprocess_lock:
            orchestrator._subprocesses["ticket-1"] = first

        second = subprocess.Popen(["sleep", "60"])
        ok = orchestrator._register_subprocess("ticket-1", second)

        assert not ok
        assert second.returncode is not None
        assert orchestrator._is_cancelled("ticket-1")
        assert "ticket-1" not in orchestrator._subprocesses

        # Only after the worker and every process are gone does a later turn
        # clear the stale cancellation.
        orchestrator._task_wrapper("ticket-1", lambda: None)
        assert not orchestrator._is_cancelled("ticket-1")
        third = subprocess.Popen(["true"])
        try:
            assert orchestrator._register_subprocess("ticket-1", third)
        finally:
            third.wait()

    def test_scheduling_does_not_forget_a_retained_running_process(
        self, orchestrator: Orchestrator
    ) -> None:
        proc = mock.Mock()
        proc.returncode = None
        proc.poll.return_value = None
        with orchestrator._subprocess_lock:
            orchestrator._subprocesses["ticket-1"] = proc
            orchestrator._cancelled.add("ticket-1")
        ran = threading.Event()

        orchestrator._schedule_task("ticket-1", ran.set)
        time.sleep(0.1)

        assert not ran.is_set()
        assert "ticket-1" not in orchestrator._active_tasks
        assert orchestrator._subprocesses["ticket-1"] is proc
        assert orchestrator._is_cancelled("ticket-1")

        proc.returncode = 0
        orchestrator._schedule_task("ticket-1", ran.set)
        assert ran.wait(timeout=2)
        assert "ticket-1" not in orchestrator._subprocesses
        assert not orchestrator._is_cancelled("ticket-1")


# ---------------------------------------------------------------------------
# Hide paths (B3)
# ---------------------------------------------------------------------------


class TestHidePaths:
    @pytest.mark.parametrize("pipeline", ["initial", "resume"])
    def test_hide_paths_passed_to_agent_turn(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        pipeline: Literal["initial", "resume"],
    ) -> None:
        if pipeline == "initial":
            linear.set_response(
                "get_project",
                Project(
                    id="proj-1",
                    name="Test",
                    links=[
                        ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                    ],
                ),
            )
            linear.set_response("get_issue", _make_issue(description="Fix"))
            with (
                mock.patch(
                    "symphony_linear.orchestrator.clone_workspace",
                    return_value="/tmp/ws/TEAM-1",
                ),
                mock.patch("symphony_linear.orchestrator.finalize_workspace"),
                mock.patch(
                    "symphony_linear.orchestrator.load_project_config",
                    return_value=ProjectConfig(),
                ),
                mock.patch(
                    "symphony_linear.orchestrator.run_initial",
                    return_value=("ses", "msg", None),
                ) as launch,
            ):
                orchestrator._new_ticket_pipeline(_make_issue())
        else:
            ts = TicketState(
                ticket_id="ticket-1",
                ticket_identifier="TEAM-1",
                repo_url="https://x",
                workspace_path=str(orchestrator._workspace / "TEAM-1" / "repo"),
                branch="main",
                status=TicketStatus.needs_input,
                session_id="ses-abc",
                last_seen_comment_id="cmt-seen-1",
            )
            orchestrator._state.upsert(ts)
            linear.set_response("list_comments_since", [_make_comment("c1", "Go")])
            with (
                mock.patch(
                    "symphony_linear.orchestrator.load_project_config",
                    return_value=ProjectConfig(),
                ),
                mock.patch(
                    "symphony_linear.orchestrator.run_resume",
                    return_value=("Done!", None),
                ) as launch,
            ):
                orchestrator._resume_pipeline(ts)
        _, kwargs = launch.call_args
        assert kwargs.get("hide_paths") == [
            "/fake/secret",
            str(orchestrator._workspace),
        ]


# ---------------------------------------------------------------------------
# Workspace-root masking (config.yaml / state.json / sibling ticket dirs)
# ---------------------------------------------------------------------------


class TestWorkspaceRootMasking:
    """Every sandbox launch hides the daemon workspace root except the current
    ticket's own dir.  The root holds ``config.yaml`` (live API tokens),
    ``state.json`` and every sibling ticket directory."""

    def _make_orchestrator(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        *,
        qa: bool = False,
        secrets_dir: str | None = None,
    ) -> Orchestrator:
        sandbox: dict[str, Any] = {
            "hide_paths": ["/fake/secret"],
            "extra_rw_paths": [],
        }
        if secrets_dir is not None:
            sandbox["secrets_dir"] = secrets_dir
        overrides: dict[str, Any] = {"sandbox": sandbox}
        if qa:
            overrides["linear"] = {"qa_state": "In Review"}
        config = _make_config(tmp_path, **overrides)
        return Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),  # type: ignore[arg-type]
            workspace=tmp_path / "ws",
        )

    @staticmethod
    def _populate_workspace_root(root: Path) -> None:
        root.mkdir()
        (root / "TEAM-1").mkdir()
        (root / "TEAM-2").mkdir()
        (root / "config.yaml").write_text("api_key: super-secret\n")
        (root / "state.json").write_text('{"secret": true}')
        (root / "stray-file.txt").write_text("not a ticket dir")

    def test_hide_list_masks_the_whole_workspace_root(
        self, tmp_path: Path, state_mgr: StateManager, linear: FakeLinearClient
    ) -> None:
        """The root is one hide path, not one per entry.

        A per-entry mask could not cover a root entry created after launch, and
        a file hidden with ``--ro-bind /dev/null`` became readable again when
        the daemon replaced it with ``os.replace``.  ``run_in_sandbox`` tmpfs-es
        the whole root and binds the current ticket dir back.
        """
        orch = self._make_orchestrator(tmp_path, state_mgr, linear)
        root = orch._workspace
        self._populate_workspace_root(root)

        hide = orch._sandbox_hide_paths_for("TEAM-1")

        # Configured hide paths are preserved first, then the root.
        assert hide == ["/fake/secret", str(root)]
        # Nothing inside the root is masked per entry: the root mask covers it
        # and the current ticket dir is bound back by run_in_sandbox.
        assert str(root / "TEAM-2") not in hide
        assert str(root / "config.yaml") not in hide
        assert str(root / "TEAM-1") not in hide

    def test_hide_list_ignores_identifier_and_root_contents(
        self, tmp_path: Path, state_mgr: StateManager, linear: FakeLinearClient
    ) -> None:
        """The mask no longer depends on the identifier's sanitized dir name or
        on which entries exist yet; the sandbox derives the dir to bind back
        from the mounted checkout instead."""
        orch = self._make_orchestrator(tmp_path, state_mgr, linear)
        root = orch._workspace
        root.mkdir()
        (root / "TEAM_1").mkdir()

        assert orch._sandbox_hide_paths_for("TEAM/1") == [
            "/fake/secret",
            str(root),
        ]
        (root / "TEAM-3").mkdir()
        assert orch._sandbox_hide_paths_for("TEAM-1") == [
            "/fake/secret",
            str(root),
        ]

    def test_root_symlink_to_current_ticket_does_not_create_a_second_mask(
        self, tmp_path: Path, state_mgr: StateManager, linear: FakeLinearClient
    ) -> None:
        """A root-level symlink resolving to the current ticket dir is inside
        the masked root like any other entry; the ticket dir is bound back from
        the root mask, so the symlink never becomes a tmpfs over the repo."""
        orch = self._make_orchestrator(tmp_path, state_mgr, linear)
        root = orch._workspace
        root.mkdir()
        (root / "TEAM-1").mkdir()
        os.symlink("TEAM-1", root / "alias")

        hide = orch._sandbox_hide_paths_for("TEAM-1")

        assert str(root / "alias") not in hide
        assert hide == ["/fake/secret", str(root)]

    def test_root_symlinks_pointing_outside_the_root_are_masked_at_target(
        self, tmp_path: Path, state_mgr: StateManager, linear: FakeLinearClient
    ) -> None:
        """A link inside the root is hidden by the root's tmpfs, but its target
        is not.  The per-entry mask this replaced resolved every entry and so
        covered the target; a whole-root mask hides only the link, so the
        resolved targets are appended explicitly."""
        orch = self._make_orchestrator(tmp_path, state_mgr, linear)
        root = orch._workspace
        root.mkdir()
        (root / "TEAM-1").mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        config = outside / "config.yaml"
        config.write_text("api_key: super-secret\n")
        secrets = outside / "secrets"
        secrets.mkdir()
        os.symlink(config, root / "config.yaml")
        os.symlink(secrets, root / "secrets")

        hide = orch._sandbox_hide_paths_for("TEAM-1")

        assert hide[:2] == ["/fake/secret", str(root)]
        assert set(hide[2:]) == {
            os.path.realpath(config),
            os.path.realpath(secrets),
        }

    @pytest.mark.skipif(
        os.geteuid() == 0, reason="root bypasses directory permission checks"
    )
    def test_unlistable_workspace_root_fails_closed(
        self, tmp_path: Path, state_mgr: StateManager, linear: FakeLinearClient
    ) -> None:
        """The root is listed to find symlinks, so a root the daemon cannot
        read is a launch failure rather than a mask with missing targets."""
        orch = self._make_orchestrator(tmp_path, state_mgr, linear)
        root = orch._workspace
        root.mkdir()
        root.chmod(0o300)
        try:
            with pytest.raises(WorkspaceError):
                orch._sandbox_hide_paths_for("TEAM-1")
        finally:
            root.chmod(0o700)

    def test_custom_secrets_dir_outside_workspace_is_hidden(
        self, tmp_path: Path, state_mgr: StateManager, linear: FakeLinearClient
    ) -> None:
        """A secrets_dir outside the workspace root is masked explicitly; the
        root mask alone would leave it readable by the agent."""
        secrets = tmp_path / "custom-secrets"
        secrets.mkdir()
        orch = self._make_orchestrator(
            tmp_path, state_mgr, linear, secrets_dir=str(secrets)
        )
        root = orch._workspace
        self._populate_workspace_root(root)

        hide = orch._sandbox_hide_paths_for("TEAM-1")

        assert hide == ["/fake/secret", str(root), str(secrets)]

    def test_default_secrets_dir_adds_nothing_extra(
        self, tmp_path: Path, state_mgr: StateManager, linear: FakeLinearClient
    ) -> None:
        """With no custom secrets_dir, <workspace>/secrets is masked by the
        root mask and not appended a second time."""
        orch = self._make_orchestrator(tmp_path, state_mgr, linear)
        root = orch._workspace
        self._populate_workspace_root(root)
        (root / "secrets").mkdir()

        hide = orch._sandbox_hide_paths_for("TEAM-1")

        assert hide == ["/fake/secret", str(root)]
        assert str(root / "secrets") not in hide

    def test_secrets_dir_ancestor_of_ticket_dir_fails_closed(
        self, tmp_path: Path, state_mgr: StateManager, linear: FakeLinearClient
    ) -> None:
        """A secrets_dir containing the mounted ticket dir cannot be masked
        without wiping the ticket's own checkout.  Silently skipping the mask
        would expose every repo's secrets, so the launch must fail closed."""
        orch = self._make_orchestrator(
            tmp_path, state_mgr, linear, secrets_dir=str(tmp_path / "ws")
        )
        root = orch._workspace
        self._populate_workspace_root(root)

        with pytest.raises(WorkspaceError):
            orch._sandbox_hide_paths_for("TEAM-1")

    def test_secrets_dir_equal_to_ticket_dir_fails_closed(
        self, tmp_path: Path, state_mgr: StateManager, linear: FakeLinearClient
    ) -> None:
        """The secrets_dir may resolve to the mounted ticket dir exactly."""
        root = tmp_path / "ws"
        orch = self._make_orchestrator(
            tmp_path, state_mgr, linear, secrets_dir=str(root / "TEAM-1")
        )
        self._populate_workspace_root(root)

        with pytest.raises(WorkspaceError):
            orch._sandbox_hide_paths_for("TEAM-1")

    @pytest.mark.parametrize("launch_point", ["initial", "resume", "serve"])
    def test_root_masked_at_every_launch_point(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        launch_point: Literal["initial", "resume", "serve"],
    ) -> None:
        """Every sandbox launch masks the whole workspace root."""
        orch = self._make_orchestrator(
            tmp_path, state_mgr, linear, qa=launch_point == "serve"
        )
        root = orch._workspace
        root.mkdir()
        (root / "TEAM-2").mkdir()
        (root / "config.yaml").write_text("api_key: super-secret\n")
        if launch_point == "resume":
            (root / "TEAM-1").mkdir()
            (root / "state.json").write_text('{"secret": true}')

        if launch_point == "serve":
            _add_ticket_state(orch, workspace_path=str(root / "TEAM-1" / "repo"))
            issue = _make_qa_issue()
            with mock.patch(
                "symphony_linear.orchestrator.start_serve",
                return_value=_make_fake_proc(returncode=None),
            ) as m_serve:
                orch._reconcile_serve([issue], {issue.id: issue})
            m_serve.assert_called_once()
            _, kwargs = m_serve.call_args
            hide = kwargs["hide_paths"]
        elif launch_point == "resume":
            ts = TicketState(
                ticket_id="ticket-1",
                ticket_identifier="TEAM-1",
                repo_url="https://x",
                workspace_path=str(root / "TEAM-1"),
                branch="main",
                status=TicketStatus.needs_input,
                session_id="ses-abc",
                last_seen_comment_id="cmt-seen-1",
            )
            orch._state.upsert(ts)
            linear.set_response("list_comments_since", [_make_comment("c1", "Go")])
            with (
                mock.patch(
                    "symphony_linear.orchestrator.load_project_config",
                    return_value=ProjectConfig(),
                ),
                mock.patch(
                    "symphony_linear.orchestrator.run_resume",
                    return_value=("Done!", None),
                ) as m_resume,
            ):
                orch._resume_pipeline(ts)
            _, kwargs = m_resume.call_args
            hide = kwargs["hide_paths"]
        else:
            linear.set_response(
                "get_project",
                Project(
                    id="proj-1",
                    name="Test",
                    links=[
                        ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                    ],
                ),
            )
            linear.set_response("get_issue", _make_issue(description="Fix"))
            with (
                mock.patch(
                    "symphony_linear.orchestrator.clone_workspace",
                    return_value="/tmp/ws/TEAM-1",
                ),
                mock.patch(
                    "symphony_linear.orchestrator.finalize_workspace",
                ) as m_finalize,
                mock.patch(
                    "symphony_linear.orchestrator.load_project_config",
                    return_value=ProjectConfig(),
                ),
                mock.patch(
                    "symphony_linear.orchestrator.run_initial",
                    return_value=("ses", "msg", None),
                ) as m_initial,
            ):
                orch._new_ticket_pipeline(_make_issue())
            hide = m_finalize.call_args.kwargs["sandbox_hide_paths"]
            initial_hide = m_initial.call_args.kwargs["hide_paths"]
            # The setup sandbox and the agent turn get the same mask, which
            # includes the configured hide paths and the whole workspace root.
            assert initial_hide == hide

        assert hide == ["/fake/secret", str(root)]

    def test_start_serve_masks_the_root_for_a_renamed_checkout(
        self, tmp_path: Path, state_mgr: StateManager, linear: FakeLinearClient
    ) -> None:
        """An old-format state entry is handled by the same root mask when the
        tracker now reports a new-format identifier: the sandbox derives the
        directory to bind back from the mounted checkout, not from the
        identifier, so no per-entry exclusion is needed."""
        orch = self._make_orchestrator(tmp_path, state_mgr, linear, qa=True)
        root = orch._workspace
        root.mkdir()
        old_ticket_dir = root / "my-org-my-repo-42"
        (old_ticket_dir / "repo").mkdir(parents=True)
        (root / "other-ticket").mkdir()
        (root / "config.yaml").write_text("api_key: super-secret\n")

        # State entry persisted under the pre-change identifier and checkout.
        _add_ticket_state(
            orch,
            ticket_id="ticket-1",
            identifier="my-org-my-repo-42",
            workspace_path=str(old_ticket_dir / "repo"),
        )

        # Trackers now report the new, hashed identifier for the same ticket.
        issue = _make_qa_issue(identifier="my-org-my-repo-42-bcc89b7f")
        fake_proc = _make_fake_proc(returncode=None)

        with mock.patch(
            "symphony_linear.orchestrator.start_serve", return_value=fake_proc
        ) as m_serve:
            orch._reconcile_serve([issue], {issue.id: issue})

        m_serve.assert_called_once()
        _, kwargs = m_serve.call_args
        # The whole root is masked, whichever directory name the checkout uses;
        # the sandbox binds the mounted ticket dir back out of that mask.
        assert kwargs["hide_paths"] == ["/fake/secret", str(root)]


def _workspace_base_outside_tmp() -> Path:
    """Return a writable directory that is not under ``/tmp``.

    ``run_in_sandbox`` replaces ``/tmp`` with the ticket's private tmp dir, so
    anything under the host ``/tmp`` is invisible inside the sandbox whether or
    not it is masked.  A test workspace there cannot prove the mask works.
    """
    for base in (Path(__file__).resolve().parent.parent, Path.home()):
        resolved = base.resolve()
        text = str(resolved)
        if text == "/tmp" or text.startswith("/tmp/"):
            continue
        if os.access(resolved, os.W_OK):
            return resolved
    return pytest.skip("no writable directory outside /tmp for sandbox masking test")


@pytest.mark.integration
class TestWorkspaceRootMaskingIntegration:
    """Run real bwrap with the orchestrator-computed hide list.

    A positive control (no workspace-root masking) first proves the secrets are
    genuinely readable through the sandbox; the masked run then proves they are
    gone while the current ticket's own repo/tmp/attachments/mounts survive.
    """

    def _run_probe(
        self,
        *,
        root: Path,
        ticket: Path,
        repo: Path,
        sibling: Path,
        hide_paths: list[str],
    ) -> str:
        script = (
            f'echo "CONFIG=[$(cat "{root}/config.yaml" 2>/dev/null)]"; '
            f'echo "SIBLING=[$(cat "{sibling}/repo/secret.txt" 2>/dev/null)]"; '
            f'echo "ROOTLS=[$(ls -A "{root}" 2>/dev/null | tr "\\n" ",")]"; '
            f'echo "REPO=[$(cat "{repo}/repo-marker.txt" 2>/dev/null)]"; '
            f'echo "TMP=[$(cat /tmp/tmp-marker.txt 2>/dev/null)]"; '
            f'echo "ATT=[$(cat /tmp/symphony-attachments/att-marker.txt 2>/dev/null)]"; '
            f'echo "MOUNTS=[$(cat "{ticket}/mounts/mount-marker.txt" 2>/dev/null)]"; '
            f'echo "REPO_WRITE=$(touch "{repo}/wrote-inside.txt" 2>/dev/null '
            f'&& echo ok || echo no)"; '
            # The ticket dir itself is bound back read-only, so nothing outside
            # repo/ and the /tmp mount (which is <ticket>/tmp on the host) is
            # writable.
            f'echo "TICKET_WRITE=$(touch "{ticket}/wrote-outside-repo.txt" '
            f'2>/dev/null && echo ok || echo no)"'
        )
        proc = run_in_sandbox(
            cmd=["bash", "-c", script],
            workspace_path=str(repo),
            tmp_path=str(ticket / "tmp"),
            attachments_path=str(ticket / "attachments"),
            hide_paths=hide_paths,
            env={"HOME": str(Path.home())},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        stdout, stderr = proc.communicate(timeout=60)
        assert proc.returncode == 0, (
            f"Sandbox failed with exit code {proc.returncode}\n"
            f"stderr:\n{stderr.decode(errors='replace')}"
        )
        return stdout.decode(errors="replace")

    def test_workspace_root_masked_in_real_sandbox(self, tmp_path: Path) -> None:
        if shutil.which("bwrap") is None:
            pytest.skip("bwrap not available")

        # The workspace must live outside /tmp (see _workspace_base_outside_tmp).
        with tempfile.TemporaryDirectory(
            prefix=".symphony-mask-", dir=str(_workspace_base_outside_tmp())
        ) as tmp:
            root = Path(tmp) / "workspaces"
            ticket = root / "TEAM-1"
            repo = ticket / "repo"
            sibling = root / "TEAM-2"
            # Production layout: repo/, tmp/, attachments/ and mounts/ are
            # siblings under the ticket dir.
            for path in (
                repo,
                ticket / "tmp",
                ticket / "attachments",
                ticket / "mounts",
                sibling / "repo",
            ):
                path.mkdir(parents=True)
            (repo / "repo-marker.txt").write_text("repo-visible")
            (ticket / "tmp" / "tmp-marker.txt").write_text("tmp-visible")
            (ticket / "attachments" / "att-marker.txt").write_text("att-visible")
            (ticket / "mounts" / "mount-marker.txt").write_text("mount-visible")
            (sibling / "repo" / "secret.txt").write_text("sibling-secret")
            (root / "config.yaml").write_text("api_key: super-secret\n")
            (root / "state.json").write_text('{"secret": true}')
            # A root-level symlink resolving to the current ticket dir: the
            # masking must not resolve it into a tmpfs over TEAM-1 itself.
            os.symlink("TEAM-1", root / "alias")

            config = _make_config(
                tmp_path, sandbox={"hide_paths": [], "extra_rw_paths": []}
            )
            state = StateManager(tmp_path / "state.json")
            state.load()
            orch = Orchestrator(
                config=config,
                state=state,
                tracker=LinearTracker(  # type: ignore[arg-type]
                    linear=FakeLinearClient(), config=config.linear
                ),
                workspace=root,
            )

            # Positive control: with no workspace-root mask the secrets ARE
            # readable, so the exposed layout is real and the mask is what
            # removes it.
            control = self._run_probe(
                root=root, ticket=ticket, repo=repo, sibling=sibling, hide_paths=[]
            )
            assert "CONFIG=[api_key: super-secret]" in control, control
            assert "SIBLING=[sibling-secret]" in control, control
            assert "REPO=[repo-visible]" in control, control
            assert "TMP=[tmp-visible]" in control, control
            assert "ATT=[att-visible]" in control, control
            assert "MOUNTS=[mount-visible]" in control, control
            assert "REPO_WRITE=ok" in control, control

            masked = self._run_probe(
                root=root,
                ticket=ticket,
                repo=repo,
                sibling=sibling,
                hide_paths=orch._sandbox_hide_paths_for("TEAM-1"),
            )
            # The whole root is one tmpfs, so config.yaml, state.json, the
            # sibling ticket dir and the root-level alias are simply absent.
            assert "CONFIG=[]" in masked, masked
            assert "SIBLING=[]" in masked, masked
            assert "ROOTLS=[TEAM-1,]" in masked, masked
            assert "super-secret" not in masked, masked
            assert "sibling-secret" not in masked, masked
            # The current ticket's own dir is unaffected: repo (and repo write),
            # tmp, attachments and mounts all stay reachable.  The ticket dir
            # itself is read-only, so only repo/ and the /tmp mount accept writes.
            assert "REPO=[repo-visible]" in masked, masked
            assert "TMP=[tmp-visible]" in masked, masked
            assert "ATT=[att-visible]" in masked, masked
            assert "MOUNTS=[mount-visible]" in masked, masked
            assert "REPO_WRITE=ok" in masked, masked
            assert "TICKET_WRITE=no" in masked, masked

    def test_root_entries_created_or_replaced_after_launch_stay_hidden(
        self, tmp_path: Path
    ) -> None:
        """The exposure this layout exists for: the sandbox is started first,
        then the host creates a root entry and atomically replaces config.yaml
        (as the settings page does) while the turn is running.  A per-entry
        mask became readable again in both cases; a tmpfs over the root cannot.
        """
        if shutil.which("bwrap") is None:
            pytest.skip("bwrap not available")

        with tempfile.TemporaryDirectory(
            prefix=".symphony-mask-", dir=str(_workspace_base_outside_tmp())
        ) as tmp:
            root = Path(tmp) / "workspaces"
            ticket = root / "TEAM-1"
            repo = ticket / "repo"
            for path in (repo, ticket / "tmp"):
                path.mkdir(parents=True)
            (root / "config.yaml").write_text("api_key: old-secret\n")
            (root / "state.json").write_text('{"secret": true}')

            config = _make_config(
                tmp_path, sandbox={"hide_paths": [], "extra_rw_paths": []}
            )
            state = StateManager(tmp_path / "state.json")
            state.load()
            orch = Orchestrator(
                config=config,
                state=state,
                tracker=LinearTracker(  # type: ignore[arg-type]
                    linear=FakeLinearClient(), config=config.linear
                ),
                workspace=root,
            )

            # <ticket>/tmp is /tmp inside the sandbox, so these are the handshake
            # files: the sandbox signals it has started and waits for the host
            # to finish mutating the root.
            launched = ticket / "tmp" / "launched"
            go = ticket / "tmp" / "go"
            script = (
                "touch /tmp/launched; "
                "while [ ! -f /tmp/go ]; do sleep 0.05; done; "
                f'echo "CONFIG=[$(cat "{root}/config.yaml" 2>/dev/null)]"; '
                f'echo "STATE=[$(cat "{root}/state.json" 2>/dev/null)]"; '
                f'echo "NEW=[$(cat "{root}/new-file.txt" 2>/dev/null)]"; '
                f'echo "ROOTLS=[$(ls -A "{root}" 2>/dev/null | tr "\\n" ",")]"; '
                f'echo "REPO=[$(cat "{repo}/repo-marker.txt" 2>/dev/null)]"; '
                f'echo "REPO_WRITE=$(touch "{repo}/wrote-inside.txt" 2>/dev/null '
                f'&& echo ok || echo no)"'
            )
            (repo / "repo-marker.txt").write_text("repo-visible")

            proc = run_in_sandbox(
                cmd=["bash", "-c", script],
                workspace_path=str(repo),
                tmp_path=str(ticket / "tmp"),
                hide_paths=orch._sandbox_hide_paths_for("TEAM-1"),
                env={"HOME": str(Path.home())},
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            deadline = time.monotonic() + 60
            while not launched.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert launched.exists(), "sandbox never signalled it had started"

            # Mutate the host root exactly as the settings page does: atomic
            # replacement of config.yaml, plus a brand-new entry.
            replacement = root / ".config.yaml.new"
            replacement.write_text("api_key: new-secret\n")
            os.replace(replacement, root / "config.yaml")
            (root / "new-file.txt").write_text("brand-new-secret")
            go.write_text("go")

            stdout, stderr = proc.communicate(timeout=120)
            output = stdout.decode(errors="replace")
            assert proc.returncode == 0, (
                f"Sandbox failed with exit code {proc.returncode}\n"
                f"stderr:\n{stderr.decode(errors='replace')}"
            )
            assert "CONFIG=[]" in output, output
            assert "STATE=[]" in output, output
            assert "NEW=[]" in output, output
            assert "ROOTLS=[TEAM-1,]" in output, output
            assert "new-secret" not in output, output
            assert "brand-new-secret" not in output, output
            assert "REPO=[repo-visible]" in output, output
            assert "REPO_WRITE=ok" in output, output

    def test_symlinked_config_outside_the_root_is_masked_at_its_target(
        self, tmp_path: Path
    ) -> None:
        """A root-level symlink is hidden by the root tmpfs, its target is not.

        This is the case the per-entry mask covered and the whole-root mask
        does not: ``config.yaml`` linked out of the root would stay readable at
        the target's own path, so ``_sandbox_hide_paths_for`` appends resolved
        targets and this proves the sandbox honours them.
        """
        if shutil.which("bwrap") is None:
            pytest.skip("bwrap not available")

        with tempfile.TemporaryDirectory(
            prefix=".symphony-mask-", dir=str(_workspace_base_outside_tmp())
        ) as tmp:
            root = Path(tmp) / "workspaces"
            ticket = root / "TEAM-1"
            repo = ticket / "repo"
            outside = Path(tmp) / "outside"
            for path in (repo, ticket / "tmp", outside):
                path.mkdir(parents=True)
            target = outside / "config.yaml"
            target.write_text("api_key: symlink-secret\n")
            os.symlink(target, root / "config.yaml")

            config = _make_config(
                tmp_path, sandbox={"hide_paths": [], "extra_rw_paths": []}
            )
            state = StateManager(tmp_path / "state.json")
            state.load()
            orch = Orchestrator(
                config=config,
                state=state,
                tracker=LinearTracker(  # type: ignore[arg-type]
                    linear=FakeLinearClient(), config=config.linear
                ),
                workspace=root,
            )
            script = (
                f'echo "LINK=[$(cat "{root}/config.yaml" 2>/dev/null)]"; '
                f'echo "TARGET=[$(cat "{target}" 2>/dev/null)]"; '
                f'echo "REPO=[$(cat "{repo}/repo-marker.txt" 2>/dev/null)]"'
            )
            (repo / "repo-marker.txt").write_text("repo-visible")

            def probe(hide_paths: list[str]) -> str:
                proc = run_in_sandbox(
                    cmd=["bash", "-c", script],
                    workspace_path=str(repo),
                    tmp_path=str(ticket / "tmp"),
                    hide_paths=hide_paths,
                    env={"HOME": str(Path.home())},
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                stdout, stderr = proc.communicate(timeout=60)
                assert proc.returncode == 0, (
                    f"Sandbox failed with exit code {proc.returncode}\n"
                    f"stderr:\n{stderr.decode(errors='replace')}"
                )
                return stdout.decode(errors="replace")

            control = probe([])
            assert "LINK=[api_key: symlink-secret]" in control, control
            assert "TARGET=[api_key: symlink-secret]" in control, control

            masked = probe(orch._sandbox_hide_paths_for("TEAM-1"))
            assert "LINK=[]" in masked, masked
            assert "TARGET=[]" in masked, masked
            assert "symlink-secret" not in masked, masked
            assert "REPO=[repo-visible]" in masked, masked


# ---------------------------------------------------------------------------
# Extra RW paths (mirrors HidePaths but for extra_rw_paths)
# ---------------------------------------------------------------------------


class TestExtraRWPaths:
    @pytest.mark.parametrize("pipeline", ["initial", "resume"])
    def test_extra_rw_paths_passed_to_launches(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        pipeline: Literal["initial", "resume"],
    ) -> None:
        if pipeline == "initial":
            linear.set_response(
                "get_project",
                Project(
                    id="proj-1",
                    name="Test",
                    links=[
                        ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                    ],
                ),
            )
            linear.set_response("get_issue", _make_issue(description="Fix"))
            with (
                mock.patch(
                    "symphony_linear.orchestrator.clone_workspace",
                    return_value="/tmp/ws/TEAM-1",
                ),
                mock.patch(
                    "symphony_linear.orchestrator.finalize_workspace",
                ) as m_finalize,
                mock.patch(
                    "symphony_linear.orchestrator.load_project_config",
                    return_value=ProjectConfig(),
                ),
                mock.patch(
                    "symphony_linear.orchestrator.run_initial",
                    return_value=("ses", "msg", None),
                ) as m_initial,
            ):
                orchestrator._new_ticket_pipeline(_make_issue())
            assert m_finalize.call_args.kwargs.get("sandbox_extra_rw_paths") == [
                "/fake/rw"
            ]
            kwargs = m_initial.call_args.kwargs
        else:
            ts = TicketState(
                ticket_id="ticket-1",
                ticket_identifier="TEAM-1",
                repo_url="https://x",
                workspace_path="/tmp/x",
                branch="main",
                status=TicketStatus.needs_input,
                session_id="ses-abc",
                last_seen_comment_id="cmt-seen-1",
            )
            orchestrator._state.upsert(ts)
            linear.set_response("list_comments_since", [_make_comment("c1", "Go")])
            with (
                mock.patch(
                    "symphony_linear.orchestrator.load_project_config",
                    return_value=ProjectConfig(),
                ),
                mock.patch(
                    "symphony_linear.orchestrator.run_resume",
                    return_value=("Done!", None),
                ) as m_resume,
            ):
                orchestrator._resume_pipeline(ts)
            kwargs = m_resume.call_args.kwargs
        assert kwargs.get("extra_rw_paths") == ["/fake/rw"]


# ---------------------------------------------------------------------------
# Dir map (mirrors ExtraRWPaths: resolved pairs reach every sandbox entry point)
# ---------------------------------------------------------------------------


class TestDirMapPlumbing:
    """sandbox.dir_map is resolved once per pipeline via ensure_dir_map and the
    resulting (host_source, sandbox_dest) pairs reach setup, serve, the initial
    turn, and resume turns."""

    PAIRS: list[tuple[str, str]] = [("/host/src/npm", "/sandbox/dest/npm")]

    def _make_orchestrator(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        *,
        qa: bool = False,
    ) -> Orchestrator:
        overrides: dict[str, Any] = {"sandbox": {"dir_map": {"~/fake/dest": "npm"}}}
        if qa:
            overrides["linear"] = {"qa_state": "In Review"}
        config = _make_config(tmp_path, **overrides)
        return Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),  # type: ignore[arg-type]
            workspace=tmp_path / "ws",
        )

    @pytest.mark.parametrize("launch_point", ["initial", "resume", "serve"])
    def test_dir_map_passed_to_every_launch(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        launch_point: Literal["initial", "resume", "serve"],
    ) -> None:
        orch = self._make_orchestrator(
            tmp_path, state_mgr, linear, qa=launch_point == "serve"
        )
        if launch_point == "serve":
            _add_ticket_state(orch)
            issue = _make_qa_issue()
            with (
                mock.patch(
                    "symphony_linear.orchestrator.ensure_dir_map",
                    return_value=self.PAIRS,
                ) as m_ensure,
                mock.patch(
                    "symphony_linear.orchestrator.start_serve",
                    return_value=_make_fake_proc(returncode=None),
                ) as m_serve,
            ):
                orch._reconcile_serve([issue], {issue.id: issue})
            m_serve.assert_called_once()
            kwargs = m_serve.call_args.kwargs
        elif launch_point == "resume":
            ts = TicketState(
                ticket_id="ticket-1",
                ticket_identifier="TEAM-1",
                repo_url="https://x",
                workspace_path="/tmp/x",
                branch="main",
                status=TicketStatus.needs_input,
                session_id="ses-abc",
                last_seen_comment_id="cmt-seen-1",
            )
            orch._state.upsert(ts)
            linear.set_response("list_comments_since", [_make_comment("c1", "Go")])
            with (
                mock.patch(
                    "symphony_linear.orchestrator.load_project_config",
                    return_value=ProjectConfig(),
                ),
                mock.patch(
                    "symphony_linear.orchestrator.ensure_dir_map",
                    return_value=self.PAIRS,
                ) as m_ensure,
                mock.patch(
                    "symphony_linear.orchestrator.run_resume",
                    return_value=("Done!", None),
                ) as m_resume,
            ):
                orch._resume_pipeline(ts)
            kwargs = m_resume.call_args.kwargs
        else:
            linear.set_response(
                "get_project",
                Project(
                    id="proj-1",
                    name="Test",
                    links=[
                        ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                    ],
                ),
            )
            linear.set_response("get_issue", _make_issue(description="Fix"))
            with (
                mock.patch(
                    "symphony_linear.orchestrator.clone_workspace",
                    return_value="/tmp/ws/TEAM-1",
                ),
                mock.patch(
                    "symphony_linear.orchestrator.ensure_dir_map",
                    return_value=self.PAIRS,
                ) as m_ensure,
                mock.patch(
                    "symphony_linear.orchestrator.finalize_workspace",
                ) as m_finalize,
                mock.patch(
                    "symphony_linear.orchestrator.load_project_config",
                    return_value=ProjectConfig(),
                ),
                mock.patch(
                    "symphony_linear.orchestrator.run_initial",
                    return_value=("ses", "msg", None),
                ) as m_initial,
            ):
                orch._new_ticket_pipeline(_make_issue())
            assert m_finalize.call_args.kwargs.get("sandbox_dir_map") == self.PAIRS
            kwargs = m_initial.call_args.kwargs
        assert kwargs.get("dir_map") == self.PAIRS
        assert m_ensure.call_args.args[0] == orch._config.sandbox.dir_map


# ---------------------------------------------------------------------------
# Per-repo secrets file (mirrors DirMapPlumbing: reaches every launch point)
# ---------------------------------------------------------------------------


class TestSecretsPlumbing:
    """sandbox.secrets_dir drives workspace.ensure_secrets_file, and the path
    it installs reaches setup, serve, the initial turn, and resume turns."""

    SECRETS = "/ws/TEAM-1/secrets.env"

    def _make_orchestrator(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        *,
        qa: bool = False,
    ) -> Orchestrator:
        overrides: dict[str, Any] = {
            "sandbox": {"secrets_dir": "/host/secrets"},
        }
        if qa:
            overrides["linear"] = {"qa_state": "In Review"}
        config = _make_config(tmp_path, **overrides)
        return Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),  # type: ignore[arg-type]
            workspace=tmp_path / "ws",
        )

    def _set_repo_link(self, linear: FakeLinearClient) -> None:
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )

    @pytest.mark.parametrize("launch_point", ["initial", "resume", "serve"])
    def test_secrets_file_passed_to_every_launch(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        launch_point: Literal["initial", "resume", "serve"],
    ) -> None:
        orch = self._make_orchestrator(
            tmp_path, state_mgr, linear, qa=launch_point == "serve"
        )
        if launch_point == "serve":
            _add_ticket_state(orch)
            issue = _make_qa_issue()
            with (
                mock.patch(
                    "symphony_linear.orchestrator.ensure_secrets_file",
                    return_value=self.SECRETS,
                ) as m_secrets,
                mock.patch(
                    "symphony_linear.orchestrator.start_serve",
                    return_value=_make_fake_proc(returncode=None),
                ) as m_serve,
            ):
                orch._reconcile_serve([issue], {issue.id: issue})
            m_serve.assert_called_once()
            kwargs = m_serve.call_args.kwargs
        elif launch_point == "resume":
            ts = TicketState(
                ticket_id="ticket-1",
                ticket_identifier="TEAM-1",
                repo_url="https://github.com/org/repo.git",
                workspace_path="/tmp/x",
                branch="main",
                status=TicketStatus.needs_input,
                session_id="ses-abc",
                last_seen_comment_id="cmt-seen-1",
            )
            orch._state.upsert(ts)
            linear.set_response("list_comments_since", [_make_comment("c1", "Go")])
            with (
                mock.patch(
                    "symphony_linear.orchestrator.load_project_config",
                    return_value=ProjectConfig(),
                ),
                mock.patch(
                    "symphony_linear.orchestrator.ensure_secrets_file",
                    return_value=self.SECRETS,
                ) as m_secrets,
                mock.patch(
                    "symphony_linear.orchestrator.run_resume",
                    return_value=("Done!", None),
                ) as m_resume,
            ):
                orch._resume_pipeline(ts)
            kwargs = m_resume.call_args.kwargs
        else:
            self._set_repo_link(linear)
            linear.set_response("get_issue", _make_issue(description="Fix"))
            with (
                mock.patch(
                    "symphony_linear.orchestrator.clone_workspace",
                    return_value="/tmp/ws/TEAM-1",
                ),
                mock.patch(
                    "symphony_linear.orchestrator.ensure_secrets_file",
                    return_value=self.SECRETS,
                ) as m_secrets,
                mock.patch(
                    "symphony_linear.orchestrator.finalize_workspace"
                ) as m_finalize,
                mock.patch(
                    "symphony_linear.orchestrator.load_project_config",
                    return_value=ProjectConfig(),
                ),
                mock.patch(
                    "symphony_linear.orchestrator.run_initial",
                    return_value=("ses", "msg", None),
                ) as m_initial,
            ):
                orch._new_ticket_pipeline(_make_issue())
            assert m_finalize.call_args.kwargs.get("sandbox_secrets_file") == (
                self.SECRETS
            )
            kwargs = m_initial.call_args.kwargs
        assert kwargs.get("secrets_file") == self.SECRETS
        assert m_secrets.call_args.args[3] == "/host/secrets"

    @pytest.mark.parametrize("launch_point", ["initial", "resume", "serve"])
    def test_secrets_error_reports_failure(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        launch_point: Literal["initial", "resume", "serve"],
    ) -> None:
        """A SecretsError on any launch is reported, not merely logged."""
        orch = self._make_orchestrator(
            tmp_path, state_mgr, linear, qa=launch_point == "serve"
        )
        error = SecretsError("traversal refused")
        if launch_point == "serve":
            _add_ticket_state(orch)
            issue = _make_qa_issue()
            with (
                mock.patch(
                    "symphony_linear.orchestrator.ensure_secrets_file",
                    side_effect=error,
                ),
                mock.patch("symphony_linear.orchestrator.start_serve") as m_start,
            ):
                orch._reconcile_serve([issue], {issue.id: issue})
            m_start.assert_not_called()
            assert (issue.id, "Needs Input") in linear.calls.get(
                "transition_to_state", []
            )
        elif launch_point == "resume":
            ts = TicketState(
                ticket_id="ticket-1",
                ticket_identifier="TEAM-1",
                repo_url="https://github.com/org/repo.git",
                workspace_path="/tmp/x",
                branch="main",
                status=TicketStatus.needs_input,
                session_id="ses-abc",
                last_seen_comment_id="cmt-seen-1",
            )
            orch._state.upsert(ts)
            linear.set_response("list_comments_since", [_make_comment("c1", "Go")])
            with (
                mock.patch(
                    "symphony_linear.orchestrator.ensure_secrets_file",
                    side_effect=error,
                ),
                mock.patch(
                    "symphony_linear.orchestrator.run_resume",
                    return_value=("Done!", None),
                ) as m_resume,
            ):
                orch._resume_pipeline(ts)
            m_resume.assert_not_called()
            assert ("ticket-1", "Needs Input") in linear.calls.get(
                "transition_to_state", []
            )
            saved = orch._state.get("ticket-1")
            assert saved is not None
            assert saved.status == TicketStatus.failed
        else:
            self._set_repo_link(linear)
            linear.set_response("get_issue", _make_issue(description="Fix"))
            with (
                mock.patch(
                    "symphony_linear.orchestrator.clone_workspace",
                    return_value="/tmp/ws/TEAM-1",
                ),
                mock.patch(
                    "symphony_linear.orchestrator.ensure_secrets_file",
                    side_effect=[self.SECRETS, error],
                ),
                mock.patch("symphony_linear.orchestrator.finalize_workspace"),
                mock.patch(
                    "symphony_linear.orchestrator.load_project_config",
                    return_value=ProjectConfig(),
                ),
                mock.patch(
                    "symphony_linear.orchestrator.run_initial",
                    return_value=("ses", "msg", None),
                ) as m_initial,
            ):
                orch._new_ticket_pipeline(_make_issue())
            m_initial.assert_not_called()
            assert ("ticket-1", "Needs Input") in linear.calls.get(
                "transition_to_state", []
            )
            saved = orch._state.get("ticket-1")
            assert saved is not None
            assert saved.status == TicketStatus.failed
            assert saved.setup_error is not None
        bodies = [c[1] for c in linear.calls.get("post_comment", [])]
        assert any("traversal refused" in b for b in bodies)


# ---------------------------------------------------------------------------
# dir_map config-exposure warning
# ---------------------------------------------------------------------------


class TestDirMapConfigExposureWarning:
    """Startup warns — but does not block — when an absolute dir_map source
    contains the workspace root, re-exposing config.yaml inside the sandbox."""

    def _make_orchestrator(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        dir_map: dict[str, str] | None,
        *,
        workspace: Path | None = None,
    ) -> Orchestrator:
        overrides: dict[str, Any] = (
            {"sandbox": {"dir_map": dir_map}} if dir_map is not None else {}
        )
        config = _make_config(tmp_path, **overrides)
        return Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),  # type: ignore[arg-type]
            workspace=workspace if workspace is not None else tmp_path / "ws",
        )

    @pytest.mark.parametrize(
        ("case", "source_is_workspace"),
        [("workspace-root", True), ("ancestor", False)],
        ids=["workspace-root", "ancestor"],
    )
    def test_covering_source_warns(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        caplog: pytest.LogCaptureFixture,
        case: str,
        source_is_workspace: bool,
    ) -> None:
        if source_is_workspace:
            workspace = tmp_path / "ws"
            workspace.mkdir()
            source = workspace
        else:
            # The operator maps their home directory, which contains the workspace.
            source = tmp_path / "home"
            workspace = source / "user" / "ws"
            workspace.mkdir(parents=True)
        orch = self._make_orchestrator(
            tmp_path,
            state_mgr,
            linear,
            {f"/sandbox/{case}": str(source)},
            workspace=workspace,
        )

        with caplog.at_level(logging.WARNING, logger="symphony_linear.orchestrator"):
            orch._warn_if_dir_map_exposes_config()

        assert str(source) in caplog.text
        assert "readable inside the sandbox" in caplog.text

    @pytest.mark.parametrize(
        "case", ["unrelated", "inside-workspace", "relative"], ids=lambda case: case
    )
    def test_non_covering_source_does_not_warn(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        caplog: pytest.LogCaptureFixture,
        case: str,
    ) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        if case == "unrelated":
            other = tmp_path / "other"
            other.mkdir()
            dir_map = {"/sandbox/other": str(other)}
        elif case == "inside-workspace":
            inside = workspace / "sub"
            inside.mkdir()
            dir_map = {"/sandbox/sub": str(inside)}
        else:
            dir_map = {"/sandbox/npm": "npm"}
        orch = self._make_orchestrator(
            tmp_path, state_mgr, linear, dir_map, workspace=workspace
        )

        with caplog.at_level(logging.WARNING, logger="symphony_linear.orchestrator"):
            orch._warn_if_dir_map_exposes_config()

        assert caplog.text == ""

    def test_run_warns_once_at_startup(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """run() emits the warning once, before recovery, and exits cleanly."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        orch = self._make_orchestrator(
            tmp_path,
            state_mgr,
            linear,
            {"/sandbox/root": str(workspace)},
            workspace=workspace,
        )
        orch._install_signal_handlers = lambda: None  # type: ignore[method-assign]
        # Force the poll loop to exit immediately after startup.
        orch._recover_state = lambda: orch._shutdown.set()  # type: ignore[method-assign]

        with caplog.at_level(logging.WARNING, logger="symphony_linear.orchestrator"):
            orch.run()

        warnings = [
            r.getMessage()
            for r in caplog.records
            if "readable inside the sandbox" in r.getMessage()
        ]
        assert len(warnings) == 1


# ---------------------------------------------------------------------------
# Subprocess management
# ---------------------------------------------------------------------------


class TestSubprocessManagement:
    def test_register_and_cancel(self, orchestrator: Orchestrator) -> None:
        proc = subprocess.Popen(["sleep", "60"])
        ok = orchestrator._register_subprocess("ticket-1", proc)
        assert ok
        orchestrator._cancel_ticket("ticket-1")
        assert proc.returncode is not None


# ---------------------------------------------------------------------------
# Concurrency
# ---------------------------------------------------------------------------


class TestConcurrency:
    def test_double_schedule_prevented(self, orchestrator: Orchestrator) -> None:
        def slow() -> None:
            time.sleep(0.5)

        orchestrator._schedule_task("ticket-1", slow)
        orchestrator._schedule_task("ticket-1", slow)
        with orchestrator._task_lock:
            count = sum(1 for tid in orchestrator._active_tasks if tid == "ticket-1")
        assert count == 1


# ---------------------------------------------------------------------------
# Shutdown
# ---------------------------------------------------------------------------


class TestShutdown:
    def test_shutdown_does_not_hang(self, orchestrator: Orchestrator) -> None:
        orchestrator._schedule_task("t-t1", lambda: None)
        time.sleep(0.2)
        start = time.monotonic()
        orchestrator._shutdown_handler()
        assert time.monotonic() - start < 5


# ---------------------------------------------------------------------------
# QA serve reconciliation
# ---------------------------------------------------------------------------


def _make_qa_config(tmp_path: Path, qa_state: str = "In Review") -> AppConfig:
    return _make_config(tmp_path, linear={"qa_state": qa_state})


def _make_qa_issue(
    ticket_id: str = "ticket-1", identifier: str = "TEAM-1", state: str = "In Review"
) -> Issue:
    return _make_issue(
        id=ticket_id, identifier=identifier, state=state, labels=["Agent"]
    )


def _add_ticket_state(
    orchestrator: Orchestrator,
    ticket_id: str = "ticket-1",
    identifier: str = "TEAM-1",
    workspace_path: str = "/tmp/ws/TEAM-1",
    status: TicketStatus = TicketStatus.needs_input,
) -> TicketState:
    ts = TicketState(
        ticket_id=ticket_id,
        ticket_identifier=identifier,
        repo_url="https://github.com/org/repo.git",
        workspace_path=workspace_path,
        branch="feature/test",
        status=status,
        session_id="ses-abc",
        last_seen_comment_id="cmt-seen-1",
    )
    orchestrator._state.upsert(ts)
    return ts


def _make_fake_proc(returncode: int | None = None) -> mock.MagicMock:
    """Create a fake Popen-like object.

    By default (returncode=None) the process appears to be still running:
    wait() raises TimeoutExpired so the watchdog thread treats it as healthy
    and spawns a drainer, and poll() returns None.  Pass an integer returncode
    to simulate early exit: wait() returns immediately and poll() returns the code.
    """
    proc = mock.MagicMock(spec=subprocess.Popen)
    proc.returncode = returncode
    proc.stdout = None
    proc.stderr = None
    if returncode is None:
        # Simulate a long-running process: wait() always times out, poll() → None.
        proc.wait.side_effect = subprocess.TimeoutExpired(cmd="serve", timeout=10)
        proc.poll.return_value = None
    else:
        proc.wait.return_value = returncode
        proc.poll.return_value = returncode
    return proc


def _make_active_serve(
    ticket_id: str = "ticket-1",
    identifier: str = "TEAM-1",
    proc: mock.MagicMock | None = None,
    workspace_path: str = "/nonexistent/ws/TEAM-1/repo",
) -> _ActiveServe:
    """Create an _ActiveServe for tests.

    The workspace path does not exist unless a test passes one that does, so
    the end-of-QA stop is skipped in tests that do not care about it.
    """
    if proc is None:
        proc = _make_fake_proc(returncode=None)
    return _ActiveServe(
        ticket_id=ticket_id,
        ticket_identifier=identifier,
        proc=proc,
        start_monotonic=time.monotonic(),
        workspace_path=workspace_path,
        tmp_path="/nonexistent/ws/TEAM-1/tmp",
        dir_map=[],
        secrets_file=None,
    )


class TestReconcileServe:
    def test_single_ticket_enters_qa_starts_serve(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """Single ticket in QA state → serve started, _active_serve populated."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch)

        issue = _make_qa_issue()
        fake_proc = _make_fake_proc(returncode=None)

        with mock.patch(
            "symphony_linear.orchestrator.start_serve", return_value=fake_proc
        ) as m_serve:
            orch._reconcile_serve([issue], {issue.id: issue})

        m_serve.assert_called_once()
        assert orch._active_serve is not None
        assert orch._active_serve.ticket_id == "ticket-1"
        assert orch._active_serve.proc is fake_proc
        assert not orch._is_cancelled("ticket-1")

    def test_owner_leaves_qa_kills_serve(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """When the active serve owner leaves QA, the serve is killed."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

        fake_proc = _make_fake_proc(returncode=None)
        orch._active_serve = _make_active_serve(proc=fake_proc)

        # No QA tickets this tick — owner left QA.
        orch._reconcile_serve([], {})

        fake_proc.kill.assert_called_once()
        assert orch._active_serve is None

    def test_stop_runs_once_when_the_owner_leaves_qa(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """Leaving QA runs .symphony/stop with the serve's mounts, once.

        The serve exited cleanly, as `docker compose up -d` does: there is no
        process left to kill, and the stop is the only thing that can undo
        what it started.
        """
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        workspace = tmp_path / "ws" / "TEAM-1" / "repo"
        workspace.mkdir(parents=True)
        tmp_dir = workspace.parent / "tmp"
        tmp_dir.mkdir()

        clean_proc = _make_fake_proc(returncode=0)
        av = _make_active_serve(
            proc=clean_proc,
            workspace_path=str(workspace),
        )
        av.daemonised = True
        av.tmp_path = str(tmp_dir)
        av.secrets_file = str(workspace.parent / "secrets.env")
        orch._active_serve = av

        with mock.patch(
            "symphony_linear.orchestrator.run_stop_script", return_value=(0, "")
        ) as m_stop:
            orch._reconcile_serve([], {})
            # A later tick finds no record and must not run the stop again.
            orch._reconcile_serve([], {})

        m_stop.assert_called_once()
        assert m_stop.call_args.kwargs["workspace_path"] == str(workspace)
        assert m_stop.call_args.kwargs["tmp_path"] == str(tmp_dir)
        assert m_stop.call_args.kwargs["secrets_file"] == av.secrets_file
        # The workspace root is masked, as for every sandbox launch.
        assert str(tmp_path / "ws") in m_stop.call_args.kwargs["hide_paths"]
        clean_proc.kill.assert_not_called()
        assert orch._active_serve is None
        assert "post_comment" not in linear.calls

    @pytest.mark.parametrize(
        ("returncode", "outcome"),
        [(3, "rc=3"), (None, "timed out")],
        ids=["nonzero-exit", "timeout"],
    )
    def test_failed_stop_comments_and_leaves_state_alone(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        returncode: int | None,
        outcome: str,
    ) -> None:
        """A stop that fails or hangs is reported on the ticket and changes nothing else."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch)

        def snapshot() -> dict[str, object]:
            entry = state_mgr.get("ticket-1")
            assert entry is not None
            return entry.model_dump()

        before = snapshot()
        workspace = tmp_path / "ws" / "TEAM-1" / "repo"
        workspace.mkdir(parents=True)
        orch._active_serve = _make_active_serve(workspace_path=str(workspace))

        with mock.patch(
            "symphony_linear.orchestrator.run_stop_script",
            return_value=(returncode, "container still in use"),
        ):
            orch._reconcile_serve([], {})

        assert orch._active_serve is None
        assert "transition_to_state" not in linear.calls
        comments = [body for _, body in linear.calls.get("post_comment", [])]
        assert len(comments) == 1
        assert outcome in comments[0]
        assert "container still in use" in comments[0]
        assert snapshot() == before

    def test_dead_proc_posts_comment_and_no_reserve_this_tick(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """Fix 5: dead proc → comment posted, ticket transitioned to needs_input,
        pruned from qa_tickets so no re-serve happens this tick."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch)

        # Simulate a serve that died after the watchdog window: returncode is
        # set, poll() returns non-None, and the watchdog has finished.
        dead_proc = _make_fake_proc(returncode=1)
        dead_proc.poll.return_value = 1
        av = _make_active_serve(proc=dead_proc)
        av.watchdog_done.set()
        orch._active_serve = av

        issue = _make_qa_issue()
        with mock.patch("symphony_linear.orchestrator.start_serve") as m_serve:
            orch._reconcile_serve([issue], {issue.id: issue})

        # Comment posted and ticket transitioned.
        post_calls = linear.calls.get("post_comment", [])
        assert any("QA serve exited" in body for _, body in post_calls)
        transition_calls = linear.calls.get("transition_to_state", [])
        assert any("ticket-1" == tid for tid, _ in transition_calls)
        # No re-serve this tick (ticket pruned from qa_tickets).
        m_serve.assert_not_called()
        assert orch._active_serve is None

    def test_dead_proc_deduplication_with_watchdog(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """Fix 5 dedup: watchdog posts comment + transitions; dead-proc path in reconcile
        skips re-posting but still transitions; _active_serve cleared at end.

        Exercises the real handoff: run _serve_watchdog first, then _reconcile_serve.
        """
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch)

        # Proc that exited non-zero within 10s.
        dead_proc = _make_fake_proc(returncode=2)
        dead_proc.poll.return_value = 2
        av = _make_active_serve(proc=dead_proc)
        orch._active_serve = av

        # Step 1: watchdog runs — posts comment, transitions, sets failure_comment_posted,
        # clears _active_serve.
        orch._serve_watchdog(av)

        assert av.failure_comment_posted
        assert orch._active_serve is None
        post_calls_after_watchdog = list(linear.calls.get("post_comment", []))
        transition_calls_after_watchdog = list(
            linear.calls.get("transition_to_state", [])
        )
        assert any("QA serve exited" in body for _, body in post_calls_after_watchdog)
        assert any("ticket-1" == tid for tid, _ in transition_calls_after_watchdog)

        # Step 2: simulate the ticket still appearing in QA next tick (e.g. Linear
        # transition failed in the watchdog and ticket is still in qa_state).
        # Restore _active_serve pointing to the same dead av so reconcile detects it.
        orch._active_serve = av

        issue = _make_qa_issue()
        with mock.patch("symphony_linear.orchestrator.start_serve"):
            orch._reconcile_serve([issue], {issue.id: issue})

        # (a) No duplicate "QA serve exited" comment — failure_comment_posted guards it.
        post_calls_after_reconcile = linear.calls.get("post_comment", [])
        serve_exited_comments = [
            body for _, body in post_calls_after_reconcile if "QA serve exited" in body
        ]
        assert len(serve_exited_comments) == 1, (
            f"Expected exactly 1 'QA serve exited' comment, got {len(serve_exited_comments)}"
        )
        # (b) Ticket transitioned to needs_input (at least once total).
        transition_calls_total = linear.calls.get("transition_to_state", [])
        assert any("ticket-1" == tid for tid, _ in transition_calls_total)
        # (c) _active_serve cleared.
        assert orch._active_serve is None

    @pytest.mark.parametrize(
        "with_incumbent", [False, True], ids=["no-active-serve", "bumps-incumbent"]
    )
    def test_newest_qa_ticket_wins(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        with_incumbent: bool,
    ) -> None:
        """The newest QA ticket wins, bumping either an incumbent or the loser."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch, ticket_id="ticket-1", identifier="TEAM-1")
        _add_ticket_state(orch, ticket_id="ticket-2", identifier="TEAM-2")

        old_proc = _make_fake_proc(returncode=None)
        if with_incumbent:
            orch._active_serve = _make_active_serve(proc=old_proc)

        # ticket-1 is older, ticket-2 is newer → ticket-2 wins.
        issue1 = _make_qa_issue(ticket_id="ticket-1", identifier="TEAM-1")
        issue2 = _make_issue(
            id="ticket-2",
            identifier="TEAM-2",
            state="In Review",
            labels=["Agent"],
            updatedAt="2025-07-01T00:00:00Z",  # newer than issue1's default 2025-06-01
        )
        issues_by_id = {"ticket-1": issue1, "ticket-2": issue2}

        new_proc = _make_fake_proc(returncode=None)
        with mock.patch(
            "symphony_linear.orchestrator.start_serve", return_value=new_proc
        ) as m_serve:
            orch._reconcile_serve([issue1, issue2], issues_by_id)

        if with_incumbent:
            old_proc.kill.assert_called_once()
        m_serve.assert_called_once()
        assert orch._active_serve is not None
        assert orch._active_serve.ticket_id == "ticket-2"
        # ticket-1 (the loser) was bumped: got a comment and transition.
        post_calls = linear.calls.get("post_comment", [])
        assert any("ticket-1" == tid for tid, _ in post_calls)
        transition_calls = linear.calls.get("transition_to_state", [])
        assert any("ticket-1" == tid for tid, _ in transition_calls)

    def test_qa_ticket_with_human_comment_resumes_to_in_progress(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """A QA ticket in needs_input resumes normally when a human comments."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch, status=TicketStatus.needs_input)

        # The issue is in QA state in the fetched list.
        qa_issue = _make_qa_issue(state="In Review")
        linear.set_response("list_triggered_issues", [qa_issue])
        linear.set_response("list_comments_since", [_make_comment("c1", "LGTM")])

        with (
            mock.patch(
                "symphony_linear.orchestrator.start_serve",
                return_value=_make_fake_proc(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ) as m_run_resume,
        ):
            orch._tick()
            time.sleep(0.2)

        m_run_resume.assert_called_once()
        assert ("ticket-1", "In Progress") in linear.calls.get(
            "transition_to_state", []
        )

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(ServeScriptMissing("no serve script"), id="missing-script"),
            pytest.param(FileNotFoundError("bwrap not found"), id="file-not-found"),
        ],
    )
    def test_start_serve_failure_transitions_then_comments(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        error: Exception,
    ) -> None:
        """A serve that cannot start is transitioned out of QA, then reported."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch)

        issue = _make_qa_issue()
        with mock.patch(
            "symphony_linear.orchestrator.start_serve", side_effect=error
        ) as m_start_serve:
            orch._reconcile_serve([issue], {issue.id: issue})
            # The successful transition removes the issue from the QA set on
            # the next tick, so it must not be retried or notified again.
            orch._reconcile_serve([], {})

        assert orch._active_serve is None
        m_start_serve.assert_called_once()
        transition_calls = linear.calls.get("transition_to_state", [])
        assert [
            (tid, state) for tid, state in transition_calls if tid == "ticket-1"
        ] == [("ticket-1", "Needs Input")]
        post_calls = linear.calls.get("post_comment", [])
        ticket_comments = [(tid, body) for tid, body in post_calls if tid == "ticket-1"]
        assert len(ticket_comments) == 1
        assert "QA serve failed to start" in ticket_comments[0][1]

    def test_start_serve_raises_serve_script_missing_transition_fails_no_comment(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """A failed transition suppresses the serve-start failure comment."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch)
        linear.set_response("transition_to_state", TrackerError("transition failed"))

        issue = _make_qa_issue()
        with mock.patch(
            "symphony_linear.orchestrator.start_serve",
            side_effect=ServeScriptMissing("no serve script"),
        ):
            orch._reconcile_serve([issue], {issue.id: issue})
            # A failed transition leaves the issue in QA, so the next tick
            # retries the transition but still must not post another comment.
            orch._reconcile_serve([issue], {issue.id: issue})

        transition_calls = linear.calls.get("transition_to_state", [])
        assert all(
            (tid, state) == ("ticket-1", "Needs Input")
            for tid, state in transition_calls
            if tid == "ticket-1"
        )
        assert [
            (tid, state) for tid, state in transition_calls if tid == "ticket-1"
        ] == [
            ("ticket-1", "Needs Input"),
            ("ticket-1", "Needs Input"),
        ]
        post_calls = linear.calls.get("post_comment", [])
        assert not any(tid == "ticket-1" for tid, _ in post_calls)

    def test_start_serve_raises_file_not_found(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """FileNotFoundError (bwrap missing) → transitioned, then commented."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch)

        issue = _make_qa_issue()
        with mock.patch(
            "symphony_linear.orchestrator.start_serve",
            side_effect=FileNotFoundError("bwrap not found"),
        ):
            orch._reconcile_serve([issue], {issue.id: issue})

        assert orch._active_serve is None
        transition_calls = linear.calls.get("transition_to_state", [])
        assert [
            (tid, state) for tid, state in transition_calls if tid == "ticket-1"
        ] == [("ticket-1", "Needs Input")]
        post_calls = linear.calls.get("post_comment", [])
        ticket_comments = [(tid, body) for tid, body in post_calls if tid == "ticket-1"]
        assert len(ticket_comments) == 1
        assert "QA serve failed to start" in ticket_comments[0][1]

    @pytest.mark.parametrize(
        "winner_kind", ["snapshot", "empty-path"], ids=["snapshot", "empty-path"]
    )
    def test_winner_without_workspace_bails(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        winner_kind: str,
    ) -> None:
        """A QA winner with no usable workspace is transitioned out and reported."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        if winner_kind == "snapshot":
            # No state entry, but a durable session snapshot exists: a lost
            # local clone cannot be re-cloned safely, so no setup runs.
            orch._state.set_session(
                "ticket-1",
                SessionRecord(session_id="ses-abc", workspace_path="/tmp/ws/TEAM-1"),
            )
        else:
            # State exists but workspace_path is empty.
            _add_ticket_state(orch, workspace_path="")

        issue = _make_qa_issue()
        with (
            mock.patch("symphony_linear.orchestrator.start_serve") as m_serve,
            mock.patch.object(orch, "_schedule_task") as m_schedule,
        ):
            orch._reconcile_serve([issue], {issue.id: issue})

        m_serve.assert_not_called()
        m_schedule.assert_not_called()
        assert orch._active_serve is None
        transition_calls = linear.calls.get("transition_to_state", [])
        assert any(
            tid == "ticket-1" and state == "Needs Input"
            for tid, state in transition_calls
        ), f"Expected transition for ticket-1 to Needs Input, got {transition_calls}"
        post_calls = linear.calls.get("post_comment", [])
        assert any(
            "Can't start QA" in body and "no workspace exists" in body
            for _, body in post_calls
        ), (
            f"Expected comment with 'Can't start QA' and 'no workspace exists', got {post_calls}"
        )
        assert any("ticket-1" == tid for tid, _ in post_calls), (
            f"Expected post_comment for ticket-1, got {post_calls}"
        )

    def test_winner_no_workspace_transition_fails_no_comment(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """When transition raises LinearError, no comment is posted — avoids spam on flaky transitions."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        # No state entry but a session snapshot → hits the _bail_qa_no_workspace path.
        orch._state.set_session(
            "ticket-1",
            SessionRecord(session_id="ses-abc", workspace_path="/tmp/ws/TEAM-1"),
        )
        linear.set_response("transition_to_state", LinearError("test transition error"))

        issue = _make_qa_issue()
        with mock.patch("symphony_linear.orchestrator.start_serve") as m_serve:
            orch._reconcile_serve([issue], {issue.id: issue})

        m_serve.assert_not_called()
        assert orch._active_serve is None
        # Transition was attempted (recorded before the raise).
        transition_calls = linear.calls.get("transition_to_state", [])
        assert any(
            tid == "ticket-1" and state == "Needs Input"
            for tid, state in transition_calls
        ), f"Expected transition attempt for ticket-1, got {transition_calls}"
        # No comment posted because transition failed.
        post_calls = linear.calls.get("post_comment", [])
        assert not any("ticket-1" == tid for tid, _ in post_calls), (
            f"Expected no post_comment for ticket-1, got {post_calls}"
        )

    def test_watchdog_nonzero_exit_posts_comment_and_transitions(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """Watchdog: proc exits non-zero within 10s (not intentional) → failure comment posted
        AND ticket transitioned to needs_input to prevent respawn loop."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

        fake_proc = mock.MagicMock(spec=subprocess.Popen)
        fake_proc.returncode = 1
        fake_proc.stderr = None
        fake_proc.stdout = None
        fake_proc.wait.return_value = 1

        av = _make_active_serve(proc=fake_proc)
        orch._active_serve = av

        orch._serve_watchdog(av)

        assert orch._active_serve is None
        post_calls = linear.calls.get("post_comment", [])
        assert any("rc=1" in body for _, body in post_calls)
        # Transition must also be called to prevent respawn loop.
        transition_calls = linear.calls.get("transition_to_state", [])
        assert any(
            tid == "ticket-1" and state == "Needs Input"
            for tid, state in transition_calls
        )

    def test_watchdog_intentional_kill_suppresses_comment(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """Fix 1: watchdog suppresses failure comment when intentional_kill is set."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

        fake_proc = mock.MagicMock(spec=subprocess.Popen)
        fake_proc.returncode = -9
        fake_proc.stderr = None
        fake_proc.stdout = None
        fake_proc.wait.return_value = -9

        av = _make_active_serve(proc=fake_proc)
        av.intentional_kill.set()  # simulate intentional kill
        orch._active_serve = av

        orch._serve_watchdog(av)

        assert orch._active_serve is None
        assert "post_comment" not in linear.calls

    def test_watchdog_zero_exit_keeps_the_record_silently(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """Watchdog: proc exits with rc=0 within 10s → record kept and marked, no comment."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

        fake_proc = mock.MagicMock(spec=subprocess.Popen)
        fake_proc.returncode = 0
        fake_proc.stderr = None
        fake_proc.stdout = None
        fake_proc.wait.return_value = 0

        av = _make_active_serve(proc=fake_proc)
        orch._active_serve = av

        orch._serve_watchdog(av)

        assert orch._active_serve is av
        assert av.daemonised
        assert "post_comment" not in linear.calls

    def test_clean_early_exit_is_not_served_again_nor_reported_dead(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """A serve that exits 0 within 10s keeps its QA place across ticks.

        The record used to be cleared on the clean exit, so every later tick
        saw a QA winner with no serve and ran the script again, once per poll
        for as long as the ticket stayed in QA; had the record stayed, the
        post-watchdog check would instead have reported the exited process as
        dead and moved the ticket to Needs Input.
        """
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch)

        clean_proc = _make_fake_proc(returncode=0)
        av = _make_active_serve(proc=clean_proc)
        orch._active_serve = av
        orch._serve_watchdog(av)

        issue = _make_qa_issue()
        with mock.patch("symphony_linear.orchestrator.start_serve") as m_serve:
            for _ in range(3):
                orch._reconcile_serve([issue], {issue.id: issue})

        m_serve.assert_not_called()
        assert "post_comment" not in linear.calls
        assert "transition_to_state" not in linear.calls
        assert orch._active_serve is av

        # Leaving QA still ends the ticket's ownership: the record is dropped,
        # and nothing is signalled because the process has already exited.
        orch._reconcile_serve([], {})
        assert orch._active_serve is None
        clean_proc.kill.assert_not_called()

    def test_exited_cleanly_before_the_watchdog_finished_is_left_to_it(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """A reconcile inside the watchdog window does not judge the exit.

        The process has exited with 0, as `docker compose up -d` does, but the
        watchdog has not marked the record daemonised yet.  The reconcile used
        to read that as a dead serve: it posted "serve died", moved the ticket
        to Needs Input and ran `.symphony/stop`, tearing down what the serve
        had just started.  The watchdog is the only classifier of an exit
        inside its window.
        """
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch)
        workspace = tmp_path / "ws" / "TEAM-1" / "repo"
        workspace.mkdir(parents=True)

        clean_proc = _make_fake_proc(returncode=0)
        av = _make_active_serve(proc=clean_proc, workspace_path=str(workspace))
        orch._active_serve = av
        assert not av.watchdog_done.is_set()

        issue = _make_qa_issue()
        with (
            mock.patch("symphony_linear.orchestrator.run_stop_script") as m_stop,
            mock.patch("symphony_linear.orchestrator.start_serve") as m_serve,
        ):
            orch._reconcile_serve([issue], {issue.id: issue})

        m_stop.assert_not_called()
        m_serve.assert_not_called()
        assert "post_comment" not in linear.calls
        assert "transition_to_state" not in linear.calls
        assert orch._active_serve is av
        assert not av.daemonised

        # Once the watchdog has classified the exit the record is kept the
        # same way, and a later exit is still reported.
        orch._serve_watchdog(av)
        assert av.watchdog_done.is_set()
        assert av.daemonised

    @pytest.mark.parametrize(
        ("error", "detail"),
        [
            (
                OSError(8, "Exec format error", "./.symphony/stop"),
                "could not be started: [Errno 8] Exec format error",
            ),
            (
                WorkspaceError("cannot list the workspace root"),
                "could not be started: cannot list the workspace root",
            ),
        ],
        ids=["oserror", "workspace-error"],
    )
    def test_stop_launch_failure_comments_and_does_not_escape(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        error: Exception,
        detail: str,
    ) -> None:
        """A stop that cannot be launched is reported like a failed stop.

        The record is already detached when the stop is launched, so an
        exception here would abort the cleanup or the shutdown that ended QA.
        """
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        workspace = tmp_path / "ws" / "TEAM-1" / "repo"
        workspace.mkdir(parents=True)
        av = _make_active_serve(workspace_path=str(workspace))
        av.daemonised = True
        orch._active_serve = av

        with mock.patch(
            "symphony_linear.orchestrator.run_stop_script", side_effect=error
        ):
            orch._reconcile_serve([], {})

        assert orch._active_serve is None
        comments = [body for _, body in linear.calls.get("post_comment", [])]
        assert len(comments) == 1
        assert ".symphony/stop` did not finish" in comments[0]
        assert detail in comments[0]
        assert "transition_to_state" not in linear.calls

    def test_watchdog_timeout_no_comment(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """Watchdog: proc still alive after 10s → no comment, _active_serve not cleared."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

        fake_proc = mock.MagicMock(spec=subprocess.Popen)
        fake_proc.returncode = None
        fake_proc.stdout = None
        fake_proc.stderr = None
        fake_proc.wait.side_effect = subprocess.TimeoutExpired(cmd="serve", timeout=10)

        av = _make_active_serve(proc=fake_proc)
        orch._active_serve = av

        orch._serve_watchdog(av)

        # No failure comment posted.
        assert "post_comment" not in linear.calls
        # _active_serve not cleared by watchdog.
        assert orch._active_serve is not None

    def test_cancel_ticket_kills_serve(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """_cancel_ticket on the serve owner kills the serve process."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

        fake_proc = mock.MagicMock(spec=subprocess.Popen)
        fake_proc.returncode = None
        orch._active_serve = _make_active_serve(proc=fake_proc)

        orch._cancel_ticket("ticket-1")

        fake_proc.kill.assert_called_once()
        assert orch._active_serve is None

    def test_cancel_ticket_does_not_kill_other_serve(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """_cancel_ticket on a non-owner ticket does not kill the serve."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

        fake_proc = mock.MagicMock(spec=subprocess.Popen)
        fake_proc.returncode = None
        orch._active_serve = _make_active_serve(proc=fake_proc)

        orch._cancel_ticket("ticket-2")

        fake_proc.kill.assert_not_called()
        assert orch._active_serve is not None

    def test_shutdown_kills_serve(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """Daemon shutdown kills the active serve process."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

        fake_proc = mock.MagicMock(spec=subprocess.Popen)
        fake_proc.returncode = None
        orch._active_serve = _make_active_serve(proc=fake_proc)

        orch._shutdown_handler()

        fake_proc.kill.assert_called_once()
        assert orch._active_serve is None

    def test_bump_comment_linear_error_does_not_abort(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """LinearError when posting bump comment is caught and logged; reconciliation continues."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch, ticket_id="ticket-1", identifier="TEAM-1")
        _add_ticket_state(orch, ticket_id="ticket-2", identifier="TEAM-2")

        issue1 = _make_qa_issue(ticket_id="ticket-1", identifier="TEAM-1")
        issue2 = _make_qa_issue(ticket_id="ticket-2", identifier="TEAM-2")
        issues_by_id = {"ticket-1": issue1, "ticket-2": issue2}

        # Make post_comment raise LinearError.
        linear.set_response("post_comment", LinearError("network error"))

        fake_proc = _make_fake_proc(returncode=None)
        with mock.patch(
            "symphony_linear.orchestrator.start_serve", return_value=fake_proc
        ):
            # Should not raise.
            orch._reconcile_serve([issue1, issue2], issues_by_id)

        # Winner was still started despite the bump comment failure.
        assert orch._active_serve is not None

    def test_watchdog_output_included_in_comment(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """Watchdog failure comment includes captured stdout/stderr in fenced code blocks."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

        fake_proc = mock.MagicMock(spec=subprocess.Popen)
        fake_proc.returncode = 2
        fake_proc.stderr = None
        fake_proc.stdout = None
        fake_proc.wait.return_value = 2

        av = _make_active_serve(proc=fake_proc)
        # Pre-populate the drainer buffers (simulating what the drainer threads would capture).
        av.stderr_head.extend(b"error: something went wrong\nfatal: crash\n")
        av.stdout_head.extend(b"starting up...\n")
        orch._active_serve = av

        orch._serve_watchdog(av)

        post_calls = linear.calls.get("post_comment", [])
        assert post_calls, "Expected a post_comment call"
        body = post_calls[0][1]
        assert "```" in body
        assert "error: something went wrong" in body or "fatal: crash" in body


# ---------------------------------------------------------------------------
# Fix 2: cancelled agent must not post final comment or edit metadata
# ---------------------------------------------------------------------------


class TestFix2CancelledAgentGuards:
    def test_new_pipeline_skips_edit_comment_when_cancelled(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        """Fix 2: if cancelled before edit_comment, edit_comment is NOT called."""
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))

        # Cancel the ticket inside run_initial (before edit_comment).
        def cancel_then_return(*a: Any, **kw: Any) -> tuple[str, str, int | None]:
            orchestrator._cancel_ticket("ticket-1")
            return ("ses-abc", "Done!", None)

        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace",
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                side_effect=cancel_then_return,
            ),
        ):
            orchestrator._new_ticket_pipeline(_make_issue())

        # edit_comment must NOT have been called (cancelled before that point).
        assert "edit_comment" not in linear.calls


# ---------------------------------------------------------------------------
# Fix 3: transition-first in loser bump loop
# ---------------------------------------------------------------------------


class TestFix3TransitionFirst:
    @pytest.mark.parametrize("transition_fails", [False, True])
    def test_bump_comment_only_after_successful_transition(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        transition_fails: bool,
    ) -> None:
        """Fix 3: a loser gets a bump comment only if its transition succeeded."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch, ticket_id="ticket-1", identifier="TEAM-1")
        _add_ticket_state(orch, ticket_id="ticket-2", identifier="TEAM-2")

        issue1 = _make_qa_issue(ticket_id="ticket-1", identifier="TEAM-1")
        issue2 = _make_issue(
            id="ticket-2",
            identifier="TEAM-2",
            state="In Review",
            labels=["Agent"],
            updatedAt="2025-07-01T00:00:00Z",
        )
        issues_by_id = {"ticket-1": issue1, "ticket-2": issue2}

        if transition_fails:
            # Fail the loser's (ticket-1) transition to Needs Input.
            linear.set_response("transition_to_state", LinearError("transition failed"))

        fake_proc = _make_fake_proc(returncode=None)
        with mock.patch(
            "symphony_linear.orchestrator.start_serve", return_value=fake_proc
        ):
            orch._reconcile_serve([issue1, issue2], issues_by_id)

        post_calls = linear.calls.get("post_comment", [])
        bump_comments = [
            (tid, body)
            for tid, body in post_calls
            if tid == "ticket-1" and "Bumped out of QA" in body
        ]
        assert len(bump_comments) == (0 if transition_fails else 1)


# ---------------------------------------------------------------------------
# Fix 4: drainer captures output and caps at 1000 bytes
# ---------------------------------------------------------------------------


class TestFix4Drainer:
    def test_drainer_caps_buffer_and_reads_all_data(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """Fix 4: the drainer caps the buffer but consumes the whole pipe."""
        import io
        from symphony_linear.orchestrator import _DRAINER_CAP

        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

        # More data than the cap: it must all be read without blocking.
        data = b"x" * (_DRAINER_CAP * 3)
        pipe = io.BytesIO(data)
        buf: bytearray = bytearray()

        orch._pipe_drainer(pipe, buf)

        # Pipe fully consumed (BytesIO position at end) and buffer capped.
        assert pipe.tell() == len(data)
        assert len(buf) == _DRAINER_CAP
        assert buf == bytearray(b"x" * _DRAINER_CAP)

    def test_drainers_started_immediately_after_start_serve(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """Fix 4: drainer threads are started immediately when serve starts (not after 10s)."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch)

        issue = _make_qa_issue()
        fake_proc = _make_fake_proc(returncode=None)

        drainer_started = threading.Event()
        original_start_drainers = orch._start_drainers

        def patched_start_drainers(av: _ActiveServe) -> None:
            drainer_started.set()
            original_start_drainers(av)

        with mock.patch(
            "symphony_linear.orchestrator.start_serve", return_value=fake_proc
        ):
            with mock.patch.object(
                orch, "_start_drainers", side_effect=patched_start_drainers
            ):
                orch._reconcile_serve([issue], {issue.id: issue})

        assert drainer_started.is_set(), "_start_drainers was not called"


class TestQaWorkspaceSetup:
    """QA winners with no state entry and no session snapshot get bootstrapped."""

    def _make_orch(
        self, tmp_path: Path, state_mgr: StateManager, linear: FakeLinearClient
    ) -> Orchestrator:
        config = _make_qa_config(tmp_path)
        return Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]

    def _set_repo_link(self, linear: FakeLinearClient) -> None:
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )

    def test_winner_no_state_no_snapshot_schedules_setup(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """No state entry and no snapshot → schedule the QA setup task, no bail."""
        orch = self._make_orch(tmp_path, state_mgr, linear)
        issue = _make_qa_issue()

        with (
            mock.patch("symphony_linear.orchestrator.start_serve") as m_serve,
            mock.patch.object(
                orch, "_submit_task_locked", return_value=True
            ) as m_submit,
        ):
            orch._reconcile_serve([issue], {issue.id: issue})

        m_serve.assert_not_called()
        m_submit.assert_called_once_with("ticket-1", orch._qa_setup_pipeline, issue)
        assert "ticket-1" in orch._qa_setup_tasks
        # No bail: no transition, no "Can't start QA" comment.
        assert linear.calls.get("transition_to_state", []) == []
        assert not any(
            tid == "ticket-1" for tid, _ in linear.calls.get("post_comment", [])
        )

    @pytest.mark.parametrize("setup_tracked", [False, True])
    def test_in_flight_tasks_block_qa_serve(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        setup_tracked: bool,
    ) -> None:
        """An in-flight agent task or setup task leaves the QA winner untouched."""
        orch = self._make_orch(tmp_path, state_mgr, linear)
        if setup_tracked:
            with orch._task_lock:
                orch._qa_setup_tasks.add("ticket-1")
        not_done: mock.MagicMock = mock.MagicMock()
        not_done.done.return_value = False
        with orch._task_lock:
            orch._active_tasks["ticket-1"] = not_done  # type: ignore[assignment]

        issue = _make_qa_issue()
        with (
            mock.patch("symphony_linear.orchestrator.start_serve") as m_serve,
            mock.patch.object(orch, "_qa_setup_pipeline") as m_pipeline,
            mock.patch.object(orch, "_cancel_ticket") as m_cancel,
        ):
            orch._reconcile_serve([issue], {issue.id: issue})

        m_serve.assert_not_called()
        m_pipeline.assert_not_called()
        m_cancel.assert_not_called()
        assert ("ticket-1" in orch._qa_setup_tasks) is setup_tracked
        assert orch._active_tasks["ticket-1"] is not_done
        assert linear.calls.get("transition_to_state", []) == []
        assert not any(
            tid == "ticket-1" for tid, _ in linear.calls.get("post_comment", [])
        )

    def test_setup_prepares_workspace_then_serve_starts_on_later_tick(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """Setup is driven by _reconcile_serve: the guard is set while the
        scheduled task runs, then the next reconcile tick starts the serve."""
        orch = self._make_orch(tmp_path, state_mgr, linear)
        self._set_repo_link(linear)
        linear.set_response(
            "list_comments_since", [_make_comment("cmt-1", "earlier note")]
        )
        issue = _make_qa_issue()

        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as m_clone,
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as m_load_config,
            mock.patch("symphony_linear.orchestrator.run_initial") as m_run_initial,
            mock.patch.object(orch, "_submit_task_locked", return_value=True),
        ):
            m_clone.return_value = "/tmp/workspaces/TEAM-1"
            m_load_config.return_value = ProjectConfig()
            orch._reconcile_serve([issue], {issue.id: issue})
            assert "ticket-1" in orch._qa_setup_tasks
            # _reconcile_serve released _task_lock; run the scheduled task.
            orch._task_wrapper("ticket-1", orch._qa_setup_pipeline, issue)

        # No agent turn runs.
        m_run_initial.assert_not_called()
        # The guard is cleared and the tracker stays in QA: no transitions.
        assert "ticket-1" not in orch._qa_setup_tasks
        assert linear.calls.get("transition_to_state", []) == []

        ts = orch._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.needs_input
        assert ts.session_id is None
        assert ts.agent is None
        assert ts.workspace_path == "/tmp/workspaces/TEAM-1"
        assert ts.last_seen_comment_id == "cmt-1"

        post_calls = linear.calls.get("post_comment", [])
        assert any(
            "workspace" in body and "/tmp/workspaces/TEAM-1" in body
            for _, body in post_calls
        ), f"Expected a workspace metadata comment, got {post_calls}"

        # A later tick sees the workspace and starts the serve.
        fake_proc = _make_fake_proc(returncode=None)
        with mock.patch(
            "symphony_linear.orchestrator.start_serve", return_value=fake_proc
        ) as m_serve:
            orch._reconcile_serve([issue], {issue.id: issue})

        m_serve.assert_called_once()
        assert orch._active_serve is not None
        assert orch._active_serve.ticket_id == "ticket-1"

    def test_setup_failure_transitions_to_needs_input_with_error(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """A setup failure follows the existing failure path and clears the guard."""
        orch = self._make_orch(tmp_path, state_mgr, linear)
        self._set_repo_link(linear)
        issue = _make_qa_issue()

        with mock.patch(
            "symphony_linear.orchestrator.clone_workspace",
            side_effect=WorkspaceError("clone boom"),
        ):
            orch._qa_setup_pipeline(issue)

        assert "ticket-1" not in orch._qa_setup_tasks
        transition_calls = linear.calls.get("transition_to_state", [])
        assert ("ticket-1", "Needs Input") in transition_calls
        post_calls = linear.calls.get("post_comment", [])
        assert any("Workspace clone failed" in body for _, body in post_calls)

        ts = orch._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.failed
        assert ts.setup_error is not None

    def test_cancelled_during_baseline_does_not_resurrect(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """A cancellation/cleanup during the baseline fetch discards the write."""
        orch = self._make_orch(tmp_path, state_mgr, linear)
        self._set_repo_link(linear)
        issue = _make_qa_issue()

        def cancel_during_baseline(tid: str) -> str:
            orch._cancel_ticket(tid)
            orch._state.remove(tid)
            return "cmt-1"

        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as m_clone,
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config"
            ) as m_load_config,
            mock.patch.object(
                orch, "_baseline_comment_id", side_effect=cancel_during_baseline
            ),
        ):
            m_clone.return_value = "/tmp/workspaces/TEAM-1"
            m_load_config.return_value = ProjectConfig()
            orch._qa_setup_pipeline(issue)

        # The entry was not resurrected and no workspace comment was posted.
        assert orch._state.get("ticket-1") is None
        assert "ticket-1" not in orch._qa_setup_tasks
        assert not any(
            tid == "ticket-1" for tid, _ in linear.calls.get("post_comment", [])
        )


# ---------------------------------------------------------------------------
# Correction 3: cancel in-flight task + final-transition guard
# ---------------------------------------------------------------------------


class TestCorrection3:
    def test_inflight_working_task_cancelled_for_qa_becomes_resumable(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """QA cancellation parks a working turn without moving the tracker ticket."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch, status=TicketStatus.working)

        # Simulate an in-flight task: insert a non-done Future into _active_tasks
        # and a running subprocess into _subprocesses.
        agent_proc = subprocess.Popen(["sleep", "60"])
        with orch._subprocess_lock:
            orch._subprocesses["ticket-1"] = agent_proc
        not_done_future: mock.MagicMock = mock.MagicMock()
        not_done_future.done.return_value = False
        with orch._task_lock:
            orch._active_tasks["ticket-1"] = not_done_future  # type: ignore[assignment]

        issue = _make_qa_issue()
        new_proc = _make_fake_proc(returncode=None)

        with (
            mock.patch(
                "symphony_linear.orchestrator.start_serve", return_value=new_proc
            ) as m_serve,
            mock.patch.object(
                orch, "_post_comment_safe", wraps=orch._post_comment_safe
            ) as m_comment,
        ):
            orch._reconcile_serve([issue], {issue.id: issue})

        # The in-flight agent subprocess was killed and the serve was started.
        assert agent_proc.returncode is not None, "agent proc should have been killed"
        assert orch._is_cancelled("ticket-1")
        m_serve.assert_called_once()
        assert orch._active_serve is not None
        assert orch._active_serve.ticket_id == "ticket-1"

        updated = orch._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.needs_input
        # The QA notice becomes the new anchor: earlier comments are not new,
        # and the old anchor is kept for the next turn to replay them.
        assert updated.last_seen_comment_id == "cmt-ticket-1-2"
        assert updated.replay_from_comment_id == "cmt-seen-1"
        assert linear.calls.get("transition_to_state", []) == []

        m_comment.assert_called_once_with(
            "ticket-1",
            (
                "**Symphony**: The running turn was stopped because this ticket "
                "entered QA. A reply on this ticket will continue the work."
            ),
            return_comment=True,
            kind="qa",
        )
        posted = [
            body
            for ticket_id, body in linear.calls.get("post_comment", [])
            if ticket_id == "ticket-1"
        ]
        assert len(posted) == 1
        assert "*Symphony · qa*" in posted[0]

    def test_qa_cancel_then_next_tick_does_not_resume(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """After a QA cancel, the notice anchors last_seen, so the next tick
        finds nothing new: the ticket stays parked and the serve keeps running."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch, status=TicketStatus.working)

        agent_proc = subprocess.Popen(["sleep", "60"])
        with orch._subprocess_lock:
            orch._subprocesses["ticket-1"] = agent_proc
        not_done_future: mock.MagicMock = mock.MagicMock()
        not_done_future.done.return_value = False
        with orch._task_lock:
            orch._active_tasks["ticket-1"] = not_done_future  # type: ignore[assignment]

        issue = _make_qa_issue()
        # Timeline: an earlier human comment, then the QA notice.  The fake is
        # anchor-aware: only the notice anchor yields "nothing new"; a stale
        # anchor still surfaces the earlier human comment.
        linear.set_response(
            "list_comments_since",
            [
                _make_comment("cmt-human-1", "Started this work"),
                _make_comment(
                    "cmt-ticket-1-2",
                    "stopped\n\n*Symphony · qa*",
                    user_id="usr-bot",
                ),
            ],
        )
        with (
            mock.patch(
                "symphony_linear.orchestrator.start_serve",
                return_value=_make_fake_proc(returncode=None),
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch("symphony_linear.orchestrator.run_resume") as m_run_resume,
        ):
            orch._reconcile_serve([issue], {issue.id: issue})

            # The cancelled turn's task wrapper would clear these on completion;
            # without that the in-flight dedup would mask the bug.
            with orch._task_lock:
                orch._active_tasks.pop("ticket-1", None)
            with orch._subprocess_lock:
                orch._cancelled.discard("ticket-1")

            # The notice anchor means nothing is new on the following tick.
            linear.set_response("list_triggered_issues", [issue])
            orch._tick()
            time.sleep(0.2)

        m_run_resume.assert_not_called()
        assert ("ticket-1", "In Progress") not in linear.calls.get(
            "transition_to_state", []
        )
        updated = orch._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.needs_input
        assert updated.last_seen_comment_id == "cmt-ticket-1-2"
        assert orch._active_serve is not None
        assert orch._active_serve.ticket_id == "ticket-1"

    def test_qa_cancel_then_human_reply_resumes(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """After a QA cancel, a human comment posted after the notice resumes."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch, status=TicketStatus.working)

        agent_proc = subprocess.Popen(["sleep", "60"])
        with orch._subprocess_lock:
            orch._subprocesses["ticket-1"] = agent_proc
        not_done_future: mock.MagicMock = mock.MagicMock()
        not_done_future.done.return_value = False
        with orch._task_lock:
            orch._active_tasks["ticket-1"] = not_done_future  # type: ignore[assignment]

        issue = _make_qa_issue()
        with (
            mock.patch(
                "symphony_linear.orchestrator.start_serve",
                return_value=_make_fake_proc(returncode=None),
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ) as m_run_resume,
        ):
            orch._reconcile_serve([issue], {issue.id: issue})

            with orch._task_lock:
                orch._active_tasks.pop("ticket-1", None)
            with orch._subprocess_lock:
                orch._cancelled.discard("ticket-1")

            # A human comment posted after the notice.
            linear.set_response(
                "list_comments_since", [_make_comment("cmt-human-2", "Continue")]
            )
            linear.set_response("list_triggered_issues", [issue])
            orch._tick()
            time.sleep(0.2)

        m_run_resume.assert_called_once()
        assert ("ticket-1", "In Progress") in linear.calls.get(
            "transition_to_state", []
        )

    def test_qa_cancel_notice_post_failure_baselines_last_seen(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """If the QA notice cannot be posted, fall back to the newest comment id."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch, status=TicketStatus.working)

        agent_proc = subprocess.Popen(["sleep", "60"])
        with orch._subprocess_lock:
            orch._subprocesses["ticket-1"] = agent_proc
        not_done_future: mock.MagicMock = mock.MagicMock()
        not_done_future.done.return_value = False
        with orch._task_lock:
            orch._active_tasks["ticket-1"] = not_done_future  # type: ignore[assignment]

        issue = _make_qa_issue()
        linear.set_response("post_comment", TrackerError("post failed"))
        linear.set_response("list_comments_since", [_make_comment("cmt-latest", "hi")])

        with mock.patch(
            "symphony_linear.orchestrator.start_serve",
            return_value=_make_fake_proc(returncode=None),
        ):
            orch._reconcile_serve([issue], {issue.id: issue})

        updated = orch._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.needs_input
        assert updated.last_seen_comment_id == "cmt-latest"


# ---------------------------------------------------------------------------
# Mid-turn stop when a ticket leaves In Progress
# ---------------------------------------------------------------------------


class TestMidTurnLeftInProgressStop:
    """Tick step 4 stops a turn whose ticket a human moved out of In Progress."""

    def _register_live_proc(self, orch: Orchestrator, tid: str = "ticket-1") -> Any:
        proc = subprocess.Popen(["sleep", "60"])
        assert orch._register_subprocess(tid, proc)
        return proc

    def test_stop_when_moved_to_needs_input_mid_turn(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        _add_ticket_state(orchestrator, status=TicketStatus.working)
        agent_proc = self._register_live_proc(orchestrator)

        tick_issue = _make_issue(id="ticket-1", state="Needs Input", labels=["Agent"])
        refetched = _make_issue(id="ticket-1", state="Needs Input", labels=["Agent"])
        linear.set_response("list_triggered_issues", [tick_issue])
        linear.set_response("get_issue", refetched)

        orchestrator._tick()

        assert agent_proc.returncode is not None, "the running turn should be killed"
        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.needs_input
        posts = [
            (tid, body)
            for tid, body in linear.calls.get("post_comment", [])
            if tid == "ticket-1"
        ]
        assert len(posts) == 1, f"expected exactly one notice, got {posts}"
        assert "moved to **Needs Input**" in posts[0][1]
        assert "*Symphony · cleanup*" in posts[0][1]
        # The notice anchors last_seen so the cancelled turn's comments are not
        # replayed; the workflow state is deliberately left alone.
        assert updated.last_seen_comment_id == "cmt-ticket-1-2"
        assert linear.calls.get("transition_to_state", []) == []

    def test_stopped_turn_resumes_on_later_human_reply(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        _add_ticket_state(orchestrator, status=TicketStatus.working)
        self._register_live_proc(orchestrator)

        tick_issue = _make_issue(id="ticket-1", state="Needs Input", labels=["Agent"])
        linear.set_response("list_triggered_issues", [tick_issue])
        linear.set_response("get_issue", tick_issue)
        orchestrator._tick()

        assert orchestrator._state.get("ticket-1").status == TicketStatus.needs_input  # type: ignore[union-attr]

        # The cancelled task's wrapper would clear this on completion; without
        # that the resume below would early-return as cancelled.
        with orchestrator._subprocess_lock:
            orchestrator._cancelled.discard("ticket-1")

        # A human comment posted after the notice resumes the session.
        linear.set_response(
            "list_comments_since", [_make_comment("cmt-human-2", "Continue")]
        )
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ) as m_run_resume,
        ):
            orchestrator._tick()
            time.sleep(0.2)

        m_run_resume.assert_called_once()
        assert ("ticket-1", "In Progress") in linear.calls.get(
            "transition_to_state", []
        )

    def test_stop_parks_bootstrapping_setup_turn(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        """.symphony/setup leaves the entry bootstrapping; the stop must park it."""
        _add_ticket_state(orchestrator, status=TicketStatus.bootstrapping)
        agent_proc = self._register_live_proc(orchestrator)

        tick_issue = _make_issue(id="ticket-1", state="Needs Input", labels=["Agent"])
        linear.set_response("list_triggered_issues", [tick_issue])
        linear.set_response("get_issue", tick_issue)

        orchestrator._tick()

        assert agent_proc.returncode is not None
        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.needs_input
        assert updated.last_seen_comment_id == "cmt-ticket-1-2"

    def test_cancelled_setup_failure_does_not_clobber_parked_entry(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        """A cancel that kills .symphony/setup must not be reported as a failure.

        Drives the real ``_prepare_workspace`` path: ``finalize_workspace``
        (running the setup subprocess) raises ``SetupFailed`` after the tick
        kills the process.  The except branch must notice the cancel and return
        quietly, leaving the entry parked by ``_park_cancelled_turn`` with no
        error comment and no sticky ``setup_error``.
        """
        issue = _make_issue(id="ticket-1", state="Needs Input", labels=["Agent"])
        linear.set_response("list_triggered_issues", [issue])
        linear.set_response("get_issue", issue)
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )

        proc_registered = threading.Event()

        def fake_finalize(*args: Any, **kwargs: Any) -> None:
            proc = subprocess.Popen(["sleep", "60"])
            kwargs["on_subprocess"](proc)
            proc_registered.set()
            # Mirror run_setup: wait for the process, then report failure once
            # the tick's cancel kills it.
            proc.wait()
            raise SetupFailed("setup killed")

        def prepare() -> None:
            orchestrator._prepare_workspace(issue)

        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace",
                side_effect=fake_finalize,
            ),
        ):
            worker = threading.Thread(target=prepare)
            worker.start()
            assert proc_registered.wait(timeout=5), "setup subprocess not registered"
            orchestrator._tick()
            worker.join(timeout=5)

        assert not worker.is_alive()
        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.needs_input
        assert updated.setup_error is None
        posts = [
            (tid, body)
            for tid, body in linear.calls.get("post_comment", [])
            if tid == "ticket-1"
        ]
        assert len(posts) == 1, f"expected only the stop notice, got {posts}"
        assert "moved to **Needs Input**" in posts[0][1]
        assert not any("Symphony error" in body for _, body in posts)
        assert linear.calls.get("transition_to_state", []) == []

    def test_no_stop_when_no_live_subprocess(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        ts = _add_ticket_state(orchestrator, status=TicketStatus.working)
        # A finished process leaves a registration behind but is not live.
        dead_proc = mock.MagicMock(spec=subprocess.Popen)
        dead_proc.returncode = 0
        with orchestrator._subprocess_lock:
            orchestrator._subprocesses["ticket-1"] = dead_proc
        # Keep the recovery branch from scheduling a rerun for the working entry.
        ts.cleanup_refused_state = "Needs Input"
        ts.session_id = None
        orchestrator._state.save()

        tick_issue = _make_issue(id="ticket-1", state="Needs Input", labels=["Agent"])
        linear.set_response("list_triggered_issues", [tick_issue])
        linear.set_response("get_issue", tick_issue)

        orchestrator._tick()

        assert not orchestrator._is_cancelled("ticket-1")
        assert dead_proc.kill.call_count == 0
        assert linear.calls.get("post_comment") is None

    def test_no_stop_when_refetch_shows_in_progress(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        _add_ticket_state(orchestrator, status=TicketStatus.working)
        agent_proc = self._register_live_proc(orchestrator)
        # An in-flight task keeps step 4's working branch from scheduling recovery.
        not_done_future: mock.MagicMock = mock.MagicMock()
        not_done_future.done.return_value = False
        with orchestrator._task_lock:
            orchestrator._active_tasks["ticket-1"] = not_done_future  # type: ignore[assignment]

        # Tick list is stale (Needs Input) but the fresh read shows In Progress:
        # the pipeline's own transition already landed, so nothing stops.
        tick_issue = _make_issue(id="ticket-1", state="Needs Input", labels=["Agent"])
        refetched = _make_issue(id="ticket-1", state="In Progress", labels=["Agent"])
        linear.set_response("list_triggered_issues", [tick_issue])
        linear.set_response("get_issue", refetched)

        orchestrator._tick()

        assert not orchestrator._is_cancelled("ticket-1")
        assert agent_proc.returncode is None
        assert linear.calls.get("post_comment") is None

    def test_no_stop_for_qa_tickets(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch, status=TicketStatus.working)
        agent_proc = self._register_live_proc(orch)
        not_done_future: mock.MagicMock = mock.MagicMock()
        not_done_future.done.return_value = False
        with orch._task_lock:
            orch._active_tasks["ticket-1"] = not_done_future  # type: ignore[assignment]

        qa_issue = _make_qa_issue(state="In Review")
        linear.set_response("list_triggered_issues", [qa_issue])

        # QA has its own handling (and its own tests); isolate step 4 here.
        with mock.patch.object(orch, "_reconcile_serve"):
            orch._tick()

        assert not orch._is_cancelled("ticket-1")
        assert agent_proc.returncode is None
        assert linear.calls.get("post_comment") is None

    def test_refetch_tracker_error_skips_without_stopping(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        _add_ticket_state(orchestrator, status=TicketStatus.working)
        agent_proc = self._register_live_proc(orchestrator)
        not_done_future: mock.MagicMock = mock.MagicMock()
        not_done_future.done.return_value = False
        with orchestrator._task_lock:
            orchestrator._active_tasks["ticket-1"] = not_done_future  # type: ignore[assignment]

        tick_issue = _make_issue(id="ticket-1", state="Needs Input", labels=["Agent"])
        linear.set_response("list_triggered_issues", [tick_issue])
        linear.set_response("get_issue", TrackerError("boom"))

        orchestrator._tick()

        assert not orchestrator._is_cancelled("ticket-1")
        assert agent_proc.returncode is None
        assert linear.calls.get("post_comment") is None


# ---------------------------------------------------------------------------
# Keeping a stopped turn's input for the next turn
# ---------------------------------------------------------------------------


class TestStoppedTurnInputReplay:
    """A stopped turn's comments are read by the next turn with the new reply."""

    def _register_live_proc(self, orch: Orchestrator, tid: str = "ticket-1") -> Any:
        proc = subprocess.Popen(["sleep", "60"])
        assert orch._register_subprocess(tid, proc)
        return proc

    def test_stop_mid_turn_then_reply_replays_earlier_comment(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        _add_ticket_state(orchestrator, status=TicketStatus.working)
        self._register_live_proc(orchestrator)

        timeline = [
            _make_comment("cmt-seen-1", "previous answer", user_id="usr-bot"),
            _make_comment("cmt-human-1", "first instruction"),
        ]
        linear.set_response("list_comments_since", timeline)
        tick_issue = _make_issue(id="ticket-1", state="Needs Input", labels=["Agent"])
        linear.set_response("list_triggered_issues", [tick_issue])
        linear.set_response("get_issue", tick_issue)

        orchestrator._tick()

        stopped = orchestrator._state.get("ticket-1")
        assert stopped is not None
        assert stopped.status == TicketStatus.needs_input
        assert stopped.last_seen_comment_id == "cmt-ticket-1-2"
        assert stopped.replay_from_comment_id == "cmt-seen-1"

        with orchestrator._subprocess_lock:
            orchestrator._cancelled.discard("ticket-1")
        timeline.append(
            _make_comment(
                "cmt-ticket-1-2",
                "stopped\n\n*Symphony · cleanup*",
                user_id="usr-bot",
            )
        )

        # A stop alone does not start a turn: nothing follows the notice yet.
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ) as m_run_resume,
        ):
            orchestrator._tick()
            time.sleep(0.2)
            m_run_resume.assert_not_called()

            # A human reply after the notice gets both comments, in order.
            timeline.append(_make_comment("cmt-human-2", "second instruction"))
            orchestrator._tick()
            time.sleep(0.2)

        m_run_resume.assert_called_once()
        msg = m_run_resume.call_args.kwargs["message"]
        assert "first instruction" in msg
        assert "second instruction" in msg
        assert msg.index("first instruction") < msg.index("second instruction")
        assert "previous answer" not in msg
        finished = orchestrator._state.get("ticket-1")
        assert finished is not None
        assert finished.replay_from_comment_id is None

    def test_two_stops_keep_the_oldest_anchor(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        _add_ticket_state(orchestrator, status=TicketStatus.working)
        self._register_live_proc(orchestrator)

        timeline = [
            _make_comment("cmt-seen-1", "previous answer", user_id="usr-bot"),
            _make_comment("cmt-human-1", "first instruction"),
        ]
        linear.set_response("list_comments_since", timeline)
        tick_issue = _make_issue(id="ticket-1", state="Needs Input", labels=["Agent"])
        linear.set_response("list_triggered_issues", [tick_issue])
        linear.set_response("get_issue", tick_issue)

        orchestrator._tick()
        first = orchestrator._state.get("ticket-1")
        assert first is not None
        assert first.replay_from_comment_id == "cmt-seen-1"
        assert first.last_seen_comment_id == "cmt-ticket-1-2"

        timeline.extend(
            [
                _make_comment(
                    "cmt-ticket-1-2",
                    "stopped\n\n*Symphony · cleanup*",
                    user_id="usr-bot",
                ),
                _make_comment("cmt-human-2", "second instruction"),
            ]
        )

        # Simulate the resumed turn for the second comment starting and being
        # stopped mid-turn as well: status working, anchor still the first stop's.
        first.status = TicketStatus.working
        orchestrator._state.save()
        with orchestrator._subprocess_lock:
            orchestrator._cancelled.discard("ticket-1")
        self._register_live_proc(orchestrator)
        orchestrator._tick()

        second = orchestrator._state.get("ticket-1")
        assert second is not None
        assert second.status == TicketStatus.needs_input
        assert second.last_seen_comment_id == "cmt-ticket-1-3"
        assert second.replay_from_comment_id == "cmt-seen-1"

        timeline.extend(
            [
                _make_comment(
                    "cmt-ticket-1-3",
                    "stopped\n\n*Symphony · cleanup*",
                    user_id="usr-bot",
                ),
                _make_comment("cmt-human-3", "third instruction"),
            ]
        )
        with orchestrator._subprocess_lock:
            orchestrator._cancelled.discard("ticket-1")
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ) as m_run_resume,
        ):
            orchestrator._tick()
            time.sleep(0.2)

        m_run_resume.assert_called_once()
        msg = m_run_resume.call_args.kwargs["message"]
        assert (
            msg.index("first instruction")
            < msg.index("second instruction")
            < msg.index("third instruction")
        )
        assert "previous answer" not in msg

    def test_stop_with_no_anchor_replays_from_the_start(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        ts = _add_ticket_state(orchestrator, status=TicketStatus.working)
        ts.last_seen_comment_id = None
        orchestrator._state.save()
        self._register_live_proc(orchestrator)

        timeline = [_make_comment("cmt-human-1", "first instruction")]
        linear.set_response("list_comments_since", timeline)
        tick_issue = _make_issue(id="ticket-1", state="Needs Input", labels=["Agent"])
        linear.set_response("list_triggered_issues", [tick_issue])
        linear.set_response("get_issue", tick_issue)

        orchestrator._tick()

        stopped = orchestrator._state.get("ticket-1")
        assert stopped is not None
        assert stopped.replay_from_comment_id == REPLAY_FROM_START
        assert stopped.replay_from_comment_id == ""
        assert stopped.last_seen_comment_id == "cmt-ticket-1-2"

        timeline.extend(
            [
                _make_comment(
                    "cmt-ticket-1-2",
                    "stopped\n\n*Symphony · cleanup*",
                    user_id="usr-bot",
                ),
                _make_comment("cmt-human-2", "second instruction"),
            ]
        )
        with orchestrator._subprocess_lock:
            orchestrator._cancelled.discard("ticket-1")
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ) as m_run_resume,
        ):
            orchestrator._tick()
            time.sleep(0.2)

        m_run_resume.assert_called_once()
        msg = m_run_resume.call_args.kwargs["message"]
        assert "first instruction" in msg
        assert "second instruction" in msg
        assert msg.index("first instruction") < msg.index("second instruction")

    def test_two_stops_without_session_keep_oldest_anchor(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        """Two stops keep the oldest anchor across the no-session fresh start."""
        ts = _add_ticket_state(orchestrator, status=TicketStatus.working)
        ts.session_id = None
        orchestrator._state.save()
        self._register_live_proc(orchestrator)

        timeline = [
            _make_comment("cmt-seen-1", "previous answer", user_id="usr-bot"),
            _make_comment("cmt-human-1", "first instruction"),
        ]
        linear.set_response("list_comments_since", timeline)
        tick_issue = _make_issue(id="ticket-1", state="Needs Input", labels=["Agent"])
        linear.set_response("list_triggered_issues", [tick_issue])
        linear.set_response("get_issue", tick_issue)
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )

        orchestrator._tick()  # stop 1
        first = orchestrator._state.get("ticket-1")
        assert first is not None
        assert first.status == TicketStatus.needs_input
        assert first.last_seen_comment_id == "cmt-ticket-1-2"
        assert first.replay_from_comment_id == "cmt-seen-1"

        timeline.extend(
            [
                _make_comment(
                    "cmt-ticket-1-2",
                    "stopped\n\n*Symphony · cleanup*",
                    user_id="usr-bot",
                ),
                _make_comment("cmt-human-2", "second instruction"),
            ]
        )
        with orchestrator._subprocess_lock:
            orchestrator._cancelled.discard("ticket-1")

        # H2 starts the no-session fresh-start pipeline.  Pause it in
        # .symphony/setup, after _prepare_workspace has written the fresh
        # state entry, and stop it again mid-setup.
        setup_registered = threading.Event()

        def fake_finalize(*args: Any, **kwargs: Any) -> None:
            proc = subprocess.Popen(["sleep", "60"])
            kwargs["on_subprocess"](proc)
            setup_registered.set()
            try:
                proc.wait(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            raise SetupFailed("setup killed")

        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.finalize_workspace",
                side_effect=fake_finalize,
            ),
        ):
            orchestrator._tick()
            assert setup_registered.wait(timeout=5)
            orchestrator._tick()  # stop 2
            with orchestrator._task_lock:
                active = list(orchestrator._active_tasks.values())
            for future in active:
                future.result(timeout=5)

        second = orchestrator._state.get("ticket-1")
        assert second is not None
        assert second.status == TicketStatus.needs_input
        assert second.last_seen_comment_id == "cmt-ticket-1-3"
        assert second.replay_from_comment_id == "cmt-seen-1"

        timeline.extend(
            [
                _make_comment(
                    "cmt-ticket-1-3",
                    "stopped\n\n*Symphony · cleanup*",
                    user_id="usr-bot",
                ),
                _make_comment("cmt-human-3", "third instruction"),
            ]
        )
        prompts: list[str] = []
        prompt_seen = threading.Event()

        def fake_run_initial(*args: Any, **kwargs: Any) -> tuple[str, str, None]:
            prompts.append(kwargs["prompt"])
            prompt_seen.set()
            return ("ses-new", "Done!", None)

        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                side_effect=fake_run_initial,
            ),
        ):
            orchestrator._tick()
            assert prompt_seen.wait(timeout=5)
            with orchestrator._task_lock:
                active = list(orchestrator._active_tasks.values())
            for future in active:
                future.result(timeout=5)

        assert prompts
        prompt = prompts[0]
        assert (
            prompt.index("first instruction")
            < prompt.index("second instruction")
            < prompt.index("third instruction")
        )
        assert "previous answer" not in prompt
        finished = orchestrator._state.get("ticket-1")
        assert finished is not None
        assert finished.replay_from_comment_id is None

    def test_deleted_replay_anchor_falls_back_to_post_notice_comments(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        ts = _add_ticket_state(orchestrator, status=TicketStatus.needs_input)
        ts.last_seen_comment_id = "cmt-notice"
        ts.replay_from_comment_id = "cmt-deleted"
        orchestrator._state.save()

        def list_comments_since(issue_id: str, comment_id: str | None) -> list[Comment]:
            if comment_id == "cmt-deleted":
                return []
            return [_make_comment("cmt-human-2", "later reply")]

        with (
            mock.patch.object(
                orchestrator._tracker,
                "list_comments_since",
                side_effect=list_comments_since,
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ) as m_run_resume,
        ):
            orchestrator._resume_pipeline(ts)

        m_run_resume.assert_called_once()
        msg = m_run_resume.call_args.kwargs["message"]
        assert "later reply" in msg

    def test_stop_during_final_post_keeps_replay_anchor(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        """A stop parked while the final reply posts survives the late write."""
        ts = _add_ticket_state(orchestrator, status=TicketStatus.needs_input)
        timeline = [_make_comment("cmt-human-1", "Work")]
        linear.set_response("list_comments_since", timeline)

        def park_during_final_post(*args: Any, **kwargs: Any) -> Comment:
            orchestrator._cancel_ticket("ticket-1")
            orchestrator._park_cancelled_turn(
                "ticket-1", "**Symphony**: stopped", kind="cleanup"
            )
            return _make_comment("cmt-final-1", "Done!")

        with (
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ),
            mock.patch.object(
                orchestrator,
                "_post_final_message",
                side_effect=park_during_final_post,
            ),
        ):
            orchestrator._resume_pipeline(ts)

        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.needs_input
        assert updated.last_seen_comment_id == "cmt-ticket-1-2"
        assert updated.replay_from_comment_id == "cmt-seen-1"

        timeline.extend(
            [
                _make_comment(
                    "cmt-ticket-1-2",
                    "stopped\n\n*Symphony · cleanup*",
                    user_id="usr-bot",
                ),
                _make_comment("cmt-human-2", "Next"),
            ]
        )
        orchestrator._clear_cancelled("ticket-1")
        with mock.patch(
            "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
        ) as m_run_resume:
            orchestrator._resume_pipeline(updated)
        m_run_resume.assert_called_once()
        assert "Next" in m_run_resume.call_args.kwargs["message"]

    def test_stop_during_error_post_keeps_replay_anchor(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        """A stop parked while the error comment posts survives the late write."""
        ts = _add_ticket_state(orchestrator, status=TicketStatus.needs_input)
        timeline = [_make_comment("cmt-human-1", "Work")]
        linear.set_response("list_comments_since", timeline)
        orig_post = orchestrator._post_comment_safe
        parked = False

        def post_safe(tid: str, body: str, **kwargs: Any) -> Comment | None:
            nonlocal parked
            if not parked:
                parked = True
                orchestrator._cancel_ticket(tid)
                orchestrator._park_cancelled_turn(
                    tid, "**Symphony**: stopped", kind="cleanup"
                )
            return orig_post(tid, body, **kwargs)

        with (
            mock.patch(
                "symphony_linear.orchestrator.run_resume",
                side_effect=OpenCodeError("boom"),
            ),
            mock.patch.object(
                orchestrator, "_post_comment_safe", side_effect=post_safe
            ),
        ):
            orchestrator._resume_pipeline(ts)

        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.needs_input
        assert updated.last_seen_comment_id == "cmt-ticket-1-2"
        assert updated.replay_from_comment_id == "cmt-seen-1"
        assert updated.session_id == "ses-abc"

        timeline.extend(
            [
                _make_comment(
                    "cmt-ticket-1-2",
                    "stopped\n\n*Symphony · cleanup*",
                    user_id="usr-bot",
                ),
                _make_comment("cmt-human-2", "Next"),
            ]
        )
        orchestrator._clear_cancelled("ticket-1")
        with mock.patch(
            "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
        ) as m_run_resume:
            orchestrator._resume_pipeline(updated)
        m_run_resume.assert_called_once()
        assert "Next" in m_run_resume.call_args.kwargs["message"]

    def test_new_ticket_stop_during_final_post_keeps_park(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        """A stop parked while a first turn's reply posts survives the late write."""
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        timeline: list[Comment] = []
        linear.set_response("list_comments_since", timeline)

        def park_during_final_post(*args: Any, **kwargs: Any) -> Comment:
            orchestrator._cancel_ticket("ticket-1")
            orchestrator._park_cancelled_turn(
                "ticket-1", "**Symphony**: stopped", kind="cleanup"
            )
            return _make_comment("cmt-final-1", "Done!")

        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                return_value=("ses-abc", "Done!", None),
            ),
            mock.patch.object(
                orchestrator,
                "_post_final_message",
                side_effect=park_during_final_post,
            ),
        ):
            orchestrator._new_ticket_pipeline(_make_issue(description="Fix"))

        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.needs_input
        assert updated.last_seen_comment_id == "cmt-ticket-1-3"
        assert updated.replay_from_comment_id == REPLAY_FROM_START
        assert updated.session_id == "ses-abc"

        timeline.extend(
            [
                _make_comment(
                    "cmt-ticket-1-3",
                    "stopped\n\n*Symphony · cleanup*",
                    user_id="usr-bot",
                ),
                _make_comment("cmt-human-1", "Next"),
            ]
        )
        orchestrator._clear_cancelled("ticket-1")
        with mock.patch(
            "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
        ) as m_run_resume:
            orchestrator._resume_pipeline(updated)
        m_run_resume.assert_called_once()
        assert "Next" in m_run_resume.call_args.kwargs["message"]

    def test_new_ticket_stop_during_error_post_keeps_park_and_session(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        """A stopped first-turn timeout keeps the park and salvages its session."""
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        timeline: list[Comment] = []
        linear.set_response("list_comments_since", timeline)
        orig_post = orchestrator._post_comment_safe
        parked = False

        def post_safe(tid: str, body: str, **kwargs: Any) -> Comment | None:
            nonlocal parked
            if not parked:
                parked = True
                orchestrator._cancel_ticket(tid)
                orchestrator._park_cancelled_turn(
                    tid, "**Symphony**: stopped", kind="cleanup"
                )
            return orig_post(tid, body, **kwargs)

        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                side_effect=OpenCodeTimeout(
                    "timeout",
                    session_id="ses_salvaged",
                    reason="produced no output for 1200s",
                ),
            ),
            mock.patch.object(
                orchestrator, "_post_comment_safe", side_effect=post_safe
            ),
        ):
            orchestrator._new_ticket_pipeline(_make_issue(description="Fix"))

        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.needs_input
        assert updated.last_seen_comment_id == "cmt-ticket-1-3"
        assert updated.replay_from_comment_id == REPLAY_FROM_START
        assert updated.session_id == "ses_salvaged"
        assert updated.agent == "opencode"

        timeline.extend(
            [
                _make_comment(
                    "cmt-ticket-1-3",
                    "stopped\n\n*Symphony · cleanup*",
                    user_id="usr-bot",
                ),
                _make_comment("cmt-human-1", "Next"),
            ]
        )
        orchestrator._clear_cancelled("ticket-1")
        with mock.patch(
            "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
        ) as m_run_resume:
            orchestrator._resume_pipeline(updated)
        m_run_resume.assert_called_once()
        assert "Next" in m_run_resume.call_args.kwargs["message"]

    def test_new_ticket_stop_during_agent_error_keeps_park(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        """A stopped first-turn error does not overwrite the park."""
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        orig_post = orchestrator._post_comment_safe
        parked = False

        def post_safe(tid: str, body: str, **kwargs: Any) -> Comment | None:
            nonlocal parked
            if not parked:
                parked = True
                orchestrator._cancel_ticket(tid)
                orchestrator._park_cancelled_turn(
                    tid, "**Symphony**: stopped", kind="cleanup"
                )
            return orig_post(tid, body, **kwargs)

        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                side_effect=OpenCodeError("boom"),
            ),
            mock.patch.object(
                orchestrator, "_post_comment_safe", side_effect=post_safe
            ),
        ):
            orchestrator._new_ticket_pipeline(_make_issue(description="Fix"))

        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.needs_input
        assert updated.last_seen_comment_id == "cmt-ticket-1-3"
        assert updated.replay_from_comment_id == REPLAY_FROM_START

    def test_stop_during_finish_turn_keeps_park(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        """A stop parked during the final transition survives the guarded write."""
        ts = _add_ticket_state(orchestrator, status=TicketStatus.needs_input)
        linear.set_response(
            "list_comments_since", [_make_comment("cmt-human-1", "Work")]
        )

        def park_during_finish_turn(tid: str, turn: str | None) -> None:
            orchestrator._cancel_ticket(tid)
            orchestrator._park_cancelled_turn(
                tid, "**Symphony**: stopped", kind="cleanup"
            )

        with (
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ),
            mock.patch.object(
                orchestrator, "_finish_turn", side_effect=park_during_finish_turn
            ),
        ):
            orchestrator._resume_pipeline(ts)

        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.needs_input
        assert updated.last_seen_comment_id == "cmt-ticket-1-3"
        assert updated.replay_from_comment_id == "cmt-seen-1"

    def test_new_ticket_stop_during_finish_turn_keeps_park(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        """A first-turn stop during the final transition survives the guarded write."""
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))
        linear.set_response("list_comments_since", [])

        def park_during_finish_turn(tid: str, turn: str | None) -> None:
            orchestrator._cancel_ticket(tid)
            orchestrator._park_cancelled_turn(
                tid, "**Symphony**: stopped", kind="cleanup"
            )

        with (
            mock.patch(
                "symphony_linear.orchestrator.clone_workspace",
                return_value="/tmp/ws/TEAM-1",
            ),
            mock.patch("symphony_linear.orchestrator.finalize_workspace"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                return_value=("ses-abc", "Done!", None),
            ),
            mock.patch.object(
                orchestrator, "_finish_turn", side_effect=park_during_finish_turn
            ),
        ):
            orchestrator._new_ticket_pipeline(_make_issue(description="Fix"))

        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.needs_input
        assert updated.last_seen_comment_id == "cmt-ticket-1-4"
        assert updated.replay_from_comment_id == REPLAY_FROM_START
        assert updated.session_id == "ses-abc"

    def test_final_post_failure_after_park_does_not_overwrite_park(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        """The failure write skips an entry parked without setting the cancel flag."""
        ts = _add_ticket_state(orchestrator, status=TicketStatus.needs_input)
        linear.set_response(
            "list_comments_since", [_make_comment("cmt-human-1", "Work")]
        )
        orig_retry = orchestrator._retry_transient

        def retry(tid: str, description: str, call: Any) -> Any:
            if description == "posting the final reply":
                orchestrator._park_cancelled_turn(
                    tid, "**Symphony**: stopped", kind="cleanup"
                )
                raise TrackerError("post failed")
            return orig_retry(tid, description, call)

        with (
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ),
            mock.patch.object(orchestrator, "_retry_transient", side_effect=retry),
        ):
            orchestrator._resume_pipeline(ts)

        assert not orchestrator._is_cancelled("ticket-1")
        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.status == TicketStatus.needs_input
        assert updated.last_seen_comment_id == "cmt-ticket-1-2"
        assert updated.replay_from_comment_id == "cmt-seen-1"

    def test_error_write_between_cancel_and_park_leaves_entry_for_park(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        """A cancel before the park lets the error write skip, then the park lands."""
        ts = _add_ticket_state(orchestrator, status=TicketStatus.needs_input)
        linear.set_response(
            "list_comments_since", [_make_comment("cmt-human-1", "Work")]
        )
        orig_post = orchestrator._post_comment_safe

        def cancel_during_error_post(
            tid: str, body: str, **kwargs: Any
        ) -> Comment | None:
            orchestrator._cancel_ticket(tid)
            return orig_post(tid, body, **kwargs)

        with (
            mock.patch(
                "symphony_linear.orchestrator.run_resume",
                side_effect=OpenCodeError("boom"),
            ),
            mock.patch.object(
                orchestrator,
                "_post_comment_safe",
                side_effect=cancel_during_error_post,
            ),
        ):
            orchestrator._resume_pipeline(ts)

        after_error = orchestrator._state.get("ticket-1")
        assert after_error is not None
        assert after_error.status == TicketStatus.working
        assert after_error.last_seen_comment_id == "cmt-seen-1"
        assert after_error.replay_from_comment_id is None

        orchestrator._park_cancelled_turn(
            "ticket-1", "**Symphony**: stopped", kind="cleanup"
        )
        parked = orchestrator._state.get("ticket-1")
        assert parked is not None
        assert parked.status == TicketStatus.needs_input
        assert parked.last_seen_comment_id == "cmt-ticket-1-3"
        assert parked.replay_from_comment_id == "cmt-seen-1"

    def test_deleted_replay_anchor_no_session_path_uses_post_notice_comments(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        ts = _add_ticket_state(orchestrator, status=TicketStatus.needs_input)
        ts.session_id = None
        ts.last_seen_comment_id = "cmt-notice"
        ts.replay_from_comment_id = "cmt-deleted"
        orchestrator._state.save()
        tick_issue = _make_issue(id="ticket-1", state="Needs Input", labels=["Agent"])
        linear.set_response("list_triggered_issues", [tick_issue])

        def list_comments_since(issue_id: str, comment_id: str | None) -> list[Comment]:
            if comment_id == "cmt-deleted":
                return []
            return [_make_comment("cmt-human-2", "later reply")]

        with (
            mock.patch.object(
                orchestrator._tracker,
                "list_comments_since",
                side_effect=list_comments_since,
            ),
            mock.patch.object(orchestrator, "_schedule_task") as m_schedule,
        ):
            orchestrator._tick()

        m_schedule.assert_called_once()
        pending = m_schedule.call_args.args[3]
        assert "later reply" in pending

    def test_replay_fetch_error_no_session_path_skips_ticket(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
    ) -> None:
        ts = _add_ticket_state(orchestrator, status=TicketStatus.needs_input)
        ts.session_id = None
        ts.last_seen_comment_id = "cmt-notice"
        ts.replay_from_comment_id = "cmt-seen-1"
        orchestrator._state.save()
        tick_issue = _make_issue(id="ticket-1", state="Needs Input", labels=["Agent"])
        linear.set_response("list_triggered_issues", [tick_issue])

        def list_comments_since(issue_id: str, comment_id: str | None) -> list[Comment]:
            if comment_id == "cmt-seen-1":
                raise TrackerError("transient")
            return [_make_comment("cmt-human-2", "later reply")]

        with (
            mock.patch.object(
                orchestrator._tracker,
                "list_comments_since",
                side_effect=list_comments_since,
            ),
            mock.patch.object(orchestrator, "_schedule_task") as m_schedule,
        ):
            orchestrator._tick()

        m_schedule.assert_not_called()
        updated = orchestrator._state.get("ticket-1")
        assert updated is not None
        assert updated.replay_from_comment_id == "cmt-seen-1"

    @staticmethod
    def _restarted(orchestrator: Orchestrator, tmp_path: Path) -> Orchestrator:
        reloaded = StateManager(tmp_path / "state.json")
        reloaded.load()
        return Orchestrator(
            config=orchestrator._config,
            state=reloaded,
            tracker=orchestrator._tracker,
            workspace=orchestrator._workspace,
        )

    @staticmethod
    def _wait_for_tasks(orchestrator: Orchestrator) -> None:
        with orchestrator._task_lock:
            futures = list(orchestrator._active_tasks.values())
        for future in futures:
            future.result(timeout=5)

    def test_stop_exit_after_notice_does_not_restart_turn(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
    ) -> None:
        """A daemon exit between the mid-turn stop notice and the anchor write
        leaves the ticket parked, and the notice does not start a turn."""
        _add_ticket_state(orchestrator, status=TicketStatus.working)
        orchestrator._state.save()
        self._register_live_proc(orchestrator)

        timeline = [
            _make_comment("cmt-seen-1", "previous answer", user_id="usr-bot"),
            _make_comment("cmt-human-1", "first instruction"),
        ]
        linear.set_response("list_comments_since", list(timeline))
        tick_issue = _make_issue(id="ticket-1", state="Needs Input", labels=["Agent"])
        linear.set_response("list_triggered_issues", [tick_issue])
        linear.set_response("get_issue", tick_issue)

        def die_after_notice(tid: str, body: str, **kwargs: Any) -> Comment:
            timeline.append(
                _make_comment(
                    "cmt-ticket-1-2",
                    f"{body}\n\n*Symphony · {kwargs['kind']}*",
                    user_id="usr-bot",
                )
            )
            linear.set_response("list_comments_since", list(timeline))
            raise SystemExit(1)

        with mock.patch.object(
            orchestrator, "_post_comment_safe", side_effect=die_after_notice
        ):
            with pytest.raises(SystemExit):
                orchestrator._tick()

        restarted = self._restarted(orchestrator, tmp_path)
        saved = restarted._state.get("ticket-1")
        assert saved is not None
        assert saved.status == TicketStatus.needs_input
        assert saved.last_seen_comment_id == "cmt-human-1"
        assert saved.replay_from_comment_id == "cmt-seen-1"

        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ) as m_run_resume,
        ):
            restarted._tick()
            self._wait_for_tasks(restarted)
            m_run_resume.assert_not_called()

            timeline.append(_make_comment("cmt-human-2", "second instruction"))
            linear.set_response("list_comments_since", list(timeline))
            restarted._tick()
            self._wait_for_tasks(restarted)

        m_run_resume.assert_called_once()
        msg = m_run_resume.call_args.kwargs["message"]
        assert "first instruction" in msg
        assert "second instruction" in msg
        assert msg.index("first instruction") < msg.index("second instruction")
        assert "previous answer" not in msg

    def test_dirty_refusal_exit_after_notice_does_not_restart_turn(
        self,
        orchestrator: Orchestrator,
        linear: FakeLinearClient,
        tmp_path: Path,
    ) -> None:
        """A daemon exit between the dirty-workspace refusal post and the
        cleanup_refused_state write leaves the ticket parked at the baseline."""
        ws_dir = tmp_path / "workspaces" / "TEAM-1" / "repo"
        ws_dir.mkdir(parents=True)
        (ws_dir / "sentinel").write_text("x")

        _add_ticket_state(
            orchestrator,
            workspace_path=str(ws_dir),
            status=TicketStatus.working,
        )
        orchestrator._state.save()
        timeline = [
            _make_comment("cmt-seen-1", "previous answer", user_id="usr-bot"),
            _make_comment("cmt-human-1", "first instruction"),
        ]
        linear.set_response("list_comments_since", list(timeline))
        linear.set_response("list_triggered_issues", [])
        linear.set_response("get_issue", _make_issue(state="Done"))
        orchestrator._active_tasks["ticket-1"] = Future()

        def die_after_notice(tid: str, body: str, **kwargs: Any) -> Comment:
            timeline.append(
                _make_comment(
                    "cmt-ticket-1-2",
                    f"{body}\n\n*Symphony · {kwargs['kind']}*",
                    user_id="usr-bot",
                )
            )
            linear.set_response("list_comments_since", list(timeline))
            raise SystemExit(1)

        with (
            mock.patch(
                "symphony_linear.orchestrator.dirty_summary",
                return_value="2 uncommitted files.",
            ),
            mock.patch.object(orchestrator, "_cancel_ticket"),
            mock.patch.object(
                orchestrator, "_post_comment_safe", side_effect=die_after_notice
            ),
        ):
            with pytest.raises(SystemExit):
                orchestrator._tick()

        restarted = self._restarted(orchestrator, tmp_path)
        saved = restarted._state.get("ticket-1")
        assert saved is not None
        assert saved.status == TicketStatus.needs_input
        assert saved.last_seen_comment_id == "cmt-human-1"
        assert saved.replay_from_comment_id == "cmt-seen-1"
        assert saved.cleanup_refused_state is None
        assert ws_dir.exists()

        moved = _make_issue(id="ticket-1", state="Needs Input", labels=["Agent"])
        linear.set_response("list_triggered_issues", [moved])
        linear.set_response("get_issue", moved)
        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ) as m_run_resume,
        ):
            restarted._tick()
            self._wait_for_tasks(restarted)
            m_run_resume.assert_not_called()

            timeline.append(_make_comment("cmt-human-2", "second instruction"))
            linear.set_response("list_comments_since", list(timeline))
            restarted._tick()
            self._wait_for_tasks(restarted)

        m_run_resume.assert_called_once()
        msg = m_run_resume.call_args.kwargs["message"]
        assert "first instruction" in msg
        assert "second instruction" in msg
        assert msg.index("first instruction") < msg.index("second instruction")
        assert "previous answer" not in msg

    def test_qa_repair_exit_after_notice_does_not_restart_turn(
        self,
        tmp_path: Path,
        state_mgr: StateManager,
        linear: FakeLinearClient,
    ) -> None:
        """A daemon exit between the stale QA repair notice and the anchor
        write leaves the ticket parked, and the notice starts no turn."""
        config = _make_qa_config(tmp_path)
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=tmp_path / "ws",
        )  # type: ignore[arg-type]
        _add_ticket_state(orch, status=TicketStatus.working)
        orch._state.save()
        qa_issue = _make_issue(id="ticket-1", state="In Review", labels=["Agent"])
        timeline = [
            _make_comment("cmt-seen-1", "previous answer", user_id="usr-bot"),
            _make_comment("cmt-human-1", "first instruction"),
        ]
        linear.set_response("list_comments_since", list(timeline))
        linear.set_response("list_triggered_issues", [qa_issue])

        def die_after_notice(tid: str, body: str, **kwargs: Any) -> Comment:
            timeline.append(
                _make_comment(
                    "cmt-ticket-1-2",
                    f"{body}\n\n*Symphony · {kwargs['kind']}*",
                    user_id="usr-bot",
                )
            )
            linear.set_response("list_comments_since", list(timeline))
            raise SystemExit(1)

        with (
            mock.patch.object(orch, "_reconcile_serve"),
            mock.patch.object(orch, "_post_comment_safe", side_effect=die_after_notice),
        ):
            with pytest.raises(SystemExit):
                orch._tick()

        restarted = self._restarted(orch, tmp_path)
        saved = restarted._state.get("ticket-1")
        assert saved is not None
        assert saved.status == TicketStatus.needs_input
        assert saved.last_seen_comment_id == "cmt-human-1"
        assert saved.replay_from_comment_id == "cmt-seen-1"

        with (
            mock.patch.object(restarted, "_reconcile_serve"),
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume", return_value=("Done!", None)
            ) as m_run_resume,
        ):
            restarted._tick()
            self._wait_for_tasks(restarted)
            m_run_resume.assert_not_called()

            timeline.append(_make_comment("cmt-human-2", "second instruction"))
            linear.set_response("list_comments_since", list(timeline))
            restarted._tick()
            self._wait_for_tasks(restarted)

        m_run_resume.assert_called_once()
        msg = m_run_resume.call_args.kwargs["message"]
        assert "first instruction" in msg
        assert "second instruction" in msg
        assert msg.index("first instruction") < msg.index("second instruction")
        assert "previous answer" not in msg


# ---------------------------------------------------------------------------
# Wake event and tick lock
# ---------------------------------------------------------------------------


class TestWake:
    def test_wake_causes_immediate_tick(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """wake() causes the next _tick to run within ~1s instead of the full 30s poll."""
        orchestrator._config.poll_interval_seconds = 30
        linear.set_response("list_triggered_issues", [])

        tick_times: list[float] = []
        first_done = threading.Event()
        second_done = threading.Event()
        orig = orchestrator._tick

        def counting_tick() -> None:
            tick_times.append(time.monotonic())
            if len(tick_times) == 1:
                first_done.set()
            elif len(tick_times) == 2:
                second_done.set()
            orig()

        orchestrator._tick = counting_tick  # type: ignore[method-assign]

        # signal.signal() only works in the main thread, so stub it out.
        orchestrator._install_signal_handlers = lambda: None  # type: ignore[method-assign]

        def do_run() -> None:
            orchestrator.run()

        t = threading.Thread(target=do_run, daemon=True)
        t.start()

        assert first_done.wait(timeout=3), "First tick never happened"

        t0 = time.monotonic()
        orchestrator.wake()
        assert second_done.wait(timeout=5), "Second tick never arrived after wake"
        latency = time.monotonic() - t0

        # Should be well under the 30s poll interval
        assert latency < 5.0, (
            f"Tick latency {latency:.2f}s >> expected <5s (poll interval=30s)"
        )

        orchestrator._shutdown.set()
        orchestrator._wake.set()
        t.join(timeout=2)

    def test_wake_does_not_cause_infinite_ticks(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A single wake() causes exactly one extra tick — _wake is cleared each iteration."""
        orchestrator._config.poll_interval_seconds = 10
        linear.set_response("list_triggered_issues", [])

        tick_count = 0
        orig = orchestrator._tick

        def counting_tick() -> None:
            nonlocal tick_count
            tick_count += 1
            time.sleep(0.02)
            orig()

        orchestrator._tick = counting_tick  # type: ignore[method-assign]
        orchestrator._install_signal_handlers = lambda: None  # type: ignore[method-assign]

        def do_run() -> None:
            orchestrator.run()

        t = threading.Thread(target=do_run, daemon=True)
        t.start()

        # Wait for first tick
        time.sleep(0.3)
        assert tick_count >= 1, f"Expected at least 1 tick, got {tick_count}"

        count_before = tick_count
        orchestrator.wake()

        # Wait for the extra tick from wake (should be fast)
        time.sleep(0.5)
        assert tick_count == count_before + 1, (
            f"Expected {count_before + 1} ticks after wake, got {tick_count}"
        )

        # After more time, no additional ticks (not spinning)
        time.sleep(0.5)
        assert tick_count == count_before + 1, (
            f"Expected still {count_before + 1} ticks, got {tick_count}"
        )

        orchestrator._shutdown.set()
        orchestrator._wake.set()
        t.join(timeout=2)

    def test_shutdown_wakes_loop(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """Shutdown via _signal_handler wakes a sleeping run loop immediately."""
        import signal

        orchestrator._config.poll_interval_seconds = 30
        linear.set_response("list_triggered_issues", [])

        loop_exited = threading.Event()
        tick_count = 0

        def quick_tick() -> None:
            nonlocal tick_count
            tick_count += 1

        orchestrator._tick = quick_tick  # type: ignore[method-assign]
        orchestrator._install_signal_handlers = lambda: None  # type: ignore[method-assign]

        def do_run() -> None:
            orchestrator.run()
            loop_exited.set()

        t = threading.Thread(target=do_run, daemon=True)
        t.start()

        # Wait for first tick
        time.sleep(0.3)
        assert tick_count >= 1

        # Trigger shutdown via signal handler
        t0 = time.monotonic()
        orchestrator._signal_handler(signal.SIGTERM, None)

        # Loop should exit quickly (not after 30s)
        assert loop_exited.wait(timeout=5), "Loop did not exit within 5s"
        elapsed = time.monotonic() - t0
        assert elapsed < 5.0, (
            f"Shutdown took {elapsed:.2f}s, expected <5s (poll interval=30s)"
        )

        t.join(timeout=2)


class TestTickLock:
    def test_tick_lock_prevents_overlap(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """Two concurrent calls to _tick are serialized by _tick_lock."""
        linear.set_response("list_triggered_issues", [])

        fetch_calls: list[str] = []
        t1_inside = threading.Event()
        t1_release = threading.Event()

        def slow_fetch() -> list[Any]:
            fetch_calls.append(threading.current_thread().name)
            t1_inside.set()
            t1_release.wait()
            return []

        with mock.patch.object(orchestrator, "_fetch_triggered_issues", slow_fetch):
            # Thread A: starts _tick, acquires lock, calls fetch, blocks
            t1 = threading.Thread(target=orchestrator._tick, name="t1")
            t1.start()
            assert t1_inside.wait(timeout=2), "t1 never entered fetch"

            # Thread B: starts _tick, should block on _tick_lock
            t2 = threading.Thread(target=orchestrator._tick, name="t2")
            t2.start()

            # Give t2 time to try to acquire the lock
            time.sleep(0.3)

            # t2 should NOT have called fetch (still blocked on lock)
            assert len(fetch_calls) == 1, (
                f"_fetch_triggered_issues called {len(fetch_calls)} times "
                f"(expected 1 — t2 should be blocked on _tick_lock)"
            )

            # Release t1
            t1_release.set()
            t1.join(timeout=2)
            t2.join(timeout=2)

            # Both threads should have called fetch
            assert len(fetch_calls) == 2, (
                f"Expected 2 fetch calls, got {len(fetch_calls)}"
            )


# ---------------------------------------------------------------------------
# Checkout-change auto-restart
# ---------------------------------------------------------------------------


class TestCheckoutRestart:
    def test_changed_while_task_in_flight_waits_until_idle(
        self, orchestrator: Orchestrator
    ) -> None:
        watcher = _FakeCheckoutWatcher("aaa", "bbb")
        orchestrator._checkout_watcher = watcher
        with orchestrator._task_lock:
            orchestrator._active_tasks["ticket-1"] = Future()

        with mock.patch(
            "symphony_linear.orchestrator.validate_checkout"
        ) as mock_validate:
            assert orchestrator._checkout_restart_due() is False
        # In flight: no validation, baseline untouched, so the change is still
        # pending once the task finishes.
        mock_validate.assert_not_called()
        assert watcher.head == "aaa"

        with orchestrator._task_lock:
            orchestrator._active_tasks.clear()
        with mock.patch(
            "symphony_linear.orchestrator.validate_checkout", return_value=True
        ):
            assert orchestrator._checkout_restart_due() is True
        assert watcher.head == "bbb"

    def test_changed_idle_and_valid_requests_restart(
        self, orchestrator: Orchestrator, caplog: pytest.LogCaptureFixture
    ) -> None:
        watcher = _FakeCheckoutWatcher("aaaaaaaaaaaa", "bbbbbbbbbbbb")
        orchestrator._checkout_watcher = watcher

        with mock.patch(
            "symphony_linear.orchestrator.validate_checkout", return_value=True
        ) as mock_validate:
            with caplog.at_level(logging.INFO, logger="symphony_linear.orchestrator"):
                assert orchestrator._checkout_restart_due() is True

        mock_validate.assert_called_once_with(orchestrator._workspace)
        assert watcher.head == "bbbbbbbbbbbb"
        assert "Checkout changed (aaaaaaaaaaaa -> bbbbbbbbbbbb); restarting" in (
            caplog.text
        )

    def test_head_moved_again_during_validation_does_not_restart(
        self, orchestrator: Orchestrator
    ) -> None:
        """A newer HEAD than the validated one defers the restart to next tick."""
        watcher = _FakeCheckoutWatcher("aaa", "bbb")
        orchestrator._checkout_watcher = watcher

        with (
            mock.patch.object(watcher, "read_head", side_effect=["bbb", "ccc"]),
            mock.patch(
                "symphony_linear.orchestrator.validate_checkout", return_value=True
            ) as mock_validate,
        ):
            assert orchestrator._checkout_restart_due() is False

        mock_validate.assert_called_once_with(orchestrator._workspace)
        # Baseline is untouched, so the next tick validates the newer HEAD.
        assert watcher.head == "aaa"

    def test_validation_failure_advances_baseline_without_retry(
        self, orchestrator: Orchestrator
    ) -> None:
        watcher = _FakeCheckoutWatcher("aaa", "bbb")
        orchestrator._checkout_watcher = watcher

        with mock.patch(
            "symphony_linear.orchestrator.validate_checkout", return_value=False
        ) as mock_validate:
            assert orchestrator._checkout_restart_due() is False
            # Baseline advanced, so the same HEAD is not validated again.
            assert orchestrator._checkout_restart_due() is False

        assert mock_validate.call_count == 1
        assert watcher.head == "bbb"

    def test_later_move_after_failed_validation_retries(
        self, orchestrator: Orchestrator
    ) -> None:
        watcher = _FakeCheckoutWatcher("aaa", "bbb")
        orchestrator._checkout_watcher = watcher

        with mock.patch(
            "symphony_linear.orchestrator.validate_checkout", return_value=False
        ):
            assert orchestrator._checkout_restart_due() is False

        watcher.current = "ccc"
        with mock.patch(
            "symphony_linear.orchestrator.validate_checkout", return_value=True
        ) as mock_validate:
            assert orchestrator._checkout_restart_due() is True
        mock_validate.assert_called_once_with(orchestrator._workspace)

    def test_disabled_watcher_never_reads_or_validates(
        self, orchestrator: Orchestrator
    ) -> None:
        watcher = _FakeCheckoutWatcher("aaa", "bbb", disabled=True)
        orchestrator._checkout_watcher = watcher

        with mock.patch(
            "symphony_linear.orchestrator.validate_checkout"
        ) as mock_validate:
            assert orchestrator._checkout_restart_due() is False

        assert watcher.read_calls == 0
        mock_validate.assert_not_called()

    def test_run_restarts_and_runs_shutdown_handler(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        linear.set_response("list_triggered_issues", [])
        orchestrator._config.poll_interval_seconds = 30
        orchestrator._checkout_watcher = _FakeCheckoutWatcher("aaa", "bbb")
        orchestrator._install_signal_handlers = lambda: None  # type: ignore[method-assign]

        ticks: list[int] = []
        orchestrator._tick = lambda: ticks.append(1)  # type: ignore[method-assign]

        shutdown_called = threading.Event()
        original_shutdown = orchestrator._shutdown_handler

        def spy_shutdown() -> None:
            shutdown_called.set()
            original_shutdown()

        orchestrator._shutdown_handler = spy_shutdown  # type: ignore[method-assign]

        with mock.patch(
            "symphony_linear.orchestrator.validate_checkout", return_value=True
        ):
            result = orchestrator.run()

        assert result is True
        assert shutdown_called.is_set()
        assert ticks == []

    def test_run_does_not_restart_when_signal_lands_during_validation(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        linear.set_response("list_triggered_issues", [])
        orchestrator._checkout_watcher = _FakeCheckoutWatcher("aaa", "bbb")
        orchestrator._install_signal_handlers = lambda: None  # type: ignore[method-assign]

        def signal_during_validation(_workspace: object) -> bool:
            orchestrator._shutdown.set()
            return True

        with mock.patch(
            "symphony_linear.orchestrator.validate_checkout",
            side_effect=signal_during_validation,
        ):
            assert orchestrator.run() is False

    def test_run_does_not_restart_when_signal_lands_during_cleanup(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """A signal during _shutdown_handler turns a restart into a plain exit."""
        import signal

        linear.set_response("list_triggered_issues", [])
        orchestrator._config.poll_interval_seconds = 30
        orchestrator._checkout_watcher = _FakeCheckoutWatcher("aaa", "bbb")
        orchestrator._install_signal_handlers = lambda: None  # type: ignore[method-assign]
        orchestrator._tick = lambda: None  # type: ignore[method-assign]

        original_shutdown = orchestrator._shutdown_handler

        def signal_during_cleanup() -> None:
            orchestrator._signal_handler(signal.SIGTERM, None)
            original_shutdown()

        orchestrator._shutdown_handler = signal_during_cleanup  # type: ignore[method-assign]

        with mock.patch(
            "symphony_linear.orchestrator.validate_checkout", return_value=True
        ):
            assert orchestrator.run() is False


# ---------------------------------------------------------------------------
# Restart on request (the web UI's settings page)
# ---------------------------------------------------------------------------


class TestRequestedRestart:
    def test_request_wakes_the_loop_and_reports_pending(
        self, orchestrator: Orchestrator
    ) -> None:
        assert orchestrator.is_restart_pending() is False

        orchestrator.request_restart()

        assert orchestrator.is_restart_pending() is True
        # Otherwise the request waits in _wake.wait() for a whole poll
        # interval after the human pressed the button.
        assert orchestrator._wake.is_set()

    def test_deferred_while_task_in_flight_logs_once(
        self, orchestrator: Orchestrator, caplog: pytest.LogCaptureFixture
    ) -> None:
        with orchestrator._task_lock:
            orchestrator._active_tasks["ticket-1"] = Future()
        orchestrator.request_restart()

        with caplog.at_level(logging.INFO, logger="symphony_linear.orchestrator"):
            assert orchestrator._requested_restart_due() is False
            # The loop calls this every tick while a turn runs; one line per
            # request, not one per tick.
            assert orchestrator._requested_restart_due() is False

        assert (
            caplog.text.count(
                "Restart requested; deferred until 1 active task(s) finish"
            )
            == 1
        )
        assert orchestrator.is_restart_pending() is True

        with orchestrator._task_lock:
            orchestrator._active_tasks.clear()
        with caplog.at_level(logging.INFO, logger="symphony_linear.orchestrator"):
            assert orchestrator._requested_restart_due() is True
        assert "Restart requested; restarting" in caplog.text
        # Cleared as it is acted on, so the banner goes away.
        assert orchestrator.is_restart_pending() is False

    def test_a_second_request_after_a_deferral_logs_again(
        self, orchestrator: Orchestrator, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Each request gets one deferral line; the flag is not sticky."""
        with orchestrator._task_lock:
            orchestrator._active_tasks["ticket-1"] = Future()

        orchestrator.request_restart()
        with caplog.at_level(logging.INFO, logger="symphony_linear.orchestrator"):
            assert orchestrator._requested_restart_due() is False

        with orchestrator._task_lock:
            orchestrator._active_tasks.clear()
        assert orchestrator._requested_restart_due() is True

        with orchestrator._task_lock:
            orchestrator._active_tasks["ticket-2"] = Future()
        orchestrator.request_restart()
        with caplog.at_level(logging.INFO, logger="symphony_linear.orchestrator"):
            assert orchestrator._requested_restart_due() is False

        assert caplog.text.count("Restart requested; deferred until") == 2

    def test_a_new_request_revalidates_a_head_that_already_failed(
        self, orchestrator: Orchestrator
    ) -> None:
        """A failed checkout validation is cached per HEAD, but a new request
        (another save on the settings page) must check again: the earlier
        failure may have been fixed, and the human is asking for a restart."""
        watcher = _FakeCheckoutWatcher("aaa", "bbb")
        orchestrator._checkout_watcher = watcher
        orchestrator._checkout_head_at_start = "aaa"

        with mock.patch(
            "symphony_linear.orchestrator.validate_checkout", return_value=False
        ) as mock_validate:
            orchestrator.request_restart()
            assert orchestrator._requested_restart_due() is False
            # The same request on later ticks does not run the minute-long
            # check again.
            assert orchestrator._requested_restart_due() is False
            assert mock_validate.call_count == 1

            orchestrator.request_restart()
            assert orchestrator._requested_restart_due() is False
            assert mock_validate.call_count == 2

        # The request stays pending: the banner keeps showing and the old code
        # keeps running.
        assert orchestrator.is_restart_pending() is True

    def test_run_restarts_on_a_request_from_another_thread(
        self, orchestrator: Orchestrator, linear: FakeLinearClient
    ) -> None:
        """The request wakes the sleeping loop and re-executes the daemon."""
        linear.set_response("list_triggered_issues", [])
        orchestrator._config.poll_interval_seconds = 30
        orchestrator._install_signal_handlers = lambda: None  # type: ignore[method-assign]

        ticked = threading.Event()
        orchestrator._tick = lambda: ticked.set()  # type: ignore[method-assign]

        shutdown_called = threading.Event()
        original_shutdown = orchestrator._shutdown_handler

        def spy_shutdown() -> None:
            shutdown_called.set()
            original_shutdown()

        orchestrator._shutdown_handler = spy_shutdown  # type: ignore[method-assign]

        result: list[bool] = []
        thread = threading.Thread(target=lambda: result.append(orchestrator.run()))
        thread.start()
        try:
            assert ticked.wait(timeout=5)
            orchestrator.request_restart()
            thread.join(timeout=5)
            assert not thread.is_alive()
        finally:
            if thread.is_alive():
                orchestrator._shutdown.set()
                orchestrator._wake.set()
                thread.join(timeout=5)

        assert result == [True]
        assert shutdown_called.is_set()


# ---------------------------------------------------------------------------
# Webhook server integration in orchestrator
# ---------------------------------------------------------------------------


class TestWebhookServerIntegration:
    def test_started_after_recovery(
        self,
        tmp_config: AppConfig,
        state_mgr: StateManager,
        linear: FakeLinearClient,
        tmp_path: Path,
    ) -> None:
        """WebhookServer.start() is called after _recover_state() in run()."""
        mock_ws = mock.MagicMock(spec=WebhookServer)
        mock_ws.port = 8888

        orch = Orchestrator(
            config=tmp_config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=tmp_config.linear),
            workspace=tmp_path / "ws",
            webhook_server=mock_ws,
        )  # type: ignore[arg-type]

        # Quiet: no Linear calls during recovery (state is empty).
        linear.set_response("list_triggered_issues", [])

        # Avoid real signal handlers interfering.
        orch._install_signal_handlers = lambda: None  # type: ignore[method-assign]

        def do_run_then_shutdown() -> None:
            orch.run()

        t = threading.Thread(target=do_run_then_shutdown, daemon=True)
        t.start()

        # Give run() time to enter the loop, then signal shutdown.
        time.sleep(0.15)
        orch._shutdown.set()
        orch._wake.set()
        t.join(timeout=2)

        # start() must have been called after _recover_state (which always runs first).
        mock_ws.start.assert_called_once()
        # stop() must have been called by _shutdown_handler.
        mock_ws.stop.assert_called_once()


# ---------------------------------------------------------------------------
# Integration
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestIntegration:
    def test_new_ticket_end_to_end(
        self, tmp_path: Path, tmp_config: AppConfig, state_mgr: StateManager
    ) -> None:
        import shutil

        if shutil.which("bwrap") is None:
            pytest.skip("bwrap not available")
        if shutil.which("git") is None:
            pytest.skip("git not available")

        linear = FakeLinearClient()
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[
                    ProjectLink(label="Repo", url="https://github.com/org/repo.git")
                ],
            ),
        )
        linear.set_response("get_issue", _make_issue(description="Fix"))

        ws_root = tmp_path / "ws"
        ws_root.mkdir()
        source_repo = tmp_path / "source"
        source_repo.mkdir()
        subprocess.run(
            ["git", "init", "-b", "main"], cwd=str(source_repo), capture_output=True
        )
        subprocess.run(
            ["git", "config", "user.email", "test@test.com"],
            cwd=str(source_repo),
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test"],
            cwd=str(source_repo),
            capture_output=True,
        )
        (source_repo / "README.md").write_text("# Test\n")
        subprocess.run(
            ["git", "add", "README.md"], cwd=str(source_repo), capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", "init"], cwd=str(source_repo), capture_output=True
        )
        linear.set_response(
            "get_project",
            Project(
                id="proj-1",
                name="Test",
                links=[ProjectLink(label="Repo", url=str(source_repo))],
            ),
        )

        config = _make_config(tmp_path, **{"linear": {"api_key": "test"}})
        orch = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=LinearTracker(linear=linear, config=config.linear),
            workspace=ws_root,
        )  # type: ignore[arg-type]

        with mock.patch(
            "symphony_linear.orchestrator.run_initial",
            return_value=("ses-int", "Done.", None),
        ):
            orch._new_ticket_pipeline(_make_issue())

        ts = orch._state.get("ticket-1")
        assert ts is not None
        assert ts.status == TicketStatus.needs_input
        assert Path(ts.workspace_path).is_dir()
        from symphony_linear.workspace import remove

        remove("TEAM-1", str(ws_root))


# ---------------------------------------------------------------------------
# A user's Done survives a turn that already read its input
# ---------------------------------------------------------------------------


class TestLocalTrackerSecretsURL:
    def test_resume_renders_the_project_secrets_map_after_a_url_edit(
        self, tmp_path: Path
    ) -> None:
        from types import SimpleNamespace

        from symphony_linear.webui import repos as repos_module

        secrets_dir = tmp_path / "secrets"
        config = _make_config(tmp_path, sandbox={"secrets_dir": str(secrets_dir)})
        tracker = LocalTracker(tmp_path / "local")
        store = tracker.store
        project = store.resolve_project("https://github.com/org/repo.git", "Repo")
        store.set_project_secret(project.id, "TOKEN", "it's value")
        ticket = store.create_started_draft(
            title="A ticket", description="Work", project_id=project.id
        )
        store.set_state(ticket.id, STATE_NEEDS_INPUT)
        previous = tracker.post_comment(ticket.id, "previous reply", "final")
        store.add_human_comment(ticket.id, "please continue")

        ws_root = tmp_path / "workspaces"
        repo_dir = ws_root / ticket.id / "repo"
        (repo_dir / ".git").mkdir(parents=True)
        git_config = repo_dir / ".git" / "config"
        old_remote = '[remote "origin"]\n\turl = https://github.com/org/repo.git\n'
        git_config.write_text(old_remote)
        legacy_file = secrets_dir / "github.com" / "org" / "repo.env"
        legacy_file.parent.mkdir(parents=True)
        legacy_file.write_text("LEGACY='ignored'\n")

        request = SimpleNamespace(
            app=SimpleNamespace(store=store, config=config, workspace_dir=ws_root)
        )
        repos_module.update_project(
            request,
            project.id,
            new_url="https://github.com/org/gadgets.git",
        )
        assert store.project_secrets(project.id) == {"TOKEN": "it's value"}
        assert legacy_file.read_text() == "LEGACY='ignored'\n"

        state_mgr = StateManager(tmp_path / "state.json")
        state_mgr.load()
        ticket_state = TicketState(
            ticket_id=ticket.id,
            ticket_identifier=ticket.id,
            repo_url="https://github.com/org/repo.git",
            workspace_path=str(repo_dir),
            branch=f"symphony/{ticket.id}",
            status=TicketStatus.needs_input,
            session_id="ses-1",
            last_seen_comment_id=previous.id,
        )
        state_mgr.upsert(ticket_state)
        orchestrator = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=tracker,
            workspace=ws_root,
        )

        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume",
                return_value=("Done!", None),
            ) as m_resume,
        ):
            orchestrator._resume_pipeline(ticket_state)

        installed = ws_root / ticket.id / "secrets.env"
        assert installed.read_text() == "export TOKEN='it'\\''s value'\n"
        assert m_resume.call_args.kwargs.get("secrets_file") == str(installed)
        assert git_config.read_text() == old_remote

    def test_empty_map_never_falls_back_to_a_legacy_file(self, tmp_path: Path) -> None:
        from types import SimpleNamespace

        from symphony_linear.webui import repos as repos_module

        secrets_dir = tmp_path / "secrets"
        config = _make_config(tmp_path, sandbox={"secrets_dir": str(secrets_dir)})
        tracker = LocalTracker(tmp_path / "local")
        store = tracker.store
        project = store.resolve_project("https://github.com/org/repo.git", "Repo")
        ticket = store.create_started_draft(
            title="A ticket", description="Work", project_id=project.id
        )
        ws_root = tmp_path / "workspaces"
        ticket_dir = ws_root / ticket.id
        ticket_dir.mkdir(parents=True, mode=0o700)
        stale = ticket_dir / "secrets.env"
        stale.write_text("STALE='1'\n")
        legacy_file = secrets_dir / "github.com" / "org" / "repo.env"
        legacy_file.parent.mkdir(parents=True)
        legacy_file.write_text("LEGACY='1'\n")
        legacy_file_new = secrets_dir / "github.com" / "org" / "gadgets.env"
        request = SimpleNamespace(
            app=SimpleNamespace(store=store, config=config, workspace_dir=ws_root)
        )
        repos_module.update_project(
            request,
            project.id,
            new_url="https://github.com/org/gadgets.git",
        )
        orchestrator = Orchestrator(
            config=config,
            state=StateManager(tmp_path / "state.json"),
            tracker=tracker,
            workspace=ws_root,
        )

        installed = orchestrator._install_secrets_file(
            ticket.id, "https://github.com/org/gadgets.git"
        )

        assert installed is None
        assert not stale.exists()
        assert legacy_file.exists()
        assert not legacy_file_new.exists()


class TestLocalTrackerDoneDuringATurn:
    def test_a_done_ticket_is_not_pulled_back_by_the_resume_turn(
        self, tmp_path: Path
    ) -> None:
        """The *start* of a resume turn must not undo Done.

        The resume worker reads its input and is inside the agent turn when the
        user presses Done.  ``transition_to(in_progress)`` must not move it.
        The end-of-turn ``needs_input`` transition is allowed from Done on
        purpose (the dirty-workspace refusal depends on it), so the final
        state is Needs Input; the state while the turn is blocked is what this
        test protects.
        """
        config = _make_config(tmp_path)
        tracker = LocalTracker(tmp_path / "local")
        store = tracker.store
        ticket = store.create_draft(
            title="A ticket", description="Work", repo="owner/name"
        )
        store.set_state(ticket.id, STATE_NEEDS_INPUT)
        previous = tracker.post_comment(ticket.id, "previous reply", "final")
        store.add_human_comment(ticket.id, "please continue")

        state_mgr = StateManager(tmp_path / "state.json")
        state_mgr.load()
        ticket_state = TicketState(
            ticket_id=ticket.id,
            ticket_identifier=ticket.id,
            repo_url="git@github.com:owner/name.git",
            workspace_path=str(tmp_path / "workspaces" / ticket.id / "repo"),
            branch=f"symphony/{ticket.id}",
            status=TicketStatus.needs_input,
            session_id="ses-1",
            last_seen_comment_id=previous.id,
        )
        state_mgr.upsert(ticket_state)
        orchestrator = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=tracker,
            workspace=tmp_path / "workspaces",
        )

        entered = threading.Event()
        release = threading.Event()

        def blocking_resume(**_kwargs: Any) -> tuple[str, None]:
            entered.set()
            assert release.wait(10), "the test never released the turn"
            return "Done!", None

        with (
            mock.patch(
                "symphony_linear.orchestrator.load_project_config",
                return_value=ProjectConfig(),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_resume",
                side_effect=blocking_resume,
            ),
        ):
            worker = threading.Thread(
                target=orchestrator._resume_pipeline, args=(ticket_state,)
            )
            worker.start()
            try:
                assert entered.wait(10), "the resume turn never started"
                # The user presses Done while the agent is working.
                store.set_state(ticket.id, STATE_DONE)
                blocked = store.get(ticket.id)
                assert blocked is not None
                # The turn's start transition was refused: Done is intact
                # until the turn ends.
                assert blocked.state == STATE_DONE
            finally:
                release.set()
                worker.join(10)

        assert not worker.is_alive()
        # The end-of-turn needs_input transition is allowed from Done for the
        # dirty-workspace refusal, so the completed turn parks it there.
        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.state == STATE_NEEDS_INPUT


class TestLocalTrackerDirtyWorkspaceRefusal:
    @pytest.mark.parametrize("finished_state", [STATE_DONE, STATE_PARKED])
    def test_one_finished_click_never_deletes_uncommitted_work(
        self, tmp_path: Path, finished_state: str
    ) -> None:
        """Done or Parked with a dirty workspace: the refusal must be able to
        move it back.

        The first tick on an untriggered ticket with a dirty workspace
        transitions it to Needs Input and records that state.  If the
        transition is a no-op the next tick sees a difference and deletes the
        dirty workspace.  A second click, after the refusal moved the ticket
        back, is the user moving it away from that recorded state, which is
        the one case that does delete.
        """
        config = _make_config(tmp_path)
        tracker = LocalTracker(tmp_path / "local")
        store = tracker.store
        ticket = store.create_draft(
            title="Dirty work", description="Work", repo="owner/name"
        )
        store.set_state(ticket.id, STATE_NEEDS_INPUT)

        state_mgr = StateManager(tmp_path / "state.json")
        state_mgr.load()
        ws_root = tmp_path / "workspaces"
        repo_dir = ws_root / ticket.id / "repo"
        repo_dir.mkdir(parents=True)
        (repo_dir / "sentinel").write_text("uncommitted work")
        state_mgr.upsert(
            TicketState(
                ticket_id=ticket.id,
                ticket_identifier=ticket.id,
                repo_url="git@github.com:owner/name.git",
                workspace_path=str(repo_dir),
                branch=f"symphony/{ticket.id}",
                status=TicketStatus.needs_input,
            )
        )
        orchestrator = Orchestrator(
            config=config,
            state=state_mgr,
            tracker=tracker,
            workspace=ws_root,
        )

        # The user's single Done or Park click.
        store.set_state(ticket.id, finished_state)

        with mock.patch(
            "symphony_linear.orchestrator.dirty_summary",
            return_value="1 uncommitted file.",
        ):
            orchestrator._tick()
            after_first = store.get(ticket.id)
            recorded = state_mgr.get(ticket.id)
            assert after_first is not None
            assert after_first.state == STATE_NEEDS_INPUT
            assert recorded is not None
            assert recorded.cleanup_refused_state == STATE_NEEDS_INPUT
            assert repo_dir.exists()

            orchestrator._tick()
            after_second = store.get(ticket.id)
            assert after_second is not None
            assert after_second.state == STATE_NEEDS_INPUT
            assert repo_dir.exists()

            # A second click moves the ticket away from the recorded refusal
            # state, so this time the cleanup is allowed to delete.
            store.set_state(ticket.id, finished_state)
            orchestrator._tick()
            assert state_mgr.get(ticket.id) is None
            assert not repo_dir.exists()


class TestProjectlessTickets:
    """Explicit No project tickets run and clean up without Git or scripts."""

    def _setup(
        self, tmp_path: Path
    ) -> tuple[LocalTracker, StateManager, Orchestrator, Path]:
        config = _make_config(tmp_path)
        tracker = LocalTracker(tmp_path / "local")
        state_mgr = StateManager(tmp_path / "state.json")
        state_mgr.load()
        ws_root = tmp_path / "workspaces"
        orchestrator = Orchestrator(
            config=config, state=state_mgr, tracker=tracker, workspace=ws_root
        )
        return tracker, state_mgr, orchestrator, ws_root

    def _started(self, tracker: LocalTracker):
        ticket = tracker.store.create_started_draft(
            title="Projectless", description="Work", no_project=True
        )
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
        return ticket

    def _state(
        self,
        ticket,
        ws_root: Path,
        *,
        status: TicketStatus = TicketStatus.needs_input,
        **overrides: Any,
    ) -> tuple[TicketState, Path]:
        repo_dir = ws_root / ticket.id / "repo"
        repo_dir.mkdir(parents=True, exist_ok=True)
        defaults: dict[str, Any] = {
            "ticket_id": ticket.id,
            "ticket_identifier": ticket.id,
            "repo_url": "",
            "no_project": True,
            "workspace_path": str(repo_dir),
            "branch": "",
            "status": status,
        }
        defaults.update(overrides)
        return TicketState(**defaults), repo_dir

    @staticmethod
    def _finish_active_task(orchestrator: Orchestrator, ticket_id: str) -> None:
        """Simulate the task wrapper finishing after cancellation."""
        with orchestrator._task_lock:
            future = orchestrator._active_tasks.pop(ticket_id, None)
        if future is not None and not future.done():
            future.set_result(None)
        with orchestrator._subprocess_lock:
            proc = orchestrator._subprocesses.get(ticket_id)
            if proc is None or orchestrator._process_stopped(proc):
                orchestrator._subprocesses.pop(ticket_id, None)
                orchestrator._cancelled.discard(ticket_id)

    def test_initial_turn_uses_empty_projectless_workspace_without_repo_mechanisms(
        self, tmp_path: Path
    ) -> None:
        tracker, state_mgr, orchestrator, ws_root = self._setup(tmp_path)
        ticket = tracker.store.create_started_draft(
            title="Projectless", description="Work", no_project=True
        )
        issue = tracker.get_issue(ticket.id)

        with (
            mock.patch("symphony_linear.orchestrator.clone_workspace") as m_clone,
            mock.patch("symphony_linear.orchestrator.finalize_workspace") as m_finalize,
            mock.patch("symphony_linear.orchestrator.load_project_config") as m_config,
            mock.patch("symphony_linear.orchestrator.ensure_secrets_file") as m_secrets,
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                return_value=("ses-1", "Done.", None),
            ) as m_run,
        ):
            orchestrator._new_ticket_pipeline(issue)

        m_clone.assert_not_called()
        m_finalize.assert_not_called()
        m_config.assert_not_called()
        m_secrets.assert_not_called()
        m_run.assert_called_once()
        repo_dir = ws_root / ticket.id / "repo"
        assert repo_dir.is_dir()
        assert list(repo_dir.iterdir()) == []
        kwargs = m_run.call_args.kwargs
        assert Path(kwargs["workspace_path"]).resolve() == repo_dir.resolve()
        assert kwargs["secrets_file"] is None
        prompt = kwargs["prompt"]
        assert PROJECTLESS_WORKSPACE_NOTE in prompt
        assert "Do not push anything without" in prompt
        assert SECRETS_FILE_NOTE not in prompt
        assert QA_SCRIPTS_NOTE not in prompt
        assert "repository paths included" not in prompt
        assert "symphony-outbox" in prompt
        state = state_mgr.get(ticket.id)
        assert state is not None
        assert state.no_project is True
        assert state.repo_url == ""
        assert state.branch == ""

    def test_resume_preserves_projectless_files_and_omits_secrets(
        self, tmp_path: Path
    ) -> None:
        tracker, state_mgr, orchestrator, ws_root = self._setup(tmp_path)
        ticket = self._started(tracker)
        tracker.store.add_human_comment(ticket.id, "please continue")
        state, repo_dir = self._state(
            ticket, ws_root, session_id="ses-1", last_seen_comment_id=None
        )
        state_mgr.upsert(state)
        (repo_dir / "notes.txt").write_text("keep")

        with (
            mock.patch("symphony_linear.orchestrator.load_project_config") as m_config,
            mock.patch("symphony_linear.orchestrator.ensure_secrets_file") as m_secrets,
            mock.patch(
                "symphony_linear.orchestrator.run_resume",
                return_value=("Done!", None),
            ) as m_run,
        ):
            orchestrator._resume_pipeline(state)

        m_config.assert_not_called()
        m_secrets.assert_not_called()
        assert (repo_dir / "notes.txt").read_text() == "keep"
        kwargs = m_run.call_args.kwargs
        assert kwargs["secrets_file"] is None
        assert Path(kwargs["workspace_path"]).resolve() == repo_dir.resolve()
        message = kwargs["message"]
        assert PROJECTLESS_WORKSPACE_NOTE in message
        assert "Do not push anything without" in message
        assert SECRETS_FILE_NOTE not in message
        assert "repository paths included" not in message
        stored = state_mgr.get(ticket.id)
        assert stored is not None
        assert stored.no_project is True

    def test_choice_survives_restart_and_recovery_keeps_files(
        self, tmp_path: Path
    ) -> None:
        tracker, state_mgr, _orchestrator, ws_root = self._setup(tmp_path)
        ticket = self._started(tracker)
        tracker.store.add_human_comment(ticket.id, "continue after restart")
        state, repo_dir = self._state(
            ticket,
            ws_root,
            status=TicketStatus.working,
            session_id="ses-1",
            last_seen_comment_id=None,
        )
        state_mgr.upsert(state)
        state_mgr.save()
        (repo_dir / "keep.txt").write_text("survive")

        restarted_state = StateManager(tmp_path / "state.json")
        restarted_state.load()
        resumed = restarted_state.get(ticket.id)
        assert resumed is not None
        assert resumed.no_project is True
        restarted = Orchestrator(
            config=_make_config(tmp_path),
            state=restarted_state,
            tracker=tracker,
            workspace=ws_root,
        )
        issue = tracker.get_issue(ticket.id)

        with (
            mock.patch("symphony_linear.orchestrator.ensure_secrets_file") as m_secrets,
            mock.patch(
                "symphony_linear.orchestrator.run_resume",
                return_value=("Done!", None),
            ) as m_run,
        ):
            restarted._rerun_interrupted_turn(resumed, issue)

        m_secrets.assert_not_called()
        assert (repo_dir / "keep.txt").read_text() == "survive"
        kwargs = m_run.call_args.kwargs
        assert kwargs["secrets_file"] is None
        assert PROJECTLESS_WORKSPACE_NOTE in kwargs["message"]
        assert SECRETS_FILE_NOTE not in kwargs["message"]

    def test_empty_working_directory_cleanup_needs_no_confirmation_or_git_check(
        self, tmp_path: Path
    ) -> None:
        tracker, state_mgr, orchestrator, ws_root = self._setup(tmp_path)
        ticket = self._started(tracker)
        state, _repo_dir = self._state(ticket, ws_root)
        state_mgr.upsert(state)
        ticket_dir = ws_root / ticket.id
        (ticket_dir / "tmp").mkdir(exist_ok=True)
        (ticket_dir / "tmp" / "runtime").write_text("ignored sibling")
        (ticket_dir / "attachments").mkdir()
        (ticket_dir / "attachments" / "file.txt").write_text("ignored sibling")
        (ticket_dir / "secrets.env").write_text("IGNORED=1")
        tracker.store.set_state(ticket.id, STATE_DONE)

        with mock.patch(
            "symphony_linear.orchestrator.dirty_summary",
            side_effect=AssertionError("Git cleanup check must not run"),
        ) as m_dirty:
            orchestrator._tick()
            time.sleep(0.2)

        m_dirty.assert_not_called()
        assert state_mgr.get(ticket.id) is None
        assert not ticket_dir.exists()
        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert stored.comments == []

    def test_nonempty_working_directory_refuses_then_confirms_and_new_work_resets(
        self, tmp_path: Path
    ) -> None:
        tracker, state_mgr, orchestrator, ws_root = self._setup(tmp_path)
        ticket = self._started(tracker)
        state, repo_dir = self._state(ticket, ws_root, session_id="ses-1")
        state_mgr.upsert(state)
        (repo_dir / ".hidden").write_text("keep me")
        tracker.store.set_state(ticket.id, STATE_DONE)

        with mock.patch(
            "symphony_linear.orchestrator.dirty_summary",
            side_effect=AssertionError("Git cleanup check must not run"),
        ):
            orchestrator._tick()
            time.sleep(0.2)

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert stored.state == STATE_NEEDS_INPUT
        current_state = state_mgr.get(ticket.id)
        assert current_state is not None
        assert current_state.cleanup_refused_state == STATE_NEEDS_INPUT
        assert repo_dir.exists()
        refusal = [c for c in stored.comments if c.kind == "cleanup"]
        assert len(refusal) == 1
        body = refusal[0].body
        assert "**Workspace not clean — I did not delete it.**" in body
        assert "1 entry" in body
        assert ".hidden" not in body
        assert "Move or copy the files out" in body
        assert "push" not in body.lower()
        assert "Commit and push" not in body

        # New work resets the confirmation guard.
        tracker.store.add_human_comment(ticket.id, "please work on it")
        with mock.patch(
            "symphony_linear.orchestrator.run_resume",
            return_value=("Done!", None),
        ):
            orchestrator._resume_pipeline(current_state)
        after_work = state_mgr.get(ticket.id)
        assert after_work is not None
        assert after_work.cleanup_refused_state is None
        assert repo_dir.exists()

        # Moving out again warns once more instead of deleting.
        tracker.store.set_state(ticket.id, STATE_DONE)
        with mock.patch(
            "symphony_linear.orchestrator.dirty_summary",
            side_effect=AssertionError("Git cleanup check must not run"),
        ):
            orchestrator._tick()
            time.sleep(0.2)
        stored_again = tracker.store.get(ticket.id)
        assert stored_again is not None
        assert stored_again.state == STATE_NEEDS_INPUT
        assert repo_dir.exists()
        assert len([c for c in stored_again.comments if c.kind == "cleanup"]) == 2

        # A second move away confirms and deletes.
        tracker.store.set_state(ticket.id, STATE_DONE)
        with mock.patch(
            "symphony_linear.orchestrator.dirty_summary",
            side_effect=AssertionError("Git cleanup check must not run"),
        ):
            orchestrator._tick()
            time.sleep(0.2)
        assert state_mgr.get(ticket.id) is None
        assert not (ws_root / ticket.id).exists()
        final = tracker.store.get(ticket.id)
        assert final is not None
        deleted = [c for c in final.comments if c.kind == "cleanup"]
        assert len(deleted) == 3
        assert "**Workspace deleted.**" in deleted[-1].body
        assert "push" not in deleted[-1].body.lower()

    def test_unverifiable_working_directory_refuses_without_following_link(
        self, tmp_path: Path
    ) -> None:
        tracker, state_mgr, orchestrator, ws_root = self._setup(tmp_path)
        ticket = self._started(tracker)
        ticket_dir = ws_root / ticket.id
        ticket_dir.mkdir(parents=True)
        outside = tmp_path / "outside"
        outside.mkdir()
        (ticket_dir / "repo").symlink_to(outside)
        state = TicketState(
            ticket_id=ticket.id,
            ticket_identifier=ticket.id,
            repo_url="",
            no_project=True,
            workspace_path=str(ticket_dir / "repo"),
            branch="",
            status=TicketStatus.needs_input,
        )
        state_mgr.upsert(state)
        tracker.store.set_state(ticket.id, STATE_DONE)

        with mock.patch(
            "symphony_linear.orchestrator.dirty_summary",
            side_effect=AssertionError("Git cleanup check must not run"),
        ):
            orchestrator._tick()
            time.sleep(0.2)

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert stored.state == STATE_NEEDS_INPUT
        current = state_mgr.get(ticket.id)
        assert current is not None
        assert current.cleanup_refused_state == STATE_NEEDS_INPUT
        assert (ticket_dir / "repo").is_symlink()
        assert outside.is_dir()
        refusal = [c for c in stored.comments if c.kind == "cleanup"]
        assert len(refusal) == 1
        assert "Could not verify" in refusal[0].body

    def test_projectless_qa_state_never_starts_serve_scripts_or_setup(
        self, tmp_path: Path
    ) -> None:
        tracker, state_mgr, orchestrator, ws_root = self._setup(tmp_path)
        ticket = self._started(tracker)
        state, _repo_dir = self._state(ticket, ws_root)
        state_mgr.upsert(state)
        issue = tracker.get_issue(ticket.id).model_copy(update={"state": STATE_QA})

        with (
            mock.patch("symphony_linear.orchestrator.start_serve") as m_serve,
            mock.patch("symphony_linear.orchestrator.ensure_secrets_file") as m_secrets,
            mock.patch.object(orchestrator, "_start_qa_setup") as m_setup,
        ):
            orchestrator._reconcile_serve([issue], {issue.id: issue})

        m_serve.assert_not_called()
        m_secrets.assert_not_called()
        m_setup.assert_not_called()
        assert orchestrator._active_serve is None

    def test_cancellation_write_is_kept_by_projectless_refusal(
        self, tmp_path: Path
    ) -> None:
        tracker, state_mgr, orchestrator, ws_root = self._setup(tmp_path)
        ticket = self._started(tracker)
        state, repo_dir = self._state(ticket, ws_root, status=TicketStatus.working)
        state_mgr.upsert(state)
        tracker.store.set_state(ticket.id, STATE_DONE)
        orchestrator._active_tasks[ticket.id] = Future()

        def cancel_and_write(ticket_id: str) -> None:
            (repo_dir / "late.txt").write_text("written while cancelling")

        with mock.patch.object(
            orchestrator, "_cancel_ticket", side_effect=cancel_and_write
        ) as m_cancel:
            orchestrator._tick()
            time.sleep(0.2)

            assert m_cancel.call_count == 1
            # Worker is still in flight: inspection and deletion wait.
            deferred = tracker.store.get(ticket.id)
            assert deferred is not None
            assert deferred.state == STATE_DONE
            assert repo_dir.exists()
            assert state_mgr.get(ticket.id) is not None

        self._finish_active_task(orchestrator, ticket.id)
        orchestrator._tick()
        time.sleep(0.2)

        assert m_cancel.call_count == 1
        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert stored.state == STATE_NEEDS_INPUT
        assert (repo_dir / "late.txt").read_text() == "written while cancelling"
        current = state_mgr.get(ticket.id)
        assert current is not None
        assert current.cleanup_refused_state == STATE_NEEDS_INPUT
        cleanup = [c for c in stored.comments if c.kind == "cleanup"]
        assert len(cleanup) == 2
        assert "Stopped the running agent turn" in cleanup[0].body
        assert "1 entry" in cleanup[1].body
        assert "late.txt" not in cleanup[1].body

    def test_projectless_cleanup_defers_cancel_before_process_registration(
        self, tmp_path: Path
    ) -> None:
        tracker, state_mgr, orchestrator, ws_root = self._setup(tmp_path)
        ticket = self._started(tracker)
        state, repo_dir = self._state(ticket, ws_root, status=TicketStatus.working)
        state_mgr.upsert(state)
        tracker.store.set_state(ticket.id, STATE_DONE)
        orchestrator._active_tasks[ticket.id] = Future()

        with mock.patch(
            "symphony_linear.orchestrator.projectless_workspace_summary",
            side_effect=AssertionError("must defer while worker is in flight"),
        ):
            orchestrator._tick()
            time.sleep(0.2)

        assert ticket.id in orchestrator._cancelled
        entry = state_mgr.get(ticket.id)
        assert entry is not None
        assert entry.status == TicketStatus.needs_input
        assert entry.last_seen_comment_id is not None
        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert stored.state == STATE_DONE
        cleanup = [c for c in stored.comments if c.kind == "cleanup"]
        assert len(cleanup) == 1
        assert "Stopped the running agent turn" in cleanup[0].body
        assert entry.last_seen_comment_id == cleanup[0].id
        assert repo_dir.exists()

        self._finish_active_task(orchestrator, ticket.id)
        orchestrator._tick()
        time.sleep(0.2)

        assert state_mgr.get(ticket.id) is None
        assert not (ws_root / ticket.id).exists()
        assert len([c for c in stored.comments if c.kind == "cleanup"]) == 1

    def test_projectless_cleanup_defers_when_cancel_wait_times_out(
        self, tmp_path: Path
    ) -> None:
        tracker, state_mgr, orchestrator, ws_root = self._setup(tmp_path)
        ticket = self._started(tracker)
        state, repo_dir = self._state(ticket, ws_root, status=TicketStatus.working)
        state_mgr.upsert(state)
        tracker.store.set_state(ticket.id, STATE_DONE)
        orchestrator._active_tasks[ticket.id] = Future()
        proc = mock.Mock()
        proc.returncode = None
        proc.wait = mock.Mock(side_effect=subprocess.TimeoutExpired("agent", 5))
        orchestrator._subprocesses[ticket.id] = proc

        with mock.patch(
            "symphony_linear.orchestrator.projectless_workspace_summary",
            side_effect=AssertionError("must defer while worker is in flight"),
        ):
            orchestrator._tick()
            time.sleep(0.2)

        proc.kill.assert_called_once()
        proc.wait.assert_called_once_with(timeout=5)
        assert orchestrator._subprocesses[ticket.id] is proc
        assert ticket.id in orchestrator._cancelled
        assert state_mgr.get(ticket.id) is not None
        assert repo_dir.exists()

        # The worker exits, but the process handle is still live: cleanup must
        # keep deferring rather than deleting on worker exit alone.
        self._finish_active_task(orchestrator, ticket.id)
        with mock.patch(
            "symphony_linear.orchestrator.projectless_workspace_summary",
            side_effect=AssertionError("must not inspect a live process"),
        ):
            orchestrator._tick()
            time.sleep(0.2)

        assert orchestrator._subprocesses[ticket.id] is proc
        assert ticket.id in orchestrator._cancelled
        assert proc.kill.call_count == 1
        assert state_mgr.get(ticket.id) is not None
        assert repo_dir.exists()

        # Only positive confirmation that the process exited allows deletion.
        proc.returncode = 0
        orchestrator._tick()
        time.sleep(0.2)

        assert ticket.id not in orchestrator._subprocesses
        assert ticket.id not in orchestrator._cancelled
        assert state_mgr.get(ticket.id) is None
        assert not (ws_root / ticket.id).exists()

    def test_projectless_deferral_blocks_replay_when_returned_to_active(
        self, tmp_path: Path
    ) -> None:
        tracker, state_mgr, orchestrator, ws_root = self._setup(tmp_path)
        ticket = self._started(tracker)
        old = tracker.store.add_human_comment(ticket.id, "old instruction")
        state, repo_dir = self._state(
            ticket,
            ws_root,
            status=TicketStatus.working,
            session_id="ses-1",
            last_seen_comment_id=old.id,
        )
        state_mgr.upsert(state)
        tracker.store.set_state(ticket.id, STATE_DONE)
        orchestrator._active_tasks[ticket.id] = Future()

        orchestrator._tick()
        time.sleep(0.2)

        parked = state_mgr.get(ticket.id)
        assert parked is not None
        assert parked.status == TicketStatus.needs_input
        assert parked.last_seen_comment_id != old.id

        # The user reopens the ticket before the cancelled worker finishes.
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
        self._finish_active_task(orchestrator, ticket.id)
        with (
            mock.patch(
                "symphony_linear.orchestrator.run_resume",
                side_effect=AssertionError("replayed the cancelled turn"),
            ),
            mock.patch(
                "symphony_linear.orchestrator.run_initial",
                side_effect=AssertionError("replayed the cancelled turn"),
            ),
        ):
            orchestrator._tick()
            time.sleep(0.2)

        assert repo_dir.exists()
        assert state_mgr.get(ticket.id) is not None

    def test_preparation_filesystem_error_becomes_setup_failure(
        self, tmp_path: Path
    ) -> None:
        tracker, state_mgr, orchestrator, _ws_root = self._setup(tmp_path)
        ticket = tracker.store.create_started_draft(
            title="Projectless", description="Work", no_project=True
        )
        issue = tracker.get_issue(ticket.id)

        with mock.patch(
            "symphony_linear.orchestrator.ensure_projectless_workspace",
            side_effect=PermissionError("permission denied"),
        ):
            orchestrator._new_ticket_pipeline(issue)

        state = state_mgr.get(ticket.id)
        assert state is not None
        assert state.status == TicketStatus.failed
        assert state.setup_error == "permission denied"
        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert stored.state == STATE_NEEDS_INPUT
        assert any("Workspace preparation failed" in c.body for c in stored.comments)

    def test_arbitrary_byte_filename_cleanup_notice_is_safe(
        self, tmp_path: Path
    ) -> None:
        tracker, state_mgr, orchestrator, ws_root = self._setup(tmp_path)
        ticket = self._started(tracker)
        state, repo_dir = self._state(ticket, ws_root)
        state_mgr.upsert(state)
        bad_path = os.fsencode(str(repo_dir)) + b"/bad-\xff.md"
        fd = os.open(bad_path, os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(fd)
        tracker.store.set_state(ticket.id, STATE_DONE)

        orchestrator._tick()
        time.sleep(0.2)

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert stored.state == STATE_NEEDS_INPUT
        refusal = [c for c in stored.comments if c.kind == "cleanup"]
        assert len(refusal) == 1
        assert "1 entry" in refusal[0].body
        assert "bad-" not in refusal[0].body


class TestLocalTrackerReplyOutbox:
    """The built-in tracker's turns name an outbox and collect it on the reply."""

    @pytest.mark.parametrize("pipeline", ["initial", "resume"])
    def test_the_outbox_note_is_sent_and_the_final_reply_attaches_files(
        self, tmp_path: Path, pipeline: Literal["initial", "resume"]
    ) -> None:
        config = _make_config(tmp_path)
        tracker = LocalTracker(tmp_path / "local")
        store = tracker.store
        ticket = store.create_draft(
            title="A ticket", description="Work", repo="owner/name"
        )
        store.set_state(ticket.id, STATE_NEEDS_INPUT)
        state_mgr = StateManager(tmp_path / "state.json")
        state_mgr.load()
        ws_root = tmp_path / "workspaces"
        orchestrator = Orchestrator(
            config=config, state=state_mgr, tracker=tracker, workspace=ws_root
        )
        outbox = ws_root / ticket.id / "tmp" / "symphony-outbox"

        def write_outbox_file() -> None:
            outbox.mkdir(parents=True, exist_ok=True)
            (outbox / "chart.png").write_bytes(b"\x89PNG\r\n")

        if pipeline == "initial":
            issue = tracker.get_issue(ticket.id)

            def run_initial(**_kwargs: Any) -> tuple[str, str, None]:
                write_outbox_file()
                return (
                    "ses-1",
                    "![chart](/tmp/symphony-outbox/chart.png)",
                    None,
                )

            with (
                mock.patch(
                    "symphony_linear.orchestrator.clone_workspace",
                    return_value=str(ws_root / ticket.id / "repo"),
                ),
                mock.patch("symphony_linear.orchestrator.finalize_workspace"),
                mock.patch(
                    "symphony_linear.orchestrator.load_project_config",
                    return_value=ProjectConfig(),
                ),
                mock.patch(
                    "symphony_linear.orchestrator.run_initial",
                    side_effect=run_initial,
                ) as launch,
            ):
                orchestrator._new_ticket_pipeline(issue)
            text = launch.call_args.kwargs["prompt"]
        else:
            previous = tracker.post_comment(ticket.id, "previous reply", "final")
            store.add_human_comment(ticket.id, "please continue")
            ticket_state = TicketState(
                ticket_id=ticket.id,
                ticket_identifier=ticket.id,
                repo_url="git@github.com:owner/name.git",
                workspace_path=str(ws_root / ticket.id / "repo"),
                branch=f"symphony/{ticket.id.lower()}",
                status=TicketStatus.needs_input,
                session_id="ses-1",
                last_seen_comment_id=previous.id,
            )
            state_mgr.upsert(ticket_state)

            def run_resume(**_kwargs: Any) -> tuple[str, None]:
                write_outbox_file()
                return ("![chart](/tmp/symphony-outbox/chart.png)", None)

            with mock.patch(
                "symphony_linear.orchestrator.run_resume", side_effect=run_resume
            ) as launch:
                orchestrator._resume_pipeline(ticket_state)
            text = launch.call_args.kwargs["message"]

        assert REPLY_FILES_NOTE.format(outbox="/tmp/symphony-outbox") in text
        # The question-format note stays the message's last text.
        assert text.endswith(f"\n\n{QUESTION_FORMAT_NOTE}")

        stored = store.get(ticket.id)
        assert stored is not None
        [reply] = [
            comment
            for comment in stored.comments
            if comment.kind == "final" and "chart" in comment.body
        ]
        assert [item.original_name for item in reply.files] == ["chart.png"]
        [record] = reply.files
        assert f"![chart](/files/{ticket.id}/{record.name})" in reply.body
        assert store.read_file(ticket.id, record.name) == b"\x89PNG\r\n"
        assert list(outbox.iterdir()) == []

    def test_linear_gets_no_note_no_collector_and_no_outbox(
        self, orchestrator: Orchestrator, tmp_path: Path
    ) -> None:
        tmp = tmp_path / "workspaces" / "TEAM-1" / "tmp"
        tmp.mkdir(parents=True)

        text, reply_files = orchestrator._with_reply_files_note("PROMPT", str(tmp))

        assert text == "PROMPT"
        assert reply_files is None
        assert not (tmp / "symphony-outbox").exists()


class TestQueuedReplyDelivery:
    """A queued reply leaves only with a turn that succeeds."""

    def _setup(
        self, tmp_path: Path
    ) -> tuple[LocalTracker, Orchestrator, TicketState, str]:
        tracker = LocalTracker(tmp_path / "local")
        store = tracker.store
        ticket = store.create_draft(
            title="A ticket", description="Work", repo="owner/name"
        )
        store.set_state(ticket.id, STATE_NEEDS_INPUT)
        previous = tracker.post_comment(ticket.id, "previous reply", "final")
        store.add_human_comment(ticket.id, "please continue")
        state_mgr = StateManager(tmp_path / "state.json")
        state_mgr.load()
        ticket_state = TicketState(
            ticket_id=ticket.id,
            ticket_identifier=ticket.id,
            repo_url="git@github.com:owner/name.git",
            workspace_path=str(tmp_path / "workspaces" / ticket.id / "repo"),
            branch=f"symphony/{ticket.id.lower()}",
            status=TicketStatus.needs_input,
            session_id="ses-1",
            last_seen_comment_id=previous.id,
        )
        state_mgr.upsert(ticket_state)
        orchestrator = Orchestrator(
            config=_make_config(tmp_path),
            state=state_mgr,
            tracker=tracker,
            workspace=tmp_path / "workspaces",
        )
        return tracker, orchestrator, ticket_state, ticket.id

    def _queue(self, tracker: LocalTracker, ticket_id: str) -> None:
        turn = tracker.current_turn(ticket_id)
        assert turn is not None
        assert tracker.store.queue_reply(
            ticket_id, "and then this", token="queue-1", turn=turn, draft_text="kept"
        )

    def test_the_next_resume_reads_the_queued_reply_once(self, tmp_path: Path) -> None:
        tracker, orchestrator, ticket_state, ticket_id = self._setup(tmp_path)
        messages: list[str] = []

        def run_resume(**kwargs: Any) -> tuple[str, None]:
            messages.append(kwargs["message"])
            if len(messages) == 1:
                self._queue(tracker, ticket_id)
            return "Done", None

        with mock.patch(
            "symphony_linear.orchestrator.run_resume", side_effect=run_resume
        ):
            orchestrator._resume_pipeline(ticket_state)
            stored = tracker.store.get(ticket_id)
            assert stored is not None
            final, queued = stored.comments[-2:]
            assert queued.body == "and then this"
            assert ticket_state.last_seen_comment_id == final.id
            orchestrator._resume_pipeline(ticket_state)
            orchestrator._resume_pipeline(ticket_state)

        assert len(messages) == 2
        assert "and then this" in messages[1]
        assert "please continue" not in messages[1]

    def test_a_restart_right_after_delivery_reads_only_the_queued_reply(
        self, tmp_path: Path
    ) -> None:
        tracker, orchestrator, ticket_state, ticket_id = self._setup(tmp_path)
        finish_turn = tracker.finish_turn

        class DaemonDied(BaseException):
            pass

        def finish_then_die(id: str, turn: str | None) -> TurnEnd:
            finish_turn(id, turn)
            raise DaemonDied

        def run_resume(**_kwargs: Any) -> tuple[str, None]:
            self._queue(tracker, ticket_id)
            return "Done", None

        with (
            mock.patch(
                "symphony_linear.orchestrator.run_resume", side_effect=run_resume
            ),
            mock.patch.object(tracker, "finish_turn", side_effect=finish_then_die),
            pytest.raises(DaemonDied),
        ):
            orchestrator._resume_pipeline(ticket_state)

        state_mgr = StateManager(tmp_path / "state.json")
        state_mgr.load()
        reloaded = state_mgr.get(ticket_id)
        assert reloaded is not None
        assert reloaded.status == TicketStatus.working
        restarted = Orchestrator(
            config=_make_config(tmp_path),
            state=state_mgr,
            tracker=LocalTracker(tmp_path / "local"),
            workspace=tmp_path / "workspaces",
        )
        with mock.patch(
            "symphony_linear.orchestrator.run_resume",
            return_value=("Followed up", None),
        ) as resume:
            restarted._rerun_interrupted_turn(reloaded, tracker.get_issue(ticket_id))
            restarted._resume_pipeline(reloaded)

        resume.assert_called_once()
        message = resume.call_args.kwargs["message"]
        assert "and then this" in message
        assert "please continue" not in message

    def test_no_ignored_notice_while_the_delivering_task_runs(
        self, tmp_path: Path
    ) -> None:
        tracker, orchestrator, ticket_state, ticket_id = self._setup(tmp_path)
        finish_turn = tracker.finish_turn

        def finish_then_tick(id: str, turn: str | None) -> TurnEnd:
            outcome = finish_turn(id, turn)
            orchestrator._warn_ignored_comments(ticket_state)
            return outcome

        def run_resume(**_kwargs: Any) -> tuple[str, None]:
            self._queue(tracker, ticket_id)
            return "Done", None

        with (
            mock.patch(
                "symphony_linear.orchestrator.run_resume", side_effect=run_resume
            ),
            mock.patch.object(tracker, "finish_turn", side_effect=finish_then_tick),
            mock.patch.object(orchestrator, "_is_task_in_flight", return_value=True),
        ):
            orchestrator._resume_pipeline(ticket_state)

        stored = tracker.store.get(ticket_id)
        assert stored is not None
        assert stored.comments[-1].body == "and then this"

    @pytest.mark.parametrize(
        "failure",
        [OpenCodeError("boom"), OpenCodeTimeout("slow", reason="idle")],
        ids=["failure", "timeout"],
    )
    def test_an_unsuccessful_turn_keeps_the_draft_unsent(
        self, tmp_path: Path, failure: Exception
    ) -> None:
        tracker, orchestrator, ticket_state, ticket_id = self._setup(tmp_path)

        def run_resume(**_kwargs: Any) -> tuple[str, None]:
            self._queue(tracker, ticket_id)
            raise failure

        with mock.patch(
            "symphony_linear.orchestrator.run_resume", side_effect=run_resume
        ):
            orchestrator._resume_pipeline(ticket_state)

        stored = tracker.store.get(ticket_id)
        assert stored is not None
        assert stored.queued_reply is None
        assert stored.reply_draft == "kept"
        assert all(comment.body != "and then this" for comment in stored.comments)
