"""Daemon orchestrator: poll loop, per-ticket lifecycle, concurrency, error handling."""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

from symphony_linear import claude, metrics, omp, opencode, pi
from symphony_linear.agent_runner import AgentCancelled, AgentError, AgentTimeout
from symphony_linear.attachments import process_attachments
from symphony_linear.checkout import CheckoutWatcher, validate_checkout
from symphony_linear.config import AppConfig
from symphony_linear.linear import (
    Comment,
    Issue,
)
from symphony_linear.project_config import (
    ProjectConfigError,
    load_project_config,
)
from symphony_linear.sandbox import is_sandboxed, is_strict_ancestor
from symphony_linear.state import (
    REPLAY_FROM_START,
    SessionRecord,
    StateManager,
    TicketState,
    TicketStatus,
)
from symphony_linear.tracker import (
    ReplyFiles,
    ReplyMetadata,
    Tracker,
    TrackerError,
    TrackerNotFoundError,
    TrackerTransientError,
    TransitionTarget,
    TurnEnd,
    is_bot_comment,
    model_for_issue,
)
from symphony_linear.turn_activity import AgentStep, TurnActivity
from symphony_linear.webhook import WebhookServer
from symphony_linear.workspace import (
    ServeScriptMissing,
    SetupFailed,
    WorkspaceError,
    clone_workspace,
    compute_ticket_dir,
    compute_workspace_path,
    dirty_summary,
    ensure_attachments_dir,
    ensure_dir_map,
    ensure_projectless_workspace,
    ensure_secrets_file,
    ensure_tmp_dir,
    finalize_workspace,
    projectless_workspace_summary,
    remove,
    resolve_secrets_dir,
    run_stop_script,
    start_serve,
)

logger = logging.getLogger(__name__)

# Module-level aliases for the OpenCode adapter.  They exist only so the
# long-standing `symphony_linear.orchestrator.run_initial` patch target keeps
# working for the existing tests; OMP is reached through `omp.<name>` instead.
# Both go through _agent_callables — neither alias carries any meaning beyond
# being a stable patch seam.
run_initial = opencode.run_initial
run_resume = opencode.run_resume

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_SHUTDOWN_GRACE_SECONDS = 5
_MAX_INTERRUPTED_TURNS = 3
_RESTART_NOTICE_BODY = (
    "**Symphony**: Restarted before setup completed. "
    "Picking this ticket up again on the next poll."
)
# Posted when a stale `working` entry is found on a ticket that is already in
# QA after a daemon restart.  The comment id becomes the new
# ``last_seen_comment_id`` anchor; the comments that fed the stopped turn are
# kept in ``replay_from_comment_id`` for the next turn.
_QA_RESTART_NOTICE_BODY = (
    "**Symphony**: The daemon restarted during a turn, and this ticket is now "
    "in QA, so I stopped. I will not re-read earlier comments. Reply with "
    "anything I should know to continue the work."
)
# Posted (once) when a human comment lands while a turn is genuinely
# running.  The em dash and apostrophes are deliberate; keep verbatim.
_IGNORED_COMMENT_BODY = (
    "**I did not read this — I'm mid-turn.**\n\n"
    "I'll post my reply when this turn finishes. Comment again after that "
    "and I'll pick it up."
)
# Appended to a step-3 cleanup comment when an in-flight agent turn was
# stopped because the ticket is no longer triggered.
_STOPPED_TURN_LINE = "\n\nI also stopped the running agent turn."

# Where bwrap mounts the per-ticket attachments directory.  Prompts are
# rewritten to name this path, so it is only valid while a sandbox is in play.
_SANDBOX_ATTACHMENTS_MOUNT = "/tmp/symphony-attachments"

#: Name of the agent's reply-attachment outbox inside the ticket's ``tmp/``
#: directory, and the path it presents inside the sandbox (which binds that
#: tmp dir at ``/tmp``).
_OUTBOX_DIR_NAME = "symphony-outbox"
_SANDBOX_OUTBOX_MOUNT = "/tmp/symphony-outbox"

# Delays between retries of a transient-prone pipeline tracker call.  Three
# attempts total: the first immediately, then one after each delay.
_TRANSIENT_RETRY_DELAYS: tuple[float, ...] = (2.0, 5.0)

# Return type of the callable handed to Orchestrator._retry_transient.
_T = TypeVar("_T")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _attachment_mount(host_attachments_dir: str) -> str:
    """Return the prefix attachment paths in a prompt must use.

    Downloaded attachments are rewritten to these paths before the agent sees
    them.  Inside bwrap the host directory is mounted at a fixed location, so
    the rewritten paths have to name that location.  Without the sandbox there
    is no mount and the host directory is the real path; the sandbox location
    would name a directory that does not exist.
    """
    if is_sandboxed():
        return _SANDBOX_ATTACHMENTS_MOUNT
    return host_attachments_dir


def _reply_files_path(host_outbox_dir: str) -> str:
    """Return the outbox path a prompt must name, for the same reason as
    :func:`_attachment_mount`: only the sandbox path exists inside bwrap."""
    if is_sandboxed():
        return _SANDBOX_OUTBOX_MOUNT
    return host_outbox_dir


def _build_metadata_comment(workspace_path: str) -> str:
    return f"**Symphony**\n- workspace: `{workspace_path}`\n- session: _pending_"


def _build_metadata_comment_final(workspace_path: str, session_id: str) -> str:
    return f"**Symphony**\n- workspace: `{workspace_path}`\n- session: `{session_id}`"


def _build_restored_comment(
    workspace_path: str, session_id: str, *, pending: bool
) -> str:
    tail = (
        "Resuming the previous session with your comment."
        if pending
        else "The previous session will resume on your next comment."
    )
    return (
        f"**Restored**\n"
        f"- workspace: `{workspace_path}`\n"
        f"- session: `{session_id}`\n\n"
        f"{tail}"
    )


# The agent is otherwise never told the file exists: the env var is set, but the
# prompt warns it away from secret files and the docs that describe the file
# live in this repo, not the ticket's. It is sent on every turn for the same
# reason as the question-format note (compaction can drop a one-time
# instruction), and the values stay out of the environment on purpose (gnosis
# ywwbnx), so the agent has to load them itself.
SECRETS_FILE_NOTE = (
    "When a command needs this repo's secrets, they are in the KEY=value file "
    'at $SYMPHONY_SECRETS_FILE: load them with `set -a; . "$SYMPHONY_SECRETS_FILE"; '
    "set +a` in that same command, and never print or post the values."
)


# The scripts are documented only in Symphony's own docs, which the agent never
# sees from the ticket's repo, so without this note it does not know QA exists
# or that it can write these scripts. Unlike the secrets and question-format
# notes it is sent in the initial prompt only: it is reference information an
# agent needs only when asked to set up QA, and repeating it costs context on
# every turn. It is sent only when QA is enabled, because otherwise serve and
# stop never run.
QA_SCRIPTS_NOTE = (
    "Symphony runs optional executable scripts from this repo's `.symphony/` "
    "directory inside the same sandbox: `setup` once after a fresh clone, "
    "`serve` while the ticket is in QA (for a dev server or similar), and `stop` "
    "when QA ends (to undo what `serve` started outside its own processes, such "
    "as Docker containers)."
)


# Sent once on the first resume after a turn Symphony stopped before the
# harness returned (a cancel, timeout, error or daemon restart).  Without this
# the agent can believe a background job or subagent it started is still
# running (SYM-560).  The wording promises only that the jobs and subagents
# were stopped with the turn, not that nothing the turn started still runs:
# work outside the sandbox's processes, such as containers, can survive.
PREVIOUS_TURN_STOPPED_NOTE = (
    "Your previous turn was stopped before it finished, and the background jobs "
    "and subagents it started were stopped with it: start them again if you "
    "still need their results."
)


PROJECTLESS_WORKSPACE_NOTE = (
    "This ticket has no repository: you are working directly in this ticket's "
    "own working directory, which is preserved between turns. Do not push "
    "anything without the human's explicit confirmation."
)

_PROJECTLESS_REPLY_FILES_NOTE = (
    "Save files to attach to this reply in {outbox}, creating the directory if "
    "it is missing, using simple file names, and refer to each with a Markdown "
    "link or image whose target is the full path, e.g. "
    "![chart]({outbox}/chart.png). Other local paths do not work, so copy the "
    "file into {outbox} to attach it. Outbox files are moved when the reply "
    "posts. Images show inline, audio and video files play inline and .glb and "
    ".stl 3D models open in a viewer, so use them where they help."
)


def _with_secrets_note(text: str, secrets_file: str | None) -> str:
    if secrets_file is None:
        return text
    return f"{text}\n\n{SECRETS_FILE_NOTE}"


def _with_projectless_workspace_note(text: str) -> str:
    return f"{text}\n\n{PROJECTLESS_WORKSPACE_NOTE}"


def _with_previous_turn_stopped_note(text: str, previous_turn_unfinished: bool) -> str:
    if not previous_turn_unfinished:
        return text
    return f"{text}\n\n{PREVIOUS_TURN_STOPPED_NOTE}"


def _stopped_turn_notice(state: str) -> str:
    return (
        "**Stopped the running agent turn.**\n\n"
        "This ticket is no longer triggered (its current "
        f"state is **{state}**), so I stopped the "
        "agent turn that was running for it."
    )


# A failed .symphony/setup does not stop a new ticket: the human gets the
# error in a comment, and the first turn gets it in the prompt so the agent can
# repair a broken setup script itself.  The notice and the prompt section say
# the same thing because the agent never sees ticket comments written before
# its turn.
def _build_setup_failure_notice(error: str) -> str:
    return (
        "**Symphony**: `.symphony/setup` failed. Work on the ticket continues, "
        "and a new session's first turn gets this error so the agent can fix "
        "it.\n\n"
        f"```\n{error}\n```"
    )


def _build_setup_failure_section(error: str) -> str:
    return (
        "## Setup script failed\n\n"
        "`.symphony/setup` failed before you started, with this error:\n\n"
        f"```\n{error}\n```\n\n"
        "If the cause is in this repo, fix it. You can run "
        "`./.symphony/setup` yourself to check your fix. Then continue with "
        "the ticket. If it is outside the repo, say so plainly instead of trying "
        "to fix it, then continue with the ticket."
    )


# The error text ends up in the agent's argv, whose length is bounded by the
# kernel (128 KiB per argument on Linux) and which cannot contain a NUL byte at
# all: either one would make the turn fail to launch instead of running with the
# error.  workspace._tail only limits how many lines it keeps, so a single
# unbroken stderr line can be megabytes long.
_SETUP_FAILURE_MAX_CHARS = 4000


def _tidy_setup_failure(error: str) -> str:
    cleaned = error.replace("\x00", "")
    if len(cleaned) <= _SETUP_FAILURE_MAX_CHARS:
        return cleaned
    return "…" + cleaned[-_SETUP_FAILURE_MAX_CHARS:]


def _build_initial_prompt(title: str, description: str | None, agent: str) -> str:
    desc = description.strip() if description else "(no description)"
    if agent == "opencode":
        # Only OpenCode posts every response of a run joined together
        # (opencode._assemble_final_reply); Claude Code posts its last result
        # event and pi/OMP their last turn_end, so their prompt keeps the
        # single-message rule. Telling OpenCode otherwise makes an agent woken
        # by a background job restate its whole answer.
        reply_rule = (
            "Text between tool calls is dropped, but each reply you finish is "
            "posted. If you are woken again in the same turn, for example by a "
            "finished subagent or background job, your new reply is posted after "
            "the earlier one, so do not repeat it; say only what is new."
        )
    else:
        reply_rule = (
            "Only your last message is posted. Anything you say between tool "
            "calls is dropped, so put the whole answer in your final message — "
            "do not spread it across the turn."
        )
    return (
        "You're working on a ticket. Anything you say will be posted as a "
        "comment on the ticket. The human will reply by commenting on the ticket, "
        "and their replies will be delivered to you as user messages. There's no "
        f"other way to talk to them. {reply_rule}\n\n"
        "You are running on the human's own machine, with their home directory "
        "readable. Unless the ticket actually calls for it, don't read files "
        "that usually hold secrets — credential and token files, environment "
        "files, shell history, and private keys.\n\n---\n\n"
        f"# {title}\n\n{desc}"
    )


def _format_comments_message(comments: list[Comment]) -> str:
    parts: list[str] = []
    for c in comments:
        author = c.user_id or "unknown"
        parts.append(f"[{author} at {c.created_at}]\n{c.body}")
    return "\n\n".join(parts)


def _replay_anchor(ticket_state: TicketState) -> str | None:
    """Return the comment anchor the next turn should read human input from.

    A stopped turn remembers its old ``last_seen_comment_id`` in
    ``replay_from_comment_id`` before moving last_seen past its stop notice.
    ``None`` in that field means no stopped turn left input behind, so the
    ordinary ``last_seen_comment_id`` anchor applies; ``REPLAY_FROM_START``
    means the old anchor was ``None`` (read from the beginning of the thread).
    """
    replay_from = ticket_state.replay_from_comment_id
    if replay_from is None:
        return ticket_state.last_seen_comment_id
    if replay_from == REPLAY_FROM_START:
        return None
    return replay_from


def _remember_replay_anchor(ticket_state: TicketState) -> None:
    """Keep the input anchor before a stop notice moves last_seen past it.

    Only the first stop stores its anchor: later stops on the same ticket keep
    the oldest one, so two stops in a row still carry every earlier comment
    into the next turn.
    """
    if ticket_state.replay_from_comment_id is not None:
        return
    ticket_state.replay_from_comment_id = (
        ticket_state.last_seen_comment_id
        if ticket_state.last_seen_comment_id is not None
        else REPLAY_FROM_START
    )


def _agent_callables(agent: str) -> tuple[Any, Any]:
    """Return the initial and resume callables for a configured agent."""
    if agent == "opencode":
        return run_initial, run_resume
    if agent == "omp":
        return omp.run_initial, omp.run_resume
    if agent == "pi":
        return pi.run_initial, pi.run_resume
    if agent == "claude":
        return claude.run_initial, claude.run_resume
    raise ValueError(f"Unsupported coding agent: {agent!r}")


# ---------------------------------------------------------------------------
# QA serve container
# ---------------------------------------------------------------------------

_DRAINER_CAP = 1000  # bytes captured per pipe


@dataclass
class _ActiveServe:
    """Mutable container for a running QA serve process."""

    ticket_id: str
    ticket_identifier: str
    proc: subprocess.Popen[bytes]
    start_monotonic: float
    # What the optional ``.symphony/stop`` needs to run with the same mounts
    # as the serve it undoes (see Orchestrator._end_qa).  The hide paths are
    # not kept: they are rebuilt from the identifier and the checkout at stop
    # time, as every sandbox launch rebuilds them, because the workspace
    # root's entries change while the ticket is in QA.
    workspace_path: str
    tmp_path: str
    dir_map: list[tuple[str, str]]
    secrets_file: str | None
    stdout_head: bytearray = field(default_factory=bytearray)
    stderr_head: bytearray = field(default_factory=bytearray)
    intentional_kill: threading.Event = field(default_factory=threading.Event)
    failure_comment_posted: bool = False
    # Set by the watchdog when the script exited with rc 0 inside its window.
    # The record is then deliberately kept: a script such as
    # `docker compose up -d` starts a server in the background and exits, so
    # an exited process is still a serving ticket.  The record is what makes
    # the ticket the QA owner, so clearing it here (as this used to) made the
    # next tick start the serve again, once per poll for as long as the ticket
    # stayed in QA.
    daemonised: bool = False
    # Set by the watchdog once it has classified the process's exit, or once
    # the 10s window has passed with the process still alive.  Until then the
    # watchdog is the only reader allowed to judge an exit: a process that
    # exited with rc 0 and one that crashed look the same to ``poll()``, and
    # the watchdog needs its whole window to tell them apart.  The
    # post-watchdog check in _reconcile_serve waits for this, so a clean
    # `docker compose up -d` exit is never reported as a dead serve and torn
    # down a moment before the watchdog marks it daemonised.
    watchdog_done: threading.Event = field(default_factory=threading.Event)


def _format_stop_failed_comment(outcome: str, stderr_tail: str) -> str:
    """Format the comment for a ``.symphony/stop`` that failed or timed out."""
    return (
        f"**Symphony**: QA ended for this ticket, but `.symphony/stop` did not "
        f"finish ({outcome}). Whatever the QA serve started outside its own "
        "process — containers, remote resources — may still be running.\n\n"
        f"stderr tail:\n```\n{stderr_tail}\n```"
    )


def _format_serve_died_comment(rc: int | None, stdout: str, stderr: str) -> str:
    """Format the 'QA serve exited' Linear comment body."""
    stdout_body = stdout[:_DRAINER_CAP] if stdout else "(empty)"
    stderr_body = stderr[:_DRAINER_CAP] if stderr else "(empty)"
    return (
        f"**Symphony**: QA serve exited (rc={rc}). "
        "Transitioning ticket back to Needs Input — re-enter QA to retry.\n\n"
        f"**stdout** (first 1000 chars):\n```\n{stdout_body}\n```\n\n"
        f"**stderr** (first 1000 chars):\n```\n{stderr_body}\n```"
    )


# ---------------------------------------------------------------------------
# Workspace preparation container
# ---------------------------------------------------------------------------


@dataclass
class _PreparedWorkspace:
    """Artifacts produced by :meth:`Orchestrator._prepare_workspace`."""

    repo_url: str
    workspace_path: str
    ticket_state: TicketState
    tmp_path: str
    dir_map: list[tuple[str, str]]
    secrets_file: str | None
    setup_failure: str | None = None


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


