"""Tests for the OpenCode adapter module.

Only the JSON event parser is exercised here. We deliberately do not run
the real ``opencode`` binary in tests: it requires a live LLM, model
credentials, and is inherently non-deterministic. The parser is what we
own; everything else is OpenCode's problem.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from symphony_linear import agent_runner
from symphony_linear.opencode import (
    OpenCodeCancelled,
    OpenCodeError,
    OpenCodeTimeout,
    _assemble_final_reply,
    _assemble_message,
    _BACKGROUND_WAIT_GRACE_SECONDS,
    _extract_context_tokens,
    _parse_session_model,
    _parse_stream,
    _step_from_line,
    _stopped_jobs_line,
    run_initial,
    run_resume,
)
from symphony_linear.turn_activity import AgentStep

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"

# Ensure DEBUG logs are visible during test runs.
logging.basicConfig(level=logging.DEBUG)


# ---------------------------------------------------------------------------
# Unit: context token extraction from step_finish events
# ---------------------------------------------------------------------------


class TestExtractContextTokens:
    """Verify context-token computation from the last step_finish event."""

    def test_existing_fixture_context_tokens(self) -> None:
        """Fixture: input=6, cache.read=0, cache.write=23097 → 23103."""
        events = _load_fixture_events("opencode_events.jsonl")
        assert _extract_context_tokens(events) == 23103

    def test_multi_step_fixture_last_wins(self) -> None:
        """Multiple step_finish events: the last one's tokens are used."""
        events = _load_fixture_events("opencode_events_multi_step.jsonl")
        assert _extract_context_tokens(events) == 175

    def test_no_step_finish_returns_none(self) -> None:
        """Events with no step_finish → context_tokens is None."""
        events = [
            _make_text("Just a text event, no step_finish."),
        ]
        assert _extract_context_tokens(events) is None

    @pytest.mark.parametrize(
        ("part", "expected"),
        [
            ({"tokens": {"input": 42, "output": 10}}, 42),
            ({"tokens": {"output": 10, "cache": {"read": 5, "write": 7}}}, 12),
            ({"tokens": {"input": None, "cache": {"read": None, "write": None}}}, 0),
            (None, 0),
            ({"type": "step-finish"}, 0),
            ({"tokens": "invalid"}, 0),
        ],
    )
    def test_missing_or_malformed_token_fields_default_to_zero(
        self, part: dict[str, Any] | None, expected: int
    ) -> None:
        event = {"type": "step_finish", "sessionID": "ses_test", "part": part}
        assert _extract_context_tokens([event]) == expected


# ---------------------------------------------------------------------------
# Unit: message assembly (text + tool_use segments)
# ---------------------------------------------------------------------------


class TestAssembleMessage:
    """Verify the segment-based message assembly logic."""

    def test_existing_fixture_still_yields_hi(self) -> None:
        """The original single-text-burst fixture must still produce 'hi'."""
        events = _load_fixture_events()
        assert _assemble_message(events) == "hi"

    def test_tool_use_fixture_full_sequence(self) -> None:
        """The tool_use fixture file produces the expected assembled message."""
        events = _load_fixture_events("opencode_events_tool_use.jsonl")
        result = _assemble_message(events)
        assert (
            result == "Let me check that for you.\n\n*Running shell command*\n\nDone."
        )

    @pytest.mark.parametrize(
        ("tool", "title", "expected"),
        [
            (
                "bash",
                "Running shell command",
                "Hello\n\n*Running shell command*\n\nDone.",
            ),
            ("read_file", "", "Hello\n\n*read_file*\n\nDone."),
            ("", "", "Hello\n\nDone."),
        ],
    )
    def test_tool_use_label_falls_back_from_title_to_tool_name(
        self, tool: str, title: str, expected: str
    ) -> None:
        """A tool_use contributes *<title>* or *<tool>*, or nothing."""
        events = [
            _make_text("Hello"),
            _make_tool_use(tool=tool, title=title),
            _make_text("Done."),
        ]
        assert _assemble_message(events) == expected


# ---------------------------------------------------------------------------
# Unit: trimmed final-reply assembly (success path)
# ---------------------------------------------------------------------------


