"""Claude Code adapter for symphony-agent.

Launches Claude Code inside the bwrap sandbox and extracts the session ID,
final assistant reply, and context-window token count from its stream-JSON
event stream (``claude -p --output-format stream-json``).

The format is Claude Code's own, so this module carries its own parser rather
than sharing the pi-family or OpenCode ones.
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Callable

from symphony_linear import agent_runner
from symphony_linear.sandbox import SECRETS_ENV_VAR
from symphony_linear.turn_activity import (
    AgentStep,
    report_step,
    tool_step_summary,
)

logger = logging.getLogger(__name__)

# Keep adapter-facing exception names while sharing the agent-neutral classes
# used by the orchestrator-facing runner.
ClaudeError = agent_runner.AgentError
ClaudeTimeout = agent_runner.AgentTimeout
ClaudeCancelled = agent_runner.AgentCancelled


def run_initial(
    workspace_path: str,
    prompt: str,
    *,
    timeout_seconds: int,
    idle_timeout_seconds: int,
    on_subprocess: Callable[[subprocess.Popen[bytes]], None],
    on_output: Callable[[], None] | None = None,
    on_step: Callable[[AgentStep], None] | None = None,
    on_model: agent_runner.ModelCallback | None = None,
    hide_paths: list[str] | None = None,
    extra_rw_paths: list[str] | None = None,
    attachments_path: str | None = None,
    dir_map: list[tuple[str, str]] | None = None,
    secrets_file: str | None = None,
    tmp_path: str,
    files: list[str] | None = None,
    model: str | None = None,
) -> tuple[str, str, int | None]:
    """Launch Claude Code for a new session.

    Returns ``(session_id, final_message, context_tokens)``. Claude Code's
    print mode has no attachment flag, so ``files`` are listed in the prompt
    text instead, and ``model`` optionally overrides the primary agent's
    model. ``on_model`` is called once with the model the turn ran on, after a
    successful turn only, and says whether a fallback model replaced the init
    model.
    """
    cmd: list[str] = [
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        # --verbose is required for stream-json in print mode.
        "--verbose",
        # The sandbox is the boundary and no human is present to answer a
        # permission prompt, so every tool call must be pre-approved.
        "--dangerously-skip-permissions",
    ]
    if model:
        cmd += ["--model", model]

    # A leading '--' keeps a prompt that begins with '-' from being read as
    # another flag.
    cmd += ["--", _with_files(prompt, files)]

    return _execute(
        cmd=cmd,
        workspace_path=workspace_path,
        timeout_seconds=timeout_seconds,
        idle_timeout_seconds=idle_timeout_seconds,
        on_subprocess=on_subprocess,
        on_output=on_output,
        on_step=on_step,
        on_model=on_model,
        hide_paths=hide_paths or [],
        extra_rw_paths=extra_rw_paths or [],
        attachments_path=attachments_path,
        dir_map=dir_map,
        secrets_file=secrets_file,
        tmp_path=tmp_path,
    )


def run_resume(
    workspace_path: str,
    session_id: str | None,
    message: str,
    *,
    timeout_seconds: int,
    idle_timeout_seconds: int,
    on_subprocess: Callable[[subprocess.Popen[bytes]], None],
    on_output: Callable[[], None] | None = None,
    on_step: Callable[[AgentStep], None] | None = None,
    on_model: agent_runner.ModelCallback | None = None,
    hide_paths: list[str] | None = None,
    extra_rw_paths: list[str] | None = None,
    attachments_path: str | None = None,
    dir_map: list[tuple[str, str]] | None = None,
    secrets_file: str | None = None,
    tmp_path: str,
    files: list[str] | None = None,
    model: str | None = None,
) -> tuple[str, int | None]:
    """Resume a Claude Code session with a follow-up message.

    Returns ``(final_message, context_tokens)``. An empty session ID is
    rejected so Claude Code cannot silently start an unrelated new session.
    """
    if not session_id:
        raise ClaudeError(
            "run_resume requires a non-empty session_id; refusing to launch "
            "an empty claude session"
        )

    cmd: list[str] = [
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--dangerously-skip-permissions",
    ]
    if model:
        cmd += ["--model", model]
    cmd += ["--resume", session_id]
    cmd += ["--", _with_files(message, files)]

    _, final_message, context_tokens = _execute(
        cmd=cmd,
        workspace_path=workspace_path,
        timeout_seconds=timeout_seconds,
        idle_timeout_seconds=idle_timeout_seconds,
        on_subprocess=on_subprocess,
        on_output=on_output,
        on_step=on_step,
        on_model=on_model,
        hide_paths=hide_paths or [],
        extra_rw_paths=extra_rw_paths or [],
        attachments_path=attachments_path,
        dir_map=dir_map,
        secrets_file=secrets_file,
        tmp_path=tmp_path,
    )
    return final_message, context_tokens


def _with_files(prompt: str, files: list[str] | None) -> str:
    """Append the attachment paths to the prompt text, one short line.

    ``claude -p`` has no positional attachment argument, so naming the files
    is the only way the agent learns about them.
    """
    if not files:
        return prompt
    return f"{prompt}\n\nAttached files: {', '.join(files)}"


def _execute(
    cmd: list[str],
    workspace_path: str,
    tmp_path: str,
    timeout_seconds: int,
    idle_timeout_seconds: int,
    on_subprocess: Callable[[subprocess.Popen[bytes]], None],
    on_output: Callable[[], None] | None = None,
    on_step: Callable[[AgentStep], None] | None = None,
    on_model: agent_runner.ModelCallback | None = None,
    hide_paths: list[str] | None = None,
    extra_rw_paths: list[str] | None = None,
    attachments_path: str | None = None,
    dir_map: list[tuple[str, str]] | None = None,
    secrets_file: str | None = None,
) -> tuple[str, str, int | None]:
    """Run a Claude Code command, then parse and validate its event stream."""
    env = {"HOME": str(Path.home())}
    if secrets_file:
        env[SECRETS_ENV_VAR] = secrets_file
    (
        returncode,
        stdout_text,
        stderr_text,
        timeout_reason,
        _planned_stop,
    ) = agent_runner.run(
        cmd=cmd,
        workspace_path=workspace_path,
        tmp_path=tmp_path,
        timeout_seconds=timeout_seconds,
        idle_timeout_seconds=idle_timeout_seconds,
        on_subprocess=on_subprocess,
        env=env,
        on_output=on_output,
        on_stdout_line=_step_line_hook(on_step),
        hide_paths=hide_paths,
        extra_rw_paths=extra_rw_paths or [],
        attachments_path=attachments_path,
        dir_map=dir_map,
    )

    if timeout_reason is not None:
        stderr_tail = agent_runner._tail(stderr_text)
        try:
            partial_session_id, partial_events = _parse_stream(stdout_text)
            partial_message = _assemble_message(partial_events)
        except Exception:
            logger.debug("Failed to salvage partial output on timeout", exc_info=True)
            partial_session_id = None
            partial_message = ""
        raise ClaudeTimeout(
            f"claude turn timed out: {timeout_reason}\nstderr: {stderr_tail}",
            partial_message=partial_message,
            session_id=partial_session_id,
            reason=timeout_reason,
        )

    logger.debug("=== raw claude stdout ===\n%s\n=== end stdout ===", stdout_text)
    if stderr_text:
        logger.debug("=== raw claude stderr ===\n%s\n=== end stderr ===", stderr_text)

    session_id, parsed_events = _parse_stream(stdout_text)
    result_event = _result_event(parsed_events)

    # Preserve the runner's cancellation distinction before handling an error
    # result or a generic non-zero exit.
    if returncode is not None and returncode < 0:
        raise ClaudeCancelled(
            f"claude process killed by signal {-returncode}", session_id=session_id
        )

    if returncode != 0:
        raise ClaudeError(
            "claude exited with code "
            f"{returncode}{_result_detail(result_event)}\n"
            f"stderr: {stderr_text[-2000:]}"
        )

    # Never trust the 'subtype' field: an unknown --model exits 1 with
    # subtype 'success' and is_error true, so only is_error and the return
    # code decide the outcome.
    if result_event is not None and result_event.get("is_error"):
        raise ClaudeError(
            f"claude turn failed{_result_detail(result_event)}\n"
            f"stderr: {stderr_text[-2000:]}"
        )

    if result_event is None:
        raise ClaudeError(
            "No result event found in claude JSON stream.\n"
            f"stdout: {stdout_text[:2000]}\n"
            f"stderr: {stderr_text[-2000:]}"
        )

    if session_id is None:
        raise ClaudeError(
            "No session ID found in claude JSON stream.\n"
            f"stdout: {stdout_text[:2000]}\n"
            f"stderr: {stderr_text[-2000:]}"
        )

    if on_model is not None:
        reported_model, fell_back = _model_report(parsed_events)
        if reported_model is None:
            logger.warning("Could not read the model claude used for this turn")
        else:
            on_model(reported_model, fell_back=fell_back)

    return (
        session_id,
        _final_reply(result_event),
        _extract_context_tokens(parsed_events),
    )


def _model_report(events: list[dict]) -> tuple[str | None, bool]:
    """Return the model the turn ran on, and whether it replaced the init model.

    The newest top-level assistant message wins, because that is what really
    ran when a fallback model took over mid-turn; it also carries the id a
    resume accepts back (a real turn reported ``claude-opus-5-5`` there and a
    resume passing it back as ``--model`` ran on it unchanged).  The
    ``system``/``init`` event names the CLI's resolved model, but it describes
    the start of the turn, so it is only the fallback for a stream without an
    assistant message that names one.  An event carrying a non-null
    ``parent_tool_use_id`` belongs to a subagent and is ignored.

    The second value is true only when both models exist and differ: that is a
    fallback mid-turn, so the reported model is not the configured default.
    With no init model, or no assistant model, nothing proves a fallback.
    """
    init_model = _init_model(events)
    for event in reversed(events):
        if event.get("type") != "assistant" or not _is_top_level(event):
            continue
        message = event.get("message")
        model = message.get("model") if isinstance(message, dict) else None
        if isinstance(model, str) and model:
            return model, init_model is not None and init_model != model

    return init_model, False


def _init_model(events: list[dict]) -> str | None:
    """Return the model the CLI resolved from its configuration at turn start."""
    for event in events:
        if event.get("type") != "system" or event.get("subtype") != "init":
            continue
        model = event.get("model")
        if isinstance(model, str) and model:
            return model

    return None


def _result_detail(result_event: dict | None) -> str:
    """Return the result event's message as a line for an error, or nothing.

    Some failures, such as an API outage, carry no ``result`` text at all and
    put the reason in the ``errors`` array instead, which is the only thing
    the human would otherwise see in the failure comment.
    """
    if result_event is None:
        return ""
    text = result_event.get("result")
    if not isinstance(text, str) or not text.strip():
        errors = result_event.get("errors")
        if not isinstance(errors, list):
            return ""
        text = "; ".join(
            error.strip()
            for error in errors
            if isinstance(error, str) and error.strip()
        )
        if not text:
            return ""
    return f"\n{text.strip()}"


def _result_event(events: list[dict]) -> dict | None:
    """Return the last ``result`` event, or None when the stream has none."""
    for event in reversed(events):
        if event.get("type") == "result":
            return event
    return None


def _final_reply(result_event: dict) -> str:
    """Return the final reply text the ``result`` event carries."""
    text = result_event.get("result")
    return text if isinstance(text, str) else ""


def _parse_stream(stdout_text: str) -> tuple[str | None, list[dict]]:
    """Parse a lenient Claude Code JSON stream into its session ID and events.

    Corrupt lines and JSON values other than objects are logged at DEBUG and
    skipped. This also tolerates a truncated final line after a timeout.
    """
    session_id: str | None = None
    parsed_events: list[dict] = []

    # Split on "\n" alone: JSON.stringify leaves U+2028 and U+2029 unescaped
    # inside strings, and str.splitlines() would tear a valid event in two at
    # one of them.
    for line in stdout_text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue

        try:
            event = json.loads(stripped)
        except json.JSONDecodeError:
            logger.debug("Skipping unparseable JSON line: %s", stripped[:200])
            continue

        if not isinstance(event, dict):
            logger.debug("Skipping non-dict JSON value: %s", stripped[:200])
            continue

        if session_id is None:
            candidate = event.get("session_id")
            if isinstance(candidate, str) and candidate:
                session_id = candidate

        parsed_events.append(event)

    return session_id, parsed_events


def _is_top_level(event: dict) -> bool:
    """True for an event from the main session, not a subagent."""
    return event.get("parent_tool_use_id") is None


def _assemble_message(events: list[dict]) -> str:
    """Join the top-level assistant text blocks, for timeout salvage."""
    segments: list[str] = []
    for event in events:
        if event.get("type") != "assistant" or not _is_top_level(event):
            continue
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = block.get("text")
            if isinstance(text, str) and text:
                segments.append(text)
    return "\n\n".join(segments).strip()


def _extract_context_tokens(events: list[dict]) -> int | None:
    """Return input plus cache creation and reads from the final assistant event.

    ``None`` means no top-level assistant event carried usage at all.
    """
    for event in reversed(events):
        if event.get("type") != "assistant" or not _is_top_level(event):
            continue
        message = event.get("message")
        usage = message.get("usage") if isinstance(message, dict) else None
        if not isinstance(usage, dict):
            return None
        return (
            _token_count(usage.get("input_tokens"))
            + _token_count(usage.get("cache_creation_input_tokens"))
            + _token_count(usage.get("cache_read_input_tokens"))
        )
    return None


def _token_count(value: object) -> int:
    """Treat missing or malformed usage values as zero."""
    return value if isinstance(value, int) else 0


def _step_line_hook(
    on_step: Callable[[AgentStep], None] | None,
) -> Callable[[str], None] | None:
    """Return the stdout line hook that reports steps, or None without one."""
    if on_step is None:
        return None
    return lambda line: report_step(on_step, _step_from_line, line)


def _step_from_line(line: str) -> AgentStep | None:
    """Return the step a Claude Code stdout line describes, or None.

    Only top-level assistant events are steps: subagent chatter carries a
    non-null ``parent_tool_use_id``. One line can hold several content blocks
    while the hook may report only one step, so the last block wins; it is
    normally the tool call (or the final text) of that model turn.
    """
    # Only assistant events are steps, so the pre-filter skips the JSON parse
    # (and the cost of it on large tool-result lines) for everything else.
    if '"assistant"' not in line:
        return None
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(event, dict) or event.get("type") != "assistant":
        return None
    if not _is_top_level(event):
        return None

    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list) or not content:
        return None
    block = content[-1]
    if not isinstance(block, dict):
        return None

    if block.get("type") == "text":
        text = block.get("text")
        if not isinstance(text, str) or not text.strip():
            return None
        return AgentStep(kind="text", text=text)

    if block.get("type") != "tool_use":
        return None
    tool_name = block.get("name")
    if not isinstance(tool_name, str) or not tool_name:
        return None
    return AgentStep(
        kind="tool",
        tool=tool_name,
        text=tool_step_summary(block.get("input")),
    )
