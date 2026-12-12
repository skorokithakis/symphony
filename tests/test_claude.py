"""Tests for the Claude Code agent adapter.

The tests use a captured Claude Code stream-JSON fixture and a mocked shared
runner; they never invoke the real ``claude`` binary or an LLM.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from symphony_linear import claude, opencode
from symphony_linear.claude import (
    ClaudeCancelled,
    ClaudeError,
    ClaudeTimeout,
    run_initial,
    run_resume,
)
from symphony_linear.turn_activity import AgentStep

FIXTURE_PATH = (
    Path(__file__).resolve().parent / "fixtures" / "claude_success_events.jsonl"
)
ERROR_FIXTURE_PATH = (
    Path(__file__).resolve().parent / "fixtures" / "claude_error_events.jsonl"
)
SESSION_ID = "9db01584-0fe5-4ab7-bacf-9459cbc71046"


def _fixture_text() -> str:
    """Return the captured stream for a completed one-tool-call turn."""
    return FIXTURE_PATH.read_text()


def _error_fixture_text() -> str:
    """Return the captured stream of an unrecognised --model failure."""
    return ERROR_FIXTURE_PATH.read_text()


def _run_initial(**overrides: object) -> tuple[str, str, int | None]:
    """Run a representative initial turn through the mocked runner."""
    kwargs: dict[str, object] = {
        "workspace_path": "/workspace",
        "tmp_path": "/workspace/tmp",
        "prompt": "do it",
        "timeout_seconds": 60,
        "idle_timeout_seconds": 30,
        "on_subprocess": lambda process: None,
    }
    kwargs.update(overrides)
    return run_initial(**kwargs)  # type: ignore[arg-type]


# This regression test catches Claude Code wire-format drift.
class TestRealClaudeStream:
    """Exercise Claude Code's real event format through the adapter."""

    def test_run_initial_extracts_real_claude_stream(self) -> None:
        stream = _fixture_text()

        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(0, stream, "", None, False),
        ):
            session_id, message, context_tokens = _run_initial()

        assert (session_id, message, context_tokens) == (SESSION_ID, "DONE", 24017)

    def test_the_result_event_is_the_final_reply(self) -> None:
        stream = "\n".join(
            [
                json.dumps(
                    {"type": "system", "subtype": "init", "session_id": SESSION_ID}
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "parent_tool_use_id": None,
                        "message": {
                            "content": [{"type": "text", "text": "assistant text"}]
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "result",
                        "subtype": "success",
                        "is_error": False,
                        "result": "result text",
                        "session_id": SESSION_ID,
                    }
                ),
            ]
        )

        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(0, stream, "", None, False),
        ):
            _, message, _ = _run_initial()

        assert message == "result text"


class TestStreamParsing:
    """The lenient stream parser survives characters Node leaves unescaped."""

    def test_a_line_separator_inside_the_result_survives_parsing(self) -> None:
        # Node's JSON.stringify leaves U+2028 unescaped inside a string, while
        # str.splitlines() treats it as a line break. Splitting on "\n" alone
        # keeps the event whole; splitlines() would drop it and the turn would
        # fail with "No result event".
        stream = (
            json.dumps({"type": "system", "subtype": "init", "session_id": SESSION_ID})
            + "\n"
            + '{"type":"result","subtype":"success","is_error":false,'
            + '"result":"first\u2028second","session_id":"'
            + SESSION_ID
            + '"}'
        )

        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(0, stream, "", None, False),
        ):
            session_id, message, _ = _run_initial()

        assert session_id == SESSION_ID
        assert message == "first\u2028second"