class TestAssembleFinalReply:
    """Verify the trimmed final-reply assembly used on successful turns.

    Success-path comments must contain only the closing reply: no tool-title
    lines, no mid-turn narration, no subagent chatter.  A turn that ends on a
    tool call falls back to the full assembly.
    """

    def test_tool_calls_keep_only_closing_reply(self) -> None:
        """Text before/between tool calls is dropped; only the text after the
        last tool_use survives, with no tool-title lines."""
        events = [
            _make_text("Let me check that for you."),
            _make_tool_use(tool="bash", title="Running shell command"),
            _make_text("Halfway there, still working."),
            _make_tool_use(tool="read", title="Reading file"),
            _make_text("Done. Here is the full answer."),
        ]
        result = _assemble_final_reply(events, "ses_test")
        assert result == "Done. Here is the full answer."

    def test_no_tool_use_keeps_all_text(self) -> None:
        """Without any tool_use, all text segments survive (nothing to trim)."""
        events = [
            _make_text("First burst."),
            _make_text("Second burst."),
        ]
        result = _assemble_final_reply(events, "ses_test")
        assert result == "First burst.\n\nSecond burst."

    def test_turn_ending_on_tool_call_falls_back_to_full_assembly(self) -> None:
        """No text after the last tool_use → fall back to the full trace, so
        the comment is never empty."""
        events = [
            _make_text("Let me check that for you."),
            _make_tool_use(tool="bash", title="Running shell command"),
            _make_text("Halfway there, still working."),
            _make_tool_use(tool="read", title="Reading file"),
        ]
        result = _assemble_final_reply(events, "ses_test")
        assert result == (
            "Let me check that for you.\n\n*Running shell command*\n\n"
            "Halfway there, still working.\n\n*Reading file*"
        )

    def test_foreign_session_events_are_dropped(self) -> None:
        """Events whose top-level sessionID differs from the main session
        (subagent chatter) never appear in the trimmed reply — even when they
        fall after the main session's last tool_use."""
        events = [
            _make_text("Main session intro."),
            _make_tool_use(tool="read", title="Reading file"),
            {
                "type": "tool_use",
                "sessionID": "ses_sub",
                "part": {
                    "type": "tool-use",
                    "tool": "bash",
                    "state": {"title": "Subagent tool", "status": "running"},
                },
            },
            {
                "type": "text",
                "sessionID": "ses_sub",
                "part": {"type": "text", "text": "Subagent chatter."},
            },
            _make_text("Closing reply."),
        ]
        result = _assemble_final_reply(events, "ses_test")
        assert result == "Closing reply."

    def test_foreign_session_tool_use_does_not_reset_trim_window(self) -> None:
        """A subagent tool_use must not count as the last tool_use: the main
        session's own last tool call is what delimits the closing reply."""
        events = [
            _make_text("Intro."),
            _make_tool_use(tool="bash", title="Main tool"),
            {
                "type": "text",
                "sessionID": "ses_sub",
                "part": {"type": "text", "text": "Subagent chatter."},
            },
            {
                "type": "tool_use",
                "sessionID": "ses_sub",
                "part": {
                    "type": "tool-use",
                    "tool": "bash",
                    "state": {"title": "Subagent tool", "status": "running"},
                },
            },
            _make_text("Closing reply."),
        ]
        result = _assemble_final_reply(events, "ses_test")
        assert result == "Closing reply."

    def test_multiple_responses_are_posted_in_stream_order(self) -> None:
        """A background wait that wakes the agent starts another response; both
        responses' closing replies are posted in stream order."""
        events = [
            _make_text("First response."),
            {
                "type": "step_finish",
                "sessionID": "ses_test",
                "part": {"type": "step-finish", "reason": "stop"},
            },
            _background_wait(("shell", "sleep 1")),
            {"type": "step_start", "sessionID": "ses_test", "part": {}},
            _make_text("Narration before the tool."),
            _make_tool_use(tool="bash", title="Running shell command"),
            _make_text("Second response."),
            {
                "type": "step_finish",
                "sessionID": "ses_test",
                "part": {"type": "step-finish", "reason": "stop"},
            },
        ]
        result = _assemble_final_reply(events, "ses_test")
        assert result == "First response.\n\n---\n\nSecond response."

    def test_single_response_is_unchanged(self) -> None:
        """A single-response stream with a stop finish keeps today's rule."""
        events = [
            _make_text("Let me check that for you."),
            _make_tool_use(tool="bash", title="Running shell command"),
            _make_text("Done."),
            {
                "type": "step_finish",
                "sessionID": "ses_test",
                "part": {"type": "step-finish", "reason": "stop"},
            },
        ]
        assert _assemble_final_reply(events, "ses_test") == "Done."

    def test_repeated_response_text_is_not_deduplicated(self) -> None:
        events = [
            _make_text("Ok."),
            {
                "type": "step_finish",
                "sessionID": "ses_test",
                "part": {"type": "step-finish", "reason": "stop"},
            },
            _make_text("Ok."),
            {
                "type": "step_finish",
                "sessionID": "ses_test",
                "part": {"type": "step-finish", "reason": "stop"},
            },
        ]
        assert _assemble_final_reply(events, "ses_test") == "Ok.\n\n---\n\nOk."

    def test_success_path_through_run_initial_returns_trimmed_reply(self) -> None:
        """The _execute success path uses the trimmed assembly end to end."""
        events = [
            {"type": "step_start", "sessionID": "ses_main", "part": {}},
            {
                "type": "text",
                "sessionID": "ses_main",
                "part": {"type": "text", "text": "Working on it..."},
            },
            {
                "type": "tool_use",
                "sessionID": "ses_main",
                "part": {
                    "type": "tool-use",
                    "tool": "bash",
                    "state": {"title": "Running shell command", "status": "running"},
                },
            },
            {
                "type": "text",
                "sessionID": "ses_main",
                "part": {"type": "text", "text": "Done. The answer is 42."},
            },
            {"type": "step_finish", "sessionID": "ses_main", "part": {}},
        ]
        stdout = "\n".join(json.dumps(e) for e in events).encode()
        proc = _FakePopen(stdout=stdout, exit_code=0)
        with patch("symphony_linear.agent_runner.run_in_sandbox", return_value=proc):
            session_id, final_message, _ = run_initial(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                prompt="do it",
                timeout_seconds=10,
                idle_timeout_seconds=10,
                on_subprocess=lambda p: None,
            )
        assert session_id == "ses_main"
        assert final_message == "Done. The answer is 42."


# ---------------------------------------------------------------------------
# Unit: steps for the web UI's live turn view
# ---------------------------------------------------------------------------


def _completed_tool_use(
    tool: str,
    arguments: dict[str, Any] | None,
    *,
    title: str | None = None,
) -> dict[str, Any]:
    """Build an OpenCode 2.3.2 ``tool_use`` event, emitted when the tool ends."""
    state: dict[str, Any] = {"status": "completed"}
    if arguments is not None:
        state["input"] = arguments
    if title is not None:
        state["title"] = title
    return {
        "type": "tool_use",
        "sessionID": "ses_main",
        "part": {
            "type": "tool",
            "tool": tool,
            "state": state,
        },
    }


class TestStepExtraction:
    """Each stdout line yields at most one step, and only for real events."""

    def test_text_event_carries_the_whole_part(self) -> None:
        event = _make_text("Let me check that for you.")

        step = _step_from_line(json.dumps(event))

        assert step == AgentStep(kind="text", text="Let me check that for you.")

    def test_completed_tool_use_carries_the_tool_and_its_input_summary(self) -> None:
        event = _completed_tool_use(
            "bash",
            {"command": "ls -la", "description": "List the files"},
            title="bash",
        )

        step = _step_from_line(json.dumps(event))

        assert step == AgentStep(
            kind="tool", tool="bash", text="ls -la, List the files"
        )

    def test_a_tool_use_without_string_input_gives_an_empty_summary(self) -> None:
        step = _step_from_line(json.dumps(_completed_tool_use("read", {"limit": 20})))

        # The page shows the name alone; "read: read" would be noise.
        assert step == AgentStep(kind="tool", tool="read", text="")

    @pytest.mark.parametrize(
        "line",
        [
            json.dumps({"type": "step_start", "sessionID": "ses_main", "part": {}}),
            json.dumps({"type": "step_finish", "sessionID": "ses_main", "part": {}}),
            json.dumps({"type": "text", "part": {"text": "   "}}),
            json.dumps(
                {
                    "type": "background_wait",
                    "sessionID": "ses_main",
                    "jobs": [],
                }
            ),
            "not json",
            "null",
        ],
        ids=[
            "step_start",
            "step_finish",
            "blank_text",
            "empty_background_wait",
            "corrupt",
            "null",
        ],
    )
    def test_other_lines_are_not_steps(self, line: str) -> None:
        assert _step_from_line(line) is None

    def test_background_wait_names_each_job(self) -> None:
        step = _step_from_line(
            json.dumps(
                _background_wait(
                    ("shell", "sleep 400"),
                    ("subagent", "research the API"),
                )
            )
        )

        assert step == AgentStep(
            kind="tool",
            tool="waiting",
            text="shell: sleep 400, subagent: research the API",
        )

    def test_background_wait_job_title_is_collapsed_and_cut(self) -> None:
        step = _step_from_line(
            json.dumps(_background_wait(("shell", "echo a\necho " + "x" * 500)))
        )

        assert step is not None
        assert step.kind == "tool"
        assert step.tool == "waiting"
        assert "\n" not in step.text
        assert len(step.text) <= 60
        assert step.text.endswith("…")

    def test_long_shell_job_does_not_hide_a_later_subagent(self) -> None:
        step = _step_from_line(
            json.dumps(
                _background_wait(
                    ("shell", "echo " + "x" * 500),
                    ("subagent", "research the API"),
                )
            )
        )

        assert step is not None
        assert step.text.endswith(", subagent: research the API")

    def test_run_initial_reports_steps_and_keeps_the_grace_stop(self) -> None:
        """The step hook and the background-wait grace share one line hook:
        reporting a step must not disturb the timer."""
        steps: list[AgentStep] = []
        stdout = json.dumps({"type": "step_start", "sessionID": "ses_main", "part": {}})
        with patch(
            "symphony_linear.opencode.agent_runner.run",
            return_value=(0, stdout, "", None, False),
        ) as runner:
            run_initial(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                prompt="do it",
                timeout_seconds=10,
                idle_timeout_seconds=10,
                on_subprocess=lambda process: None,
                on_step=steps.append,
            )

        hook = runner.call_args.kwargs["on_stdout_line"]
        assert hook is not None
        hook(json.dumps(_make_text("Here is the plan.")))
        hook(json.dumps(_completed_tool_use("bash", {"command": "pytest -q"})))
        assert steps == [
            AgentStep(kind="text", text="Here is the plan."),
            AgentStep(kind="tool", tool="bash", text="pytest -q"),
        ]
        assert (
            hook(json.dumps(_background_wait(("shell", "sleep 400"))))
            == _BACKGROUND_WAIT_GRACE_SECONDS
        )
        assert steps[-1] == AgentStep(
            kind="tool", tool="waiting", text="shell: sleep 400"
        )
        assert len(steps) == 3