class Orchestrator:
    def __init__(
        self,
        config: AppConfig,
        state: StateManager,
        tracker: Tracker,
        workspace: Path,
        webhook_server: WebhookServer | None = None,
        turn_activity: TurnActivity | None = None,
    ) -> None:
        self._config = config
        self._state = state
        self._tracker = tracker
        self._workspace = workspace
        self._webhook_server = webhook_server
        # Shared with the web UI, which shows how long ago each running turn
        # last wrote output and what its steps are.  None when there is no web
        # UI (Linear and GitHub backends, tests): adapters then get neither
        # the on_output nor the on_step callback.
        self._turn_activity = turn_activity

        # The number of turns that run at the same time.  It was five until
        # the owner asked for ten; neither value was measured.  README.md,
        # docs/how-it-works.md and the sandbox.dir_map caution (in
        # docs/configuration.md and config.yaml.example) name this number,
        # so change them together.
        self._executor = ThreadPoolExecutor(max_workers=10)

        # Subprocess tracking + cancellation flags (guarded by _subprocess_lock).
        self._subprocesses: dict[str, subprocess.Popen[bytes]] = {}
        self._cancelled: set[str] = set()
        self._subprocess_lock = threading.Lock()

        # Active task guard.
        self._active_tasks: dict[str, Future[None]] = {}
        self._task_lock = threading.Lock()

        # Ticket ids whose QA workspace-setup task is in flight (guarded by
        # _task_lock).  _reconcile_serve returns early for a winner in this set
        # so the setup task is never cancelled and no bail comment is posted;
        # the task removes itself in a finally.
        self._qa_setup_tasks: set[str] = set()

        # Per-turn input markers (guarded by _task_lock).  Key present means
        # "this turn's input is fixed"; the value is the id of the newest
        # comment on the ticket at that moment (None when there were none).
        # _warn_ignored_comments measures "pending" from this marker so it
        # never accuses the comment that started the turn, and never touches
        # last_seen_comment_id mid-turn (which would leave restart recovery
        # nothing to replay).  In-memory by design: per-turn, and on restart
        # the map is empty, nothing warns, recovery behaves as today.
        self._turn_input_marker: dict[str, str | None] = {}
        #: Tickets whose running task posted a queued reply, guarded by _task_lock.
        self._delivered_replies: set[str] = set()

        # Active QA serve process (in-memory only; not persisted).
        self._active_serve: _ActiveServe | None = None
        self._serve_lock = threading.Lock()
        # Held for the whole of a `.symphony/stop` run and for a serve start, so
        # a new serve never starts while a stop runs.  Every checkout is
        # `<ticket>/repo`, so a tool that names its resources after the
        # working directory (docker compose's default project name) gives
        # every ticket the same name: a stop for ticket A that ran after
        # ticket B's serve started would tear down B's resources.  It is
        # separate from _serve_lock on purpose: that one guards the record
        # pointer and stays short, while this one is held across a sandbox
        # launch and up to STOP_TIMEOUT_SECONDS.
        self._qa_lock = threading.Lock()

        # Serialises upsert+save pairs.
        self._state_lock = threading.Lock()

        self._shutdown = threading.Event()
        self._wake = threading.Event()
        self._tick_lock = threading.Lock()

        # Git checkout watcher, set on run() entry (or injected by tests).
        # None means "not initialised yet".  When disabled, the daemon is not
        # running from a git checkout and auto-restart is off.
        self._checkout_watcher: CheckoutWatcher | None = None
        # Last HEAD for which a deferred-restart INFO line was logged, so a
        # restart waiting on in-flight tasks is reported once per new HEAD
        # rather than once per poll tick.
        self._restart_deferred_head: str | None = None
        # The checkout's HEAD when this process started, set in run().  A
        # requested restart compares against this rather than against
        # watcher.head: the watcher advances its baseline even when validation
        # failed, and restarting into the revision validation just refused is
        # exactly what must not happen.
        self._checkout_head_at_start: str | None = None
        # A HEAD that already failed validation for the pending request, so a
        # request waiting on a broken checkout does not run the minute-long
        # check on every poll tick.
        self._restart_validation_failed_head: str | None = None

        # A restart asked for by another thread (the web UI's settings page)
        # rather than observed by the checkout watcher.  It is a separate
        # Event from _shutdown because run() must tell "exit" apart from
        # "restart".  The caller validated the config it just wrote before
        # asking (see rep-lrsle); what still needs validating here is the
        # package checkout, if it moved since startup.
        self._restart_requested = threading.Event()
        # Whether the deferral of the current request was already logged.
        # Unlike a HEAD change, a request is a one-shot flag, so this only
        # needs to be a boolean, and it is reset with the request itself.
        self._restart_request_deferred_logged = False

    # ==================================================================
    # Public API
    # ==================================================================

    def wake(self) -> None:
        """Signal the poll loop to run a tick immediately.

        Safe to call from any thread (e.g. a webhook handler).
        """
        self._wake.set()

    def request_restart(self) -> None:
        """Ask the poll loop to restart the daemon.

        Safe to call from any thread (e.g. the web UI's settings page, after
        it has written and validated ``config.yaml``).  The restart goes
        through the checkout restarter: ``run()`` returns True and
        ``cli.main`` re-executes the daemon with the same argv, so the new
        process picks the new config up.  It waits for in-flight tasks to
        finish, exactly like a checkout change, because re-executing the
        process kills them.  If the package checkout also moved since startup,
        it is validated first, as a checkout change is; a failure keeps the
        request pending and the old code running, and a later request (another
        save on the settings page) validates that same HEAD again.
        """
        self._restart_requested.set()
        # A new request gets a fresh checkout check even when the HEAD that
        # failed before has not moved: the settings page asks again because a
        # human changed the config, and the earlier failure may well have been
        # fixed (or was a transient failure of the validation subprocess).
        self._restart_validation_failed_head = None
        # The poll loop sleeps in _wake.wait(), so without this the restart
        # would wait up to a poll interval after the human pressed the button.
        self.wake()

    def is_restart_pending(self) -> bool:
        """Return whether a requested restart is still waiting to happen.

        True from ``request_restart()`` until ``run()`` acts on it, so the web
        UI can show a banner.  Never True for the checkout watcher's own
        restart, which keeps no request state until it fires.
        """
        return self._restart_requested.is_set()

    def set_webhook_server(self, server: WebhookServer) -> None:
        """Attach a WebhookServer to be started/stopped with the daemon.

        Must be called before ``run()``.  The CLI uses this to break the
        construction-order cycle: WebhookServer needs ``orchestrator.wake``
        as its callback, but the orchestrator must exist first.
        """
        self._webhook_server = server

    def run(self) -> bool:
        """Run the poll loop until shutdown or a restart.

        Returns True when the daemon should be re-executed, False on an
        ordinary shutdown.  A restart comes from the checkout watcher, when
        the package checkout moved, or from :meth:`request_restart`, when
        another thread wrote a new config; both wait for in-flight tasks.  The
        re-exec itself lives in ``cli.main`` so this method stays testable.
        """
        self._install_signal_handlers()
        logger.info(
            "symphony-lite daemon starting (poll interval=%ds)",
            self._config.poll_interval_seconds,
        )
        self._warn_if_dir_map_exposes_config()
        if self._checkout_watcher is None:
            self._checkout_watcher = CheckoutWatcher()
        self._checkout_head_at_start = self._checkout_watcher.head
        self._recover_state()
        if self._webhook_server is not None:
            self._webhook_server.start()
            logger.info(
                "Webhook server listening on port %d at %s",
                self._webhook_server.port,
                "/webhooks/linear/",
            )
        else:
            logger.info("Webhook disabled; relying on polling only")
        restart_requested = False
        try:
            while not self._shutdown.is_set():
                self._wake.clear()
                # Check shutdown flag again after clearing the wake event.
                # A signal landing between the loop-condition check and the
                # clear/wait could otherwise still run one more tick before
                # exiting.
                if self._shutdown.is_set():
                    break
                if self._requested_restart_due() or self._checkout_restart_due():
                    restart_requested = True
                    break
                if self._shutdown.is_set():
                    # A signal landed while a restart was being checked or
                    # validated; honour it instead of running another tick.
                    break
                try:
                    with metrics.record_tick():
                        self._tick()
                except Exception:
                    logger.exception("Unhandled error during poll tick")
                self._wake.wait(timeout=self._config.poll_interval_seconds)
        finally:
            self._shutdown_handler()
        # A signal that landed during cleanup still means "exit", not
        # "restart": only report a restart if no shutdown was requested.
        return restart_requested and not self._shutdown.is_set()

    def _requested_restart_due(self) -> bool:
        """Return True when a requested restart can happen now.

        Called once per loop iteration, *before* ``_tick``, like
        :meth:`_checkout_restart_due` and under the same rule: only ``_tick``
        schedules work, so an empty ``_active_tasks`` here means nothing can
        start between this check and the shutdown handler.  A re-exec kills
        in-flight turns, so a request only defers them, never cancels them.
        """
        if not self._restart_requested.is_set():
            return False
        with self._task_lock:
            active = len(self._active_tasks)
        if active:
            if not self._restart_request_deferred_logged:
                self._restart_request_deferred_logged = True
                logger.info(
                    "Restart requested; deferred until %d active task(s) finish",
                    active,
                )
            return False
        if not self._requested_restart_checkout_ok():
            return False
        # Cleared before the loop breaks so is_restart_pending() stops
        # reporting a restart that is already under way.
        self._restart_requested.clear()
        self._restart_request_deferred_logged = False
        self._restart_validation_failed_head = None
        logger.info("Restart requested; restarting")
        return True

    def _requested_restart_checkout_ok(self) -> bool:
        """Validate a checkout that moved since startup, before restarting.

        The settings page checks the config it wrote, but if the package
        checkout itself moved under the running process (a pull, a rebase),
        the new code was never checked.  Restarting into it would replace a
        working daemon with one that may not even load its config, so the same
        validation the checkout watcher runs happens here first.

        The request stays pending on failure: nothing clears the event, so the
        banner remains and the next HEAD change tries again.  A HEAD that
        already failed is not validated every tick, because the check is a
        subprocess with a one-minute timeout; a new request clears that memo
        (see :meth:`request_restart`) so another save on the settings page
        tries the same HEAD once more.  Watcher disabled (no checkout) means
        there is nothing to validate.
        """
        watcher = self._checkout_watcher
        if watcher is None or watcher.disabled:
            return True
        current = watcher.read_head()
        if current is None:
            return True
        start = self._checkout_head_at_start
        if start is None:
            # No run() (a direct call from a test) or no HEAD at startup.
            # The watcher's baseline is the best available "at start" value.
            start = watcher.head
            self._checkout_head_at_start = start
        if current == start:
            return True
        if current == self._restart_validation_failed_head:
            return False
        if not validate_checkout(self._workspace):
            self._restart_validation_failed_head = current
            # Keep the watcher's baseline in step with its own failure policy,
            # so the same revision is not handed to _checkout_restart_due for
            # a second minute-long validation in the same loop iteration.
            watcher.head = current
            logger.error(
                "Restart requested, but the checkout changed since startup "
                "and failed validation (HEAD %s); not restarting, the request "
                "stays pending",
                current[:12],
            )
            return False
        # Validation can take up to a minute, so the HEAD may have moved
        # again; leave the request pending rather than restart into a revision
        # that was never checked.
        if watcher.read_head() != current:
            self._restart_validation_failed_head = current
            return False
        if self._shutdown.is_set():
            # A signal landed while validating; exit rather than re-exec.
            return False
        watcher.head = current
        return True

    def _checkout_restart_due(self) -> bool:
        """Return True when the checkout moved and a restart is safe.

        Called once per loop iteration, *before* ``_tick``.  Only ``_tick``
        schedules work, so an empty ``_active_tasks`` here means nothing can
        start between this check and the shutdown handler.  A failed
        validation advances the baseline to the new HEAD so it is not retried
        every tick; the next HEAD move triggers another attempt.
        """
        watcher = self._checkout_watcher
        if watcher is None or watcher.disabled:
            return False
        new_head = watcher.read_head()
        if new_head is None or new_head == watcher.head:
            return False
        with self._task_lock:
            active = len(self._active_tasks)
        if active:
            if self._restart_deferred_head != new_head:
                self._restart_deferred_head = new_head
                logger.info(
                    "Checkout changed (%s -> %s); restart deferred until %d "
                    "active task(s) finish",
                    (watcher.head or "")[:12],
                    new_head[:12],
                    active,
                )
            return False
        if not validate_checkout(self._workspace):
            watcher.head = new_head
            return False
        if self._shutdown.is_set():
            # A signal landed while validating; exit rather than re-exec.
            return False
        # Validation can take up to a minute, so HEAD may have moved again.
        # Leave the baseline untouched so the next tick validates the newer
        # HEAD instead of restarting into a revision we did not validate.
        if watcher.read_head() != new_head:
            return False
        old_head = watcher.head or ""
        watcher.head = new_head
        logger.info(
            "Checkout changed (%s -> %s); restarting",
            old_head[:12],
            new_head[:12],
        )
        return True

    # ==================================================================
    # Startup recovery
    # ==================================================================

    def _warn_if_dir_map_exposes_config(self) -> None:
        """Warn, once at startup, when a dir_map source exposes config.yaml.

        Absolute ``sandbox.dir_map`` values are shared host directories with no
        containment check, and their binds are emitted after the sandbox's hide
        block, so they punch through the workspace-root masking by design.  An
        operator who maps the workspace root or an ancestor of it (for example
        their home directory) therefore makes ``config.yaml`` — including the
        live API token — readable inside the sandbox.  That is the operator's
        call, so this only makes the footgun visible; it never blocks.

        Only absolute values are considered: relative values resolve under the
        ticket's ``mounts/`` directory with ``..`` rejected and a containment
        check, so they cannot reach the workspace root.  ``extra_rw_paths`` are
        emitted before the hide block and so cannot defeat the masking either.
        """
        workspace_real = os.path.realpath(self._workspace)
        for dest, source in self._config.sandbox.dir_map.items():
            if not os.path.isabs(source):
                continue
            source_real = os.path.realpath(source)
            if source_real != workspace_real and not workspace_real.startswith(
                source_real.rstrip(os.sep) + os.sep
            ):
                continue
            logger.warning(
                "sandbox.dir_map maps host %r onto sandbox %r, which contains "
                "the daemon workspace root: config.yaml (including the API "
                "token) will be readable inside the sandbox at %r",
                source,
                dest,
                dest,
            )

    def _recover_state(self) -> None:
        # Only bootstrapping entries are handled at startup: their workspaces
        # may be half-prepared, so the entry is dropped and the ticket is
        # picked up as a fresh one on the first tick.  Working tickets are
        # left alone — run() ticks immediately after this, and tick step 4
        # re-runs interrupted turns there, where the issue list, the QA skip,
        # and step-3 cleanup are all available.
        for ticket_state in list(self._state.tickets):
            if ticket_state.status == TicketStatus.bootstrapping:
                logger.info(
                    "Recovery: dropping bootstrapping %s", ticket_state.ticket_id
                )
                if ticket_state.metadata_comment_id:
                    # A metadata comment was already posted; edit it rather
                    # than leave it looking like a normal run.
                    try:
                        self._tracker.edit_comment(
                            ticket_state.metadata_comment_id,
                            _RESTART_NOTICE_BODY,
                            "restart",
                        )
                    except Exception:
                        logger.exception(
                            "Failed to edit metadata comment %s during recovery of %s",
                            ticket_state.metadata_comment_id,
                            ticket_state.ticket_id,
                        )
                self._state.remove(ticket_state.ticket_id)
        self._state.save()
        logger.info("Startup recovery complete")

    def _rerun_interrupted_turn(self, ticket_state: TicketState, issue: Issue) -> None:
        """Re-run a turn interrupted by a restart or pipeline-thread death.

        Called from tick step 4 for tickets stuck in ``working``.  With a
        session id and pending human comments the interrupted resume is
        re-run; without a session id the initial turn restarts (carrying any
        pending comments into the prompt); with a session id but nothing
        pending there is nothing to replay, so the ticket is parked in
        needs_input.  After ``_MAX_INTERRUPTED_TURNS`` consecutive
        interruptions the daemon gives up and parks the ticket.  The re-run
        branches do not transition the tracker themselves: both pipelines
        transition to In Progress.
        """
        tid = ticket_state.ticket_id
        if self._is_cancelled(tid):
            return

        anchor = self._tracker.delivered_reply_anchor(
            tid, ticket_state.last_seen_comment_id
        )
        if anchor is not None:
            # The turn finished and only its last state write was lost.  Make
            # that write, so the next tick reads the delivered reply alone.
            with self._state_lock:
                ticket_state.last_seen_comment_id = anchor
                ticket_state.replay_from_comment_id = None
                ticket_state.status = TicketStatus.needs_input
                ticket_state.interrupted_turns = 0
                ticket_state.updated_at = _iso_now()
                self._state.upsert(ticket_state)
                self._state.save()
            return

        if ticket_state.interrupted_turns >= _MAX_INTERRUPTED_TURNS:
            self._park_interrupted_turn(
                ticket_state,
                (
                    "**Symphony**: I re-ran the last turn "
                    f"{_MAX_INTERRUPTED_TURNS} times and it kept getting "
                    "interrupted, so I stopped. Reply to continue, or "
                    f"{self._tracker.human_trigger_description()} to stop."
                ),
            )
            return

        try:
            pending = self._fetch_pending_human_comments(
                tid, _replay_anchor(ticket_state)
            )
        except Exception:
            # A flaky fetch must not be mistaken for "nothing pending":
            # parking the ticket would advance last_seen past the
            # unconsumed human comment.  Leave the ticket working and let
            # the next tick retry.
            logger.warning(
                "Recovery: failed to fetch pending comments for %s — "
                "leaving the ticket working",
                tid,
                exc_info=True,
            )
            return

        if (
            ticket_state.session_id is not None
            and not self._session_matches_current_agent(ticket_state.agent)
        ):
            logger.info(
                "Recovery: discarding %s session for %s; configured agent is %s",
                ticket_state.agent or "opencode",
                tid,
                self._config.agent,
            )
            self._drop_stale_session(ticket_state)

        if ticket_state.session_id is not None and pending is None:
            self._park_interrupted_turn(
                ticket_state,
                (
                    "**Symphony**: Daemon restarted while I was working on "
                    "this, but I have nothing to re-run. Reply to continue, "
                    "or "
                    f"{self._tracker.human_trigger_description()} to stop."
                ),
            )
            return

        # A real re-run: count it and persist before starting, so a death
        # during the re-run itself is attributed to the interruption streak.
        with self._state_lock:
            ticket_state.interrupted_turns += 1
            ticket_state.updated_at = _iso_now()
            self._state.upsert(ticket_state)
            self._state.save()
        attempt = ticket_state.interrupted_turns

        if self._is_cancelled(tid):
            return

        if ticket_state.session_id is not None:
            self._post_comment_safe(
                tid,
                (
                    "**Symphony**: Restarted — re-running the last turn "
                    f"(attempt {attempt} of {_MAX_INTERRUPTED_TURNS}), "
                    "no reply needed."
                ),
                kind="restart",
            )
            # pending is not None here (the nothing-to-replay branch returned
            # above); replay_message being set is what makes the resume a
            # recovery re-run rather than a fresh human-input turn.
            self._resume_pipeline(
                ticket_state,
                model_for_issue(issue, self._config.models),
                replay_message=pending,
            )
        else:
            self._post_comment_safe(
                tid,
                (
                    "**Symphony**: Restarted before the first turn finished — "
                    f"starting it again (attempt {attempt} of "
                    f"{_MAX_INTERRUPTED_TURNS}), no reply needed."
                ),
                kind="restart",
            )
            self._new_ticket_pipeline(issue, pending, recovering=True)
        logger.info("Recovery: re-running interrupted turn for %s", tid)

    def _park_interrupted_turn(self, ticket_state: TicketState, message: str) -> None:
        """Post *message*, move the ticket to needs_input, and baseline comments.

        Used by the give-up and nothing-to-replay branches.  The
        ``interrupted_turns`` counter is deliberately left untouched: give-up
        does not reset it (a stale-comment replay stays capped), and the
        nothing-to-replay branch never had anything to count.
        """
        tid = ticket_state.ticket_id
        if self._is_cancelled(tid):
            return
        comment = self._post_comment_safe(
            tid, message, return_comment=True, kind="restart"
        )
        if self._is_cancelled(tid):
            return
        try:
            self._tracker.transition_to(tid, TransitionTarget.needs_input)
        except Exception:
            logger.exception(
                "Failed to transition %s to '%s' during restart recovery",
                tid,
                TransitionTarget.needs_input.value,
            )
        with self._state_lock:
            # Advance last_seen best-effort so the triggering comment is not
            # re-seen as new on the next tick (a replay would reset the
            # interruption counter and could loop forever).  When the comment
            # post fails, always try the baseline; never clobber a good value
            # with a failed baseline (None).
            advanced = False
            if comment is not None:
                ticket_state.last_seen_comment_id = comment.id
                advanced = True
            else:
                baseline = self._baseline_comment_id(tid)
                if baseline is not None:
                    ticket_state.last_seen_comment_id = baseline
                    advanced = True
            if advanced:
                # Recovery gave up on this input: the next reply must not
                # resend it through the replay anchor.
                ticket_state.replay_from_comment_id = None
            ticket_state.status = TicketStatus.needs_input
            ticket_state.updated_at = _iso_now()
            self._state.upsert(ticket_state)
            self._state.save()
        logger.info("Recovery: %s parked in needs_input", tid)

    # ==================================================================
    # Tick
    # ==================================================================

    def _tick(self) -> None:
        with self._tick_lock:
            logger.debug("Poll tick starting")
            issues = self._fetch_triggered_issues()

            # Tickets that already had a pipeline scheduled this tick.  Step 4
            # must not schedule a second pipeline for the same ticket in the
            # same tick: _schedule_task dedup only skips in-flight tasks, so a
            # fast pipeline could otherwise run twice and post two comments.
            scheduled_this_tick: set[str] = set()

            # --- Step 2: new tickets + setup-error retries ---
            for issue in issues:
                # Skip any pipeline scheduling while the ticket is in QA — the serve
                # handles it; the agent should not run concurrently.
                if self._is_in_qa(issue):
                    logger.debug(
                        "Skipping step-2 scheduling for %s: ticket is in QA state",
                        issue.id,
                    )
                    continue

                existing = self._state.get(issue.id)
                if existing is not None:
                    # Retry setup-error tickets if user commented.
                    if existing.setup_error is not None:
                        pending = self._pending_human_comments(
                            issue.id, existing.last_seen_comment_id
                        )
                        if pending is not None:
                            logger.info(
                                "User commented on setup-error %s – retrying",
                                issue.id,
                            )
                            with self._state_lock:
                                existing.setup_error = None
                                existing.updated_at = _iso_now()
                                self._state.upsert(existing)
                                self._state.save()
                            # Route to resume when the entry already has a
                            # session, otherwise start a fresh initial
                            # pipeline, carrying the pending comment into the
                            # prompt.
                            if existing.session_id:
                                self._schedule_task(
                                    issue.id,
                                    self._resume_pipeline,
                                    existing,
                                    model_for_issue(issue, self._config.models),
                                )
                            else:
                                self._schedule_task(
                                    issue.id,
                                    self._new_ticket_pipeline,
                                    issue,
                                    pending,
                                )
                            scheduled_this_tick.add(issue.id)
                    continue  # known ticket

                # Genuinely new ticket.
                self._schedule_task(issue.id, self._new_ticket_pipeline, issue)

            # --- Step 3: cleanup tickets that are no longer triggered ---
            # Build a lookup from the trigger list. Tickets that appear there
            # already meet the configured trigger condition, are in an active state,
            # and are not archived (Linear excludes archived by default), so they
            # are still triggered and we can skip the per-ticket get_issue call.
            issues_by_id = {i.id: i for i in issues}

            for ticket_state in list(self._state.tickets):
                tid = ticket_state.ticket_id

                if tid in issues_by_id:
                    continue

                # Derive the path from the identifier, not the state entry:
                # the entry may carry an empty or stale workspace_path (e.g.
                # while bootstrapping).  The dirtiness check inspects the
                # repo directory; remove() deletes the containing ticket dir.
                workspace_path = compute_workspace_path(
                    ticket_state.ticket_identifier, str(self._workspace)
                )

                try:
                    current = self._tracker.get_issue(tid)
                except TrackerNotFoundError:
                    # Ticket deletion is a deliberate act — clean up
                    # unconditionally, dirty or not.
                    logger.info("Ticket %s not found — cleaning up", tid)
                    self._cancel_ticket(tid)
                    identifier = ticket_state.ticket_identifier
                    self._state.remove(tid)
                    self._state.remove_session(tid)
                    try:
                        remove(identifier, str(self._workspace))
                    except Exception:
                        logger.exception("Failed to remove workspace for %s", tid)
                    self._state.save()
                    continue
                except TrackerError:
                    logger.exception(
                        "Tracker error fetching %s — skipping cleanup", tid
                    )
                    continue

                if self._is_still_triggered(current):
                    continue

                # Checked once per ticket, before any cancel, so every cleanup
                # path below agrees on whether a turn was actually running.
                in_flight = self._is_task_in_flight(tid)
                cancelled = False
                if current.no_project:
                    live_proc = self._live_subprocess(tid)
                    if in_flight or live_proc is not None:
                        # Stop the turn before judging the working directory: a
                        # cancel can land while the process is still writing a
                        # file, and a late write after the empty decision would
                        # be deleted unseen.  Cancellation can happen before
                        # the subprocess is registered, its wait can time out,
                        # or a worker can exit while its process is still
                        # alive.  Defer until both the task and a positively
                        # confirmed process are gone, parking with the stop
                        # notice now so a ticket returned to an active state
                        # cannot replay the interrupted turn.
                        if not self._is_cancelled(tid):
                            self._cancel_ticket(tid)
                        cancelled = True
                        if (
                            self._is_task_in_flight(tid)
                            or self._live_subprocess(tid) is not None
                        ):
                            self._park_cancelled_turn(
                                tid,
                                _stopped_turn_notice(current.state),
                                kind="cleanup",
                            )
                            continue
                        self._clear_cancelled(tid)
                    elif self._is_cancelled(tid):
                        self._clear_cancelled(tid)
                        cancelled = True

                if current.no_project:
                    # Projectless tickets have no Git checkout: protect their
                    # working directory by inspecting it directly, without
                    # following links and without counting sibling runtime
                    # files such as tmp/, attachments/ or secrets.env.
                    summary = projectless_workspace_summary(workspace_path)
                elif not os.path.isdir(workspace_path):
                    # The checkout is already gone, so there is nothing to
                    # inspect or protect; creating its tmp dir here would only
                    # delete it again below.
                    summary = None
                else:
                    try:
                        # dirty_summary runs git inside the sandbox, so it needs
                        # the same hide list and tmp dir as a turn would.
                        hide_paths = self._sandbox_hide_paths_for(
                            ticket_state.ticket_identifier, workspace_path
                        )
                        tmp_path = ensure_tmp_dir(
                            ticket_state.ticket_identifier, str(self._workspace)
                        )
                    except WorkspaceError:
                        # No safe sandbox can be built, so the checkout cannot
                        # be inspected.  Keep the state entry and the workspace
                        # and retry next tick rather than deleting a checkout
                        # whose contents we could not read.
                        logger.exception(
                            "Cannot sandbox the dirty check for %s — skipping cleanup",
                            tid,
                        )
                        continue

                    summary = dirty_summary(
                        workspace_path, hide_paths, tmp_path=tmp_path
                    )
                if summary is not None:
                    if ticket_state.cleanup_refused_state is None:
                        # First time cleanup fires on a dirty workspace: refuse.
                        # Keep the state entry (and the in-flight turn's
                        # ticket_state.status) and ask the human to decide.
                        logger.info(
                            "Ticket %s no longer triggered but workspace is dirty — "
                            "refusing cleanup",
                            tid,
                        )
                        if in_flight and not cancelled:
                            # Stop the turn before the transition so a cancelled
                            # turn cannot race the state write below.  The
                            # pipeline's AgentCancelled handler salvages the
                            # session id into the entry we keep.
                            self._cancel_ticket(tid)
                            cancelled = True
                        needs_input_name = self._tracker.transition_name_for(
                            TransitionTarget.needs_input
                        )
                        # Transition first, so the comment can report what
                        # actually happened.
                        transition_ok = True
                        try:
                            self._tracker.transition_to(
                                tid, TransitionTarget.needs_input
                            )
                        except Exception:
                            logger.exception(
                                "Failed to transition %s to '%s' during "
                                "dirty-workspace refusal",
                                tid,
                                TransitionTarget.needs_input.value,
                            )
                            transition_ok = False
                        moved_line = (
                            f"I moved the ticket back to **{needs_input_name}**."
                            if transition_ok
                            else f"I could not move the ticket back to "
                            f"**{needs_input_name}** — please move it yourself."
                        )
                        if current.no_project:
                            refusal_body = (
                                "**Workspace not clean — I did not delete it.**\n\n"
                                "This ticket's working directory is not empty:\n\n"
                                f"{summary}\n\n"
                                f"{moved_line} "
                                "Move or copy the files out, or tell me what to "
                                "do with them. "
                                "If you move the ticket out again, I will delete "
                                "the workspace."
                                + (_STOPPED_TURN_LINE if in_flight else "")
                            )
                        else:
                            refusal_body = (
                                "**Workspace not clean — I did not delete it.**\n\n"
                                "This ticket has work that only exists in its "
                                "workspace:\n\n"
                                f"{summary}\n\n"
                                f"{moved_line} "
                                "Commit and push the work, or ask me to do it. "
                                "If you move the ticket out again, I will delete "
                                "the workspace."
                                + (_STOPPED_TURN_LINE if in_flight else "")
                            )
                        comment = self._post_comment_safe(
                            tid,
                            refusal_body,
                            return_comment=True,
                            kind="cleanup",
                        )
                        # Remember which state we left the ticket in: the
                        # needs-input state if the transition worked, otherwise
                        # wherever it already was.  A later tick deletes only
                        # when the ticket has moved away from that state.
                        #
                        # A killed in-flight turn leaves the entry in
                        # working/bootstrapping, which step 4 skips, so a human
                        # reply would never resume it.  Park it at needs_input
                        # and anchor last_seen to the refusal comment so the
                        # notice does not start a turn; the old anchor goes to
                        # replay_from_comment_id so the comments that fed the
                        # cancelled turn are read by the next turn together with
                        # the human comment that resumes it.  Re-check the live
                        # entry under the lock: a pipeline may have written it
                        # since we snapshot the loop list, and get() returns the
                        # live object (never upsert a stale snapshot here).
                        with self._state_lock:
                            live_entry = self._state.get(tid)
                            if live_entry is not None:
                                live_entry.cleanup_refused_state = (
                                    needs_input_name if transition_ok else current.state
                                )
                                if in_flight and live_entry.status in (
                                    TicketStatus.working,
                                    TicketStatus.bootstrapping,
                                ):
                                    live_entry.status = TicketStatus.needs_input
                                    _remember_replay_anchor(live_entry)
                                    if comment is not None:
                                        live_entry.last_seen_comment_id = comment.id
                                    else:
                                        baseline = self._baseline_comment_id(tid)
                                        if baseline is not None:
                                            live_entry.last_seen_comment_id = baseline
                                live_entry.updated_at = _iso_now()
                                self._state.save()
                        continue
                    if current.state == ticket_state.cleanup_refused_state:
                        # The ticket is exactly where we left it after the
                        # refusal: either the human never moved it again (the
                        # trigger went away for another reason — label removed,
                        # archived), or the refusal transition itself failed and
                        # the human has not acted.  Stop tracking but keep the
                        # dirty directory, and tell the human where it is.
                        logger.info(
                            "Ticket %s no longer triggered, workspace still dirty, "
                            "still in %s — dropping state, keeping workspace",
                            tid,
                            current.state,
                        )
                        self._post_comment_safe(
                            tid,
                            (
                                "**Stopped tracking this ticket.**\n\n"
                                "It is no longer triggered, but its workspace "
                                "holds work that exists nowhere else, so I kept "
                                "the directory:\n\n"
                                f"`{workspace_path}`\n\n"
                                "Trigger the ticket again and I will pick up "
                                "that workspace where it is. Nothing deletes it "
                                "on its own."
                                + (_STOPPED_TURN_LINE if in_flight else "")
                            ),
                            kind="cleanup",
                        )
                        if not cancelled:
                            self._cancel_ticket(tid)
                        if ticket_state.session_id is not None:
                            record = SessionRecord(
                                session_id=ticket_state.session_id,
                                agent=ticket_state.agent or "opencode",
                                workspace_path=ticket_state.workspace_path,
                                last_seen_comment_id=ticket_state.last_seen_comment_id,
                                model_override=ticket_state.model_override,
                            )
                            self._state.set_session(tid, record)
                        self._state.remove(tid)
                        self._state.save()
                        continue
                    # The human moved the ticket out again — tell them what the
                    # workspace held before the full cleanup (including rmtree)
                    # deletes it.
                    self._post_comment_safe(
                        tid,
                        (
                            "**Workspace deleted.**\n\n"
                            "You moved the ticket out again, so I deleted the "
                            "workspace. It still held:\n\n"
                            f"{summary}\n\n"
                            "Those changes are gone."
                            + (_STOPPED_TURN_LINE if in_flight else "")
                        ),
                        kind="cleanup",
                    )

                logger.info(
                    "Ticket %s no longer triggered (state=%s labels=%s archived=%s) — cleaning up",
                    tid,
                    current.state,
                    current.labels,
                    current.archived_at is not None,
                )
                if not cancelled:
                    self._cancel_ticket(tid)
                if in_flight and summary is None:
                    # Step 3 normally cleans a clean workspace silently; when a
                    # turn was actually running, say why it was stopped.  A dirty
                    # workspace already got its receipt above, with the stop line
                    # appended, so it must not get a second comment here.  The
                    # trigger can go away for reasons other than a human move
                    # (label removed, archived), so name the current state
                    # rather than claiming the human moved the ticket.
                    self._post_comment_safe(
                        tid,
                        _stopped_turn_notice(current.state),
                        kind="cleanup",
                    )
                identifier = ticket_state.ticket_identifier

                # Snapshot session into persistent mapping before removing state.
                if ticket_state.session_id is not None:
                    record = SessionRecord(
                        session_id=ticket_state.session_id,
                        agent=ticket_state.agent or "opencode",
                        workspace_path=ticket_state.workspace_path,
                        last_seen_comment_id=ticket_state.last_seen_comment_id,
                        model_override=ticket_state.model_override,
                    )
                    self._state.set_session(tid, record)

                self._state.remove(tid)
                try:
                    remove(identifier, str(self._workspace))
                except Exception:
                    logger.exception("Failed to remove workspace for %s", tid)
                self._state.save()

            # --- Step 3b: QA serve reconciliation ---
            self._reconcile_serve(issues, issues_by_id)

            # --- Step 4: per-status tasks ---
            for ticket_state in self._state.tickets:
                tid = ticket_state.ticket_id
                st = ticket_state.status

                # Step 2 already scheduled a pipeline for this ticket this tick
                # (e.g. a setup-error retry): skip it so no ticket can get two
                # pipelines scheduled in one tick.
                if tid in scheduled_this_tick:
                    continue

                # _resume_pipeline handles its own early-return when there are no new
                # human comments, so QA tickets naturally fall through here — only
                # tickets with actual new human comments will get an agent turn.
                # _reconcile_serve on the next tick kills the serve when the ticket
                # leaves QA.  Recovery of a working ticket, however, is unconditional
                # (no comment gating), so untriggered and cleanup-refused tickets are
                # left alone.  A QA ticket is left alone only while its task is in
                # flight; a stale QA entry is parked in needs_input, where a human
                # comment can reach it again.

                # A human may move a ticket out of In Progress while a turn runs.
                # Step-3 cleanup only fires for untriggered tickets and
                # _reconcile_serve only handles tickets entering QA, so a move to
                # Needs Input (still an active state, so still triggered) would
                # leave the turn running.  Stop it here.
                #
                # "Task in flight" is deliberately not the signal: the daemon
                # itself leaves the ticket in Needs Input at turn start (before
                # its In Progress transition) and at turn end (after its Needs
                # Input transition).  Re-reading the issue before checking
                # process liveness avoids both.  A live process implies the
                # pipeline already ran its In Progress transition (it happens
                # first), so the fresh read shows In Progress and nothing stops;
                # a finished turn's process is dead, so liveness is false.
                # Accepted risk: if that In Progress transition failed, the next
                # tick stops the turn.
                tick_issue = issues_by_id.get(tid)
                if tick_issue is not None and not self._is_in_qa(tick_issue):
                    in_progress_name = self._tracker.transition_name_for(
                        TransitionTarget.in_progress
                    )
                    if tick_issue.state != in_progress_name:
                        with self._subprocess_lock:
                            registered = self._subprocesses.get(tid) is not None
                        if registered:
                            try:
                                refetched = self._tracker.get_issue(tid)
                            except TrackerError:
                                logger.exception(
                                    "Tracker error re-fetching %s during mid-turn "
                                    "stop check — skipping this tick",
                                    tid,
                                )
                                continue
                            if (
                                refetched.state != in_progress_name
                                and not self._is_in_qa(refetched)
                            ):
                                with self._subprocess_lock:
                                    proc = self._subprocesses.get(tid)
                                if proc is not None and proc.returncode is None:
                                    logger.info(
                                        "Ticket %s left In Progress (state=%s) "
                                        "mid-turn — stopping the running turn",
                                        tid,
                                        refetched.state,
                                    )
                                    self._cancel_ticket(tid)
                                    self._park_cancelled_turn(
                                        tid,
                                        (
                                            "**Symphony**: I stopped the running "
                                            "turn because this ticket was moved to "
                                            f"**{refetched.state}**. Reply on this "
                                            "ticket to continue."
                                        ),
                                        kind="cleanup",
                                    )
                                    continue

                if st == TicketStatus.failed and ticket_state.setup_error is not None:
                    continue
                if st == TicketStatus.working:
                    fetched = issues_by_id.get(tid)
                    if fetched is None:
                        # Not in the trigger list: step 3 handles cleanup (or a
                        # transient fetch failure resolves on the next tick).  Do
                        # not schedule a re-run for a ticket we may be dropping.
                        logger.debug(
                            "Skipping recovery for working ticket %s: not triggered",
                            tid,
                        )
                        continue
                    if ticket_state.cleanup_refused_state is not None:
                        # Step-3 cleanup was refused for a dirty workspace; leave
                        # the entry alone until the human moves the ticket.
                        logger.debug(
                            "Skipping recovery for working ticket %s: cleanup refused",
                            tid,
                        )
                        continue
                    if self._is_in_qa(fetched):
                        if self._is_task_in_flight(tid):
                            logger.debug(
                                "Skipping recovery for working QA ticket %s: task in flight",
                                tid,
                            )
                            continue

                        repaired = False
                        with self._state_lock:
                            state_entry = self._state.get(tid)
                            if (
                                state_entry is not None
                                and state_entry.status == TicketStatus.working
                            ):
                                # Without this write, the ticket stays working forever and
                                # tick step 4 never reaches the needs_input/failed resume
                                # branch for new human comments.
                                state_entry.status = TicketStatus.needs_input
                                state_entry.updated_at = _iso_now()
                                self._state.upsert(state_entry)
                                self._state.save()
                                repaired = True
                        if repaired:
                            comment = self._post_comment_safe(
                                tid,
                                _QA_RESTART_NOTICE_BODY,
                                return_comment=True,
                                kind="qa",
                            )
                            with self._state_lock:
                                # Advance last_seen past the notice so the
                                # notice does not start a turn and re-enter the
                                # work, which would kill the serve again; keep
                                # the old anchor so the next turn still reads
                                # the comments that fed the stopped turn.
                                # Re-check the entry: step-3 cleanup removes
                                # entries without holding _state_lock.
                                live_entry = self._state.get(tid)
                                if live_entry is not None:
                                    _remember_replay_anchor(live_entry)
                                    if comment is not None:
                                        live_entry.last_seen_comment_id = comment.id
                                    else:
                                        baseline = self._baseline_comment_id(tid)
                                        if baseline is not None:
                                            live_entry.last_seen_comment_id = baseline
                                    self._state.save()
                            logger.info(
                                "Repaired stale working QA ticket %s to needs_input",
                                tid,
                            )
                        else:
                            logger.debug(
                                "Skipping recovery for working QA ticket %s", tid
                            )
                        continue
                    if self._is_task_in_flight(tid):
                        # A turn is genuinely running right now (as opposed to a
                        # ticket stuck in working because a turn was interrupted):
                        # the running turn will not consume a mid-turn comment, so
                        # acknowledge it explicitly instead of discarding it in
                        # silence.  _rerun_interrupted_turn is scheduled only when
                        # no task is in flight — that path replays pending comments
                        # as its input and must not have them warned away.
                        self._warn_ignored_comments(ticket_state)
                        continue
                    self._schedule_task(
                        tid, self._rerun_interrupted_turn, ticket_state, fetched
                    )
                elif st in (TicketStatus.needs_input, TicketStatus.failed):
                    tracked_issue = issues_by_id.get(tid)
                    if ticket_state.session_id:
                        # Resolve the effective model override (issue label,
                        # else the issue's project label) from the freshly
                        # fetched issue.  When the ticket is not in the trigger
                        # list this tick there is no Issue at hand — pass None
                        # rather than making an extra tracker API call.
                        model = (
                            model_for_issue(tracked_issue, self._config.models)
                            if tracked_issue is not None
                            else None
                        )
                        self._schedule_task(
                            tid, self._resume_pipeline, ticket_state, model
                        )
                    else:
                        # No session and no setup_error (failed + setup_error is
                        # skipped above): run the full initial turn so the agent
                        # gets the ticket title/description instead of resuming
                        # an empty session.  Gate on a new human comment, the
                        # same gate _resume_pipeline applies, so a turn never
                        # starts out of nowhere.  Tickets not in the trigger
                        # list (e.g. cleanup-refused ones) are left alone.
                        if tracked_issue is not None:
                            trigger_pending = self._pending_human_comments(
                                tid, ticket_state.last_seen_comment_id
                            )
                            if trigger_pending is not None:
                                anchor = _replay_anchor(ticket_state)
                                if anchor == ticket_state.last_seen_comment_id:
                                    pending = trigger_pending
                                else:
                                    try:
                                        pending = self._fetch_pending_human_comments(
                                            tid, anchor
                                        )
                                    except Exception:
                                        logger.exception(
                                            "Failed to fetch replay comments for %s",
                                            tid,
                                        )
                                        continue
                                    if pending is None:
                                        # The replay anchor comment may have
                                        # been deleted on the tracker; fall
                                        # back to the post-notice comments
                                        # that passed the gate.
                                        pending = trigger_pending
                                if pending is not None:
                                    self._schedule_task(
                                        tid,
                                        self._new_ticket_pipeline,
                                        tracked_issue,
                                        pending,
                                    )

            self._record_state_metrics()

    def _record_state_metrics(self) -> None:
        """Sample the gauges that describe the daemon's current state.

        Called at the end of every completed tick.  A gauge set from a
        callback instead would bind one module-level metric to one
        orchestrator instance, and the default registry would then reject a
        second instance in the same process (tests construct several).  The
        cost is up to one poll interval of staleness, which the scrape
        config's interval dwarfs.
        """
        counts = {status.value: 0 for status in TicketStatus}
        for ticket_state in self._state.tickets:
            counts[ticket_state.status.value] += 1
        metrics.set_ticket_counts(counts)

        with self._task_lock:
            active = sum(
                1 for future in self._active_tasks.values() if not future.done()
            )
        metrics.active_tasks.set(active)

        with self._serve_lock:
            serving = self._active_serve is not None
        metrics.qa_serve_active.set(1 if serving else 0)

    # ==================================================================
    # QA serve reconciliation
    # ==================================================================

    def _reconcile_serve(
        self, issues: list[Issue], issues_by_id: dict[str, Issue]
    ) -> None:
        """Reconcile the active QA serve process against the current set of issues.

        Called once per tick after pipeline scheduling.  No-op when QA is
        not configured.
        """
        if not self._tracker.qa_enabled:
            return

        # Fix 5: if the active serve process has already exited (without the
        # watchdog noticing — e.g. it exited after the 10s window), post a
        # 'serve died' comment, transition the ticket back to needs_input, and
        # prune it from qa_tickets so we don't re-serve it this tick.
        # Projectless tickets have no repository and no .symphony/serve, so
        # they never take part in QA even if one reaches the QA state.
        qa_tickets = [i for i in issues if self._is_in_qa(i)]
        qa_ids = {i.id for i in qa_tickets}

        with self._serve_lock:
            av = self._active_serve
        if (
            av is not None
            and av.watchdog_done.is_set()
            and not av.intentional_kill.is_set()
            and not av.daemonised
            and av.proc.poll() is not None
        ):
            rc = av.proc.returncode
            logger.info(
                "QA serve for %s exited (rc=%s) post-watchdog — notifying",
                av.ticket_identifier,
                rc,
            )
            if not av.failure_comment_posted:
                stdout_text = bytes(av.stdout_head).decode(errors="replace")
                stderr_text = bytes(av.stderr_head).decode(errors="replace")
                body = _format_serve_died_comment(rc, stdout_text, stderr_text)
                try:
                    self._tracker.post_comment(av.ticket_id, body, "qa")
                except Exception:
                    logger.exception(
                        "Failed to post serve-died comment for %s", av.ticket_id
                    )
            try:
                self._tracker.transition_to(av.ticket_id, TransitionTarget.needs_input)
            except Exception:
                logger.exception(
                    "Failed to transition %s after serve died", av.ticket_id
                )
            # Prune from qa_tickets so we don't re-serve this tick.
            qa_tickets = [t for t in qa_tickets if t.id != av.ticket_id]
            qa_ids = {t.id for t in qa_tickets}
            # A serve that failed ends QA for its owner too: whatever it
            # started before exiting is still out there, so stop runs.
            self._end_qa(av)

        with self._serve_lock:
            active_id = self._active_serve.ticket_id if self._active_serve else None

        # 1. Kill the active serve if its owner left QA.
        if active_id is not None and active_id not in qa_ids:
            logger.info("QA serve owner %s left QA — killing serve", active_id)
            self._end_qa()

        if not qa_tickets:
            return

        # 2. Determine the winner: the ticket with the most recent updated_at.
        winner = max(qa_tickets, key=lambda i: i.updated_at)
        winner_id = winner.id

        # Re-read active_id (may have been cleared by kill above).
        with self._serve_lock:
            active_id = self._active_serve.ticket_id if self._active_serve else None

        # If the winner changed, kill the current serve so we can start a new one.
        if active_id is not None and active_id != winner_id:
            logger.info(
                "QA winner changed from %s to %s — killing old serve",
                active_id,
                winner_id,
            )
            self._end_qa()
            active_id = None

        # 3. Bump losers: Fix 3 — transition first, comment only on success.
        for loser in qa_tickets:
            if loser.id == winner_id:
                continue
            logger.info(
                "Bumping %s out of QA — %s is the winner",
                loser.identifier,
                winner.identifier,
            )
            try:
                self._tracker.transition_to(loser.id, TransitionTarget.needs_input)
            except TrackerError:
                logger.exception(
                    "Failed to transition bumped ticket %s to needs_input", loser.id
                )
                continue  # skip comment — loser still in QA, will retry next tick
            try:
                self._tracker.post_comment(
                    loser.id,
                    f"**Symphony**: Bumped out of QA — {winner.identifier} took over.",
                    "qa",
                )
            except TrackerError:
                logger.exception("Failed to post bump comment for %s", loser.id)

        # 4. Start serve for winner if not already running.
        if active_id == winner_id:
            return  # already serving the winner

        # A QA setup task is preparing this winner's workspace.  Wait for it
        # to finish: do not bail (there is no workspace yet, but one is being
        # created) and do not cancel the in-flight task.
        with self._task_lock:
            setup_in_flight = winner_id in self._qa_setup_tasks
        if setup_in_flight:
            logger.info(
                "QA workspace setup for %s is in flight — waiting",
                winner.identifier,
            )
            return

        ts = self._state.get(winner_id)
        if ts is None:
            if self._state.get_session(winner_id) is None:
                # Never worked: prepare the workspace (clone + setup) in the
                # background, then start the serve on a later tick.
                self._start_qa_setup(winner_id, winner)
            else:
                # A session snapshot means the workspace held commits that
                # only exist locally (see gnosis zqgxcm: re-cloning would serve
                # base-branch code), so keep today's refusal.
                self._bail_qa_no_workspace(winner_id, "has no state entry")
            return

        workspace_path = ts.workspace_path
        if not workspace_path:
            self._bail_qa_no_workspace(winner_id, "has empty workspace_path")
            return

        # Cancel any in-flight agent task for the winner before starting the serve.
        with self._task_lock:
            has_inflight = (
                winner_id in self._active_tasks
                and not self._active_tasks[winner_id].done()
            )
        if has_inflight:
            logger.info(
                "Cancelling in-flight task for QA winner %s before starting serve",
                winner.identifier,
            )
            self._cancel_ticket(winner_id)
            self._park_cancelled_turn(
                winner_id,
                (
                    "**Symphony**: The running turn was stopped because this ticket "
                    "entered QA. A reply on this ticket will continue the work."
                ),
                kind="qa",
            )

        logger.info(
            "Starting QA serve for %s (workspace=%s)", winner.identifier, workspace_path
        )
        try:
            # Under _qa_lock for the whole launch and the record's
            # publication: a stop that a worker thread is running for the
            # previous owner finishes before this serve starts, and none can
            # begin between the two (see _qa_lock in __init__).
            with self._qa_lock:
                # The serve-reconcile path runs without prepare(), so ensure
                # the per-ticket tmp directory exists before launching the
                # sandbox (bwrap --bind is fatal when the source dir is
                # missing).
                tmp_path = ensure_tmp_dir(winner.identifier, str(self._workspace))
                dir_map = ensure_dir_map(
                    self._config.sandbox.dir_map,
                    winner.identifier,
                    str(self._workspace),
                )
                secrets_file = ensure_secrets_file(
                    ts.repo_url,
                    winner.identifier,
                    str(self._workspace),
                    self._config.sandbox.secrets_dir,
                )
                proc = start_serve(
                    workspace_path=workspace_path,
                    hide_paths=self._sandbox_hide_paths_for(
                        winner.identifier, workspace_path
                    ),
                    extra_rw_paths=self._config.sandbox.extra_rw_paths,
                    dir_map=dir_map,
                    secrets_file=secrets_file,
                    tmp_path=tmp_path,
                )
                av = _ActiveServe(
                    ticket_id=winner_id,
                    ticket_identifier=winner.identifier,
                    proc=proc,
                    start_monotonic=time.monotonic(),
                    workspace_path=workspace_path,
                    tmp_path=tmp_path,
                    dir_map=dir_map,
                    secrets_file=secrets_file,
                )
                with self._serve_lock:
                    self._active_serve = av
        except (ServeScriptMissing, WorkspaceError, FileNotFoundError) as exc:
            logger.error("Failed to start QA serve for %s: %s", winner.identifier, exc)
            try:
                self._tracker.transition_to(winner_id, TransitionTarget.needs_input)
            except TrackerError:
                logger.exception(
                    "Failed to transition QA winner %s to needs_input after serve start failure",
                    winner_id,
                )
                return
            self._post_comment_safe(
                winner_id,
                f"**Symphony**: QA serve failed to start:\n```\n{exc}\n```",
            )
            return

        # Fix 4: start drainer threads immediately so pipes never block.
        self._start_drainers(av)

        # Spawn watchdog thread: monitors the first 10s of the serve process.
        t = threading.Thread(
            target=self._serve_watchdog,
            args=(av,),
            daemon=True,
            name=f"serve-watchdog-{winner.identifier}",
        )
        t.start()

    def _park_cancelled_turn(
        self, ticket_id: str, notice_body: str, *, kind: str
    ) -> None:
        """Park a cancelled in-flight turn so a human reply can resume it.

        A killed turn leaves its state entry in ``working``/``bootstrapping``,
        which tick step 4 skips, so without this a human reply would never
        reach it.  When the live entry is in one of those states, set it to
        ``needs_input`` and post exactly one *notice_body* comment
        (*kind* labels its footer), then anchor ``last_seen_comment_id`` to
        that notice (falling back to the newest comment via
        ``_baseline_comment_id``) so the notice itself never starts a turn.
        The old anchor is kept in ``replay_from_comment_id`` (when unset), so
        the comments that fed the cancelled turn are read by the next turn
        together with the human comment that resumes it.  Does nothing when
        the entry is missing or already in any other state.

        Shared by the QA serve reconciliation and the mid-turn
        left-In-Progress stop.  The tracker ticket's workflow state is
        deliberately left alone: the caller owns that decision.

        Lock discipline mirrors the QA path: re-read the live entry under
        ``_state_lock`` and never upsert a stale snapshot, because step-3
        cleanup removes entries without holding the lock and an upsert would
        resurrect a cleaned-up ticket.  ``get()`` returns the live object, so
        mutating it needs no upsert.
        """
        made_resumable = False
        with self._state_lock:
            state_entry = self._state.get(ticket_id)
            if state_entry is not None and state_entry.status in (
                TicketStatus.working,
                TicketStatus.bootstrapping,
            ):
                state_entry.status = TicketStatus.needs_input
                state_entry.updated_at = _iso_now()
                self._state.save()
                made_resumable = True
        if not made_resumable:
            return
        comment = self._post_comment_safe(
            ticket_id, notice_body, return_comment=True, kind=kind
        )
        with self._state_lock:
            # Advance last_seen past the notice so the notice does not start a
            # turn; keep the old anchor so the cancelled turn's comments are
            # replayed by the next one.  Re-check the entry: step-3 cleanup may
            # have removed it while the comment post was in flight, and get()
            # returns the live entry.
            live_entry = self._state.get(ticket_id)
            if live_entry is not None:
                _remember_replay_anchor(live_entry)
                if comment is not None:
                    live_entry.last_seen_comment_id = comment.id
                else:
                    baseline = self._baseline_comment_id(ticket_id)
                    if baseline is not None:
                        live_entry.last_seen_comment_id = baseline
                self._state.save()

    def _start_qa_setup(self, winner_id: str, winner: Issue) -> None:
        """Schedule workspace preparation for a never-worked QA winner.

        The in-flight check, the submit, and the ``_qa_setup_tasks`` insert all
        happen under one ``_task_lock`` acquisition.  The id is added only when
        a task was actually submitted, and before the lock is released, so the
        task's own ``finally`` can never discard before the insert (a leak) and
        a no-op submit can never leave the id behind — either would make the
        serve wait forever.
        """
        with self._task_lock:
            if not self._submit_task_locked(winner_id, self._qa_setup_pipeline, winner):
                logger.info(
                    "Not scheduling QA workspace setup for %s: a task is in flight",
                    winner.identifier,
                )
                return
            self._qa_setup_tasks.add(winner_id)
        logger.info("Scheduling QA workspace setup for %s", winner.identifier)

    def _qa_setup_pipeline(self, issue: Issue) -> None:
        """Prepare a QA winner's workspace without running an agent turn.

        Runs the shared prep helper (clone, project config, ``.symphony/setup``),
        then parks the ticket in ``needs_input`` with no session and a comment
        baseline, and posts the normal workspace metadata comment.  The tracker
        ticket is deliberately left in QA: the next tick's serve reconciliation
        finds the workspace and starts the serve.  No agent turn runs.
        """
        tid = issue.id
        logger.info("QA setup pipeline starting for %s (%s)", tid, issue.identifier)
        try:
            if issue.no_project:
                logger.info(
                    "Skipping QA setup for projectless %s (%s)", tid, issue.identifier
                )
                return
            prepared = self._prepare_workspace(issue)
            if prepared is None:
                return

            # Baseline before the metadata comment, so it becomes the anchor:
            # the comment is the bot's own and must not look like new input.
            baseline = self._baseline_comment_id(tid)
            with self._state_lock:
                live_state = self._state.get(tid)
                if live_state is None or self._is_cancelled(tid):
                    # Step-3 cleanup (or a human moving the ticket) removed the
                    # entry / cancelled the ticket while we were fetching the
                    # baseline.  Writing here would resurrect a cleaned-up
                    # ticket and its deleted workspace, so drop the work.
                    logger.info(
                        "QA setup for %s was cancelled or cleaned up during "
                        "baseline fetch — discarding",
                        tid,
                    )
                    return
                live_state.status = TicketStatus.needs_input
                live_state.session_id = None
                live_state.agent = None
                live_state.last_seen_comment_id = baseline
                live_state.replay_from_comment_id = None
                live_state.updated_at = _iso_now()
                self._state.save()

            if self._is_cancelled(tid):
                return
            self._post_comment_safe(
                tid,
                _build_metadata_comment(prepared.workspace_path),
                kind="workspace",
            )
            logger.info("QA setup pipeline complete for %s", tid)
        finally:
            with self._task_lock:
                self._qa_setup_tasks.discard(tid)

    def _bail_qa_no_workspace(self, ticket_id: str, log_reason: str) -> None:
        """Transition QA ticket to needs_input and post a comment when workspace is missing.

        Transition first (the atomic de-dup).  Only post the comment if the
        transition succeeds, to avoid comment spam when the transition is flaky.
        """
        logger.warning("QA winner %s %s — cannot start serve", ticket_id, log_reason)
        try:
            self._tracker.transition_to(ticket_id, TransitionTarget.needs_input)
        except TrackerError:
            logger.exception(
                "Failed to transition QA winner %s to needs_input (%s)",
                ticket_id,
                log_reason,
            )
            return
        self._post_comment_safe(
            ticket_id,
            f"**Symphony**: Can't start QA — no workspace exists for this ticket. "
            f"This usually happens after the ticket was moved out of an active state "
            f"(e.g. to Done), which cleans up the workspace. "
            f"Transitioning back to "
            f"`{self._tracker.transition_name_for(TransitionTarget.needs_input)}`; "
            f"re-trigger the agent to reclone, then move to QA again.",
        )

    def _serve_watchdog(self, av: _ActiveServe) -> None:
        """Watch the serve process for the first 10 seconds.

        - If it exits with rc != 0 within 10s and was NOT intentionally killed:
          post a failure comment and end QA for the record (stop included).
        - If it exits with rc == 0 within 10s: mark the serve as daemonised and keep
          _active_serve, so the ticket stays the QA owner.
        - If still alive after 10s: exit the watchdog (drainers are already running).
        - If it was killed intentionally: the record was already ended elsewhere;
          this only confirms it is gone.

        ``watchdog_done`` is set on every return, including the still-alive one.
        The post-watchdog check in ``_reconcile_serve`` skips a record whose
        watchdog has not finished, which hands this method the whole window as
        the only classifier of an exit.  Without that, a reconcile between a
        clean exit and ``daemonised = True`` below saw an exited process,
        posted "serve died", moved the ticket to Needs Input and ran
        ``.symphony/stop``, undoing what a serve such as ``docker compose
        up -d`` had just started.
        """
        try:
            self._classify_exit(av)
        finally:
            av.watchdog_done.set()

    def _classify_exit(self, av: _ActiveServe) -> None:
        """Wait out the watchdog window and act on how the serve ended."""
        try:
            av.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            # Serve is still alive after 10s — healthy.  Drainers are already
            # running (started immediately after start_serve returned).
            return

        # Process exited within 10s.
        rc = av.proc.returncode
        if rc == 0:
            logger.info(
                "QA serve for %s exited cleanly (rc=0) within 10s — keeping it as the "
                "QA owner",
                av.ticket_identifier,
            )
            # Keep the record, so the ticket stays the QA owner and the next
            # tick's reconciliation does not start the serve again.  The
            # ordinary end-of-QA paths (_end_qa, the shutdown handler) drop
            # the record as before, and run .symphony/stop there; killing a
            # process that has already exited is a no-op there.
            av.daemonised = True
            return
        elif av.intentional_kill.is_set():
            # Fix 1: we killed it ourselves — suppress the failure comment.
            logger.info(
                "QA serve for %s killed intentionally (rc=%s) — suppressing comment",
                av.ticket_identifier,
                rc,
            )
        else:
            # Brief pause to let drainers capture post-mortem output.
            time.sleep(0.2)
            stderr_text = bytes(av.stderr_head).decode(errors="replace")
            stdout_text = bytes(av.stdout_head).decode(errors="replace")
            body = _format_serve_died_comment(rc, stdout_text, stderr_text)
            logger.error(
                "QA serve for %s exited with rc=%s within 10s", av.ticket_identifier, rc
            )
            self._post_comment_safe(av.ticket_id, body, kind="qa")
            av.failure_comment_posted = True
            # Transition the ticket out of QA so the next tick doesn't respawn the serve.
            try:
                self._tracker.transition_to(av.ticket_id, TransitionTarget.needs_input)
            except TrackerError:
                logger.exception(
                    "Failed to transition %s out of QA after serve failure",
                    av.ticket_id,
                )

        # A failed serve ends QA for its owner.  _end_qa detaches this record
        # only if it is still the active one and then runs .symphony/stop;
        # the process has already exited, so nothing is signalled.
        self._end_qa(av)

    def _start_drainers(self, av: _ActiveServe) -> None:
        """Start two daemon threads that drain stdout and stderr of *av.proc*.

        Each thread reads in chunks, appending to the corresponding head buffer
        until _DRAINER_CAP bytes have been captured, then continues reading and
        discarding to prevent pipe-buffer deadlock.
        """
        for pipe_attr, buf_attr, name in (
            ("stdout", "stdout_head", "stdout"),
            ("stderr", "stderr_head", "stderr"),
        ):
            pipe = getattr(av.proc, pipe_attr)
            if pipe is None:
                continue
            buf: bytearray = getattr(av, buf_attr)
            t = threading.Thread(
                target=self._pipe_drainer,
                args=(pipe, buf),
                daemon=True,
                name=f"serve-drainer-{av.ticket_identifier}-{name}",
            )
            t.start()

    def _pipe_drainer(self, pipe: Any, buf: bytearray) -> None:
        """Read *pipe* in chunks until EOF, appending to *buf* up to _DRAINER_CAP bytes.

        Buffer reads from the watchdog and the dead-proc path in _reconcile_serve
        are intentionally lock-free.  ``bytes(bytearray)`` is atomic under the GIL,
        so readers always see a consistent snapshot; at worst they see a slightly
        truncated capture if a read races with an append.  This is an accepted
        tradeoff — the comment may show partial output, which is fine for diagnostics.
        """
        try:
            while True:
                chunk = pipe.read(4096)
                if not chunk:
                    break
                if len(buf) < _DRAINER_CAP:
                    buf.extend(chunk[: _DRAINER_CAP - len(buf)])
        except Exception:
            pass

    def _end_qa(
        self, av: _ActiveServe | None = None, *, ticket_id: str | None = None
    ) -> None:
        """End QA for one serve record: kill the serve, then run ``.symphony/stop``.

        This is the only way a serve record leaves ``_active_serve``, so it is
        the one place every end of QA goes through: the owner left QA or a
        newer ticket won, the serve failed, the ticket was cancelled or its
        checkout replaced, and daemon shutdown.  A serve that exited cleanly
        within the watchdog window is none of these and keeps its record.

        The record is selected by identity (*av*: no-op unless it is still the
        active one, so a late watcher of a serve that was already ended, or
        replaced by a newer serve of the same ticket, never ends that one) or
        by *ticket_id* (no-op unless the active serve belongs to that ticket;
        ``None`` selects whichever record is active).  Detaching the record
        and the ownership test share one ``_serve_lock`` acquisition, so a
        serve replaced between a caller's own check and this call is never
        ended twice or killed by mistake, and the stop runs exactly once per
        serve.

        ``intentional_kill`` is set before killing so the watchdog and the
        post-watchdog reconcile suppress the failure comment.  The stop then
        runs for every record, whether or not its process is still alive:
        ``docker compose up -d`` exits at once and leaves its work in
        containers that killing bwrap cannot reach.  It is synchronous, so a
        cleanup caller that removes the workspace afterwards cannot remove it
        under a running stop.  Nothing here changes the tracker state or the
        ticket's ``TicketStatus``.
        """
        with self._qa_lock:
            with self._serve_lock:
                active = self._active_serve
                if av is not None:
                    if active is not av:
                        return
                elif active is None or (
                    ticket_id is not None and active.ticket_id != ticket_id
                ):
                    return
                self._active_serve = None

            if active.proc.returncode is None:
                logger.info("Killing QA serve process for %s", active.ticket_id)
                active.intentional_kill.set()
                try:
                    active.proc.kill()
                    active.proc.wait(timeout=5)
                except Exception:
                    pass

            self._run_stop_script(active)

    def _run_stop_script(self, av: _ActiveServe) -> None:
        """Run the repo's optional ``.symphony/stop`` for an ended serve.

        Nothing happens, at debug level only, when the repo has no executable
        script.  A stop that exits non-zero, hits its time limit or cannot be
        launched gets one ``qa`` comment; the person is the only one who can
        clean up what the serve left behind, and the ticket's state is
        deliberately untouched.

        No launch failure may leave this method: ``_end_qa`` calls it after the
        record is already detached, so an escaping exception would abort the
        cleanup or the shutdown that asked for the end of QA.
        """
        if not os.path.isdir(av.workspace_path):
            logger.info(
                "Skipping .symphony/stop for %s: workspace %s no longer exists",
                av.ticket_id,
                av.workspace_path,
            )
            return
        try:
            hide_paths = self._sandbox_hide_paths_for(
                av.ticket_identifier, av.workspace_path
            )
            outcome = run_stop_script(
                workspace_path=av.workspace_path,
                hide_paths=hide_paths,
                extra_rw_paths=self._config.sandbox.extra_rw_paths,
                dir_map=av.dir_map,
                secrets_file=av.secrets_file,
                tmp_path=av.tmp_path,
            )
        except (WorkspaceError, OSError) as exc:
            # The same failures that keep any sandbox launch from starting: an
            # unlistable workspace root cannot be masked, bwrap is missing, or
            # the unsandboxed trial could not exec the script.  Commented on
            # exactly like a failed stop, because the outcome for the human is
            # the same: whatever the serve started is still out there, and
            # only they can undo it.
            logger.error("Cannot run .symphony/stop for %s: %s", av.ticket_id, exc)
            self._post_comment_safe(
                av.ticket_id,
                _format_stop_failed_comment(
                    f"could not be started: {exc}", "(no stderr)"
                ),
                kind="qa",
            )
            return
        if outcome is None:
            return
        returncode, stderr_tail = outcome
        if returncode == 0:
            return
        outcome_text = "timed out" if returncode is None else f"rc={returncode}"
        self._post_comment_safe(
            av.ticket_id,
            _format_stop_failed_comment(outcome_text, stderr_tail),
            kind="qa",
        )

    # ==================================================================
    # Task scheduling
    # ==================================================================

    def _is_task_in_flight(self, ticket_id: str) -> bool:
        """Return True if a task for *ticket_id* is currently running.

        Mirrors the ``_active_tasks`` lookup :meth:`_schedule_task` uses,
        under the same lock.  This is the only reliable signal that a turn
        is genuinely running right now: ``TicketStatus.working`` also
        covers turns interrupted by a daemon restart or a dead pipeline
        thread, and those must not warn (recovery replays pending comments
        as input).
        """
        with self._task_lock:
            existing = self._active_tasks.get(ticket_id)
            return existing is not None and not existing.done()

    def _schedule_task(self, ticket_id: str, target: Any, *args: Any) -> None:
        with self._task_lock:
            self._submit_task_locked(ticket_id, target, *args)

    def _submit_task_locked(self, ticket_id: str, target: Any, *args: Any) -> bool:
        """Submit *target* unless a task for *ticket_id* is already in flight.

        Caller must hold ``_task_lock``.  Returns whether a new task was
        submitted, so a caller that must record bookkeeping atomically with the
        submit (e.g. :meth:`_start_qa_setup`) can do so before releasing the
        lock.
        """
        existing = self._active_tasks.get(ticket_id)
        if existing is not None and not existing.done():
            return False
        with self._subprocess_lock:
            proc = self._subprocesses.get(ticket_id)
            if proc is not None and not self._process_stopped(proc):
                return False
            if proc is not None:
                self._subprocesses.pop(ticket_id, None)
            # Worker and any retained process are both gone, so this stale
            # cancellation cannot belong to a live turn.
            self._cancelled.discard(ticket_id)
        future = self._executor.submit(self._task_wrapper, ticket_id, target, *args)
        self._active_tasks[ticket_id] = future
        return True

    def _task_wrapper(self, ticket_id: str, target: Any, *args: Any) -> None:
        try:
            target(*args)
        except Exception:
            logger.exception("Task for %s failed unexpectedly", ticket_id)
        finally:
            with self._task_lock:
                # Clear the activity before releasing the task slot: a new
                # turn can only be scheduled after this pop, and its freshly
                # recorded output must not be wiped by this one finishing.
                if self._turn_activity is not None:
                    self._turn_activity.clear(ticket_id)
                self._active_tasks.pop(ticket_id, None)
                self._turn_input_marker.pop(ticket_id, None)
                delivered = ticket_id in self._delivered_replies
                self._delivered_replies.discard(ticket_id)
            with self._subprocess_lock:
                proc = self._subprocesses.get(ticket_id)
                # A worker can return while its process is still alive after a
                # failed cancel, so exit of the task is not proof the process
                # stopped.  Keep both until a poll confirms it exited.
                if proc is None or self._process_stopped(proc):
                    self._subprocesses.pop(ticket_id, None)
                    self._cancelled.discard(ticket_id)
            # Woken only now: a tick that ran while this task still held the
            # ticket could not schedule the turn for the delivered reply.
            if delivered:
                self.wake()

    def _output_callback(self, ticket_id: str) -> Callable[[], None] | None:
        """Return the turn-output callback for *ticket_id*, if there is one.

        None when no ``TurnActivity`` was supplied, so adapters skip the call
        in the Linear and GitHub deployments that run without a web UI.  The
        callback runs on the adapter's drain threads; ``record_output`` takes
        its own lock.
        """
        if self._turn_activity is None:
            return None
        # Bind the record in a local: mypy does not narrow the attribute
        # inside the closure, and the attribute is never reassigned anyway.
        activity = self._turn_activity
        return lambda: activity.record_output(ticket_id)

    def _step_callback(self, ticket_id: str) -> Callable[[AgentStep], None] | None:
        """Return the turn-step callback for *ticket_id*, if there is one.

        None when no ``TurnActivity`` was supplied, exactly as for
        :meth:`_output_callback`.  The callback runs on the adapter's stdout
        drain thread; ``record_step`` takes its own lock.
        """
        if self._turn_activity is None:
            return None
        activity = self._turn_activity
        return lambda step: activity.record_step(ticket_id, step)

    # ==================================================================
    # Cancellation (B1 + S1)
    # ==================================================================

    @staticmethod
    def _process_stopped(proc: subprocess.Popen[bytes] | None) -> bool:
        """Return True only when *proc* is positively known to have exited."""
        if proc is None:
            return True
        if proc.returncode is not None:
            return True
        try:
            result = proc.poll()
        except Exception:
            return False
        return isinstance(result, int) and not isinstance(result, bool)

    def _live_subprocess(self, ticket_id: str) -> subprocess.Popen[bytes] | None:
        """Return *ticket_id*'s process if it is still alive, pruning exited ones."""
        with self._subprocess_lock:
            proc = self._subprocesses.get(ticket_id)
            if proc is None:
                return None
            if self._process_stopped(proc):
                self._subprocesses.pop(ticket_id, None)
                return None
            return proc

    def _clear_cancelled(self, ticket_id: str) -> None:
        with self._subprocess_lock:
            self._cancelled.discard(ticket_id)

    def _cancel_ticket(self, ticket_id: str) -> None:
        with self._subprocess_lock:
            self._cancelled.add(ticket_id)
            proc = self._subprocesses.get(ticket_id)
        if proc is not None and not self._process_stopped(proc):
            logger.info("Cancelling subprocess for %s", ticket_id)
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
        if proc is not None:
            with self._subprocess_lock:
                current = self._subprocesses.get(ticket_id)
                if current is proc and self._process_stopped(current):
                    self._subprocesses.pop(ticket_id, None)

        # Also end this ticket's QA serve, if it owns it (stop included).
        self._end_qa(ticket_id=ticket_id)

    def _is_cancelled(self, ticket_id: str) -> bool:
        with self._subprocess_lock:
            return ticket_id in self._cancelled

    def _register_subprocess(
        self, ticket_id: str, proc: subprocess.Popen[bytes]
    ) -> bool:
        """Register a Popen for cancellation.  Returns False if already cancelled (S1)."""
        with self._subprocess_lock:
            existing = self._subprocesses.get(ticket_id)
            if existing is not None and self._process_stopped(existing):
                self._subprocesses.pop(ticket_id, None)
            cancelled = ticket_id in self._cancelled
            if not cancelled:
                self._subprocesses[ticket_id] = proc
                return True
            if not self._process_stopped(proc):
                # Retain the handle even if killing it fails below; cleanup
                # must confirm its exit before touching the workspace.  The
                # cancellation stays for the whole turn, not just this handle.
                self._subprocesses[ticket_id] = proc
        if not self._process_stopped(proc):
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
        with self._subprocess_lock:
            current = self._subprocesses.get(ticket_id)
            if current is proc and self._process_stopped(proc):
                self._subprocesses.pop(ticket_id, None)
        return False

    def _sandbox_hide_paths_for(
        self, identifier: str, workspace_path: str | None = None
    ) -> list[str]:
        """Return sandbox hide paths that also mask the daemon workspace root.

        The sandbox binds the whole host filesystem read-only, so the agent's
        cwd under ``<workspace_root>/<ticket>/`` would otherwise expose
        ``config.yaml`` (API tokens), ``symphony.db``, the built-in tracker's
        ``tickets/`` and every sibling ticket directory.  The workspace root
        itself is appended to the configured ``sandbox.hide_paths``;
        ``run_in_sandbox`` masks a hide path that contains the checkout's
        ticket directory with one ``tmpfs`` and binds the ticket directory
        back.  Masking the directory as a whole, rather than each of its
        entries, is what keeps a file the daemon creates or atomically
        replaces during a turn (the settings page rewriting ``config.yaml``)
        out of reach: a per-entry mask becomes readable again once the host
        replaces the file.

        *workspace_path*, when given, is the checkout actually being mounted.
        Its ticket directory is the one ``run_in_sandbox`` binds back, and it
        is also what the ``secrets_dir`` containment check below compares
        against; the current identifier may derive a different (newer)
        directory name than the existing checkout, e.g. after an
        identifier-format change.  The new-ticket pipeline has no pre-existing
        checkout yet, so it passes only *identifier*.

        Two conditions fail closed with :class:`WorkspaceError`.  A custom
        ``secrets_dir`` that is (or contains) the mounted ticket dir cannot be
        masked without wiping the ticket's checkout, and silently skipping the
        mask would expose every repo's secrets.  The root must also be
        listable, because the targets of its symbolic links are appended to the
        hide list and an incomplete mask would leave whatever those links point
        at readable.

        The list is rebuilt on every call because the root's entries change
        between turns (a ticket directory is created by the first turn, and the
        operator may add a symlink at any time).
        """
        hide_paths = list(self._config.sandbox.hide_paths)
        if workspace_path:
            mounted = os.path.realpath(workspace_path)
        else:
            mounted = os.path.realpath(
                compute_ticket_dir(identifier, str(self._workspace))
            )
        root = os.path.realpath(str(self._workspace))

        hide_paths.append(str(self._workspace))
        # A top-level entry that is a symbolic link is hidden by the root mask,
        # but its target is not: ``config.yaml`` symlinked into the operator's
        # home stays readable at the target's real path.  The per-entry mask
        # this replaced resolved each entry and so covered the target; a tmpfs
        # over the directory hides only the link, so the targets have to be
        # listed separately.  A target inside the root needs nothing, because
        # the root mask already covers it.
        try:
            entries = list(self._workspace.iterdir())
        except OSError as exc:
            raise WorkspaceError(
                f"Cannot list workspace root {self._workspace} to mask it: {exc}"
            ) from exc
        for entry in entries:
            if not entry.is_symlink():
                continue
            target = os.path.realpath(entry)
            if target == root or is_strict_ancestor(root, target):
                continue
            hide_paths.append(target)
        # A custom secrets_dir may live outside the workspace root, where the
        # root mask above cannot reach it, letting the agent read every repo's
        # secrets.  The default <workspace>/secrets is already covered by the
        # root mask, so only an explicitly configured dir is added here.  When
        # it is (or contains) the mounted ticket dir, it cannot be masked
        # without tmpfs-ing the ticket's own checkout (run_in_sandbox binds
        # that dir back out of an ancestor mask), which would break the launch
        # while leaving the secrets readable — fail closed instead of silently
        # skipping the mask.
        custom_secrets_dir = self._config.sandbox.secrets_dir
        if custom_secrets_dir:
            secrets_real = os.path.realpath(custom_secrets_dir)
            # ``realpath('/')`` is '/', so appending a separator naively would
            # produce '//' and never match; keep the root case safe.
            prefix = (
                secrets_real if secrets_real.endswith(os.sep) else secrets_real + os.sep
            )
            if mounted == secrets_real or mounted.startswith(prefix):
                raise WorkspaceError(
                    f"sandbox.secrets_dir {custom_secrets_dir!r} is (or contains) "
                    f"the ticket directory {mounted!r}; it cannot be masked without "
                    f"hiding the ticket's own checkout. Move the secrets directory "
                    f"outside the ticket dir."
                )
            hide_paths.append(
                resolve_secrets_dir(custom_secrets_dir, str(self._workspace))
            )
        return hide_paths

    # ==================================================================
    # Workspace preparation (shared by initial turns and QA setup)
    # ==================================================================

    def _prepare_workspace(
        self,
        issue: Issue,
        *,
        recovering: bool = False,
        tolerate_setup_failure: bool = False,
    ) -> _PreparedWorkspace | None:
        """Clone and configure *issue*'s workspace, returning its artifacts.

        Shared by :meth:`_new_ticket_pipeline` and :meth:`_qa_setup_pipeline`:
        resolves the repo, writes the bootstrapping state entry, clones, loads
        the project config, computes the branch, and runs ``.symphony/setup``.
        Every failure path follows the established ordering — transition the
        tracker to Needs Input first, then post the error comment, then persist
        ``setup_error`` — and returns ``None``; callers simply return.

        *tolerate_setup_failure* is set only by the new-ticket pipeline.  A
        genuine :class:`SetupFailed` (a non-zero exit or a timeout, never a
        cancel) then leaves the workspace prepared in the returned
        :class:`_PreparedWorkspace` with the error text in ``setup_failure``,
        so the first agent turn can run and fix the cause.  Every other
        workspace failure keeps the error-comment path above, and the QA setup
        pipeline leaves the flag off because it has no turn to hand the error
        to.
        """
        tid = issue.id
        setup_failure: str | None = None

        # --- Resolve repository URL ---
        if issue.no_project:
            repo_url = ""
        else:
            try:
                repo_url = self._tracker.repo_url_for(issue)
            except TrackerError as exc:
                logger.warning("Ticket %s has no resolvable repo: %s", tid, exc)
                self._transition_failed_to_needs_input(tid)
                err_comment = self._post_comment_safe(
                    tid,
                    f"**Symphony error**: {exc}",
                    return_comment=True,
                )
                self._save_setup_error(tid, issue, "no_repo", err_comment)
                return None

        if self._is_cancelled(tid):
            return None

        # --- Save bootstrapping state EARLY (B2) ---
        # Branch is computed after loading project config; use "" as placeholder.
        # Preserve the previous last_seen_comment_id: this pipeline also runs on
        # the retry route (failed-no-session after a user comment).  Wiping it
        # here would make the next _pending_human_comments call return the whole
        # comment history again and re-run the initial pipeline every tick.
        previous_state = self._state.get(tid)
        ticket_state = TicketState(
            ticket_id=tid,
            ticket_identifier=issue.identifier,
            project_id=issue.project.id if issue.project else None,
            repo_url=repo_url,
            no_project=issue.no_project,
            workspace_path="",  # not yet known
            branch="",  # will be updated after loading project config
            last_seen_comment_id=(
                previous_state.last_seen_comment_id if previous_state else None
            ),
            # Keep a stopped turn's replay anchor across the fresh entry too:
            # a second stop before this pipeline's turn finishes must still
            # replay from the oldest anchor, not from the first stop notice.
            replay_from_comment_id=(
                previous_state.replay_from_comment_id if previous_state else None
            ),
            # Carry the previous override across the fresh entry so a failure
            # before the config is read (a clone error on a retry) does not
            # silently fall back to the global timeout on the next resume.
            # The read below overwrites it with the file's current value.
            turn_timeout_seconds=(
                previous_state.turn_timeout_seconds if previous_state else None
            ),
            # This fresh state would wipe the interruption streak; carry it
            # over when the pipeline is a recovery re-run, else start clean.
            interrupted_turns=(
                previous_state.interrupted_turns
                if previous_state is not None and recovering
                else 0
            ),
            status=TicketStatus.bootstrapping,
        )
        with self._state_lock:
            self._state.upsert(ticket_state)
            self._state.save()

        if self._is_cancelled(tid):
            return None

        # A clean checkout is deleted and cloned again below, so a QA serve
        # still running in it would lose the files under it.  If such a serve
        # then exited by itself the next reconcile would report "serve died"
        # and move the ticket to Needs Input, and the leave-In-Progress stop
        # would kill this turn.  Killing it intentionally is silent, and the
        # next tick does the same anyway because this turn takes the ticket out
        # of QA.  The ownership test and the detach share one lock acquisition
        # inside _end_qa, so another ticket's newer serve is safe.
        self._end_qa(ticket_id=tid)

        if issue.no_project:
            try:
                tmp_path = ensure_tmp_dir(issue.identifier, str(self._workspace))
                workspace_path = ensure_projectless_workspace(
                    ticket_identifier=issue.identifier,
                    workspace_root=str(self._workspace),
                )
                dir_map = ensure_dir_map(
                    self._config.sandbox.dir_map,
                    issue.identifier,
                    str(self._workspace),
                )
            except (WorkspaceError, OSError) as exc:
                logger.error(
                    "Projectless workspace preparation failed for %s: %s", tid, exc
                )
                self._transition_failed_to_needs_input(tid)
                err_comment = self._post_comment_safe(
                    tid,
                    f"**Symphony error**: Workspace preparation failed:\n```\n{exc}\n```",
                    return_comment=True,
                )
                self._save_setup_error(tid, issue, str(exc), err_comment)
                return None
            if self._is_cancelled(tid):
                return None
            ticket_state.workspace_path = workspace_path
            ticket_state.branch = ""
            ticket_state.turn_timeout_seconds = None
            with self._state_lock:
                self._state.upsert(ticket_state)
                self._state.save()
            return _PreparedWorkspace(
                repo_url=repo_url,
                workspace_path=workspace_path,
                ticket_state=ticket_state,
                tmp_path=tmp_path,
                dir_map=dir_map,
                secrets_file=None,
                setup_failure=None,
            )

        # --- Clone workspace ---
        try:
            # The tmp dir and hide list are needed by clone_workspace's
            # existing-checkout branch, which inspects the checkout with git
            # inside the sandbox.  Creating the tmp dir first also creates the
            # workspace root, which the mask helper has to list.
            tmp_path = ensure_tmp_dir(issue.identifier, str(self._workspace))
            clone_hide_paths = self._sandbox_hide_paths_for(issue.identifier)
            workspace_path = clone_workspace(
                ticket_identifier=issue.identifier,
                repo_url=repo_url,
                workspace_root=str(self._workspace),
                sandbox_hide_paths=clone_hide_paths,
                tmp_path=tmp_path,
            )
        except (WorkspaceError, FileNotFoundError) as exc:
            logger.error("Workspace clone failed for %s: %s", tid, exc)
            self._transition_failed_to_needs_input(tid)
            err_comment = self._post_comment_safe(
                tid,
                f"**Symphony error**: Workspace clone failed:\n```\n{exc}\n```",
                return_comment=True,
            )
            self._save_setup_error(tid, issue, str(exc), err_comment)
            return None

        # B2: check cancellation after clone returns.
        if self._is_cancelled(tid):
            return None

        ticket_state.workspace_path = workspace_path
        with self._state_lock:
            self._state.upsert(ticket_state)
            self._state.save()

        # --- Load per-project config ---
        try:
            project_config = load_project_config(workspace_path)
        except ProjectConfigError as exc:
            logger.error("Project config invalid for %s: %s", tid, exc)
            self._transition_failed_to_needs_input(tid)
            err_comment = self._post_comment_safe(
                tid,
                f"**Symphony error**: Invalid project config:\n```\n{exc}\n```",
                return_comment=True,
            )
            self._save_setup_error(tid, issue, "project_config_invalid", err_comment)
            return None

        # Store the override rather than the effective value, so a later change
        # to the global setting still reaches tickets that set none.
        ticket_state.turn_timeout_seconds = project_config.turn_timeout_seconds

        # Compute effective auto_branch from project config, falling back to global.
        effective_auto_branch = (
            project_config.auto_branch
            if project_config.auto_branch is not None
            else self._config.auto_branch
        )

        # Compute branch name from effective auto_branch and update state.
        if effective_auto_branch:
            branch = issue.branch_name or f"symphony/{issue.identifier.lower()}"
        else:
            branch = ""
        ticket_state.branch = branch
        with self._state_lock:
            self._state.upsert(ticket_state)
            self._state.save()

        # --- Finalize workspace (B2: pass on_subprocess for setup script) ---
        try:
            dir_map = ensure_dir_map(
                self._config.sandbox.dir_map, issue.identifier, str(self._workspace)
            )
            secrets_file = ensure_secrets_file(
                repo_url,
                issue.identifier,
                str(self._workspace),
                self._config.sandbox.secrets_dir,
            )
            finalize_workspace(
                workspace_path=workspace_path,
                ticket_identifier=issue.identifier,
                branch_name=issue.branch_name,
                # Recompute rather than reuse the clone-time list: a clone can
                # take minutes, and a sibling ticket directory created meanwhile
                # must still be masked for the setup run.
                sandbox_hide_paths=self._sandbox_hide_paths_for(issue.identifier),
                on_subprocess=lambda proc: (self._register_subprocess(tid, proc), None)[
                    1
                ],
                sandbox_extra_rw_paths=self._config.sandbox.extra_rw_paths,
                sandbox_dir_map=dir_map,
                sandbox_secrets_file=secrets_file,
                auto_branch=effective_auto_branch,
                tmp_path=tmp_path,
            )
        except (WorkspaceError, FileNotFoundError) as exc:
            if self._is_cancelled(tid):
                # The .symphony/setup subprocess was killed by a cancel (the QA
                # path, step-3 cleanup, or the mid-turn left-In-Progress stop),
                # so run_setup raised SetupFailed.  That is not a genuine
                # failure: the cancelling path owns the state (it already parked
                # the entry and posted its own notice), and reporting here would
                # clobber the parked entry with failed + a sticky setup_error and
                # post a duplicate error comment.  Return quietly, exactly like
                # the other post-cancel checks in this method.
                logger.info(
                    "Workspace finalization cancelled for %s — not reporting: %s",
                    tid,
                    exc,
                )
                return None
            if tolerate_setup_failure and isinstance(exc, SetupFailed):
                # The checkout, dir_map and secrets file are all prepared;
                # only .symphony/setup failed.  A new ticket still gets its
                # turn, with the error in the prompt, so an agent can repair a
                # broken setup script instead of the ticket dying before it
                # ever runs.
                logger.warning(
                    "Workspace setup failed for %s, handing it to the agent: %s",
                    tid,
                    exc,
                )
                setup_failure = _tidy_setup_failure(str(exc))
            else:
                logger.error("Workspace finalization failed for %s: %s", tid, exc)
                self._transition_failed_to_needs_input(tid)
                err_comment = self._post_comment_safe(
                    tid,
                    f"**Symphony error**: Workspace preparation failed:\n```\n{exc}\n```",
                    return_comment=True,
                )
                self._save_setup_error(tid, issue, str(exc), err_comment)
                return None

        # B2: check cancellation after finalize returns.
        if self._is_cancelled(tid):
            return None

        return _PreparedWorkspace(
            repo_url=repo_url,
            workspace_path=workspace_path,
            ticket_state=ticket_state,
            tmp_path=tmp_path,
            dir_map=dir_map,
            secrets_file=secrets_file,
            setup_failure=setup_failure,
        )

    # ==================================================================
    # New-ticket pipeline
    # ==================================================================

    def _with_question_format_note(self, text: str) -> str:
        """Append the tracker's question-format note as the message's last text.

        The note is re-sent on every turn on purpose: sessions are long and
        compaction can drop a one-time instruction, and in-flight tickets
        pick it up on their next turn.
        """
        note = self._tracker.question_format_note
        if note is None:
            return text
        return f"{text}\n\n{note}"

    def _with_reply_files_note(
        self, text: str, tmp_path: str, *, no_project: bool = False
    ) -> tuple[str, ReplyFiles | None]:
        """Append the tracker's reply-attachment note and build its collector.

        Returns the message and the :class:`ReplyFiles` to pass to
        ``post_comment``, or ``None`` when the tracker has no reply attachments
        (Linear and GitHub).  Deciding both here is what guarantees the
        orchestrator never hands those backends a collector, so their prompt
        and their comment stay byte-identical.  The daemon never creates the
        outbox: the agent is told to create it, so a stale path being a regular
        file or symlink cannot fail the turn.  The note goes before the
        question-format note, which stays the message's last text.
        """
        host_outbox_dir = os.path.join(tmp_path, _OUTBOX_DIR_NAME)
        link_prefix = _reply_files_path(host_outbox_dir)
        note = self._tracker.reply_files_note(link_prefix)
        if note is None:
            return text, None
        if no_project:
            note = _PROJECTLESS_REPLY_FILES_NOTE.format(outbox=link_prefix)
        return (
            f"{text}\n\n{note}",
            ReplyFiles(host_dir=host_outbox_dir, link_prefix=link_prefix),
        )

    def _new_ticket_pipeline(
        self,
        issue: Issue,
        extra_context: str | None = None,
        *,
        recovering: bool = False,
    ) -> None:
        """Run a full initial turn for *issue*.

        *extra_context* is optional pre-formatted text (e.g. pending human
        comments that triggered a rerun) appended to the initial prompt.
        *recovering* marks a re-run of an interrupted first turn: the
        ``interrupted_turns`` streak is carried over instead of starting
        fresh.
        """
        tid = issue.id
        logger.info("New ticket pipeline starting for %s (%s)", tid, issue.identifier)
        if self._is_cancelled(tid):
            return

        # --- Transition Linear to In Progress ---
        # Before workspace preparation on purpose: clone + .symphony/setup can
        # take minutes and the human should see the ticket move out of its
        # starting state (usually Needs Input) immediately.  Errors are
        # swallowed and logged so a tracker hiccup does not abort the turn;
        # every failure path below still parks the ticket in Needs Input.
        try:
            self._transition_with_retry(tid, TransitionTarget.in_progress)
        except Exception:
            logger.exception(
                "Failed to transition %s to '%s'",
                tid,
                TransitionTarget.in_progress.value,
            )
        turn = self._tracker.current_turn(tid)

        if self._is_cancelled(tid):
            return

        # Model override for the primary agent, resolved from the freshly
        # fetched issue: a ``Model:`` label on the issue itself, else one on
        # its project as a project-wide default.  Nothing is persisted:
        # changing or removing either label takes effect on the next turn.
        model = model_for_issue(issue, self._config.models)
        # *model* stays the override, the only thing the comment footer may
        # name.  The harness gets its own name because a resume can send the
        # learned default instead.
        harness_model = model

        prepared = self._prepare_workspace(
            issue, recovering=recovering, tolerate_setup_failure=True
        )
        if prepared is None:
            return

        repo_url = prepared.repo_url
        workspace_path = prepared.workspace_path
        ticket_state = prepared.ticket_state
        tmp_path = prepared.tmp_path
        dir_map = prepared.dir_map
        secrets_file = prepared.secrets_file

        # Posted here, before the rehydrate branch, because that branch returns
        # without taking a turn: it has no prompt to carry the error, so the
        # comment is the only place the human would learn about the failure.
        if prepared.setup_failure is not None:
            self._post_comment_safe(
                tid,
                _build_setup_failure_notice(prepared.setup_failure),
                kind="setup",
            )
            # A QA move during that post cancels the ticket and parks the entry
            # itself; letting the run continue here would hit the rehydrate
            # branch and overwrite the parked state.
            if self._is_cancelled(tid):
                return

        # --- Rehydrate from session snapshot (if any) ---
        # This runs *before* the metadata comment is posted.  A restore returns
        # without ever taking a turn, so posting the placeholder ("session:
        # _pending_") first would leave it stranded — nothing would edit it at
        # the end of a turn.  A restore instead posts one standalone
        # "Restored" comment carrying the workspace path and session id.
        #
        # A snapshot is only resumable when it was created by the configured
        # agent against the checkout we are about to mount: session ids are
        # keyed by both.  Any mismatch is treated like a stale agent session
        # and discarded, starting fresh rather than attempting a doomed resume.
        session_record = self._state.get_session(tid)
        if session_record is not None and (
            not self._session_matches_current_agent(session_record.agent)
            or not self._session_matches_current_workspace(
                session_record.workspace_path, workspace_path
            )
        ):
            logger.info(
                "Discarding session snapshot for %s; recorded agent/workspace "
                "(%s, %s) does not match configured agent/workspace (%s, %s)",
                tid,
                session_record.agent or "opencode",
                session_record.workspace_path,
                self._config.agent,
                workspace_path,
            )
            self._drop_stale_session(ticket_state)
            session_record = None
        if session_record is not None:
            logger.info(
                "Rehydrating session for %s from persistent snapshot (session=%s)",
                tid,
                session_record.session_id,
            )
            ticket_state.session_id = session_record.session_id
            ticket_state.agent = self._config.agent
            ticket_state.last_seen_comment_id = session_record.last_seen_comment_id
            ticket_state.replay_from_comment_id = None
            # The snapshot may predate a fresh session: a restored one is still
            # pinned by whatever override its recorded turn carried, so the mark
            # must come back with it or the next Default resume sends nothing.
            ticket_state.model_override = session_record.model_override
            ticket_state.status = TicketStatus.needs_input
            ticket_state.updated_at = _iso_now()
            with self._state_lock:
                self._state.upsert(ticket_state)
                self._state.save()

            # If the human already commented while the ticket was untriggered,
            # don't bounce the tracker back to needs_input: the next tick's
            # _resume_pipeline picks up the pending comment (state stays
            # needs_input, so step 4 schedules it) and transitions the tracker
            # to in_progress itself.  _pending_human_comments swallows tracker
            # failures, so an error falls through to the needs_input path.
            pending = (
                self._pending_human_comments(tid, session_record.last_seen_comment_id)
                is not None
            )
            if not pending:
                # Transition the tracker to needs_input.
                try:
                    self._tracker.transition_to(tid, TransitionTarget.needs_input)
                except Exception:
                    logger.exception(
                        "Failed to transition %s to '%s' during rehydrate",
                        tid,
                        TransitionTarget.needs_input.value,
                    )

            self._post_comment_safe(
                tid,
                _build_restored_comment(
                    workspace_path, session_record.session_id, pending=pending
                ),
                kind="workspace",
            )
            logger.info("New ticket pipeline rehydrated for %s", tid)
            return

        # --- Post metadata comment ---
        meta_comment: Comment | None = None
        meta_body = _build_metadata_comment(workspace_path)
        try:
            meta_comment = self._tracker.post_comment(tid, meta_body, "workspace")
            ticket_state.metadata_comment_id = meta_comment.id
            with self._state_lock:
                self._state.upsert(ticket_state)
                self._state.save()
        except Exception:
            logger.exception("Failed to post metadata comment for %s", tid)

        if self._is_cancelled(tid):
            return

        # --- Fetch description + build prompt ---
        try:
            full_issue = self._tracker.get_issue(tid)
            description = full_issue.description
        except TrackerError:
            logger.exception("Failed to fetch issue %s for description", tid)
            description = None

        # --- Process attachments ---
        # ensure_attachments_dir applies the path-containment security check
        # before creating the directory.
        host_attachments_dir = ensure_attachments_dir(
            ticket_state.ticket_identifier, str(self._workspace)
        )
        dir_map = ensure_dir_map(
            self._config.sandbox.dir_map,
            ticket_state.ticket_identifier,
            str(self._workspace),
        )
        if issue.no_project:
            secrets_file = None
        else:
            try:
                secrets_file = ensure_secrets_file(
                    repo_url,
                    ticket_state.ticket_identifier,
                    str(self._workspace),
                    self._config.sandbox.secrets_dir,
                )
            except (WorkspaceError, FileNotFoundError) as exc:
                logger.error("Secrets preparation failed for %s: %s", tid, exc)
                self._transition_failed_to_needs_input(tid)
                err_comment = self._post_comment_safe(
                    tid,
                    f"**Symphony error**: Workspace preparation failed:\n```\n{exc}\n```",
                    return_comment=True,
                )
                self._save_setup_error(tid, issue, str(exc), err_comment)
                return
        try:
            result = process_attachments(
                description or "",
                tracker=self._tracker,
                host_attachments_dir=host_attachments_dir,
                sandbox_mount=_attachment_mount(host_attachments_dir),
                existing_count=ticket_state.attachment_count,
            )
        except Exception:
            logger.exception("Attachment processing failed for %s", tid)
            result = None

        if result is None:
            # Plumbing failure — proceed with original description and no files.
            files: list[str] = []
            rewritten_description = description
        else:
            rewritten_description = result.rewritten_body
            files = result.file_paths

            if result.skipped:
                skipped_lines = "\n".join(
                    f"- {url}: {reason}" for url, reason in result.skipped
                )
                self._post_comment_safe(
                    tid,
                    f"**Symphony**: skipped attachments\n\n{skipped_lines}",
                    kind="attachments",
                )

            # Bump attachment_count to the next available index, ensuring
            # indices consumed by skipped downloads are never reused.
            ticket_state.attachment_count = max(
                ticket_state.attachment_count, result.next_index
            )
            with self._state_lock:
                self._state.upsert(ticket_state)
                self._state.save()

        prompt = _build_initial_prompt(
            issue.title, rewritten_description, self._config.agent
        )
        if prepared.setup_failure is not None:
            prompt += (
                f"\n\n---\n\n{_build_setup_failure_section(prepared.setup_failure)}"
            )
        if issue.no_project:
            prompt = _with_projectless_workspace_note(prompt)
        # NOTE: extra_context (pending human comments) is appended as plain
        # text.  Attachment processing above only ran against the ticket
        # description, so any attachments in the continuation comments are
        # not downloaded or passed to run_initial here.  Accepted limitation.
        if extra_context:
            prompt += f"\n\n---\n\n{extra_context}"
        if self._tracker.qa_enabled and not issue.no_project:
            prompt += f"\n\n{QA_SCRIPTS_NOTE}"

        prompt, reply_files = self._with_reply_files_note(
            _with_secrets_note(prompt, secrets_file),
            tmp_path,
            no_project=issue.no_project,
        )
        prompt = self._with_question_format_note(prompt)

        if self._is_cancelled(tid):
            return

        # --- Run agent (B3: pass hide_paths) ---
        ticket_state.status = TicketStatus.working
        # An initial turn starts a new session, so an override pins that
        # session from now on and no override leaves it following the agent's
        # own configuration.  The mark is persisted before the harness starts
        # because a turn killed early may already have stored the model.
        ticket_state.model_override = model is not None
        # Persisted before the harness starts, so a turn killed or interrupted
        # before it returns leaves the mark set for the next resume.
        ticket_state.previous_turn_unfinished = True
        # Agent takes a turn — re-arm the dirty-workspace guard.
        ticket_state.cleanup_refused_state = None
        if not recovering:
            # A turn started from genuinely new input ends any interruption
            # streak.
            ticket_state.interrupted_turns = 0
        with self._state_lock:
            self._state.upsert(ticket_state)
            self._state.save()

        # The turn's input is now fixed: record the newest comment id so
        # _warn_ignored_comments only flags comments arriving after this
        # point, never the comments this turn is consuming.  A failed
        # baseline fetch (None) is accepted imprecision: the turn then warns
        # about pre-existing comments once, and the marker advances past
        # them on that warning.
        marker = self._baseline_comment_id(tid)
        with self._task_lock:
            self._turn_input_marker[tid] = marker

        # Compute effective turn timeout from the stored per-project override,
        # falling back to the global setting.
        effective_turn_timeout = (
            ticket_state.turn_timeout_seconds or self._config.turn_timeout_seconds
        )

        # The adapter reports the model at most once, after a successful turn.
        # The list is the local that carries it to the learning step below and
        # keeps it available at the final post, which stores it with the reply.
        # Claude Code can finish a turn on a different model than the one it
        # resolved from its configuration; the reply still names the model that
        # really ran, but such a turn must not teach the daemon-wide default.
        reported_models: list[str] = []
        model_fell_back = False

        def record_model(model: str, *, fell_back: bool = False) -> None:
            nonlocal model_fell_back
            model_fell_back = model_fell_back or fell_back
            reported_models.append(model)

        try:
            agent_run_initial, _ = _agent_callables(self._config.agent)
            # Computed before record_turn so a WorkspaceError from the hide
            # list is not counted as a failed turn; the agent call is the only
            # thing the metric covers.
            hide_paths = self._sandbox_hide_paths_for(issue.identifier)
            on_output = self._output_callback(tid)
            on_step = self._step_callback(tid)
            with metrics.record_turn(self._config.agent, "initial"):
                session_id, final_message, _context_tokens = agent_run_initial(
                    workspace_path=workspace_path,
                    prompt=prompt,
                    timeout_seconds=effective_turn_timeout,
                    idle_timeout_seconds=self._config.turn_idle_timeout_seconds,
                    on_subprocess=lambda proc: (
                        self._register_subprocess(tid, proc),
                        None,
                    )[1],
                    # Only agent turns count; .symphony/setup and the QA serve
                    # run outside the adapter and never report output.
                    on_output=on_output,
                    on_step=on_step,
                    on_model=record_model,
                    hide_paths=hide_paths,
                    extra_rw_paths=self._config.sandbox.extra_rw_paths,
                    attachments_path=host_attachments_dir,
                    dir_map=dir_map,
                    secrets_file=secrets_file,
                    tmp_path=tmp_path,
                    files=files,
                    model=harness_model,
                )
        except AgentTimeout as exc:
            logger.error("Agent turn timed out for %s", tid)
            body = f"**Symphony error**: The AI turn timed out ({exc.reason})."
            if exc.partial_message:
                body += (
                    f"\n\nPartial output before the timeout:\n\n---\n\n"
                    f"{exc.partial_message}"
                )
            self._transition_failed_to_needs_input(tid)
            err_comment = self._post_comment_safe(
                tid,
                body,
                return_comment=True,
            )
            stopped = False
            with self._state_lock:
                live_entry = self._state.get(tid)
                if live_entry is None:
                    return
                # A stop that parked the ticket while the error comment was
                # being posted kept its status, anchor and replay anchor; this
                # late write must change none of them.
                stopped = self._turn_write_stopped(tid, live_entry)
                if not stopped:
                    live_entry.status = TicketStatus.failed
                    live_entry.updated_at = _iso_now()
                    if err_comment is not None:
                        live_entry.last_seen_comment_id = err_comment.id  # B1
                    live_entry.replay_from_comment_id = None
                    live_entry.session_id = exc.session_id  # salvaged session, if any
                    live_entry.agent = (
                        self._config.agent if exc.session_id is not None else None
                    )
                    self._state.save()
            if stopped:
                # A stopped timeout still keeps its parsed session so the next
                # human reply resumes it instead of starting over.
                self._salvage_cancelled_session(tid, exc.session_id)
            return
        except AgentCancelled as exc:
            logger.info("Agent turn cancelled for %s", tid)
            self._salvage_cancelled_session(tid, exc.session_id)
            return
        except AgentError as exc:
            logger.error("Agent failed for %s: %s", tid, exc)
            self._transition_failed_to_needs_input(tid)
            err_comment = self._post_comment_safe(
                tid,
                f"**Symphony error**: The AI turn failed:\n```\n{exc}\n```",
                return_comment=True,
            )
            with self._state_lock:
                live_entry = self._state.get(tid)
                if live_entry is None:
                    return
                # A stop that parked the ticket while the error comment was
                # being posted kept its status, anchor, replay anchor and
                # session; this late write must change none of them.
                if self._turn_write_stopped(tid, live_entry):
                    return
                live_entry.status = TicketStatus.failed
                live_entry.updated_at = _iso_now()
                if err_comment is not None:
                    live_entry.last_seen_comment_id = err_comment.id  # B1
                live_entry.replay_from_comment_id = None
                live_entry.session_id = None  # ensure no-session path on retry
                live_entry.agent = None
                self._state.save()
            return

        self._clear_previous_turn_unfinished(tid)

        if self._is_cancelled(tid):
            # The harness finished the turn, but the ticket was cancelled while
            # it ran and the session id has not reached the ticket state yet.
            # Keep it, so the next human reply resumes this session instead of
            # starting over; the model lookup makes this window much longer
            # than it used to be.
            self._salvage_cancelled_session(tid, session_id)
            return

        # Learn only from a new session that ran with no override: it followed
        # the agent's own configuration, so the model it reports is that
        # default.  Resumes are excluded because one can report the previous
        # override instead, which would teach the wrong model.  A cancelled
        # turn learns nothing, even though its harness finished, and a turn
        # whose harness fell back to another model reports the fallback rather
        # than the configured default.  The cancel is re-checked inside the
        # lock because a cancel landing after the check above would otherwise
        # still be stored; the post-check below then salvages the session.
        if model is None and reported_models and not model_fell_back:
            with self._state_lock:
                if self._is_cancelled(tid):
                    logger.info(
                        "Ticket %s was cancelled before the learned default "
                        "was stored — not learning from this turn",
                        tid,
                    )
                else:
                    self._state.set_learned_default(
                        model=reported_models[0], agent=self._config.agent
                    )

        # Fix 2: guard before edit_comment — a cancelled agent must not write to Linear.
        if self._is_cancelled(tid):
            logger.info("Ticket %s cancelled before metadata edit — skipping", tid)
            # A cancel can also land between the check above and this one,
            # while the learned default is saved, and the session id is still
            # not on the ticket state at this point.
            self._salvage_cancelled_session(tid, session_id)
            return

        # --- Edit metadata comment ---
        if meta_comment is not None:
            try:
                final_meta = _build_metadata_comment_final(workspace_path, session_id)
                self._tracker.edit_comment(meta_comment.id, final_meta, "workspace")
            except Exception:
                logger.exception("Failed to edit metadata comment for %s", tid)

        with self._state_lock:
            live_entry = self._state.get(tid)
            if live_entry is None:
                logger.info(
                    "Ticket %s was removed before its session write — skipping", tid
                )
                return
            live_entry.session_id = session_id
            live_entry.agent = self._config.agent
            self._state.save()

        # Fix 2: guard before _post_final_message.
        if self._is_cancelled(tid):
            logger.info("Ticket %s cancelled before final message — skipping", tid)
            return

        # --- Post final message ---
        last_comment = self._post_final_message(
            tid,
            final_message,
            _context_tokens,
            model,
            used_model=reported_models[0] if reported_models else None,
            reply_files=reply_files,
        )
        if last_comment is None:
            return  # state saved as failed inside _post_final_message

        # Guard: if cancelled between final message and transition (e.g. ticket moved
        # to QA state by a human), do not clobber the QA state with needs_input.
        if self._is_cancelled(tid):
            logger.info("Ticket %s cancelled before final transition — skipping", tid)
            return

        # --- Transition to Needs Input ---
        transition_ok = True
        try:
            self._finish_turn(tid, turn)
        except Exception:
            logger.exception(
                "Failed to transition %s to '%s'",
                tid,
                TransitionTarget.needs_input.value,
            )
            transition_ok = False

        if not transition_ok and self._is_cancelled(tid):
            # Cancelled while the transition was retrying (e.g. a human moved
            # the ticket to QA and the serve reconcile cancelled the turn):
            # that path has already recorded the intended state, so leave it
            # alone rather than overwrite it with a failed/reverted status.
            logger.info(
                "Ticket %s cancelled during '%s' transition — leaving state unchanged",
                tid,
                TransitionTarget.needs_input.value,
            )
            return

        with self._state_lock:
            live_entry = self._state.get(tid)
            if live_entry is None:
                logger.info(
                    "Ticket %s was removed before its final state write — skipping",
                    tid,
                )
                return
            if self._turn_write_stopped(tid, live_entry):
                logger.info(
                    "Ticket %s was stopped before its final state write — leaving state unchanged",
                    tid,
                )
                return
            live_entry.status = (
                TicketStatus.needs_input if transition_ok else TicketStatus.failed
            )
            live_entry.last_seen_comment_id = last_comment.id
            live_entry.replay_from_comment_id = None
            live_entry.updated_at = _iso_now()
            self._state.save()

        logger.info("New ticket pipeline complete for %s", tid)

    # ==================================================================
    # Resume pipeline
    # ==================================================================

    def _resume_pipeline(
        self,
        ticket_state: TicketState,
        model: str | None = None,
        *,
        replay_message: str | None = None,
    ) -> None:
        """Resume an existing agent session with new human comments.

        *model* is the per-issue model override for the primary agent,
        resolved by the caller from the freshly fetched issue's labels
        (``None`` when no override applies); it is passed through to
        ``opencode run --model`` and recorded in the final-comment footer.

        When *replay_message* is provided, the pipeline is a recovery re-run
        of an interrupted turn: the comment fetch and the new-comment gate
        are skipped entirely and *replay_message* is fed to the model as-is
        (the caller already fetched and formatted it), and the
        ``interrupted_turns`` streak is preserved instead of reset.  Without
        it, the pipeline is a normal turn started by a genuine human comment.
        """
        tid = ticket_state.ticket_id
        logger.debug("Resume pipeline tick for %s", tid)

        newest_input_comment_id: str | None = None
        if replay_message is None:
            try:
                gate_comments = self._tracker.list_comments_since(
                    tid,
                    ticket_state.last_seen_comment_id,
                )
            except Exception:
                logger.exception("Failed to fetch comments for %s", tid)
                return

            if not any(not is_bot_comment(c.body) for c in gate_comments):
                logger.debug("No new human comments on %s", tid)
                return

            if self._is_cancelled(tid):
                return

            # The trigger gate above measures from last_seen_comment_id (a
            # human comment after the stop notice is required); the turn's
            # input comes from the replay anchor when a stop kept one, so the
            # comments that fed the stopped turn are read first, in order.
            anchor = _replay_anchor(ticket_state)
            if anchor == ticket_state.last_seen_comment_id:
                input_comments = gate_comments
            else:
                try:
                    input_comments = self._tracker.list_comments_since(tid, anchor)
                except Exception:
                    logger.exception("Failed to fetch comments for %s", tid)
                    return
                if not input_comments:
                    # The replay anchor comment may have been deleted on the
                    # tracker; fall back to the post-notice comments that
                    # passed the gate.
                    input_comments = gate_comments

            human_comments = [c for c in input_comments if not is_bot_comment(c.body)]
            logger.info(
                "Resume pipeline starting for %s (%d new human comment(s))",
                tid,
                len(human_comments),
            )
            message = _format_comments_message(human_comments)
            newest_input_comment_id = input_comments[-1].id
        else:
            message = replay_message

        if self._is_cancelled(tid):
            return

        try:
            self._transition_with_retry(tid, TransitionTarget.in_progress)
        except Exception:
            logger.exception(
                "Failed to transition %s to '%s'",
                tid,
                TransitionTarget.in_progress.value,
            )
        turn = self._tracker.current_turn(tid)

        if (
            ticket_state.session_id is not None
            and not self._session_matches_current_agent(ticket_state.agent)
        ):
            logger.info(
                "Discarding %s session for %s; configured agent is %s",
                ticket_state.agent or "opencode",
                tid,
                self._config.agent,
            )
            self._drop_stale_session(ticket_state)
            try:
                issue = self._tracker.get_issue(tid)
            except TrackerError:
                logger.exception("Failed to fetch issue %s after agent switch", tid)
                return
            self._new_ticket_pipeline(
                issue,
                message,
                recovering=replay_message is not None,
            )
            return

        # --- Process attachments ---
        # ensure_attachments_dir applies the path-containment security check
        # before creating the directory.  All of these are inside the same
        # try so a mkdir/permission failure transitions the ticket to Needs
        # Input instead of leaving it in In Progress with no work running.
        no_project = ticket_state.no_project
        try:
            host_attachments_dir = ensure_attachments_dir(
                ticket_state.ticket_identifier, str(self._workspace)
            )
            # Ensure the per-ticket tmp directory exists before the resumed turn
            # runs inside the sandbox (bwrap --bind is fatal when the source dir
            # is missing).
            tmp_path = ensure_tmp_dir(
                ticket_state.ticket_identifier, str(self._workspace)
            )
            dir_map = ensure_dir_map(
                self._config.sandbox.dir_map,
                ticket_state.ticket_identifier,
                str(self._workspace),
            )
            if no_project:
                ticket_state.workspace_path = ensure_projectless_workspace(
                    ticket_state.ticket_identifier, str(self._workspace)
                )
                secrets_file = None
            else:
                secrets_file = ensure_secrets_file(
                    ticket_state.repo_url,
                    ticket_state.ticket_identifier,
                    str(self._workspace),
                    self._config.sandbox.secrets_dir,
                )
        except (WorkspaceError, OSError) as exc:
            logger.error("Workspace preparation failed for %s: %s", tid, exc)
            self._transition_failed_to_needs_input(tid)
            err_comment = self._post_comment_safe(
                tid,
                f"**Symphony error**: Workspace preparation failed:\n```\n{exc}\n```",
                return_comment=True,
            )
            with self._state_lock:
                ticket_state.status = TicketStatus.failed
                ticket_state.updated_at = _iso_now()
                if err_comment is not None:
                    ticket_state.last_seen_comment_id = err_comment.id
                ticket_state.replay_from_comment_id = None
                self._state.upsert(ticket_state)
                self._state.save()
            return
        try:
            result = process_attachments(
                message,
                tracker=self._tracker,
                host_attachments_dir=host_attachments_dir,
                sandbox_mount=_attachment_mount(host_attachments_dir),
                existing_count=ticket_state.attachment_count,
            )
        except Exception:
            logger.exception("Attachment processing failed for %s", tid)
            result = None

        if result is None:
            files_attach: list[str] = []
            rewritten_message = message
        else:
            rewritten_message = result.rewritten_body
            files_attach = result.file_paths

            if result.skipped:
                skipped_lines = "\n".join(
                    f"- {url}: {reason}" for url, reason in result.skipped
                )
                self._post_comment_safe(
                    tid,
                    f"**Symphony**: skipped attachments\n\n{skipped_lines}",
                    kind="attachments",
                )

            # Bump attachment_count to the next available index, ensuring
            # indices consumed by skipped downloads are never reused.
            ticket_state.attachment_count = max(
                ticket_state.attachment_count, result.next_index
            )
            with self._state_lock:
                self._state.upsert(ticket_state)
                self._state.save()

        rewritten_message = _with_previous_turn_stopped_note(
            _with_secrets_note(rewritten_message, secrets_file),
            ticket_state.previous_turn_unfinished,
        )
        if no_project:
            rewritten_message = _with_projectless_workspace_note(rewritten_message)
        rewritten_message, reply_files = self._with_reply_files_note(
            rewritten_message, tmp_path, no_project=no_project
        )
        rewritten_message = self._with_question_format_note(rewritten_message)

        if self._is_cancelled(tid):
            return

        # The footer may only name a real override, so *model* is left alone
        # and the harness gets its own name.  A ticket whose session was pinned
        # by an earlier override keeps that model when a later flagless turn
        # would otherwise run on it: the learned default is what the agent
        # itself would have chosen.  With no mark the ticket is already
        # following the agent's configuration, so nothing is sent.
        harness_model = model
        if model is None and ticket_state.model_override:
            learned_default = self._state.learned_default
            if (
                learned_default is not None
                and learned_default.agent == self._config.agent
            ):
                harness_model = learned_default.model
                logger.info(
                    "Sending the learned default model %s to %s for %s",
                    harness_model,
                    self._config.agent,
                    tid,
                )
            else:
                logger.info(
                    "Ticket %s has an override mark but no usable learned "
                    "default for %s; sending no model",
                    tid,
                    self._config.agent,
                )

        with self._state_lock:
            ticket_state.status = TicketStatus.working
            # A resume that carries an override pins the session from now on;
            # persist that before the harness starts, because a killed turn may
            # already have stored the model.  A resume with no override leaves
            # the mark alone: it does not unpin anything.
            if model is not None:
                ticket_state.model_override = True
            # Persisted before the harness starts, so a turn killed or
            # interrupted before it returns leaves the mark set for the next
            # resume.
            ticket_state.previous_turn_unfinished = True
            # Agent takes a turn — re-arm the dirty-workspace guard.
            ticket_state.cleanup_refused_state = None
            if replay_message is None:
                # A turn started from genuinely new input ends any
                # interruption streak.
                ticket_state.interrupted_turns = 0
            ticket_state.updated_at = _iso_now()
            self._state.upsert(ticket_state)
            self._state.save()

        # The turn's input is now fixed: record the newest comment id so
        # _warn_ignored_comments only flags comments arriving after this
        # point, never the comment(s) this turn is consuming.
        marker: str | None
        if replay_message is None:
            # input_comments is the unfiltered fetch above; its last element
            # is the newest comment on the ticket at fetch time.
            marker = newest_input_comment_id
        else:
            # The caller only passed the formatted text, so fetch the
            # newest comment id fresh (None if the fetch fails).
            marker = self._baseline_comment_id(tid)
        with self._task_lock:
            self._turn_input_marker[tid] = marker

        if self._is_cancelled(tid):
            return

        # Compute effective turn timeout from the stored per-project override,
        # falling back to the global setting.
        effective_turn_timeout = (
            ticket_state.turn_timeout_seconds or self._config.turn_timeout_seconds
        )

        # The adapter reports the model at most once, after a successful turn.
        # The list is the local that keeps it available at the final post,
        # which stores it with the reply.  Claude Code can also report a
        # mid-turn fallback; a resume never learns a default, so it is ignored.
        reported_models: list[str] = []

        def record_model(model: str, *, fell_back: bool = False) -> None:
            reported_models.append(model)

        try:
            _, agent_run_resume = _agent_callables(self._config.agent)
            # Computed before record_turn so a WorkspaceError from the hide
            # list is not counted as a failed turn; the agent call is the only
            # thing the metric covers.
            hide_paths = self._sandbox_hide_paths_for(
                ticket_state.ticket_identifier, ticket_state.workspace_path
            )
            on_output = self._output_callback(tid)
            on_step = self._step_callback(tid)
            with metrics.record_turn(self._config.agent, "resume"):
                final_message, _context_tokens = agent_run_resume(
                    workspace_path=ticket_state.workspace_path,
                    session_id=ticket_state.session_id,
                    message=rewritten_message,
                    timeout_seconds=effective_turn_timeout,
                    idle_timeout_seconds=self._config.turn_idle_timeout_seconds,
                    on_subprocess=lambda proc: (
                        self._register_subprocess(tid, proc),
                        None,
                    )[1],
                    on_output=on_output,
                    on_step=on_step,
                    on_model=record_model,
                    hide_paths=hide_paths,
                    extra_rw_paths=self._config.sandbox.extra_rw_paths,
                    attachments_path=host_attachments_dir,
                    dir_map=dir_map,
                    secrets_file=secrets_file,
                    tmp_path=tmp_path,
                    files=files_attach,
                    model=harness_model,
                )
        except AgentTimeout as exc:
            logger.error("Agent resume timed out for %s", tid)
            body = f"**Symphony error**: The AI turn timed out ({exc.reason})."
            if exc.partial_message:
                body += (
                    f"\n\nPartial output before the timeout:\n\n---\n\n"
                    f"{exc.partial_message}"
                )
            self._transition_failed_to_needs_input(tid)
            err_comment = self._post_comment_safe(
                tid,
                body,
                return_comment=True,
            )
            with self._state_lock:
                live_entry = self._state.get(tid)
                if live_entry is None:
                    return
                # A stop that parked the ticket while the error comment was
                # being posted kept its status, anchor and replay anchor; this
                # late write must change none of them.
                if self._turn_write_stopped(tid, live_entry):
                    return
                live_entry.status = TicketStatus.failed
                live_entry.updated_at = _iso_now()
                if err_comment is not None:
                    live_entry.last_seen_comment_id = err_comment.id
                live_entry.replay_from_comment_id = None
                self._state.save()
            return
        except AgentCancelled as exc:
            logger.info("Agent resume cancelled for %s", tid)
            self._salvage_cancelled_session(tid, exc.session_id)
            return
        except AgentError as exc:
            logger.error("Agent resume failed for %s: %s", tid, exc)
            self._transition_failed_to_needs_input(tid)
            err_comment = self._post_comment_safe(
                tid,
                f"**Symphony error**: The AI turn failed:\n```\n{exc}\n```",
                return_comment=True,
            )
            with self._state_lock:
                live_entry = self._state.get(tid)
                if live_entry is None:
                    return
                # A stop that parked the ticket while the error comment was
                # being posted kept its status, anchor, replay anchor and
                # session; this late write must change none of them.
                if self._turn_write_stopped(tid, live_entry):
                    return
                live_entry.status = TicketStatus.failed
                live_entry.updated_at = _iso_now()
                if err_comment is not None:
                    live_entry.last_seen_comment_id = err_comment.id
                live_entry.replay_from_comment_id = None
                self._state.save()
            return

        self._clear_previous_turn_unfinished(tid)

        if self._is_cancelled(tid):
            return

        # Fix 2: guard before _post_final_message — cancelled agent must not write to Linear.
        if self._is_cancelled(tid):
            logger.info("Ticket %s cancelled before final message — skipping", tid)
            return

        last_comment = self._post_final_message(
            tid,
            final_message,
            _context_tokens,
            model,
            used_model=reported_models[0] if reported_models else None,
            reply_files=reply_files,
        )
        if last_comment is None:
            return

        # Guard: if cancelled between final message and transition (e.g. ticket moved
        # to QA state by a human), do not clobber the QA state with needs_input.
        if self._is_cancelled(tid):
            logger.info("Ticket %s cancelled before final transition — skipping", tid)
            return

        transition_ok = True
        try:
            self._finish_turn(tid, turn)
        except Exception:
            logger.exception(
                "Failed to transition %s to '%s'",
                tid,
                TransitionTarget.needs_input.value,
            )
            transition_ok = False

        if not transition_ok and self._is_cancelled(tid):
            # Cancelled while the transition was retrying (e.g. a human moved
            # the ticket to QA and the serve reconcile cancelled the turn):
            # that path has already recorded the intended state, so leave it
            # alone rather than overwrite it with a failed/reverted status.
            logger.info(
                "Ticket %s cancelled during '%s' transition — leaving state unchanged",
                tid,
                TransitionTarget.needs_input.value,
            )
            return

        with self._state_lock:
            live_entry = self._state.get(tid)
            if live_entry is None:
                logger.info(
                    "Ticket %s was removed before its final state write — skipping",
                    tid,
                )
                return
            if self._turn_write_stopped(tid, live_entry):
                logger.info(
                    "Ticket %s was stopped before its final state write — leaving state unchanged",
                    tid,
                )
                return
            live_entry.status = (
                TicketStatus.needs_input if transition_ok else TicketStatus.failed
            )
            live_entry.last_seen_comment_id = last_comment.id
            live_entry.replay_from_comment_id = None
            live_entry.updated_at = _iso_now()
            self._state.save()

        logger.info("Resume pipeline complete for %s", tid)

    # ==================================================================
    # Shared helpers
    # ==================================================================

    def _finish_turn(self, tid: str, turn: str | None) -> None:
        """Move a successful turn's ticket to Needs Input, with any queued reply."""
        if turn is not None:
            # The reply is posted, so this turn can no longer ignore a comment.
            # Dropping the marker before a queued reply appears keeps
            # _warn_ignored_comments from calling that reply unread.
            with self._task_lock:
                self._turn_input_marker.pop(tid, None)
        outcome = self._tracker.finish_turn(tid, turn)
        if outcome is TurnEnd.unhandled:
            self._transition_with_retry(tid, TransitionTarget.needs_input)
        elif outcome is TurnEnd.delivered:
            with self._task_lock:
                self._delivered_replies.add(tid)

    def _turn_write_stopped(self, tid: str, live_entry: TicketState) -> bool:
        """Whether a stop parked *live_entry* after the turn's input was fixed.

        A cancel only marks the ticket, and a park that already landed moved
        the status off ``working``.  Either means an end-of-turn write must
        leave the stopped entry alone.  Callers hold ``_state_lock``.
        """
        return self._is_cancelled(tid) or live_entry.status != TicketStatus.working

    def _clear_previous_turn_unfinished(self, ticket_id: str) -> None:
        """Clear the interrupted-turn mark once a harness call returns normally.

        Reads and mutates the live entry under ``_state_lock`` and never
        upserts: step-3 cleanup removes entries without holding the lock, so an
        upsert could resurrect a cleaned-up ticket.
        """
        with self._state_lock:
            state_entry = self._state.get(ticket_id)
            if state_entry is None:
                return
            state_entry.previous_turn_unfinished = False
            state_entry.updated_at = _iso_now()
            self._state.save()

    def _salvage_cancelled_session(self, tid: str, session_id: str | None) -> None:
        """Keep a killed turn's session id so the next turn can resume it.

        Writes only session_id/agent, never status: the QA path in
        _reconcile_serve is the other writer of this entry.  The entry is
        mutated in place and never upserted — step-3 cleanup removes entries
        without holding _state_lock, and upsert appends an absent id, so an
        upsert here could resurrect a ticket whose workspace is already gone.
        """
        if session_id is None:
            return

        with self._state_lock:
            state_entry = self._state.get(tid)
            if state_entry is None or state_entry.session_id is not None:
                return

            state_entry.session_id = session_id
            state_entry.agent = self._config.agent
            state_entry.updated_at = _iso_now()
            self._state.save()
            logger.info("Saved cancelled agent session for %s", tid)

    def _session_matches_current_agent(self, agent: str | None) -> bool:
        """Whether a recorded session can be handed to the configured agent.

        Session IDs are adapter-specific; an untagged legacy session is OpenCode.
        """
        return (agent or "opencode") == self._config.agent

    def _session_matches_current_workspace(
        self, recorded_workspace_path: str | None, current_workspace_path: str
    ) -> bool:
        """Whether a recorded session was created against the current checkout.

        Agent sessions are keyed by the checkout path, so a snapshot recorded
        elsewhere cannot be resumed.  A record without a path (a pre-upgrade
        snapshot) cannot be verified, so it is treated as a mismatch and the
        session is started fresh instead.
        """
        if recorded_workspace_path is None:
            return False
        return os.path.realpath(recorded_workspace_path) == os.path.realpath(
            current_workspace_path
        )

    def _drop_stale_session(self, ticket_state: TicketState) -> None:
        """Forget an incompatible live session and its durable snapshot."""
        ticket_state.session_id = None
        ticket_state.agent = None
        ticket_state.updated_at = _iso_now()
        with self._state_lock:
            self._state.remove_session(ticket_state.ticket_id)
            self._state.upsert(ticket_state)
            self._state.save()

    def _retry_transient(
        self, tid: str, description: str, call: Callable[[], _T]
    ) -> _T:
        """Run *call*, retrying only transient tracker failures, and return it.

        Pipeline tracker calls that would otherwise be lost are retried here:
        state transitions (In Progress at turn start, Needs Input at turn end,
        and the failure path's Needs Input) and the final-reply post.  Nothing
        re-applies either — the poll loop only schedules turns and never
        reconciles tracker state, and a reply that failed to post is not
        re-sent, so a transient HTTP 503 or read timeout leaves the ticket in
        the wrong state or the human without the answer until someone notices.
        Other tracker calls can rely on the poll loop: a missed comment fetch,
        issue list, or non-final comment post simply happens again (or is
        re-triggered by a human) on a later tick.

        Retries only :class:`TrackerTransientError`, up to three attempts
        total (about 2s then 5s apart).  Non-transient errors (``ValueError``
        for an unmapped target, any other ``TrackerError``) propagate
        immediately, and the last transient error is re-raised after the final
        attempt, so each call site's existing ``except`` handling is unchanged.

        A retry after a timeout may duplicate the tracker call — accepted for
        the final reply, where a possible duplicate comment beats a lost one.
        """
        attempts = len(_TRANSIENT_RETRY_DELAYS) + 1
        for attempt, delay in enumerate(_TRANSIENT_RETRY_DELAYS):
            try:
                return call()
            except TrackerTransientError:
                logger.warning(
                    "Transient tracker error on %s for %s "
                    "(attempt %d/%d) — retrying in %.0fs",
                    description,
                    tid,
                    attempt + 1,
                    attempts,
                    delay,
                )
                time.sleep(delay)
                if self._is_cancelled(tid):
                    # The ticket may have been moved to QA during the sleep,
                    # and _reconcile_serve cancels its turn there.  Retrying
                    # now could pull it out of QA or post a reply it no longer
                    # wants, so give up and let the call site decide.
                    logger.info(
                        "Ticket %s cancelled during retry of %s — not retrying",
                        tid,
                        description,
                    )
                    raise
        # Final attempt: no retries left, so a transient error propagates.
        return call()

    def _transition_with_retry(self, tid: str, target: TransitionTarget) -> None:
        """Move *tid* to *target* through :meth:`_retry_transient`."""
        self._retry_transient(
            tid,
            f"transition to '{target.value}'",
            lambda: self._tracker.transition_to(tid, target),
        )

    def _transition_failed_to_needs_input(self, tid: str) -> None:
        """Best-effort: move a failed ticket to the tracker's Needs Input state.

        Called on every failure path right before the error comment is posted,
        so a failed ticket never sits in the tracker's In Progress state with
        no work in flight.  The internal ``TicketStatus.failed`` is unchanged
        and keeps driving the retry routes; only the tracker state moves.

        Skipped when the ticket is cancelled: a human may have moved it to QA
        mid-turn, and a failure path must not drag it back.  Never raises.
        """
        if self._is_cancelled(tid):
            logger.info(
                "Ticket %s cancelled — skipping failure transition to '%s'",
                tid,
                TransitionTarget.needs_input.value,
            )
            return
        try:
            self._transition_with_retry(tid, TransitionTarget.needs_input)
        except Exception:
            logger.exception(
                "Failed to transition %s to '%s'",
                tid,
                TransitionTarget.needs_input.value,
            )

    def _post_comment_safe(
        self, tid: str, body: str, *, return_comment: bool = False, kind: str = "error"
    ) -> Comment | None:
        try:
            comment = self._tracker.post_comment(tid, body, kind)
            return comment if return_comment else None
        except Exception:
            logger.exception("Failed to post comment for %s", tid)
            return None

    def _post_final_message(
        self,
        tid: str,
        final_message: str,
        context_tokens: int | None = None,
        model: str | None = None,
        *,
        used_model: str | None = None,
        reply_files: ReplyFiles | None = None,
    ) -> Comment | None:
        if self._is_cancelled(tid):
            return None
        body = final_message if final_message else "_(No output from the AI.)_"
        if context_tokens is not None:
            kind = f"context: {context_tokens:,} tokens"
        else:
            kind = "final"
        if model:
            # Middle dot (U+00B7) separator, the same one the footer already
            # uses — keeps is_bot_comment detection working.
            kind += f" · model: {model}"
        # The footer above stays the only thing a human sees, and it stays
        # exactly the same on every backend.  Backends with a comment record
        # also get the same facts as data, so no reader has to parse it.
        reply_metadata = (
            ReplyMetadata(
                context_tokens=context_tokens,
                requested_model=model,
                used_model=used_model,
            )
            if self._tracker.stores_reply_metadata
            else None
        )

        def post() -> Comment:
            # A backend whose call carried no extra keyword must keep carrying
            # none: Linear and GitHub have never received these, and their
            # posted comment must stay byte for byte what it was.
            if reply_metadata is None:
                if reply_files is None:
                    return self._tracker.post_comment(tid, body, kind)
                return self._tracker.post_comment(
                    tid, body, kind, reply_files=reply_files
                )
            if reply_files is None:
                return self._tracker.post_comment(
                    tid, body, kind, reply_metadata=reply_metadata
                )
            return self._tracker.post_comment(
                tid,
                body,
                kind,
                reply_files=reply_files,
                reply_metadata=reply_metadata,
            )

        try:
            return self._retry_transient(
                tid,
                "posting the final reply",
                post,
            )
        except Exception:
            if self._is_cancelled(tid):
                # Cancelled while the reply was retrying (e.g. a human moved
                # the ticket to QA and the serve reconcile cancelled the
                # turn): that path has already recorded the intended state, so
                # leave it alone rather than overwrite it with failed/Needs
                # Input.
                logger.info(
                    "Ticket %s cancelled during final reply retry — leaving state unchanged",
                    tid,
                )
                return None
            logger.exception("Failed to post final message for %s", tid)
            with self._state_lock:
                ts = self._state.get(tid)
                if ts is not None and not self._turn_write_stopped(tid, ts):
                    ts.status = TicketStatus.failed
                    ts.updated_at = _iso_now()
                    self._state.save()
            # The reply is lost; park the tracker ticket in Needs Input so it
            # does not sit in In Progress with nothing working.  No error
            # comment and no last_seen advance: a human comment is what
            # retries the turn.  _transition_failed_to_needs_input skips a
            # cancelled ticket itself.
            self._transition_failed_to_needs_input(tid)
            return None

    def _save_setup_error(
        self,
        tid: str,
        issue: Issue,
        error_code: str,
        error_comment: Comment | None = None,
    ) -> None:
        """Save failed state with setup_error, using error comment id as baseline (S3).

        When a state entry already exists (e.g. clone succeeded but finalize
        failed), preserve its workspace_path, branch, project_id, repo_url, and
        session_id.  Only overwrite the setup-error-related fields.
        """
        existing = self._state.get(tid)
        # Determine last_seen_comment_id baseline.
        last_seen: str | None
        if error_comment is not None:
            last_seen = error_comment.id
        elif existing is not None and existing.last_seen_comment_id is not None:
            last_seen = existing.last_seen_comment_id
        else:
            last_seen = self._baseline_comment_id(tid)

        if existing is not None:
            ts = existing.model_copy(
                update={
                    "status": TicketStatus.failed,
                    "setup_error": error_code,
                    "last_seen_comment_id": last_seen,
                    "replay_from_comment_id": None,
                    "updated_at": _iso_now(),
                }
            )
        else:
            if issue.no_project:
                branch = ""
            elif self._config.auto_branch:
                branch = issue.branch_name or f"symphony/{issue.identifier.lower()}"
            else:
                branch = ""
            ts = TicketState(
                ticket_id=tid,
                ticket_identifier=issue.identifier,
                project_id=issue.project.id if issue.project else None,
                repo_url="",
                no_project=issue.no_project,
                workspace_path="",
                branch=branch,
                status=TicketStatus.failed,
                setup_error=error_code,
                last_seen_comment_id=last_seen,
            )
        with self._state_lock:
            self._state.upsert(ts)
            self._state.save()

    def _baseline_comment_id(self, tid: str) -> str | None:
        """Return the id of the most recent comment, or None if none exist or the call fails."""
        try:
            comments = self._tracker.list_comments_since(tid, None)
            if comments:
                return comments[-1].id
        except Exception:
            logger.warning(
                "Cannot fetch comments to baseline last_seen_comment_id for %s", tid
            )
        return None

    def _fetch_pending_human_comments(
        self, issue_id: str, last_seen: str | None
    ) -> str | None:
        """Return formatted new human comments since *last_seen*, or None.

        Bot comments (``is_bot_comment``) are filtered out.  Returns None
        when there are no new human comments; tracker failures propagate, so
        callers that must distinguish "nothing pending" from "fetch failed"
        (e.g. restart recovery) can catch and act accordingly.
        """
        comments = self._tracker.list_comments_since(issue_id, last_seen)
        human_comments = [c for c in comments if not is_bot_comment(c.body)]
        if not human_comments:
            return None
        return _format_comments_message(human_comments)

    def _pending_human_comments(
        self, issue_id: str, last_seen: str | None
    ) -> str | None:
        """Return formatted new human comments since *last_seen*, or None.

        Swallowing wrapper over :meth:`_fetch_pending_human_comments`:
        returns None both when there are no new human comments and when the
        tracker call fails, so callers can gate a turn on the result
        directly.
        """
        try:
            return self._fetch_pending_human_comments(issue_id, last_seen)
        except Exception:
            logger.exception("Failed to list comments for %s", issue_id)
            return None

    def _warn_ignored_comments(self, ticket_state: TicketState) -> None:
        """Tell the human their mid-turn comment was not read (once per comment).

        Called from tick step 4 while a task for a ``working`` ticket is in
        flight; such comments are never consumed by the running turn, so
        without the notice they would be discarded in silence.  Advances
        the turn marker past the newest human comment to keep later ticks
        quiet.

        Read-only with respect to persisted state: never touches
        ``last_seen_comment_id``, the anchor restart recovery replays from.

        "Pending" is measured from the per-turn ``_turn_input_marker``, never
        ``last_seen_comment_id``; an absent key means the input is not yet
        fixed — stay silent (presence gate, not an error).
        """
        tid = ticket_state.ticket_id
        with self._task_lock:
            if tid not in self._turn_input_marker:
                # The turn is in flight but its input is not fixed yet: a
                # pending comment cannot be told apart from the triggering
                # one, so stay silent.
                return
            since = self._turn_input_marker[tid]
        try:
            comments = self._tracker.list_comments_since(tid, since)
        except Exception:
            logger.exception("Failed to list comments for %s", tid)
            return
        if not self._is_task_in_flight(tid):
            # The turn finished (or was cancelled) while the fetch blocked:
            # it posted its final reply and advanced last_seen, or is being
            # torn down — either way a notice claiming to be mid-turn now
            # would be confusing, so stay silent.
            return
        with self._task_lock:
            if tid not in self._turn_input_marker:
                return
        human_comments = [c for c in comments if not is_bot_comment(c.body)]
        if not human_comments:
            return
        self._post_comment_safe(tid, _IGNORED_COMMENT_BODY, kind="ignored")
        with self._task_lock:
            # Advance the turn marker past the warned comment too, so the
            # next tick does not warn again about the same input.  Only when
            # the entry is still there: if the task finished while the
            # warning was posting, _task_wrapper popped it, and re-adding a
            # stale value would mislead the next turn's presence-gate.
            if tid in self._turn_input_marker:
                self._turn_input_marker[tid] = human_comments[-1].id

    # ==================================================================
    # Signal handling and shutdown
    # ==================================================================

    def _install_signal_handlers(self) -> None:
        signal.signal(signal.SIGINT, self._signal_handler)
        signal.signal(signal.SIGTERM, self._signal_handler)

    def _signal_handler(self, signum: int, frame: Any) -> None:
        sig_name = signal.Signals(signum).name
        logger.info("Received %s – initiating shutdown", sig_name)
        self._shutdown.set()
        self._wake.set()

    def _shutdown_handler(self) -> None:
        self._wake.set()
        if self._webhook_server is not None:
            logger.info("Stopping webhook server")
            self._webhook_server.stop()
        logger.info("Shutting down – killing all subprocesses")
        with self._subprocess_lock:
            procs = list(self._subprocesses.items())
            self._subprocesses.clear()
            self._cancelled.update(tid for tid, _ in procs)

        for tid, proc in procs:
            if proc.returncode is None:
                logger.info("Killing subprocess for %s", tid)
                try:
                    proc.kill()
                except Exception:
                    pass

        # End the active QA serve (kill, then .symphony/stop): the daemon will
        # not run again for this serve, so nothing else would stop what it
        # started outside its process tree.
        self._end_qa()

        deadline = time.monotonic() + _SHUTDOWN_GRACE_SECONDS
        while time.monotonic() < deadline:
            if all(p.returncode is not None for _, p in procs):
                break
            time.sleep(0.1)

        try:
            self._state.save()
            logger.info("State persisted on shutdown")
        except Exception:
            logger.exception("Failed to persist state on shutdown")

        self._executor.shutdown(wait=False, cancel_futures=True)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with self._task_lock:
                if not self._active_tasks:
                    break
            time.sleep(0.1)
        with self._task_lock:
            stuck = list(self._active_tasks.keys())
        if stuck:
            logger.warning("Shutdown: %d task(s) still running: %s", len(stuck), stuck)
        logger.info("symphony-lite shutdown complete")

    # ==================================================================
    # Internal helpers
    # ==================================================================

    def _fetch_triggered_issues(self) -> list[Issue]:
        try:
            return self._tracker.list_triggered_issues()
        except TrackerTransientError as exc:
            logger.warning("Failed to fetch triggered issues (transient): %s", exc)
            return []
        except Exception:
            logger.exception("Failed to fetch triggered issues")
            return []

    def _is_still_triggered(self, issue: Issue) -> bool:
        return self._tracker.is_still_triggered(issue)

    def _is_in_qa(self, issue: Issue) -> bool:
        """Treat projectless tickets as never in QA, whatever their state.

        QA runs the repository's ``.symphony/serve`` script; a projectless
        ticket has no repository or scripts, so the whole QA path is skipped
        for it even if it somehow reached the QA workflow state.
        """
        return not issue.no_project and self._tracker.is_in_qa(issue)