class TestCommandConstruction:
    """Claude Code's print-mode flags, model, resume and prompt terminator."""

    def test_public_signatures_match_opencode(self) -> None:
        assert inspect.signature(run_initial) == inspect.signature(opencode.run_initial)
        assert inspect.signature(run_resume) == inspect.signature(opencode.run_resume)

    def test_initial_command_lists_files_in_the_prompt(self) -> None:
        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(0, _fixture_text(), "", None, False),
        ) as runner:
            _run_initial(
                files=["/workspace/attachments/brief.md", "notes.txt"],
                model="claude-opus-5-5",
                hide_paths=["/secret"],
                extra_rw_paths=["/shared"],
                attachments_path="/workspace/attachments",
                dir_map=[("/host/mount", "/sandbox/mount")],
            )

        assert runner.call_args.kwargs["cmd"] == [
            "claude",
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--dangerously-skip-permissions",
            "--model",
            "claude-opus-5-5",
            "--",
            "do it\n\nAttached files: /workspace/attachments/brief.md, notes.txt",
        ]
        kwargs = runner.call_args.kwargs
        assert kwargs["env"] == {"HOME": str(Path.home())}
        assert kwargs["hide_paths"] == ["/secret"]
        assert kwargs["extra_rw_paths"] == ["/shared"]
        assert kwargs["attachments_path"] == "/workspace/attachments"
        assert kwargs["dir_map"] == [("/host/mount", "/sandbox/mount")]

    def test_a_prompt_starting_with_a_dash_is_protected_by_the_terminator(self) -> None:
        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(0, _fixture_text(), "", None, False),
        ) as runner:
            _run_initial(prompt="--not-a-flag")

        assert runner.call_args.kwargs["cmd"][-2:] == ["--", "--not-a-flag"]

    def test_secrets_file_exported_to_env(self) -> None:
        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(0, _fixture_text(), "", None, False),
        ) as runner:
            _run_initial(secrets_file="/workspace/TEAM-1/secrets.env")

        env = runner.call_args.kwargs["env"]
        assert env["SYMPHONY_SECRETS_FILE"] == "/workspace/TEAM-1/secrets.env"

    def test_resume_uses_resume_and_lists_files_in_the_message(self) -> None:
        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(0, _fixture_text(), "", None, False),
        ) as runner:
            message, context_tokens = run_resume(
                workspace_path="/workspace",
                tmp_path="/workspace/tmp",
                session_id="claude-session",
                message="continue",
                timeout_seconds=60,
                idle_timeout_seconds=30,
                on_subprocess=lambda process: None,
                files=["/workspace/attachments/followup.txt"],
                model="claude-opus-5-5",
            )

        assert (message, context_tokens) == ("DONE", 24017)
        assert runner.call_args.kwargs["cmd"] == [
            "claude",
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--dangerously-skip-permissions",
            "--model",
            "claude-opus-5-5",
            "--resume",
            "claude-session",
            "--",
            "continue\n\nAttached files: /workspace/attachments/followup.txt",
        ]

    @pytest.mark.parametrize("session_id", ["", None])
    def test_resume_rejects_empty_session_id(self, session_id: str | None) -> None:
        with patch("symphony_linear.claude.agent_runner.run") as runner:
            with pytest.raises(ClaudeError, match="non-empty session_id"):
                run_resume(
                    workspace_path="/workspace",
                    tmp_path="/workspace/tmp",
                    session_id=session_id,
                    message="continue",
                    timeout_seconds=60,
                    idle_timeout_seconds=30,
                    on_subprocess=lambda process: None,
                )

        runner.assert_not_called()


class TestExitValidation:
    """An error result decides the turn, never the 'success' subtype."""

    def test_exit_one_error_result_raises_with_its_message(self) -> None:
        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(
                1,
                _error_fixture_text(),
                "[claude-code:unrecognized_model] {}",
                None,
                False,
            ),
        ):
            with pytest.raises(ClaudeError) as excinfo:
                _run_initial()

        message = str(excinfo.value)
        assert "claude exited with code 1" in message
        assert "There's an issue with the selected model" in message
        assert "unrecognized_model" in message

    def test_is_error_with_a_zero_exit_still_fails(self) -> None:
        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(0, _error_fixture_text(), "", None, False),
        ):
            with pytest.raises(ClaudeError) as excinfo:
                _run_initial()

        assert "claude turn failed" in str(excinfo.value)
        assert "There's an issue with the selected model" in str(excinfo.value)

    def test_an_error_result_without_result_text_reports_its_errors(self) -> None:
        stream = "\n".join(
            [
                json.dumps(
                    {"type": "system", "subtype": "init", "session_id": SESSION_ID}
                ),
                json.dumps(
                    {
                        "type": "result",
                        "subtype": "error_during_execution",
                        "is_error": True,
                        "errors": ["the model refused the turn"],
                        "session_id": SESSION_ID,
                    }
                ),
            ]
        )

        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(0, stream, "", None, False),
        ):
            with pytest.raises(ClaudeError) as excinfo:
                _run_initial()

        assert "the model refused the turn" in str(excinfo.value)

    def test_missing_result_event_is_an_error(self) -> None:
        stream = json.dumps(
            {"type": "system", "subtype": "init", "session_id": SESSION_ID}
        )

        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(0, stream, "", None, False),
        ):
            with pytest.raises(ClaudeError, match="No result event"):
                _run_initial()

    def test_missing_session_id_is_an_error(self) -> None:
        stream = json.dumps({"type": "result", "result": "DONE", "is_error": False})

        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(0, stream, "", None, False),
        ):
            with pytest.raises(ClaudeError, match="No session ID"):
                _run_initial()