# ---------------------------------------------------------------------------
# Unit: _parse_stream shared helper + OpenCodeTimeout
# ---------------------------------------------------------------------------


class TestParseStream:
    """Verify the lenient NDJSON stream parser (returns session_id + events only)."""

    def test_parse_stream_extracts_session_id_and_events(self) -> None:
        """A valid stream yields session_id and parsed events."""
        events = [
            {"type": "step_start", "sessionID": "ses_abc", "part": {}},
            {"type": "text", "sessionID": "ses_abc", "part": {"text": "Hello"}},
            {
                "type": "step_finish",
                "sessionID": "ses_abc",
                "part": {"tokens": {"input": 10}},
            },
        ]
        stdout = "\n".join(json.dumps(e) for e in events)
        session_id, parsed = _parse_stream(stdout)
        assert session_id == "ses_abc"
        assert len(parsed) == 3
        msg = _assemble_message(parsed)
        assert msg == "Hello"

    def test_partial_stream_with_truncated_last_line(self) -> None:
        """A mid-line-truncated last event is skipped without error."""
        stdout = (
            json.dumps({"type": "step_start", "sessionID": "ses_123", "part": {}})
            + "\n"
            + json.dumps(
                {
                    "type": "text",
                    "sessionID": "ses_123",
                    "part": {"text": "Partial output"},
                }
            )
            + "\n"
            + '{"type":"text","sessionID":"ses_123","part":{"text":"trunc'  # truncated
        )
        session_id, parsed = _parse_stream(stdout)
        assert session_id == "ses_123"
        assert len(parsed) == 2
        msg = _assemble_message(parsed)
        assert msg == "Partial output"

    def test_event_with_null_part_does_not_break_assembly(self) -> None:
        """An event with ``"part": null`` is parseable but assembly handles None."""
        event = {"type": "text", "sessionID": "ses_p", "part": None}
        stdout = json.dumps(event) + "\n"
        session_id, parsed = _parse_stream(stdout)
        assert session_id == "ses_p"
        assert len(parsed) == 1
        # _assemble_message must not raise on part=None.
        msg = _assemble_message(parsed)
        assert msg == ""

    @pytest.mark.parametrize(
        ("stdout", "expected_session", "expected_count"),
        [
            ("", None, 0),
            ("not json at all\n{garbage}\nbork", None, 0),
            (
                "\n\n"
                + json.dumps(
                    {"type": "text", "sessionID": "ses_x", "part": {"text": "A"}}
                )
                + "\n\n",
                "ses_x",
                1,
            ),
            (
                json.dumps(
                    {"type": "text", "sessionID": "ses_n", "part": {"text": "Hi"}}
                )
                + "\nnull\n",
                "ses_n",
                1,
            ),
            (
                json.dumps(
                    {"type": "text", "sessionID": "ses_arr", "part": {"text": "X"}}
                )
                + "\n[]\n",
                "ses_arr",
                1,
            ),
        ],
    )
    def test_skips_unusable_lines(
        self, stdout: str, expected_session: str | None, expected_count: int
    ) -> None:
        """Blank, garbage, non-dict and empty streams never raise."""
        session_id, parsed = _parse_stream(stdout)
        assert session_id == expected_session
        assert len(parsed) == expected_count


