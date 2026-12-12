"""bwrap sandbox wrapper for OpenCode execution.

Wraps arbitrary commands in a bubblewrap_ sandbox that isolates the process
from the host filesystem while providing controlled access to the workspace
and essential system resources.

.. _bubblewrap: https://github.com/containers/bubblewrap
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
from pathlib import Path
from typing import Any

from symphony_linear.sandbox_path import resolve_sandbox_path

logger = logging.getLogger(__name__)

# Environment variable through which the daemon tells the sandboxed process
# where its per-ticket secrets file (``<ticket_dir>/secrets.env``) lives.  The
# value is a host path; the whole filesystem is bound read-only at the same
# location, so the same path resolves inside the sandbox.
SECRETS_ENV_VAR = "SYMPHONY_SECRETS_FILE"

# Process-wide sandbox mode.  This is a switch rather than a parameter because
# the mode is a process-wide fact decided once at startup: a parameter would
# have to be threaded through every adapter, agent_runner, workspace and
# orchestrator signature, which would buy nothing.  Both designs fail closed,
# because the default is sandboxed, so a call site that never learns about the
# switch tries to start bwrap and errors out instead of running unsandboxed by
# accident.
_SANDBOX_ENABLED = True

# Variables copied from the daemon's environment into every launch, which is
# otherwise built from the caller's *env* alone.  On macOS Claude Code finds
# its Keychain login by ``$USER`` and reports "Not logged in" without it
# (GitHub issue #26).  They hold only the login name, which any process can
# read from the password database, so they do not weaken the rule that keeps
# tokens out of the agent's environment.  An allowlist of extra variables in
# config was rejected because it would put live tokens in that environment.
_INHERITED_ENV_VARS = ("USER", "LOGNAME")


def disable_sandbox() -> None:
    """Turn the sandbox off for the rest of this process.

    Called only by :func:`symphony_linear.cli.main`, and only for the
    interactive web UI trial run where bwrap is missing.
    """
    global _SANDBOX_ENABLED
    _SANDBOX_ENABLED = False


def is_sandboxed() -> bool:
    """Return whether commands still run inside bwrap."""
    return _SANDBOX_ENABLED


class _ProcessGroupPopen(subprocess.Popen[bytes]):
    """A Popen whose :meth:`kill` signals the whole process group.

    Used only without bwrap.  In sandboxed mode ``--unshare-pid`` removes
    every descendant when bwrap dies, but nothing does that here: a surviving
    QA dev server would keep its port and a surviving tool process could write
    to the repo during the next turn.  ``kill`` is the daemon's only
    cancellation primitive, so overriding it covers every call site without
    changing any of them.
    """

    def kill(self) -> None:
        # Mirror Popen.send_signal: reap before signalling, so a pid that has
        # already been reaped and reused is never signalled, and neither is the
        # reused pid's process group.  ProcessLookupError is suppressed for the
        # same reason the standard library suppresses it (bpo-40550): a
        # concurrent wait() can reap the leader between the check and the
        # signal.  The remaining window is the one the standard library
        # accepts, because closing it would mean holding Popen's private
        # waitpid lock, and a blocking wait() holds that lock, so kill() would
        # block behind it.  The error must not escape: agent_runner's timeout
        # path and workspace.run_setup call kill() with nothing catching it.
        self.poll()
        if self.returncode is not None:
            return
        try:
            os.killpg(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _expand(path: str) -> str:
    """Expand ``~`` and resolve symlinks in *path*."""
    # Tilde expansion
    expanded = str(Path(path).expanduser())
    # Resolve symlinks (critical for e.g. /var/run → /run)
    return os.path.realpath(expanded)


def is_strict_ancestor(ancestor: str, path: str) -> bool:
    """Return whether the directory *path* lies strictly inside *ancestor*.

    Both arguments must already be resolved.  The ``endswith`` guard covers
    ``/``: its prefix is ``/`` itself, never ``//``.  Public because the
    orchestrator uses it on the resolved target of a workspace-root symlink,
    to decide whether the root mask already covers that target.
    """
    prefix = ancestor if ancestor.endswith(os.sep) else ancestor + os.sep
    return path != ancestor and path.startswith(prefix)


def _launch_env(env: dict[str, str]) -> dict[str, str]:
    """Return *env* plus the resolved PATH and the inherited login variables.

    A value the caller supplied always wins.
    """
    env_to_set = dict(env)
    if "PATH" not in env_to_set:
        env_to_set["PATH"] = resolve_sandbox_path(env_to_set)
    for key in _INHERITED_ENV_VARS:
        if key not in env_to_set and key in os.environ:
            env_to_set[key] = os.environ[key]
    return env_to_set


def _run_unsandboxed(
    cmd: list[str],
    workspace_path: str,
    tmp_path: str,
    env: dict[str, str],
    stdin: Any,
    stdout: int,
    stderr: int,
) -> subprocess.Popen[bytes]:
    """Start *cmd* directly, with the environment the sandbox would have set.

    The environment stays clean (only ``USER`` and ``LOGNAME`` are inherited
    from ``os.environ``) so a trial run behaves like a sandboxed one.  It holds
    the caller's *env*, the PATH the sandbox would resolve, and TMPDIR, which always points at the
    per-ticket tmp dir so a ``/tmp``-relative habit still lands somewhere the
    daemon cleans up.

    ``start_new_session`` makes the command a session and process-group
    leader, which is what lets :meth:`_ProcessGroupPopen.kill` signal its
    descendants.
    """
    env_to_set = _launch_env(env)
    env_to_set["TMPDIR"] = _expand(tmp_path)

    return _ProcessGroupPopen(
        cmd,
        cwd=_expand(workspace_path),
        env=env_to_set,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        start_new_session=True,
    )


def run_in_sandbox(
    cmd: list[str],
    workspace_path: str,
    tmp_path: str,
    hide_paths: list[str],
    env: dict[str, str],
    stdin: Any = None,
    stdout: int = subprocess.PIPE,
    stderr: int = subprocess.PIPE,
    extra_rw_paths: list[str] | None = None,
    attachments_path: str | None = None,
    dir_map: list[tuple[str, str]] | None = None,
) -> subprocess.Popen[bytes]:
    """Run *cmd*, sandboxed when the sandbox is enabled, and return its handle.

    The caller is responsible for managing the process lifetime (wait, kill,
    timeout, etc.).

    When the process-wide sandbox was turned off (see :func:`disable_sandbox`),
    *cmd* starts directly with a clean environment and the resolved workspace
    as its cwd, and :meth:`_ProcessGroupPopen.kill` signals the whole process
    group.  *hide_paths*, *extra_rw_paths*, *attachments_path* and *dir_map*
    are ignored in that mode, because there is no sandbox to apply them to.

    In sandboxed mode this function is side-effect-free: it never creates
    directories.  bwrap's ``--bind`` is fatal when the source directory does
    not exist, so callers must ensure *tmp_path* (and *workspace_path*) exist
    before calling.

    Args:
        cmd: The command and arguments to execute inside the sandbox.
        workspace_path: Host path to the workspace directory, which will be
            mounted **read-write** at the same location inside the sandbox.
        tmp_path: Host path to the per-ticket tmp directory, which will be
            mounted **read-write** at ``/tmp`` inside the sandbox (replacing
            the host's shared ``/tmp``).  Must exist on the host.
        hide_paths: List of host paths to conceal inside the sandbox.
            Directories are overlaid with an empty ``tmpfs``; files (including
            sockets) are replaced with ``/dev/null``.  ``~`` and symlinks are
            expanded.  A directory that strictly contains the checkout's
            ticket directory is masked as a whole and the ticket directory is
            bound back read-only, with the checkout itself still read-write:
            that is how the daemon hides its workspace root (``config.yaml``,
            ``symphony.db`` and its sidecars, sibling ticket dirs), including
            entries created or replaced after the sandbox starts.  Hiding the
            ticket directory
            itself raises :class:`~symphony_linear.workspace.WorkspaceError`,
            because only an ancestor mask binds the ticket directory back; a
            path below it stays an ordinary hide.
        env: Environment variables to set for the sandboxed process.  The
            host environment is **not** inherited (``--clearenv`` is used),
            except ``USER`` and ``LOGNAME`` when *env* does not set them.
            If *env* does not contain ``"PATH"``, the PATH is resolved in
            this order: (1) the ``SYMPHONY_SANDBOX_PATH`` environment
            variable if set; (2) the daemon's own ``os.environ["PATH"]``
            if set; (3) the hard-coded fallback
            ``"/usr/local/bin:/usr/bin:/bin"``.  Pass ``"PATH"`` explicitly
            in *env* to override this resolution entirely.
        stdin: Passed through to :class:`subprocess.Popen` (default ``None``).
        stdout: Passed through to :class:`subprocess.Popen` (default
            :data:`subprocess.PIPE`).
        stderr: Passed through to :class:`subprocess.Popen` (default
            :data:`subprocess.PIPE`).
        extra_rw_paths: Additional host paths to bind read-write inside the
            sandbox using ``--bind`` (not ``--bind-try``).  Applied before
            *hide_paths* so hide wins on collision.  ``~`` is expanded.
        attachments_path: Optional host path to a per-ticket attachments
            directory.  When set, the directory is mounted read-only at
            ``/tmp/symphony-attachments`` inside the sandbox.
            ``~`` is expanded.
        dir_map: Pre-resolved ``(host_source, sandbox_dest)`` bind pairs
            (see ``workspace.ensure_dir_map``).  Each pair is emitted as
            ``--bind <host_source> <sandbox_dest>`` **after** the
            *hide_paths* block so an explicit mapping can punch through a
            broad hide (later bwrap mounts win).  Both sides must already
            exist on the host: ``--bind`` is fatal otherwise and bwrap
            cannot create a mount point under the read-only root bind.
            Unlike *extra_rw_paths*, no expansion is applied — the pairs
            arrive fully resolved.

    Returns:
        A :class:`subprocess.Popen` instance for the bwrap process.  The
        actual sandboxed command is a child of bwrap.

    Raises:
        FileNotFoundError: If ``bwrap`` is not available on ``$PATH`` in
            sandboxed mode.
    """
    if not is_sandboxed():
        return _run_unsandboxed(
            cmd=cmd,
            workspace_path=workspace_path,
            tmp_path=tmp_path,
            env=env,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
        )

    # ------------------------------------------------------------------
    # Pre-flight: ensure bwrap exists
    # ------------------------------------------------------------------
    if shutil.which("bwrap") is None:
        raise FileNotFoundError(
            "bwrap is required for sandbox execution but was not found on $PATH"
        )

    # ------------------------------------------------------------------
    # Expand paths on the host side
    # ------------------------------------------------------------------
    cache_dir = str(Path("~/.cache").expanduser())
    local_share_dir = str(Path("~/.local/share").expanduser())
    expanded_workspace = _expand(workspace_path)
    expanded_tmp = _expand(tmp_path)
    # The checkout always lives in ``<ticket_dir>/repo``, so its parent is the
    # per-ticket directory that holds ``secrets.env``, ``attachments/`` and
    # ``mounts/`` as well.  It is the unit bound back when a hide path masks a
    # whole subtree (see step 5).
    ticket_dir = os.path.dirname(expanded_workspace)

    # ------------------------------------------------------------------
    # Build bwrap argument list
    # ------------------------------------------------------------------
    bwrap_args: list[str] = ["bwrap"]

    # -- Filesystem construction --------------------------------------------
    # The root is an empty tmpfs by default; we layer mounts on top.
    # Order matters: earlier mounts act as lower layers.

    # 1. Read-only bind of the entire host filesystem
    bwrap_args.extend(["--ro-bind", "/", "/"])

    # 2. Read-write bind for /tmp (must come BEFORE both the attachments
    #    mount, so that bwrap can create /tmp/symphony-attachments, and the
    #    workspace bind, so that a workspace living under the host /tmp is
    #    not shadowed by the re-bound /tmp).  The per-ticket tmp dir replaces
    #    the host's shared /tmp so ticket cleanup reclaims the space.  The
    #    caller must ensure the dir exists (--bind is fatal otherwise).
    bwrap_args.extend(["--bind", expanded_tmp, "/tmp"])

    # 3. Read-write binds for tool caches and state (OpenCode, pip, etc.).
    #    Using --bind-try so missing dirs don't cause a fatal error.
    bwrap_args.extend(["--bind-try", cache_dir, cache_dir])
    bwrap_args.extend(["--bind-try", local_share_dir, local_share_dir])
    # OpenCode state directories (legacy ~/.opencode and XDG ~/.local/share/opencode).
    # Both are needed so `--session <id>` resume works inside the sandbox.
    opencode_legacy = str(Path("~/.opencode").expanduser())
    opencode_xdg = str(Path("~/.local/share/opencode").expanduser())
    omp_dir = str(Path("~/.omp").expanduser())
    pi_dir = str(Path("~/.pi").expanduser())
    claude_dir = str(Path("~/.claude").expanduser())
    bwrap_args.extend(["--bind-try", opencode_legacy, opencode_legacy])
    bwrap_args.extend(["--bind-try", opencode_xdg, opencode_xdg])
    # OpenCode V2 creates lock files here (e.g. around its session DB in
    # ~/.local/share/opencode); without a writable dir `opencode run` exits 1.
    # Bind the host dir (not a private one) so locks are shared with host
    # OpenCode, which uses the same session DB.  Only `locks/` is bound, not
    # all of ~/.local/state/opencode: that dir also holds `service.json`,
    # which points host clients at the background server, and the agent must
    # not be able to rewrite it.  The dir is created on the host first because
    # --bind-try silently skips a missing source.
    opencode_locks = str(Path("~/.local/state/opencode/locks").expanduser())
    try:
        os.makedirs(opencode_locks, exist_ok=True)
    except OSError as exc:
        logger.warning("Could not create %s: %s", opencode_locks, exc)
    bwrap_args.extend(["--bind-try", opencode_locks, opencode_locks])
    # The pi family's and Claude Code's state dirs are read-write for every
    # launch, whichever agent is selected: sessions, credentials and the global
    # settings/plugins/hooks all live under them.  A sandboxed process can
    # therefore edit settings it will not itself load — a Claude Code hook in
    # ~/.claude/settings.json, pi's ~/.pi/agent/settings.json, OMP's
    # ~/.omp/agent/config.yml — and those run outside the sandbox the next
    # time the human runs that agent on the host (the ~/.cache and
    # ~/.local/share binds above allow the same).  This is by design: the
    # sandbox defends against agent mistakes, not hostile code, which already
    # has the gh login, the SSH agent and the network.  Per-agent allowlists
    # were rejected as fragile: Claude Code has dozens of state entries that
    # change between versions, and OMP keeps SQLite WAL databases next to its
    # config, so its folder must stay writable.  Do not widen these further.
    bwrap_args.extend(["--bind-try", omp_dir, omp_dir])
    bwrap_args.extend(["--bind-try", pi_dir, pi_dir])
    bwrap_args.extend(["--bind-try", claude_dir, claude_dir])

    # 4. Extra read-write paths (applied before hide_paths so hide wins on
    #    collision — later bwrap mounts override earlier ones).
    if extra_rw_paths:
        for raw_path in extra_rw_paths:
            path = _expand(raw_path)
            bwrap_args.extend(["--bind", path, path])

    # 5. Mask every hide path that strictly contains the checkout's ticket
    #    directory — in practice the daemon's workspace root — and bind the
    #    ticket directory back.  Overlaying a tmpfs on just the root's entries
    #    was not enough: a file hidden with ``--ro-bind /dev/null`` becomes
    #    readable again once the host replaces it with ``os.replace`` (the
    #    kernel detaches the mount; see the settings page rewriting
    #    config.yaml), and entries created after launch are visible through
    #    the read-only root bind.  A tmpfs over the directory has neither hole.
    #    This sits after the tool-state and extra_rw binds so those cannot
    #    re-expose a workspace root that lives under one of them, but before
    #    dir_map, which is the one deliberate way to punch through a hide.
    #    The ticket directory is bound back read-only because the agent's cwd
    #    and ``secrets.env`` live under it; the checkout's own read-write bind
    #    follows, so the repo stays writable.  Mounts are emitted shallowest
    #    first so a nested ancestor cannot hide an earlier one's rebind.
    ancestors: list[str] = []
    concealed: list[str] = []
    for raw_path in hide_paths:
        path = _expand(raw_path)
        if os.path.isdir(path) and is_strict_ancestor(path, ticket_dir):
            ancestors.append(path)
            continue
        # A hide path that *is* the ticket directory cannot be masked and
        # bound back: only an ancestor mask emits the ``--ro-bind ticket_dir``
        # below, so this one would start a sandbox whose cwd, ``secrets.env``
        # and ``tmp/`` are gone.  Fail closed instead of building those mounts;
        # a hide path inside the checkout (``repo/.git``, say) stays an
        # ordinary mask, because it does not take the checkout with it.
        # Imported at call time because ``workspace`` imports this module at
        # the top, which would otherwise make the two unimportable in either
        # order.
        if path == ticket_dir:
            from symphony_linear.workspace import WorkspaceError

            raise WorkspaceError(
                f"Hide path {path!r} is the ticket directory of the checkout "
                f"{expanded_workspace!r}; masking it would hide the checkout "
                f"itself. Remove it from sandbox.hide_paths."
            )
        concealed.append(raw_path)
    for path in sorted(ancestors, key=len):
        bwrap_args.extend(["--tmpfs", path])
    if ancestors:
        bwrap_args.extend(["--ro-bind", ticket_dir, ticket_dir])

    # 5a. Read-write bind for the workspace (the checkout inside the ticket
    #     directory), on top of the ticket directory's read-only bind.
    bwrap_args.extend(["--bind", expanded_workspace, expanded_workspace])

    # 5b. Read-only bind for the per-ticket attachments directory (if any).
    if attachments_path is not None:
        expanded_attachments = _expand(attachments_path)
        bwrap_args.extend(
            ["--ro-bind", expanded_attachments, "/tmp/symphony-attachments"]
        )

    # 6. Conceal sensitive paths.  Paths that strictly contain the ticket
    #    directory were already handled as whole-subtree masks in step 5, so
    #    they are not emitted again here.
    for raw_path in concealed:
        path = _expand(raw_path)
        if os.path.isdir(path):
            # --tmpfs successfully overlays an existing directory, even under
            # a read-only parent mount (bwrap mounts a fresh tmpfs on top).
            bwrap_args.extend(["--tmpfs", path])
        elif os.path.exists(path):
            # --tmpfs cannot replace individual files under a read-only parent
            # because it must create the mount-point directory first, so we
            # overlay /dev/null instead.  This handles sockets, regular files,
            # and symlinks alike.
            bwrap_args.extend(["--ro-bind", "/dev/null", path])
        # else: path does not exist on the host → nothing to conceal.

    # 6a. dir_map binds.  Applied AFTER hide_paths (the inverse of
    #     extra_rw_paths) so an explicit mapping punches through a broad
    #     hide — later bwrap mounts win.  This exposes exactly the
    #     explicitly configured source at the mapped destination; for
    #     absolute values that source may be shared host data.
    if dir_map:
        for host_source, sandbox_dest in dir_map:
            bwrap_args.extend(["--bind", host_source, sandbox_dest])

    # 7. Neutralize /etc/ssh/ssh_config.d.  systemd ships a symlink here
    #    (e.g. 20-systemd-ssh-proxy.conf → /usr/lib/systemd/...) that, inside
    #    bwrap's user namespace, appears owned by nobody:nogroup because root
    #    on the host is unmapped.  OpenSSH refuses to read Include files whose
    #    owner isn't root-or-self and aborts with "Bad owner or permissions".
    #    Masking the dir with a tmpfs makes ssh inside the sandbox usable
    #    whenever the user opts in by unhiding ~/.ssh.  Harmless otherwise.
    #    Only when the dir exists: the root is already bound read-only, so
    #    bwrap cannot create a missing mount point and would fail every launch
    #    (hosts without an SSH client, e.g. minimal containers).  A missing
    #    dir has no symlink to hide.
    if os.path.isdir("/etc/ssh/ssh_config.d"):
        bwrap_args.extend(["--tmpfs", "/etc/ssh/ssh_config.d"])

    # 8. Essential pseudo-filesystems
    bwrap_args.extend(["--dev", "/dev"])
    bwrap_args.extend(["--proc", "/proc"])

    # -- Namespace isolation ------------------------------------------------
    # Share the network namespace (tools need outbound connectivity).
    # Unshare everything else for strong isolation.
    bwrap_args.extend(
        [
            "--unshare-user",
            "--unshare-pid",
            "--unshare-ipc",
            "--unshare-uts",
        ]
    )

    # -- Process lifecycle --------------------------------------------------
    bwrap_args.append("--die-with-parent")
    bwrap_args.append("--new-session")

    # -- Working directory --------------------------------------------------
    bwrap_args.extend(["--chdir", expanded_workspace])

    # -- Environment --------------------------------------------------------
    # Start with a clean slate so nothing leaks from the daemon.
    bwrap_args.append("--clearenv")

    for key, value in _launch_env(env).items():
        bwrap_args.extend(["--setenv", key, value])

    # -- Command ------------------------------------------------------------
    bwrap_args.extend(cmd)

    # ------------------------------------------------------------------
    # Launch
    # ------------------------------------------------------------------
    return subprocess.Popen(
        bwrap_args,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
    )