class TestSignalCancellation:
    """A killed claude turn stays a cancellation and salvages its session id."""

    @pytest.mark.parametrize(
        ("stdout", "expected_session"),
        [
            ("not JSON", None),
            (_fixture_text(), SESSION_ID),
        ],
    )
    def test_signal_exit_carries_parsed_session_id(
        self, stdout: str, expected_session: str | None
    ) -> None:
        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(-9, stdout, "", None, False),
        ):
            with pytest.raises(ClaudeCancelled, match="killed by signal 9") as excinfo:
                _run_initial()

        assert excinfo.value.session_id == expected_session

    def test_a_signal_win_over_an_error_result(self) -> None:
        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(-9, _error_fixture_text(), "", None, False),
        ):
            with pytest.raises(ClaudeCancelled):
                _run_initial()


class TestTimeoutSalvage:
    """A timed-out turn keeps the top-level text and its session id."""

    def test_timeout_has_salvaged_text_and_session(self) -> None:
        events = [
            {"type": "system", "subtype": "init", "session_id": "claude-timeout"},
            {
                "type": "assistant",
                "parent_tool_use_id": None,
                "message": {
                    "content": [{"type": "text", "text": "Working..."}],
                },
            },
            {
                "type": "assistant",
                "parent_tool_use_id": "toolu_subagent",
                "message": {
                    "content": [{"type": "text", "text": "Subagent noise"}],
                },
            },
            {
                "type": "assistant",
                "parent_tool_use_id": None,
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "Bash",
                            "input": {"command": "sleep 10"},
                        }
                    ],
                },
            },
            {
                "type": "assistant",
                "parent_tool_use_id": None,
                "message": {
                    "content": [{"type": "text", "text": "Done."}],
                },
            },
        ]
        stdout = "\n".join(json.dumps(event) for event in events)

        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(
                -9,
                stdout,
                "still running",
                "produced no output for 60s",
                False,
            ),
        ):
            with pytest.raises(ClaudeTimeout) as excinfo:
                _run_initial()

        exc = excinfo.value
        assert exc.session_id == "claude-timeout"
        assert exc.partial_message == "Working...\n\nDone."
        assert exc.reason == "produced no output for 60s"

    def test_a_truncated_final_line_is_tolerated(self) -> None:
        stdout = (
            json.dumps(
                {"type": "system", "subtype": "init", "session_id": "claude-timeout"}
            )
            + '\n{"type":"assistant","message":{"content":[{"type":"te'
        )

        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(-9, stdout, "", "exceeded 60s in total", False),
        ):
            with pytest.raises(ClaudeTimeout) as excinfo:
                _run_initial()

        assert excinfo.value.session_id == "claude-timeout"
        assert excinfo.value.partial_message == ""


class TestContextTokens:
    """Usage comes from the last top-level assistant event."""

    def test_a_stream_without_usage_has_no_token_count(self) -> None:
        _, events = claude._parse_stream(
            json.dumps(
                {
                    "type": "assistant",
                    "parent_tool_use_id": None,
                    "message": {"content": [{"type": "text", "text": "Done."}]},
                }
            )
        )

        assert claude._extract_context_tokens(events) is None


class TestStepExtraction:
    """Top-level assistant blocks become steps; subagent events do not."""

    def test_a_text_block_is_a_text_step(self) -> None:
        event = {
            "type": "assistant",
            "parent_tool_use_id": None,
            "message": {"content": [{"type": "text", "text": "Here is what I found."}]},
        }

        assert claude._step_from_line(json.dumps(event)) == AgentStep(
            kind="text", text="Here is what I found."
        )

    def test_a_tool_use_block_summarises_its_input(self) -> None:
        event = {
            "type": "assistant",
            "parent_tool_use_id": None,
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {"command": "echo hi", "description": "Say hi"},
                    }
                ]
            },
        }

        assert claude._step_from_line(json.dumps(event)) == AgentStep(
            kind="tool", tool="Bash", text="echo hi, Say hi"
        )

    def test_the_last_block_of_a_multi_block_event_wins(self) -> None:
        tool_block = {
            "type": "tool_use",
            "name": "Read",
            "input": {"file_path": "README.md"},
        }
        event = {
            "type": "assistant",
            "parent_tool_use_id": None,
            "message": {
                "content": [
                    {"type": "text", "text": "Let me read that."},
                    tool_block,
                ]
            },
        }

        assert claude._step_from_line(json.dumps(event)) == AgentStep(
            kind="tool", tool="Read", text="README.md"
        )

        trailing_text = dict(event)
        trailing_text["message"] = {
            "content": [tool_block, {"type": "text", "text": "Done."}]
        }
        assert claude._step_from_line(json.dumps(trailing_text)) == AgentStep(
            kind="text", text="Done."
        )

    def test_a_subagent_event_is_not_a_step(self) -> None:
        event = {
            "type": "assistant",
            "parent_tool_use_id": "toolu_subagent",
            "message": {"content": [{"type": "text", "text": "Subagent noise"}]},
        }

        assert claude._step_from_line(json.dumps(event)) is None

    @pytest.mark.parametrize(
        "line",
        [
            json.dumps({"type": "result", "result": "DONE", "is_error": False}),
            json.dumps({"type": "system", "subtype": "init"}),
            json.dumps(
                {
                    "type": "assistant",
                    "parent_tool_use_id": None,
                    "message": {"content": [{"type": "thinking", "thinking": "hm"}]},
                }
            ),
            json.dumps(
                {
                    "type": "assistant",
                    "parent_tool_use_id": None,
                    "message": {"content": []},
                }
            ),
            "not json",
        ],
        ids=["result", "system", "thinking", "empty", "corrupt"],
    )
    def test_other_lines_are_not_steps(self, line: str) -> None:
        assert claude._step_from_line(line) is None