class TestExecuteTimeout:
    """Verify the two-tier timeout path through :func:`_execute`.

    Driven by a fake Popen backed by real ``os.pipe()`` fds — never the real
    ``opencode`` binary or an LLM. The drain threads in ``_execute`` block on
    readline() until the write ends close, so silent and slowly-writing
    processes behave realistically, and the short injectable timeouts keep
    the suite fast.
    """

    @staticmethod
    def _run_initial(
        proc: "_FakePopen",
        *,
        timeout_seconds: int = 10,
        idle_timeout_seconds: int = 100,
    ) -> OpenCodeTimeout:
        """Run run_initial against *proc* and return the raised timeout."""
        with patch("symphony_linear.agent_runner.run_in_sandbox", return_value=proc):
            with pytest.raises(OpenCodeTimeout) as excinfo:
                run_initial(
                    workspace_path="/ws",
                    tmp_path="/ws/tmp",
                    prompt="do it",
                    timeout_seconds=timeout_seconds,
                    idle_timeout_seconds=idle_timeout_seconds,
                    on_subprocess=lambda p: None,
                )
        return excinfo.value

    def test_timeout_carries_partial_message_and_session(self) -> None:
        """Timeout via _execute salvages session_id and partial message."""
        stdout = (
            json.dumps({"type": "step_start", "sessionID": "ses_timeout", "part": {}})
            + "\n"
            + json.dumps(
                {
                    "type": "text",
                    "sessionID": "ses_timeout",
                    "part": {"text": "I was in the middle of..."},
                }
            )
            + "\n"
        ).encode()
        proc = _FakePopen(stdout=stdout, exit_code=None)
        exc = self._run_initial(proc, idle_timeout_seconds=0.2)
        assert exc.session_id == "ses_timeout"
        assert exc.partial_message == "I was in the middle of..."
        assert proc.killed
        # The pre-buffered output was consumed, then the process went quiet.
        assert "no output" in exc.reason

    def test_timeout_keeps_tool_titles_in_partial_message(self) -> None:
        """The timeout path uses the full assembly, not the trimmed reply:
        tool-title lines must survive in the salvaged partial message (they
        are the only diagnostic on a killed turn)."""
        stdout = (
            json.dumps({"type": "step_start", "sessionID": "ses_tt", "part": {}})
            + "\n"
            + json.dumps(
                {"type": "text", "sessionID": "ses_tt", "part": {"text": "Working..."}}
            )
            + "\n"
            + json.dumps(
                {
                    "type": "tool_use",
                    "sessionID": "ses_tt",
                    "part": {
                        "type": "tool-use",
                        "tool": "bash",
                        "state": {"title": "Installing deps", "status": "running"},
                    },
                }
            )
            + "\n"
        ).encode()
        proc = _FakePopen(stdout=stdout, exit_code=None)
        exc = self._run_initial(proc, idle_timeout_seconds=0.2)
        assert exc.partial_message == "Working...\n\n*Installing deps*"

    def test_idle_timeout_kills_silent_process(self) -> None:
        """(a) A process that stops producing output is killed at the idle
        deadline, with the idle variant of the timeout."""
        proc = _FakePopen(exit_code=None)  # silent, never exits
        exc = self._run_initial(proc, idle_timeout_seconds=0.2)
        assert "no output" in exc.reason
        assert "total" not in exc.reason
        assert proc.killed

    def test_activity_resets_idle_deadline_absolute_cap_fires(self) -> None:
        """(b) A process that keeps writing survives past the idle window
        and is not killed before the absolute cap.

        The idle window (0.2s) is deliberately shorter than the total budget
        (0.5s): a writer feeding a line every 10ms keeps pushing the idle
        deadline, so the kill must come from the absolute cap, not the
        watchdog."""
        proc = _FakePopen(exit_code=None)  # never exits on its own
        stop = threading.Event()

        def writer() -> None:
            while not stop.is_set():
                try:
                    os.write(proc.write_stderr, b"[log] working\n")
                except OSError:
                    return  # kill() closed the write end — done
                time.sleep(0.01)

        writer_thread = threading.Thread(target=writer, daemon=True)
        writer_thread.start()
        try:
            exc = self._run_initial(proc, timeout_seconds=0.5, idle_timeout_seconds=0.2)
        finally:
            stop.set()
            writer_thread.join()
        assert "total" in exc.reason
        assert "no output" not in exc.reason
        assert proc.killed

    def test_absolute_cap_fires_on_silent_process(self) -> None:
        """(c) The absolute turn_timeout_seconds cap still fires when the
        idle window is longer than the total budget."""
        proc = _FakePopen(exit_code=None)
        exc = self._run_initial(proc, timeout_seconds=0.5, idle_timeout_seconds=100)
        assert "total" in exc.reason
        assert "no output" not in exc.reason
        assert proc.killed

    def test_process_exit_reaped_promptly_within_idle_window(self) -> None:
        """A process that exits well inside both windows is reaped as soon
        as it exits — the watchdog must not sleep out the idle window.

        Regression: the loop used to sleep until the nearer deadline before
        noticing the exit; on the first iteration that is the full idle
        window, so a healthy 3-minute turn would not be detected until the
        window expired (up to 20 minutes late in production). The loop must
        block on the process instead, waking the moment it exits."""
        events = [
            {"type": "step_start", "sessionID": "ses_fast", "part": {}},
            {"type": "text", "sessionID": "ses_fast", "part": {"text": "fast done"}},
            {"type": "step_finish", "sessionID": "ses_fast", "part": {}},
        ]
        stdout = "\n".join(json.dumps(e) for e in events).encode()
        proc = _FakePopen(exit_code=None)  # alive at start, exits after 50ms

        def exit_soon() -> None:
            time.sleep(0.05)
            os.write(proc.write_stdout, stdout)
            proc.set_exit_code(0)

        threading.Thread(target=exit_soon, daemon=True).start()
        started = time.monotonic()
        with patch("symphony_linear.agent_runner.run_in_sandbox", return_value=proc):
            session_id, final_message, _ = run_initial(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                prompt="do it",
                timeout_seconds=30,
                idle_timeout_seconds=5,
                on_subprocess=lambda p: None,
            )
        elapsed = time.monotonic() - started
        assert elapsed < 1.0, (
            f"_execute took {elapsed:.2f}s — the exit was not noticed promptly"
        )
        assert session_id == "ses_fast"
        assert final_message == "fast done"


class TestExecuteExitErrors:
    """Verify the error paths through :func:`_execute` for exited processes."""

    @staticmethod
    def _run_initial(proc: "_FakePopen") -> OpenCodeError:
        """Run run_initial against *proc* and return the raised error."""
        with patch("symphony_linear.agent_runner.run_in_sandbox", return_value=proc):
            with pytest.raises(OpenCodeError) as excinfo:
                run_initial(
                    workspace_path="/ws",
                    tmp_path="/ws/tmp",
                    prompt="do it",
                    timeout_seconds=10,
                    idle_timeout_seconds=10,
                    on_subprocess=lambda p: None,
                )
        return excinfo.value

    def test_nonzero_exit_reports_stderr_tail(self) -> None:
        """A non-zero exit reports the *tail* of stderr, not the head.

        The head of OpenCode's stderr is always bootstrap noise ("loading
        path=..."); the real failure reason is at the end of the stream.
        Regression: the error used to embed ``stderr[:2000]``, so long
        startup logs pushed the actual error out of the comment entirely.
        """
        stderr_head = "loading path=/usr/bin/opencode\n" * 100
        stderr_middle = "[log] working on task\n" * 200
        stderr_tail = "AI_APICallError: Overloaded\n" * 3
        proc = _FakePopen(
            stderr=(stderr_head + stderr_middle + stderr_tail).encode(),
            exit_code=1,
        )
        exc = self._run_initial(proc)
        msg = str(exc)
        assert "AI_APICallError: Overloaded" in msg
        assert "loading path" not in msg

    def test_error_event_message_included_in_error(self) -> None:
        """V2 reports failures as a stdout error event with empty stderr."""
        events = [
            {"type": "step_start", "sessionID": "ses_e", "part": {}},
            {"type": "error", "error": {"message": "Model not found: foo/bar"}},
            {"type": "error", "error": {"message": "second problem"}},
            {"type": "error", "error": "not-a-dict"},
        ]
        proc = _FakePopen(
            stdout="\n".join(json.dumps(e) for e in events).encode(),
            exit_code=1,
        )
        msg = str(self._run_initial(proc))
        assert "Model not found: foo/bar" in msg
        assert "second problem" in msg

    def test_signal_exit_raises_open_code_cancelled(self) -> None:
        """A signal exit retains a parsed session ID for recovery."""
        proc = _FakePopen(
            stdout=(FIXTURE_DIR / "opencode_events.jsonl").read_bytes(),
            exit_code=-9,
        )
        with patch("symphony_linear.agent_runner.run_in_sandbox", return_value=proc):
            with pytest.raises(
                OpenCodeCancelled, match="killed by signal 9"
            ) as excinfo:
                run_initial(
                    workspace_path="/ws",
                    tmp_path="/ws/tmp",
                    prompt="do it",
                    timeout_seconds=10,
                    idle_timeout_seconds=10,
                    on_subprocess=lambda p: None,
                )

        assert excinfo.value.session_id == "ses_1e3790378ffecZySU3wIpFOoIz"


