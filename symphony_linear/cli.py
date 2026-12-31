"""CLI entry-point for ``symphony-agent``."""

from __future__ import annotations

import argparse
import os
import shutil
import sys

from pathlib import Path

from symphony_linear import first_run
from symphony_linear.config import AppConfig, load_config
from symphony_linear.db import DatabaseError, WorkspaceDatabase, database_path
from symphony_linear.first_run import FirstRunError
from symphony_linear.github import GitHubClient
from symphony_linear.github_tracker import GitHubTracker, GitHubTrackerConfig
from symphony_linear.linear import LinearClient
from symphony_linear.linear_tracker import LinearTracker
from symphony_linear.local_tracker import LocalTracker
from symphony_linear.local_tracker import legacy_import as legacy_ticket_import
from symphony_linear.local_tracker import (
    project_ids_conversion,
    project_secrets_import,
    reply_fields_conversion,
)
from symphony_linear.logging import get_logger, setup_logging
from symphony_linear.orchestrator import Orchestrator
from symphony_linear.presence import TicketPresence
from symphony_linear.sandbox import disable_sandbox
from symphony_linear.sandbox_path import agent_binary_error
from symphony_linear.state import LEGACY_STATE_IMPORT_NAME, load_state
from symphony_linear.state import legacy_state_import
from symphony_linear.tracker import Tracker, model_label_name
from symphony_linear.turn_activity import TurnActivity
from symphony_linear.webhook import WebhookServer
from symphony_linear.webpush import WebPushStore
from symphony_linear.webpush import legacy_import as legacy_webpush_import
from symphony_linear.webui import WebUIServer, summary
from symphony_linear.workspace import resolve_secrets_dir