class TestStepReporting:
    """claude passes a line hook only for steps; it exists for no other reason."""

    def test_no_line_hook_without_on_step(self) -> None:
        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(0, _fixture_text(), "", None, False),
        ) as runner:
            _run_initial()

        assert runner.call_args.kwargs["on_stdout_line"] is None

    def test_the_recorded_stream_reaches_on_step(self) -> None:
        steps: list[AgentStep] = []
        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(0, _fixture_text(), "", None, False),
        ) as runner:
            _run_initial(on_step=steps.append)

        hook = runner.call_args.kwargs["on_stdout_line"]
        assert hook is not None
        for line in _fixture_text().splitlines():
            hook(line)

        assert steps == [
            AgentStep(
                kind="tool", tool="Bash", text="echo fixture-ok, Print fixture-ok"
            ),
            AgentStep(kind="text", text="DONE"),
        ]


class ReportedModels:
    """Records what the adapter hands to ``on_model``, fallback flag included."""

    def __init__(self) -> None:
        self.models: list[str] = []
        self.fell_back: list[bool] = []

    def __call__(self, model: str, *, fell_back: bool = False) -> None:
        self.models.append(model)
        self.fell_back.append(fell_back)


class TestModelReport:
    """Claude Code names the model on its init event and its assistant messages."""

    def test_the_init_event_names_the_model(self) -> None:
        reported = ReportedModels()
        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(0, _fixture_text(), "", None, False),
        ):
            _run_initial(on_model=reported)

        assert reported.models == ["claude-opus-5-5"]
        assert reported.fell_back == [False]

    def test_the_newest_top_level_assistant_message_wins(self) -> None:
        stream = "\n".join(
            [
                json.dumps(
                    {
                        "type": "system",
                        "subtype": "init",
                        "model": "claude-opus-5-5",
                        "session_id": SESSION_ID,
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "parent_tool_use_id": None,
                        "message": {
                            "model": "claude-sonnet-5",
                            "content": [{"type": "text", "text": "main"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "parent_tool_use_id": "toolu_1",
                        "message": {
                            "model": "claude-haiku-4-5",
                            "content": [{"type": "text", "text": "subagent"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "result",
                        "subtype": "success",
                        "is_error": False,
                        "result": "main",
                        "session_id": SESSION_ID,
                    }
                ),
            ]
        )
        reported = ReportedModels()
        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(0, stream, "", None, False),
        ):
            _run_initial(on_model=reported)

        assert reported.models == ["claude-sonnet-5"]
        assert reported.fell_back == [True]

    def test_the_init_event_is_the_fallback_without_an_assistant_model(self) -> None:
        stream = "\n".join(
            [
                json.dumps(
                    {
                        "type": "system",
                        "subtype": "init",
                        "model": "claude-opus-5-5",
                        "session_id": SESSION_ID,
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "parent_tool_use_id": None,
                        "message": {"content": [{"type": "text", "text": "main"}]},
                    }
                ),
                json.dumps(
                    {
                        "type": "result",
                        "subtype": "success",
                        "is_error": False,
                        "result": "main",
                        "session_id": SESSION_ID,
                    }
                ),
            ]
        )
        reported = ReportedModels()
        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(0, stream, "", None, False),
        ):
            _run_initial(on_model=reported)

        assert reported.models == ["claude-opus-5-5"]
        # No assistant model proves nothing about a fallback, so this turn is
        # safe to learn from.
        assert reported.fell_back == [False]

    def test_a_failed_turn_reports_no_model(self) -> None:
        reported = ReportedModels()
        with patch(
            "symphony_linear.claude.agent_runner.run",
            return_value=(0, _error_fixture_text(), "", None, False),
        ):
            with pytest.raises(ClaudeError):
                _run_initial(on_model=reported)

        assert reported.models == []