class TestExceptionAliases:
    """Orchestrator-facing OpenCode exception names remain compatible."""

    def test_legacy_exceptions_alias_agent_runner_exceptions(self) -> None:
        assert OpenCodeError is agent_runner.AgentError
        assert OpenCodeTimeout is agent_runner.AgentTimeout
        assert OpenCodeCancelled is agent_runner.AgentCancelled


# ---------------------------------------------------------------------------
# Unit: --print-logs flag argv construction
# ---------------------------------------------------------------------------


class TestPrintLogsFlag:
    """--print-logs must be on every opencode run command line: it mirrors
    OpenCode's internal log to stderr, which is the only liveness signal
    while a subagent task runs."""

    @staticmethod
    def _make_fake_popen() -> _FakePopen:
        events = [
            {"type": "step_start", "sessionID": "ses_test", "part": {}},
            {"type": "text", "sessionID": "ses_test", "part": {"text": "ok"}},
            {"type": "step_finish", "sessionID": "ses_test", "part": {}},
        ]
        stdout = "\n".join(json.dumps(e) for e in events).encode()
        return _FakePopen(stdout=stdout, exit_code=0)

    def test_run_initial_has_print_logs(self) -> None:
        fake_proc = self._make_fake_popen()
        with patch(
            "symphony_linear.agent_runner.run_in_sandbox", return_value=fake_proc
        ) as mock_sandbox:
            run_initial(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                prompt="hello",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=lambda p: None,
            )
        cmd = mock_sandbox.call_args.kwargs["cmd"]
        assert "--print-logs" in cmd

    def test_run_resume_has_print_logs(self) -> None:
        fake_proc = self._make_fake_popen()
        with patch(
            "symphony_linear.agent_runner.run_in_sandbox", return_value=fake_proc
        ) as mock_sandbox:
            run_resume(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                session_id="ses_x",
                message="continue",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=lambda p: None,
            )
        cmd = mock_sandbox.call_args.kwargs["cmd"]
        assert "--print-logs" in cmd


# ---------------------------------------------------------------------------
# Unit: --file flag argv construction
# ---------------------------------------------------------------------------


class TestFilesArgv:
    """Verify --file flags are placed correctly in the constructed command."""

    def _make_fake_popen(self) -> _FakePopen:
        """Return a mock Popen with valid NDJSON stdout and exit code 0."""
        events = [
            {"type": "step_start", "sessionID": "ses_test", "part": {}},
            {"type": "text", "sessionID": "ses_test", "part": {"text": "ok"}},
            {"type": "step_finish", "sessionID": "ses_test", "part": {}},
        ]
        stdout = "\n".join(json.dumps(e) for e in events).encode()
        return _FakePopen(stdout=stdout, exit_code=0)

    @pytest.mark.parametrize("files", [None, []])
    def test_run_initial_no_files(self, files: list[str] | None) -> None:
        """An absent or empty file list emits no --file flags."""
        fake_proc = self._make_fake_popen()
        with patch(
            "symphony_linear.agent_runner.run_in_sandbox", return_value=fake_proc
        ) as mock_sandbox:
            run_initial(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                prompt="hello",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=lambda p: None,
                files=files,
            )
        cmd = mock_sandbox.call_args.kwargs["cmd"]
        assert "--file" not in cmd

    def test_run_initial_multiple_files(self) -> None:
        """Multiple files emit --file pairs in order."""
        fake_proc = self._make_fake_popen()
        with patch(
            "symphony_linear.agent_runner.run_in_sandbox", return_value=fake_proc
        ) as mock_sandbox:
            run_initial(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                prompt="hello",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=lambda p: None,
                files=["/a.txt", "/b.txt"],
            )
        cmd = mock_sandbox.call_args.kwargs["cmd"]
        # Find all --file positions
        file_positions = [i for i, a in enumerate(cmd) if a == "--file"]
        assert len(file_positions) == 2
        assert cmd[file_positions[0] + 1] == "/a.txt"
        assert cmd[file_positions[1] + 1] == "/b.txt"

    def test_run_initial_file_before_separator(self) -> None:
        """--file flags appear before the -- separator."""
        fake_proc = self._make_fake_popen()
        with patch(
            "symphony_linear.agent_runner.run_in_sandbox", return_value=fake_proc
        ) as mock_sandbox:
            run_initial(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                prompt="hello",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=lambda p: None,
                files=["/x.txt"],
            )
        cmd = mock_sandbox.call_args.kwargs["cmd"]
        file_idx = cmd.index("--file")
        sep_idx = cmd.index("--")
        assert file_idx < sep_idx

    def test_run_resume_with_files(self) -> None:
        """Files are emitted as --file pairs in the resume command."""
        fake_proc = self._make_fake_popen()
        with patch(
            "symphony_linear.agent_runner.run_in_sandbox", return_value=fake_proc
        ) as mock_sandbox:
            run_resume(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                session_id="ses_x",
                message="continue",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=lambda p: None,
                files=["/f1.txt", "/f2.txt"],
            )
        cmd = mock_sandbox.call_args.kwargs["cmd"]
        file_positions = [i for i, a in enumerate(cmd) if a == "--file"]
        assert len(file_positions) == 2
        assert cmd[file_positions[0] + 1] == "/f1.txt"
        assert cmd[file_positions[1] + 1] == "/f2.txt"
        # --file before --
        assert file_positions[1] < cmd.index("--")


# ---------------------------------------------------------------------------
# Unit: --model flag argv construction
# ---------------------------------------------------------------------------


class TestModelFlag:
    """A per-issue model override must reach argv as --model <id> on both
    the initial and the resume command, before the ``--`` separator."""

    @staticmethod
    def _make_fake_popen() -> _FakePopen:
        events = [
            {"type": "step_start", "sessionID": "ses_test", "part": {}},
            {"type": "text", "sessionID": "ses_test", "part": {"text": "ok"}},
            {"type": "step_finish", "sessionID": "ses_test", "part": {}},
        ]
        stdout = "\n".join(json.dumps(e) for e in events).encode()
        return _FakePopen(stdout=stdout, exit_code=0)

    @pytest.mark.parametrize("model", ["anthropic/claude-opus-5", None])
    def test_run_initial_model_flag(self, model: str | None) -> None:
        fake_proc = self._make_fake_popen()
        with patch(
            "symphony_linear.agent_runner.run_in_sandbox", return_value=fake_proc
        ) as mock_sandbox:
            run_initial(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                prompt="hello",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=lambda p: None,
                model=model,
            )
        cmd = mock_sandbox.call_args.kwargs["cmd"]
        if model is None:
            assert "--model" not in cmd
        else:
            idx = cmd.index("--model")
            assert cmd[idx + 1] == model
            assert idx < cmd.index("--")

    @pytest.mark.parametrize("model", ["anthropic/claude-opus-5", None])
    def test_run_resume_model_flag(self, model: str | None) -> None:
        fake_proc = self._make_fake_popen()
        with patch(
            "symphony_linear.agent_runner.run_in_sandbox", return_value=fake_proc
        ) as mock_sandbox:
            run_resume(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                session_id="ses_x",
                message="continue",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=lambda p: None,
                model=model,
            )
        cmd = mock_sandbox.call_args.kwargs["cmd"]
        if model is None:
            assert "--model" not in cmd
        else:
            idx = cmd.index("--model")
            assert cmd[idx + 1] == model
            assert idx < cmd.index("--")