logger = get_logger(__name__)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="symphony-agent",
        description="AI-powered ticket orchestration daemon",
    )
    parser.add_argument(
        "--workspace",
        type=str,
        default=None,
        help="Path to workspace directory (default: the current directory if "
        "it holds config.yaml, otherwise ~/symphony when run in a terminal). "
        "Expects config.yaml and a symphony.db workspace database.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug-level logging",
    )
    parser.add_argument(
        "--validate-config",
        action="store_true",
        help="Load and validate the config file, then exit",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    """Entry point for the ``symphony-agent`` CLI."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    setup_logging(debug=args.debug)

    try:
        workspace = _resolve_workspace(args)
    except FirstRunError as exc:
        logger.error("%s", exc)
        sys.exit(1)

    try:
        config: AppConfig = load_config(workspace)
    except FileNotFoundError:
        config_path = workspace / "config.yaml"
        print(
            f"Config file not found: {config_path}\n"
            f"Create a config.yaml file in {workspace} with the required settings.",
            file=sys.stderr,
        )
        sys.exit(1)
    except ValueError as exc:
        logger.error("Config error: %s", exc)
        sys.exit(1)

    # Decided after the config loads because the fallback rule needs the
    # tracker type, and before the --validate-config return so validation
    # applies it too.
    _configure_sandbox_for_missing_bwrap(config)

    agent_error = agent_binary_error(config.agent)
    if agent_error is not None:
        logger.error("%s", agent_error)
        sys.exit(1)

    if args.validate_config:
        logger.info("Config is valid.")
        logger.info("  workspace       = %s", workspace)
        logger.info("  poll_interval   = %s s", config.poll_interval_seconds)
        return

    # Prepare storage before any service starts.  Every store migrates inside
    # this one transaction, so a bad legacy file leaves the workspace untouched
    # and stops the daemon instead of starting it with a partial upgrade.
    database = _prepare_database(config, workspace)

    # Load state and create the appropriate tracker backend.  The presence
    # record is one instance per process: the web UI writes to it, the local
    # tracker reads it to decide whether a human is already looking at the
    # ticket, so both must share the same object.
    state = load_state(workspace, database=database)
    presence = TicketPresence()
    # Like presence, the turn-activity record is one instance per process: the
    # orchestrator writes a ticket's agent output time, the web UI reads it to
    # show the age on the ticket page.
    turn_activity = TurnActivity()
    tracker = _create_tracker(config, workspace, presence=presence, database=database)

    # Auto-provision the trigger field/label and model alias labels on startup.
    model_labels = [model_label_name(alias) for alias in config.models]
    tracker.ensure_trigger_setup(state, model_labels)

    # Create and run the orchestrator daemon.
    orchestrator = Orchestrator(
        config=config,
        state=state,
        tracker=tracker,
        workspace=workspace,
        turn_activity=turn_activity,
    )
    if config.webhook is not None:
        webhook_server = WebhookServer(
            port=config.webhook.port,
            linear_secret=config.webhook.linear_secret,
            on_wake=orchestrator.wake,
        )
        orchestrator.set_webhook_server(webhook_server)
    webui_server: WebUIServer | None = None
    if config.webui is not None:
        if not isinstance(tracker, LocalTracker):
            raise RuntimeError("The webui backend requires the local tracker")
        webui_server = WebUIServer(
            store=tracker.store,
            state=state,
            config=config,
            on_wake=orchestrator.wake,
            presence=presence,
            turn_activity=turn_activity,
            webpush=tracker.webpush,
            workspace_dir=workspace,
            request_restart=orchestrator.request_restart,
            is_restart_pending=orchestrator.is_restart_pending,
        )
    try:
        # Start inside the try so a failed bind/thread start still runs
        # stop(); WebUIServer.stop() is safe when the loop never started.
        if webui_server is not None:
            webui_server.start()
        # `is True` (not truthiness) so a mocked orchestrator in tests cannot
        # accidentally trigger a re-exec.
        restart = orchestrator.run() is True
    finally:
        # Stop the server before a re-exec so that requests in flight end
        # cleanly and the port is free when the new process binds it.
        if webui_server is not None:
            webui_server.stop()
    if restart:
        _reexec()


def _configure_sandbox_for_missing_bwrap(config: AppConfig) -> None:
    """Fail on a missing bwrap, except for an interactive web UI trial run.

    bwrap runs on the host, so it is resolved from the daemon's PATH rather
    than the sandbox PATH checked after this function.  The trial exception
    mirrors the first-run gate in :func:`_resolve_workspace`: a supervised
    service must fail loudly, and Linear and GitHub configs hold live API
    tokens that an unsandboxed agent could read, so only an attended web UI
    run may drop the sandbox.  That run is what the first run generates, and
    Stavros accepted its exposure (the web UI password in config.yaml) as the
    price of a trial that needs nothing installed.
    """
    if shutil.which("bwrap") is not None:
        return

    if config.webui is None or not sys.stdin.isatty():
        logger.error(
            "bwrap (bubblewrap) was not found on PATH. It is required to run the "
            "agent in a sandbox. Install it with 'apt install bubblewrap', "
            "'dnf install bubblewrap' or 'pacman -S bubblewrap'.",
        )
        sys.exit(1)

    if config.sandbox.dir_map:
        logger.error(
            "sandbox.dir_map is set, but bwrap (bubblewrap) was not found on "
            "PATH. A directory mapping needs the sandbox. Install bubblewrap, "
            "or remove sandbox.dir_map from config.yaml."
        )
        sys.exit(1)

    disable_sandbox()
    logger.warning(
        "bwrap (bubblewrap) was not found on PATH, so this run has NO sandbox. "
        "The coding agent runs as your user and can read everything you can "
        "read, including config.yaml, other tickets and ~/.ssh. "
        "sandbox.hide_paths and sandbox.extra_rw_paths are ignored. To get the "
        "sandbox, install it with 'apt install bubblewrap', 'dnf install "
        "bubblewrap' or 'pacman -S bubblewrap' and restart."
    )


def _resolve_workspace(args: argparse.Namespace) -> Path:
    """Pick the workspace directory, creating the default one on a first run.

    An explicit ``--workspace`` and a current directory that already holds a
    ``config.yaml`` both win, and neither is ever created for the user.  The
    ``~/symphony`` fallback is gated on a terminal: ``--validate-config`` is
    run unattended by the checkout watcher, and a supervised daemon's stdin is
    not a terminal either, so both keep the previous behaviour of using the
    current directory and reporting the missing config there.
    """
    if args.workspace:
        return Path(args.workspace).expanduser().resolve()
    current_directory = Path.cwd().resolve()
    if (current_directory / "config.yaml").exists():
        return current_directory
    if args.validate_config or not sys.stdin.isatty():
        return current_directory
    return first_run.ensure_default_workspace()


def _reexec() -> None:
    """Replace this process with the original command line.

    The orchestrator asks for a restart when its git checkout moved, but the
    re-exec lives here so the orchestrator stays testable.  ``os.execv`` keeps
    the same PID (and open descriptors), so a supervisor such as systemd sees
    one process that never exited and needs no configuration change.
    """
    argv = list(sys.orig_argv)
    if not argv:
        argv = [sys.executable, "-m", "symphony_linear", *sys.argv[1:]]
    os.execv(sys.executable, argv)


def _prepare_database(config: AppConfig, workspace: Path) -> WorkspaceDatabase:
    """Create the workspace database and run every applicable legacy import.

    The imports share one transaction, so an invalid legacy file rolls back
    every store's migration instead of leaving some of them upgraded.  This
    runs only after ``--validate-config`` has returned, because validation
    must not create ``symphony.db``.
    """
    database = WorkspaceDatabase(database_path(workspace))
    imports = [legacy_state_import(workspace / LEGACY_STATE_IMPORT_NAME)]
    if config.webui is not None:
        imports.append(legacy_ticket_import(workspace / "tickets"))
        # After the ticket import, so replies it copies are converted in the
        # same transaction; a marker set before a later import would leave the
        # imported replies unconverted forever.
        imports.append(reply_fields_conversion())
        imports.append(project_ids_conversion())
        imports.append(
            project_secrets_import(
                resolve_secrets_dir(config.sandbox.secrets_dir, str(workspace))
            )
        )
        imports.append(legacy_webpush_import(workspace))
    try:
        database.import_legacy(imports)
    except DatabaseError as exc:
        logger.error("Cannot prepare workspace storage: %s", exc)
        sys.exit(1)
    return database


def _create_tracker(
    config: AppConfig,
    workspace: Path,
    *,
    presence: TicketPresence | None = None,
    database: WorkspaceDatabase | None = None,
) -> Tracker:
    """Instantiate the correct tracker backend based on config.

    *presence* is the web UI's viewer-presence record; only the local backend
    uses it, to suppress the Needs Input push while the ticket's page is
    being watched.  The other backends ignore it.

    *database* is the daemon's one workspace database, shared by the state,
    ticket and Web Push stores.  A caller that omits it (tests and scripts)
    gets the same file, with each store importing its own legacy source.
    """
    if config.linear is not None:
        linear_client = LinearClient(api_key=config.linear.api_key)
        return LinearTracker(linear=linear_client, config=config.linear)
    if config.github is not None:
        github_client = GitHubClient(token=config.github.token)
        github_tracker_config = GitHubTrackerConfig(
            token=config.github.token,
            project_ref=config.github.project,
            trigger_field=config.github.trigger_field,
            status_field=config.github.status_field,
            in_progress_status=config.github.in_progress_status,
            needs_input_status=config.github.needs_input_status,
            qa_status=config.github.qa_status,
            clone_protocol=config.github.clone_protocol,
        )
        return GitHubTracker(client=github_client, config=github_tracker_config)
    if config.webui is not None:
        return LocalTracker(
            workspace,
            database=database,
            public_url=config.webui.public_url,
            presence=presence,
            on_agent_reply=summary.agent_reply_hook(config.webui),
            # Web Push is always on for this backend and has no config.  Build
            # the one store here; ``LocalTracker.webpush`` exposes it so the
            # web server adds subscriptions to the same instance the tracker
            # sends from.
            webpush=WebPushStore(workspace, database=database),
            secrets_dir=config.sandbox.secrets_dir,
        )
    # The model_validator guarantees this is unreachable, but be defensive.
    raise RuntimeError("No tracker backend configured")