# ---------------------------------------------------------------------------
# Unit: the model report
# ---------------------------------------------------------------------------

SESSION_MESSAGES_FIXTURE = FIXTURE_DIR / "opencode_session_messages.json"


class TestSessionModelParsing:
    """The session message list names the model the turn ran on."""

    def test_the_first_page_puts_the_newest_assistant_message_first(self) -> None:
        payload = SESSION_MESSAGES_FIXTURE.read_text()

        assert _parse_session_model(payload) == "anthropic/claude-opus-5-5#medium"

    def test_a_model_without_a_variant_has_no_hash_suffix(self) -> None:
        payload = json.dumps(
            {
                "data": [
                    {
                        "type": "assistant",
                        "model": {"providerID": "deepseek", "id": "deepseek-v4-pro"},
                    }
                ],
                "cursor": {},
            }
        )

        assert _parse_session_model(payload) == "deepseek/deepseek-v4-pro"

    def test_a_default_variant_is_kept(self) -> None:
        # A real resume accepted `#default` back as --model, so the report
        # carries it rather than dropping it.
        payload = json.dumps(
            {
                "data": [
                    {
                        "type": "assistant",
                        "model": {
                            "providerID": "anthropic",
                            "id": "claude-opus-5-5",
                            "variant": "default",
                        },
                    }
                ]
            }
        )

        assert _parse_session_model(payload) == "anthropic/claude-opus-5-5#default"

    def test_an_assistant_message_without_a_model_is_not_guessed(self) -> None:
        # An older message's model would misreport this turn.
        payload = json.dumps(
            {
                "data": [
                    {"type": "assistant", "content": []},
                    {
                        "type": "assistant",
                        "model": {"providerID": "anthropic", "id": "older"},
                    },
                ]
            }
        )

        assert _parse_session_model(payload) is None

    def test_unusable_output_reports_nothing(self) -> None:
        assert _parse_session_model("not json") is None
        assert _parse_session_model(json.dumps({"data": "nope"})) is None
        assert _parse_session_model(json.dumps({"data": [{"type": "user"}]})) is None


class TestModelReporting:
    """run_initial and run_resume hand the model to on_model, once."""

    @staticmethod
    def _stream() -> str:
        return (FIXTURE_DIR / "opencode_events.jsonl").read_text()

    def test_a_successful_turn_reports_the_model(self) -> None:
        reported: list[str] = []
        registered: list[object] = []
        lookup = _FakeLookupProcess(SESSION_MESSAGES_FIXTURE.read_bytes())
        with (
            patch(
                "symphony_linear.agent_runner.run",
                return_value=(0, self._stream(), "", None, False),
            ),
            patch(
                "symphony_linear.opencode.run_in_sandbox", return_value=lookup
            ) as sandbox,
        ):
            run_initial(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                prompt="hello",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=registered.append,
                on_model=reported.append,
            )

        assert reported == ["anthropic/claude-opus-5-5#medium"]
        # The lookup is a second sandboxed process and must carry the same
        # standalone flag as the turn, and be cancellable like it.
        command = sandbox.call_args.kwargs["cmd"]
        assert command == [
            "opencode",
            "api",
            "--standalone",
            "GET",
            "/api/session/ses_1e3790378ffecZySU3wIpFOoIz/message",
        ]
        assert sandbox.call_args.kwargs["hide_paths"] == []
        assert registered == [lookup]

    def test_a_resume_reports_the_model_too(self) -> None:
        reported: list[str] = []
        with (
            patch(
                "symphony_linear.agent_runner.run",
                return_value=(0, self._stream(), "", None, False),
            ),
            patch(
                "symphony_linear.opencode.run_in_sandbox",
                return_value=_FakeLookupProcess(SESSION_MESSAGES_FIXTURE.read_bytes()),
            ),
        ):
            run_resume(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                session_id="ses_1e3790378ffecZySU3wIpFOoIz",
                message="continue",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=lambda process: None,
                on_model=reported.append,
            )

        assert reported == ["anthropic/claude-opus-5-5#medium"]

    def test_no_lookup_without_an_on_model_callback(self) -> None:
        with (
            patch(
                "symphony_linear.agent_runner.run",
                return_value=(0, self._stream(), "", None, False),
            ),
            patch("symphony_linear.opencode.run_in_sandbox") as sandbox,
        ):
            run_initial(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                prompt="hello",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=lambda process: None,
            )

        sandbox.assert_not_called()

    def test_a_failed_lookup_is_one_warning_and_not_a_failed_turn(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        reported: list[str] = []
        with (
            patch(
                "symphony_linear.agent_runner.run",
                return_value=(0, self._stream(), "", None, False),
            ),
            patch(
                "symphony_linear.opencode.run_in_sandbox",
                return_value=_FakeLookupProcess(b"", returncode=1),
            ),
            caplog.at_level(logging.WARNING),
        ):
            session_id, message, _ = run_initial(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                prompt="hello",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=lambda process: None,
                on_model=reported.append,
            )

        assert session_id == "ses_1e3790378ffecZySU3wIpFOoIz"
        assert message == "hi"
        assert reported == []
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1

    def test_a_timed_out_lookup_is_killed_and_reported_as_a_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        lookup = _TimedOutLookupProcess()
        reported: list[str] = []
        with (
            patch(
                "symphony_linear.agent_runner.run",
                return_value=(0, self._stream(), "", None, False),
            ),
            patch("symphony_linear.opencode.run_in_sandbox", return_value=lookup),
            caplog.at_level(logging.WARNING),
        ):
            message, _ = run_resume(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                session_id="ses_1e3790378ffecZySU3wIpFOoIz",
                message="continue",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=lambda process: None,
                on_model=reported.append,
            )

        assert message == "hi"
        assert lookup.killed
        assert reported == []
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1

    def test_a_failed_turn_runs_no_lookup(self) -> None:
        reported: list[str] = []
        with (
            patch(
                "symphony_linear.agent_runner.run",
                return_value=(1, self._stream(), "boom", None, False),
            ),
            patch("symphony_linear.opencode.run_in_sandbox") as sandbox,
        ):
            with pytest.raises(OpenCodeError):
                run_initial(
                    workspace_path="/ws",
                    tmp_path="/ws/tmp",
                    prompt="hello",
                    timeout_seconds=60,
                    idle_timeout_seconds=60,
                    on_subprocess=lambda process: None,
                    on_model=reported.append,
                )

        sandbox.assert_not_called()
        assert reported == []


# ---------------------------------------------------------------------------
# Unit: empty-session guard
# ---------------------------------------------------------------------------


class TestRunResumeGuard:
    """run_resume must refuse to launch an empty OpenCode session."""

    @pytest.mark.parametrize("session_id", ["", None])
    def test_empty_session_id_raises(self, session_id: str | None) -> None:
        with pytest.raises(OpenCodeError, match="non-empty session_id"):
            run_resume(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                session_id=session_id,
                message="continue",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=lambda p: None,
            )


# ---------------------------------------------------------------------------
# Unit: V2 argv (security-critical --standalone, no V1 flags)
# ---------------------------------------------------------------------------


class TestV2Argv:
    """Both turns must use the V2 flag set.

    ``--standalone`` is a security requirement: without it V2 talks to the
    user's shared background server over localhost and the agent's tools run
    on the host, outside bwrap.
    """

    @staticmethod
    def _make_fake_popen() -> _FakePopen:
        events = [
            {"type": "step_start", "sessionID": "ses_test", "part": {}},
            {"type": "text", "sessionID": "ses_test", "part": {"text": "ok"}},
            {"type": "step_finish", "sessionID": "ses_test", "part": {}},
        ]
        stdout = "\n".join(json.dumps(e) for e in events).encode()
        return _FakePopen(stdout=stdout, exit_code=0)

    @staticmethod
    def _assert_v2_flags(cmd: list[str]) -> None:
        for flag in ("--standalone", "--format", "--auto", "--print-logs"):
            assert flag in cmd
        assert cmd[cmd.index("--format") + 1] == "json"
        assert "--dir" not in cmd
        assert "--dangerously-skip-permissions" not in cmd
        assert cmd.index("--standalone") < cmd.index("--")

    def test_run_initial_argv(self) -> None:
        with patch(
            "symphony_linear.agent_runner.run_in_sandbox",
            return_value=self._make_fake_popen(),
        ) as mock_sandbox:
            run_initial(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                prompt="hello",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=lambda p: None,
            )
        cmd = mock_sandbox.call_args.kwargs["cmd"]
        self._assert_v2_flags(cmd)
        assert "--session" not in cmd

    def test_run_resume_argv(self) -> None:
        with patch(
            "symphony_linear.agent_runner.run_in_sandbox",
            return_value=self._make_fake_popen(),
        ) as mock_sandbox:
            run_resume(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                session_id="ses_x",
                message="continue",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=lambda p: None,
            )
        cmd = mock_sandbox.call_args.kwargs["cmd"]
        self._assert_v2_flags(cmd)
        assert cmd[cmd.index("--session") + 1] == "ses_x"

    def test_no_opencode_permission_env(self) -> None:
        with patch(
            "symphony_linear.agent_runner.run_in_sandbox",
            return_value=self._make_fake_popen(),
        ) as mock_sandbox:
            run_initial(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                prompt="hello",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=lambda p: None,
            )
        assert "OPENCODE_PERMISSION" not in mock_sandbox.call_args.kwargs["env"]


# ---------------------------------------------------------------------------
# Unit: per-repo secrets file is exported to the sandbox env
# ---------------------------------------------------------------------------


class TestSecretsFileEnv:
    """A secrets_file is exported as SYMPHONY_SECRETS_FILE; None leaves it unset."""

    @staticmethod
    def _make_fake_popen() -> _FakePopen:
        events = [
            {"type": "step_start", "sessionID": "ses_test", "part": {}},
            {"type": "text", "sessionID": "ses_test", "part": {"text": "ok"}},
            {"type": "step_finish", "sessionID": "ses_test", "part": {}},
        ]
        stdout = "\n".join(json.dumps(e) for e in events).encode()
        return _FakePopen(stdout=stdout, exit_code=0)

    def test_run_initial_exports_secrets_file(self) -> None:
        with patch(
            "symphony_linear.agent_runner.run_in_sandbox",
            return_value=self._make_fake_popen(),
        ) as mock_sandbox:
            run_initial(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                prompt="hello",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=lambda p: None,
                secrets_file="/ws/TEAM-1/secrets.env",
            )
        env = mock_sandbox.call_args.kwargs["env"]
        assert env["SYMPHONY_SECRETS_FILE"] == "/ws/TEAM-1/secrets.env"

    def test_run_resume_exports_secrets_file(self) -> None:
        with patch(
            "symphony_linear.agent_runner.run_in_sandbox",
            return_value=self._make_fake_popen(),
        ) as mock_sandbox:
            run_resume(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                session_id="ses_x",
                message="continue",
                timeout_seconds=60,
                idle_timeout_seconds=60,
                on_subprocess=lambda p: None,
                secrets_file="/ws/TEAM-1/secrets.env",
            )
        env = mock_sandbox.call_args.kwargs["env"]
        assert env["SYMPHONY_SECRETS_FILE"] == "/ws/TEAM-1/secrets.env"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeLookupProcess:
    """Minimal stand-in for the ``opencode api`` process the model report runs."""

    def __init__(self, stdout: bytes = b"", returncode: int = 0) -> None:
        self._stdout = stdout
        self.returncode = returncode
        self.killed = False

    def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        return self._stdout, b""

    def kill(self) -> None:
        self.killed = True


class _TimedOutLookupProcess:
    """A lookup that never answers until it is killed at the deadline."""

    def __init__(self) -> None:
        self.returncode: int | None = None
        self.killed = False

    def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        if not self.killed:
            raise subprocess.TimeoutExpired(cmd=["opencode"], timeout=timeout or 0)
        return b"", b""

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


class _FakePopen:
    """Minimal Popen stand-in backed by real ``os.pipe()`` fds.

    The drain threads in ``_execute`` block on readline() until the write
    ends are closed, so silent and slowly-writing processes behave like the
    real thing without launching any subprocess or LLM. ``write_stdout`` /
    ``write_stderr`` stay open for the test to feed more output (a writer
    thread); ``kill()`` / ``set_exit_code()`` close them so the drains see
    EOF. ``wait()`` blocks until the process exits or the timeout expires,
    matching the real Popen semantics the watchdog loop depends on.
    """

    def __init__(
        self,
        stdout: bytes = b"",
        stderr: bytes = b"",
        exit_code: int | None = None,
    ) -> None:
        read_fd, self.write_stdout = os.pipe()
        self.stdout = os.fdopen(read_fd, "rb")
        read_fd, self.write_stderr = os.pipe()
        self.stderr = os.fdopen(read_fd, "rb")
        self._exit_code = exit_code
        self._exited = threading.Event()
        self.killed = False
        if stdout:
            os.write(self.write_stdout, stdout)
        if stderr:
            os.write(self.write_stderr, stderr)
        if exit_code is not None:
            self._close_write_ends()
            self._exited.set()

    def set_exit_code(self, code: int) -> None:
        """Exit the process with *code*: wake wait() and close the pipes."""
        self._exit_code = code
        self._close_write_ends()
        self._exited.set()

    def _close_write_ends(self) -> None:
        for fd in (self.write_stdout, self.write_stderr):
            try:
                os.close(fd)
            except OSError:
                pass

    def poll(self) -> int | None:
        return self._exit_code

    def kill(self) -> None:
        self.killed = True
        self._exit_code = -9
        self._close_write_ends()
        self._exited.set()

    def wait(self, timeout: float | None = None) -> int:
        if not self._exited.wait(timeout):
            raise subprocess.TimeoutExpired(cmd=[], timeout=timeout)
        assert self._exit_code is not None
        return self._exit_code

    @property
    def returncode(self) -> int | None:
        return self._exit_code


def _load_fixture_events(
    filename: str = "opencode_events.jsonl",
) -> list[dict[str, Any]]:
    """Load the recorded OpenCode JSON events from the fixture file."""
    fixture_path = FIXTURE_DIR / filename
    raw = fixture_path.read_text()
    events: list[dict[str, Any]] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped:
            events.append(json.loads(stripped))
    return events


def _make_text(text: str) -> dict[str, Any]:
    """Build a minimal ``text`` event dict."""
    return {
        "type": "text",
        "sessionID": "ses_test",
        "part": {"type": "text", "text": text},
    }


def _make_tool_use(tool: str, title: str) -> dict[str, Any]:
    """Build a minimal ``tool_use`` event dict."""
    return {
        "type": "tool_use",
        "sessionID": "ses_test",
        "part": {
            "type": "tool-use",
            "tool": tool,
            "state": {"title": title, "status": "running"},
        },
    }


# ---------------------------------------------------------------------------
# Unit: background-wait grace stop
# ---------------------------------------------------------------------------


def _background_wait(*jobs: tuple[str, str]) -> dict[str, Any]:
    """Build a ``background_wait`` event with ``(kind, title)`` jobs."""
    return {
        "type": "background_wait",
        "timestamp": 1732000000,
        "sessionID": "ses_main",
        "jobs": [
            {"id": f"sh_{index}", "kind": kind, "title": title}
            for index, (kind, title) in enumerate(jobs)
        ],
    }


class TestBackgroundWait:
    """A shell-only wait is stopped early and reported as a success."""

    def test_shell_only_wait_returns_the_reply_plus_the_stopped_jobs_line(
        self,
    ) -> None:
        events = [
            {"type": "step_start", "sessionID": "ses_main", "part": {}},
            {
                "type": "text",
                "sessionID": "ses_main",
                "part": {"text": "All done."},
            },
            {
                "type": "step_finish",
                "sessionID": "ses_main",
                "part": {"tokens": {"input": 12}},
            },
            _background_wait(("shell", "trmnlp serve --port 4569")),
        ]
        stdout = ("\n".join(json.dumps(event) for event in events) + "\n").encode()
        proc = _FakePopen(stdout=stdout, exit_code=None)

        with (
            patch("symphony_linear.opencode._BACKGROUND_WAIT_GRACE_SECONDS", 0.2),
            patch("symphony_linear.agent_runner.run_in_sandbox", return_value=proc),
        ):
            session_id, final_message, context_tokens = run_initial(
                workspace_path="/ws",
                tmp_path="/ws/tmp",
                prompt="do it",
                timeout_seconds=10,
                idle_timeout_seconds=10,
                on_subprocess=lambda p: None,
            )

        assert session_id == "ses_main"
        assert context_tokens == 12
        assert final_message == (
            "All done.\n\nStopped background jobs: `trmnlp serve --port 4569`"
        )
        assert proc.killed

    def test_wait_with_a_subagent_job_keeps_the_existing_watchdog(self) -> None:
        """Only shell-only waits may stop early; a subagent stays on the idle
        watchdog and still raises OpenCodeTimeout."""
        events = [
            {"type": "step_start", "sessionID": "ses_main", "part": {}},
            {
                "type": "text",
                "sessionID": "ses_main",
                "part": {"text": "Waiting on a subagent."},
            },
            _background_wait(("shell", "sleep 400"), ("subagent", "research")),
        ]
        stdout = ("\n".join(json.dumps(event) for event in events) + "\n").encode()
        proc = _FakePopen(stdout=stdout, exit_code=None)

        with (
            patch("symphony_linear.opencode._BACKGROUND_WAIT_GRACE_SECONDS", 0.05),
            patch("symphony_linear.agent_runner.run_in_sandbox", return_value=proc),
        ):
            with pytest.raises(OpenCodeTimeout) as excinfo:
                run_initial(
                    workspace_path="/ws",
                    tmp_path="/ws/tmp",
                    prompt="do it",
                    timeout_seconds=10,
                    idle_timeout_seconds=0.2,
                    on_subprocess=lambda p: None,
                )

        assert "no output" in excinfo.value.reason
        assert proc.killed

    def test_external_kill_racing_the_grace_stays_a_cancellation(self) -> None:
        events = [
            {"type": "step_start", "sessionID": "ses_main", "part": {}},
            _background_wait(("shell", "sleep 400")),
        ]
        stdout = ("\n".join(json.dumps(event) for event in events) + "\n").encode()
        proc = _FakePopen(stdout=stdout, exit_code=None)
        killer = threading.Timer(0.05, proc.kill)
        killer.start()
        try:
            with (
                patch("symphony_linear.opencode._BACKGROUND_WAIT_GRACE_SECONDS", 0.3),
                patch("symphony_linear.agent_runner.run_in_sandbox", return_value=proc),
            ):
                with pytest.raises(OpenCodeCancelled, match="killed by signal 9"):
                    run_initial(
                        workspace_path="/ws",
                        tmp_path="/ws/tmp",
                        prompt="do it",
                        timeout_seconds=10,
                        idle_timeout_seconds=10,
                        on_subprocess=lambda p: None,
                    )
        finally:
            killer.cancel()

    def test_stopped_jobs_line_is_a_single_escaped_line(self) -> None:
        """Job titles are raw commands: collapse newlines, survive backticks
        and truncate; an empty title must not render an empty code span."""
        line = _stopped_jobs_line(["echo `date`\nsleep 5"])
        assert "\n" not in line
        assert line == "Stopped background jobs: ``echo `date` sleep 5``"

        long_line = _stopped_jobs_line(["x" * 500])
        assert len(long_line) < 300
        assert long_line.endswith("…`")

        assert _stopped_jobs_line(["   \n\t "]) == (
            "Stopped background jobs: `unnamed job`"
        )
        assert _stopped_jobs_line([""]) == "Stopped background jobs: `unnamed job`"
