"""Per-ticket workspace lifecycle: clone, branch, setup, serve, remove.

``git clone`` into a new directory runs outside the sandbox using the daemon's
credentials.  Every git command in an existing ticket checkout — ``status``,
``rev-list`` and ``switch`` — runs inside the sandbox, because the agent that
worked in the checkout can write its configuration and hooks.  The
``.symphony/setup`` and ``.symphony/serve`` scripts also run inside the sandbox
via the sandbox wrapper, as does the optional ``.symphony/stop``, which undoes
the serve once the ticket leaves QA.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

from symphony_linear.sandbox import SECRETS_ENV_VAR, run_in_sandbox
from symphony_linear.secrets_file import render_secrets

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Character class for valid ticket identifier characters.
_VALID_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]")

# A URL scheme followed by ``://``; used to tell a malformed URL (which may
# carry credentials) from a local path or scp-style remote when ``urlsplit``
# cannot parse the string.
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")

# scp-like SSH remote (``user@host:path``); these carry no scheme, so
# ``urlsplit`` cannot decompose them.
_SCP_LIKE_RE = re.compile(r"^[^@/]+@(?P<host>[^:/]+):(?P<path>.+)$")

# Per-ticket secrets copy (relative to the ticket dir) and the default
# directory (relative to the workspace root) that holds the per-repo sources.
_SECRETS_FILE = "secrets.env"
_SECRETS_DIR = "secrets"

# Schemes we can extract a repository host from.  Anything else (a local
# path, ``file://``, a bare host) cannot be keyed into the secrets tree.
_REMOTE_SCHEMES = frozenset({"ssh", "https", "http", "git"})

# Default timeout for the setup script (5 minutes).
SETUP_TIMEOUT_SECONDS = 300

# Time limit for the optional ``.symphony/stop`` script, run once when the
# ticket that owns the QA serve leaves QA.  It is far shorter than setup's
# limit because stop runs on the poll loop thread as often as on a worker
# thread (serve reconciliation and shutdown), and the poll loop and a shutdown
# both wait for it: this is the longest a tick can stall.
STOP_TIMEOUT_SECONDS = 120

# Time limit for a git command run in a ticket checkout inside the sandbox.
# dirty_summary runs on the poll loop thread, so a hung git would stall every
# ticket; these commands (status, rev-list, switch) are short even on a large
# checkout, which makes 60 seconds generous rather than tight.
SANDBOX_GIT_TIMEOUT_SECONDS = 60

# Default branch name is derived from the ticket identifier (lowercased).
_DEFAULT_BRANCH_PREFIX = "symphony/"

# Subdirectories inside each per-ticket directory.
_REPO_DIR = "repo"
_ATTACHMENTS_DIR = "attachments"
_TMP_DIR = "tmp"
# Host-side source root for relative sandbox.dir_map entries.
_MOUNTS_DIR = "mounts"


# ---------------------------------------------------------------------------
# Typed exceptions
# ---------------------------------------------------------------------------


class WorkspaceError(Exception):
    """Base exception for all workspace lifecycle errors."""


class CloneFailed(WorkspaceError):
    """Git clone operation failed."""


class BranchFailed(WorkspaceError):
    """Git branch switch / creation failed."""


class SetupFailed(WorkspaceError):
    """The ``.symphony/setup`` script exited with a non-zero code or timed out."""


class PathContainmentError(WorkspaceError):
    """Computed workspace path escapes the workspace root (security invariant)."""


class DirMapError(WorkspaceError):
    """A sandbox ``dir_map`` entry could not be prepared for mounting."""


class ServeScriptMissing(WorkspaceError):
    """The ``.symphony/serve`` script is absent or not executable."""


class SecretsError(WorkspaceError):
    """A repo URL could not be mapped to a secrets file, or the mapped path
    escapes the configured secrets directory (security invariant)."""


class _SandboxGitTimeout(Exception):
    """A git command in a ticket checkout exceeded its time limit.

    Separate from a non-zero exit so a caller can tell "the command failed"
    apart from "we had to kill it and cannot trust anything it did".
    """


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _sanitize_identifier(identifier: str) -> str:
    """Replace any character not in ``[A-Za-z0-9._-]`` with ``_``."""
    return _VALID_CHARS_RE.sub("_", identifier)


def _validate_identifier(identifier: str) -> str:
    """Sanitize *identifier* and reject degenerate results.

    An empty identifier or one consisting only of dots sanitizes to ``""``,
    ``"."`` or ``".."``, all of which make ``compute_ticket_dir`` resolve to
    the workspace root itself (or its parent).  ``remove()`` would then
    ``rmtree`` the root, destroying ``config.yaml``, ``symphony.db`` and every
    ticket, so reject such identifiers before a path is computed.

    Raises:
        PathContainmentError: If the sanitized identifier is degenerate.
    """
    workspace_key = _sanitize_identifier(identifier)
    if workspace_key in ("", ".", ".."):
        raise PathContainmentError(
            f"Ticket identifier {identifier!r} sanitizes to {workspace_key!r}, "
            f"which would resolve to or escape the workspace root"
        )
    return workspace_key


def _redact_url(url: str) -> str:
    """Strip the userinfo (credentials) from *url* for safe logging.

    A clone URL of the form ``https://TOKEN@host/repo`` would otherwise leak
    the token into the daemon log.  Returns *url* unchanged when it carries no
    scheme or no userinfo, so local paths and scp-like SSH remotes
    (``git@host:repo``) pass through untouched.
    """
    try:
        parsed = urlsplit(url)
    except ValueError:
        # urlsplit rejects malformed URLs (e.g. an unclosed IPv6 bracket).  A
        # schemed URL there may still carry credentials, so fail closed and
        # strip anything before the last ``@`` rather than log it verbatim.
        if _URL_SCHEME_RE.match(url):
            scheme, _, rest = url.partition("://")
            if "@" in rest:
                rest = rest.rsplit("@", 1)[1]
            return f"{scheme}://{rest}"
        return url
    if not parsed.netloc or "@" not in parsed.netloc:
        return url
    host = parsed.netloc.rsplit("@", 1)[1]
    return urlunsplit((parsed.scheme, host, parsed.path, parsed.query, parsed.fragment))


def compute_ticket_dir(ticket_identifier: str, workspace_root: str) -> str:
    """Return the per-ticket directory path for *ticket_identifier*.

    The path is ``<workspace_root>/<sanitized_identifier>/`` and holds all
    per-ticket state (``repo/``, ``attachments/``, ``tmp/``).
    This function does **not** create the directory or check containment.
    """
    workspace_key = _validate_identifier(ticket_identifier)
    return os.path.join(workspace_root, workspace_key)


def compute_workspace_path(ticket_identifier: str, workspace_root: str) -> str:
    """Return the workspace (git clone) directory path for *ticket_identifier*.

    The path is ``<workspace_root>/<sanitized_identifier>/repo/``.
    This function does **not** create the directory or check containment.
    """
    return os.path.join(
        compute_ticket_dir(ticket_identifier, workspace_root), _REPO_DIR
    )


def compute_attachments_path(ticket_identifier: str, workspace_root: str) -> str:
    """Return the per-ticket attachments directory path.

    The path is ``<workspace_root>/<sanitized_identifier>/attachments/``.
    This function does **not** create the directory or check containment.
    """
    return os.path.join(
        compute_ticket_dir(ticket_identifier, workspace_root), _ATTACHMENTS_DIR
    )


def compute_tmp_path(ticket_identifier: str, workspace_root: str) -> str:
    """Return the per-ticket tmp directory path.

    The path is ``<workspace_root>/<sanitized_identifier>/tmp/``.
    This function does **not** create the directory or check containment.
    """
    return os.path.join(compute_ticket_dir(ticket_identifier, workspace_root), _TMP_DIR)


def ensure_attachments_dir(ticket_identifier: str, workspace_root: str) -> str:
    """Create and return the per-ticket attachments directory, verified safe.

    1. Computes the path via :func:`compute_attachments_path`.
    2. Validates the path is contained within *workspace_root* (blocks symlink
       escapes).
    3. Creates the directory tree with mode ``0o700``.
    4. Returns the validated host path.

    Raises:
        PathContainmentError: If the computed path is not within
            *workspace_root* after realpath resolution.
    """
    attachments_dir = compute_attachments_path(ticket_identifier, workspace_root)
    _check_containment(attachments_dir, workspace_root)
    os.makedirs(attachments_dir, mode=0o700, exist_ok=True)
    return attachments_dir


def ensure_tmp_dir(ticket_identifier: str, workspace_root: str) -> str:
    """Create and return the per-ticket tmp directory, verified safe.

    1. Computes the path via :func:`compute_tmp_path`.
    2. Validates the path is contained within *workspace_root* (blocks symlink
       escapes).
    3. Creates the directory tree with mode ``0o700``.
    4. Returns the validated host path.

    Raises:
        PathContainmentError: If the computed path is not within
            *workspace_root* after realpath resolution.
    """
    tmp_dir = compute_tmp_path(ticket_identifier, workspace_root)
    _check_containment(tmp_dir, workspace_root)
    os.makedirs(tmp_dir, mode=0o700, exist_ok=True)
    return tmp_dir


def ensure_projectless_workspace(ticket_identifier: str, workspace_root: str) -> str:
    """Create or reuse the stable working directory for a projectless ticket.

    The path is the same ``<ticket_dir>/repo`` a project ticket uses, so the
    sandbox's mask and read-write bind rules stay unchanged.  Unlike
    :func:`clone_workspace` this never replaces an existing directory and
    never runs Git, because files left by earlier turns or a daemon restart
    must survive.  A symbolic link or non-directory at that path is refused
    rather than followed or deleted.
    """
    workspace_path = compute_workspace_path(ticket_identifier, workspace_root)
    _check_containment(workspace_path, workspace_root)
    try:
        info = os.lstat(workspace_path)
    except FileNotFoundError:
        try:
            os.makedirs(workspace_path, mode=0o700, exist_ok=True)
        except OSError as exc:
            raise WorkspaceError(
                f"Could not create working directory {workspace_path}: {exc}"
            ) from exc
        try:
            info = os.lstat(workspace_path)
        except OSError as exc:
            raise WorkspaceError(
                f"Could not verify working directory {workspace_path}: {exc}"
            ) from exc
    except OSError as exc:
        raise WorkspaceError(
            f"Could not verify working directory {workspace_path}: {exc}"
        ) from exc
    if not stat.S_ISDIR(info.st_mode):
        kind = "symbolic link" if stat.S_ISLNK(info.st_mode) else "not a directory"
        raise WorkspaceError(f"Working directory {workspace_path} is a {kind}")
    return os.path.realpath(workspace_path)


def projectless_workspace_summary(workspace_path: str) -> str | None:
    """Describe what a projectless ticket's working directory still holds.

    Returns ``None`` when the directory is missing or empty, so cleanup can
    proceed without asking.  Any entry, hidden ones included, produces a
    summary that makes cleanup refuse and ask the human to confirm; opening
    the directory with ``O_NOFOLLOW`` means a symbolic link or other
    non-directory there is reported as "could not verify" instead of being
    followed.  Only entries of *workspace_path* itself count; sibling files
    such as ``tmp/``, ``attachments/`` and ``secrets.env`` live elsewhere and
    are never consulted.
    """
    try:
        fd = os.open(
            workspace_path,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK,
        )
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"Could not verify the working directory ({exc.strerror or exc})."
    try:
        try:
            names = os.listdir(fd)
        except OSError as exc:
            return f"Could not verify the working directory ({exc.strerror or exc})."
    finally:
        os.close(fd)
    if not names:
        return None
    count = len(names)
    return f"{count} entr{'y' if count == 1 else 'ies'} in the working directory."


def resolve_dir_map(
    dir_map: dict[str, str],
    ticket_identifier: str,
    workspace_root: str,
) -> list[tuple[str, str]]:
    """Resolve ``sandbox.dir_map`` entries to ``(host_source, sandbox_dest)`` pairs.

    Values are classified by :func:`os.path.isabs` after config expansion:

    * Relative values resolve under ``<ticket_dir>/mounts/`` (a sibling of
      ``repo/``, ``tmp/``, ``attachments/``, deleted with the ticket).  ``..``
      components are rejected and the result must pass containment.
    * Absolute values are used as-is — no containment check, same trust level
      as ``extra_rw_paths``.  They survive ticket cleanup; that is the point.

    This function does **not** create anything.

    Raises:
        PathContainmentError: A relative value contains ``..`` or its resolved
            path escapes *workspace_root*.
    """
    if not dir_map:
        return []
    pairs: list[tuple[str, str]] = []
    for dest, source in dir_map.items():
        if os.path.isabs(source):
            pairs.append((source, dest))
            continue
        if ".." in Path(source).parts:
            raise PathContainmentError(
                f"dir_map relative source {source!r} must not contain '..'"
            )
        host_source = os.path.join(
            compute_ticket_dir(ticket_identifier, workspace_root),
            _MOUNTS_DIR,
            source,
        )
        _check_containment(host_source, workspace_root)
        pairs.append((host_source, dest))
    return pairs


def ensure_dir_map(
    dir_map: dict[str, str],
    ticket_identifier: str,
    workspace_root: str,
) -> list[tuple[str, str]]:
    """Resolve *dir_map* and create both sides on the host, ready for bwrap.

    Returns ``(host_source, sandbox_dest)`` pairs for
    :func:`~symphony_linear.sandbox.run_in_sandbox`.  Both the host source and
    the sandbox destination are created with ``mkdir -p`` (mode 0700) — bwrap
    cannot create a mount point under the read-only root bind, so the
    destination must already exist on the host.  Only the leaf directories
    actually needed are created; an empty *dir_map* creates nothing (in
    particular, no empty ``mounts/`` directory).

    Raises:
        PathContainmentError: A relative value contains ``..`` or its resolved
            path escapes *workspace_root*.
        DirMapError: A source or destination exists on the host and is not a
            directory (a dangling symlink destination is caught too), or
            either side could not be created.
    """
    pairs = resolve_dir_map(dir_map, ticket_identifier, workspace_root)
    for host_source, dest in pairs:
        # lexists (not exists) so a dangling symlink at the destination is
        # caught here instead of failing obscurely inside bwrap.
        if os.path.lexists(dest) and not os.path.isdir(dest):
            raise DirMapError(
                f"dir_map destination {dest!r} exists on the host and is not "
                f"a directory — cannot bind a directory over it"
            )
        if os.path.exists(host_source) and not os.path.isdir(host_source):
            raise DirMapError(
                f"dir_map source {host_source!r} exists on the host and is not "
                f"a directory — cannot bind from it"
            )
        try:
            os.makedirs(host_source, mode=0o700, exist_ok=True)
        except OSError as exc:
            raise DirMapError(
                f"dir_map source {host_source!r} could not be created: {exc}"
            ) from exc
        try:
            os.makedirs(dest, mode=0o700, exist_ok=True)
        except OSError as exc:
            raise DirMapError(
                f"dir_map destination {dest!r} could not be created: {exc}"
            ) from exc
    return pairs


def resolve_secrets_dir(secrets_dir: str | None, workspace_root: str) -> str:
    """Return the effective secrets directory for *workspace_root*.

    ``None`` (or an empty string) means the default ``<workspace_root>/secrets``;
    any other value is used verbatim (already ``~`` / ``$VAR`` expanded by the
    config loader).
    """
    return secrets_dir or os.path.join(workspace_root, _SECRETS_DIR)


def _split_remote_url(repo_url: str) -> tuple[str, str] | None:
    """Return ``(host, path)`` for a remote *repo_url*, or ``None``.

    Recognises scp-like remotes (``git@host:owner/name.git``) and schemed
    remotes (``ssh://``, ``https://``, ...).  Local paths and URLs without a
    host return ``None``: they cannot be keyed into a host-based secrets tree.
    The username, port and any credentials are deliberately discarded so every
    remote form of one repository maps to the same file.
    """
    scp_match = _SCP_LIKE_RE.match(repo_url)
    if scp_match is not None:
        # Lowercase to match urlsplit's .hostname, so both forms agree.
        return scp_match.group("host").lower(), scp_match.group("path")
    try:
        parsed = urlsplit(repo_url)
    except ValueError:
        return None
    if parsed.scheme not in _REMOTE_SCHEMES or not parsed.hostname:
        return None
    return parsed.hostname, parsed.path


def _has_dot_segment(value: str) -> bool:
    """Whether *value* contains a ``.`` or ``..`` path component."""
    return any(part in (".", "..") for part in value.split("/"))


def repo_secrets_path(repo_url: str, secrets_dir: str) -> str | None:
    """Map *repo_url* to its secrets file under *secrets_dir*.

    The result is ``<secrets_dir>/<host>/<path>.env`` where ``<path>`` is the
    URL path with a trailing ``.git`` stripped.  Every remote form of the same
    repository maps to one path::

        git@github.com:org/repo.git      -> <secrets_dir>/github.com/org/repo.env
        ssh://git@github.com/org/repo    -> <secrets_dir>/github.com/org/repo.env
        https://github.com/org/repo.git  -> <secrets_dir>/github.com/org/repo.env

    GitLab subgroups become nested directories
    (``<host>/group/sub/name.env``).  Returns ``None`` when *repo_url* has no
    remote host (e.g. a local path).

    Raises:
        SecretsError: The host or path contains a ``.`` / ``..`` component, or
            the computed path is not contained within *secrets_dir* after
            symlink resolution.
    """
    split = _split_remote_url(repo_url)
    if split is None:
        return None
    host, url_path = split
    # A '.' or '..' component can cancel the host component and keep the result
    # inside secrets_dir while selecting another repo's file (e.g.
    # ``git@github.com:../gitlab.com/team/repo.git``), which the containment
    # check below would happily accept.  Reject the components outright.
    if _has_dot_segment(host) or _has_dot_segment(url_path):
        raise SecretsError(
            f"Secrets path for repo {_redact_url(repo_url)!r} contains a '.' or "
            f"'..' path component, which is not allowed"
        )
    relative = url_path.strip("/")
    if relative.endswith(".git"):
        relative = relative[: -len(".git")]
    relative = relative.strip("/")
    if not relative:
        return None
    result = os.path.join(secrets_dir, host, relative + ".env")
    try:
        _check_containment(result, secrets_dir)
    except PathContainmentError as exc:
        raise SecretsError(
            f"Secrets path for repo {_redact_url(repo_url)!r} escapes secrets "
            f"directory {secrets_dir!r}: {exc}"
        ) from exc
    return result


def ensure_secrets_file(
    repo_url: str,
    ticket_identifier: str,
    workspace_root: str,
    secrets_dir: str | None,
) -> str | None:
    """Sync the repo's secrets file into the ticket dir.

    Before every sandbox launch the daemon copies *repo_url*'s secrets file
    (mapped by :func:`repo_secrets_path`) to ``<ticket_dir>/secrets.env`` with
    mode ``0600``.  When the source does not exist, any stale copy is removed
    so that adding, editing or removing a secrets file takes effect on the next
    launch without a restart.  The file is copied, never bind-mounted: editors
    replace files by rename, and a bind would keep the old inode.

    Returns the target path when a secrets file was installed, otherwise
    ``None`` (callers then leave :data:`SECRETS_ENV_VAR` unset).

    Raises:
        SecretsError: The mapped path escapes *secrets_dir*, or the copy or
            stale-file removal failed.
    """
    resolved_dir = resolve_secrets_dir(secrets_dir, workspace_root)
    source = repo_secrets_path(repo_url, resolved_dir)
    # The sandbox masks the whole workspace root and binds the ticket directory
    # back at its canonical path.  A path built from a workspace root that is
    # itself reached through a symlink would name an alias that is gone inside
    # the sandbox, so the exported path would point at a file the agent cannot
    # read.
    ticket_dir = os.path.realpath(compute_ticket_dir(ticket_identifier, workspace_root))
    target = os.path.join(ticket_dir, _SECRETS_FILE)
    _check_containment(target, workspace_root)

    if source is not None and os.path.isfile(source):
        try:
            os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
            shutil.copyfile(source, target)
            os.chmod(target, 0o600)
        except FileNotFoundError as exc:
            # copyfile opens the source before it creates the target, so a
            # missing source means it was removed between the isfile check
            # and the open: the same case as no source at all.  A missing
            # target is a real failure and is not swallowed.
            if exc.filename != source:
                raise SecretsError(
                    f"Failed to install secrets file {source!r} at {target!r}: {exc}"
                ) from exc
        except OSError as exc:
            raise SecretsError(
                f"Failed to install secrets file {source!r} at {target!r}: {exc}"
            ) from exc
        else:
            return target

    try:
        os.remove(target)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise SecretsError(
            f"Failed to remove stale secrets file {target!r}: {exc}"
        ) from exc
    return None


def ensure_secrets_map(
    secrets: Mapping[str, str],
    ticket_identifier: str,
    workspace_root: str,
) -> str | None:
    """Write a built-in project's secrets map into the ticket's secrets file.

    The map is rendered as quoted shell assignments only here, at launch.  A
    non-empty map replaces any previous copy with a private (0600) temporary
    file and ``os.replace``; an empty map removes a stale copy so the variable
    is not exported.  Returns the target path when a file was installed.
    """
    ticket_dir = os.path.realpath(compute_ticket_dir(ticket_identifier, workspace_root))
    target = os.path.join(ticket_dir, _SECRETS_FILE)
    _check_containment(target, workspace_root)

    if not secrets:
        try:
            os.remove(target)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise SecretsError(
                f"Failed to remove stale secrets file {target!r}: {exc}"
            ) from exc
        return None

    payload = render_secrets(secrets).encode("utf-8")
    temporary_name: str | None = None
    parent = os.path.dirname(target)
    try:
        os.makedirs(parent, mode=0o700, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            dir=parent, prefix=f".{_SECRETS_FILE}.", suffix=".tmp"
        )
        with os.fdopen(descriptor, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(payload)
        os.replace(temporary_name, target)
        temporary_name = None
    except OSError as exc:
        raise SecretsError(
            f"Failed to install secrets file at {target!r}: {exc}"
        ) from exc
    finally:
        if temporary_name is not None:
            try:
                os.unlink(temporary_name)
            except OSError:
                pass
    return target


def _check_containment(workspace_path: str, workspace_root: str) -> str:
    """Verify *workspace_path* resides within *workspace_root* after symlink
    resolution.

    Returns the real path of *workspace_path* on success.

    Raises:
        PathContainmentError: If the resolved workspace path is not a child of
            the resolved workspace root.
    """
    real_root = os.path.realpath(workspace_root)
    real_path = os.path.realpath(workspace_path)

    # Normalise to avoid trailing-slash mismatches.
    if not real_path.startswith(real_root + os.sep) and real_path != real_root:
        raise PathContainmentError(
            f"Workspace path '{workspace_path}' (resolved to '{real_path}') "
            f"is not contained within workspace root '{workspace_root}' "
            f"(resolved to '{real_root}')"
        )

    return real_path


def _run_git(
    args: list[str],
    cwd: str | None = None,
    *,
    description: str = "git operation",
) -> subprocess.CompletedProcess[str]:
    """Run a git command and return the completed process.

    Args:
        args: Git command arguments (without the leading ``git``).
        cwd: Working directory for the command.
        description: Human-readable label used in error messages.

    Returns:
        The completed process.

    Raises:
        CloneFailed / BranchFailed: Depending on context, if the process exits
            with a non-zero code.
    """
    cmd = ["git"] + args
    logger.debug(
        "Running git: %s (cwd=%s)",
        " ".join(_redact_url(arg) for arg in cmd),
        cwd,
    )
    result = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        stderr_tail = result.stderr.strip().splitlines()
        tail = "\n".join(stderr_tail[-5:]) if stderr_tail else "(no stderr)"
        logger.error("Git %s failed (rc=%d): %s", description, result.returncode, tail)

        # Distinguish clone from branch by looking at the sub-command.
        if args[0] == "clone":
            raise CloneFailed(f"git clone failed (rc={result.returncode}): {tail}")
        raise BranchFailed(f"git {args[0]} failed (rc={result.returncode}): {tail}")

    return result


def _run_git_in_sandbox(
    workspace_path: str,
    args: list[str],
    hide_paths: list[str],
    *,
    tmp_path: str,
) -> subprocess.CompletedProcess[str]:
    """Run ``git <args>`` in *workspace_path* inside the sandbox.

    A ticket checkout is writable by the agent, so ``.git/config`` and
    ``.git/hooks`` are untrusted input.  ``git status`` starts whatever
    ``core.fsmonitor`` names and ``git switch`` runs ``post-checkout``, so a
    host invocation would execute agent-written programs outside bwrap.
    Running the same commands through :func:`run_in_sandbox` keeps them inside
    the boundary the agent itself runs in.

    Only *hide_paths* and *tmp_path* are passed.  These commands need nothing
    else, and the setup script's write mounts, secrets file and attachments
    mount would widen what a hook spawned here can reach.

    The process is killed and :class:`_SandboxGitTimeout` raised when it
    exceeds :data:`SANDBOX_GIT_TIMEOUT_SECONDS`, so callers can stop rather
    than treat a killed command as an ordinary failure.  ``dirty_summary``
    turns it into its "could not verify" summary; ``_git_switch_branch``
    raises :class:`BranchFailed` without a second attempt.

    Args:
        workspace_path: Host path to the checkout; mounted read-write and used
            as the working directory inside the sandbox.
        args: Git arguments without the leading ``git``.
        hide_paths: Host paths to conceal inside the sandbox.
        tmp_path: Host path to the per-ticket tmp directory, mounted at
            ``/tmp`` inside the sandbox.  Must exist on the host.

    Returns:
        A :class:`subprocess.CompletedProcess` with decoded ``stdout`` and
        ``stderr``.
    """
    cmd = ["git", *args]
    logger.debug(
        "Running sandboxed git: %s (cwd=%s)",
        " ".join(_redact_url(arg) for arg in cmd),
        workspace_path,
    )

    proc = run_in_sandbox(
        cmd=cmd,
        workspace_path=workspace_path,
        tmp_path=tmp_path,
        hide_paths=hide_paths,
        env={"HOME": os.environ.get("HOME", str(Path.home()))},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    try:
        stdout_bytes, stderr_bytes = proc.communicate(
            timeout=SANDBOX_GIT_TIMEOUT_SECONDS
        )
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        try:
            _, stderr_bytes = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            stderr_bytes = b""
        logger.error(
            "Sandboxed git %s timed out after %ss in %s",
            args[0],
            SANDBOX_GIT_TIMEOUT_SECONDS,
            workspace_path,
        )
        raise _SandboxGitTimeout(
            f"git {args[0]} timed out after {SANDBOX_GIT_TIMEOUT_SECONDS}s\n"
            + _tail(stderr_bytes.decode(errors="replace"))
        ) from exc

    return subprocess.CompletedProcess(
        cmd,
        proc.returncode,
        stdout_bytes.decode(errors="replace"),
        stderr_bytes.decode(errors="replace"),
    )


def _run_setup_script(
    workspace_path: str,
    hide_paths: list[str],
    on_subprocess: Callable[[subprocess.Popen[bytes]], None] | None = None,
    extra_rw_paths: list[str] | None = None,
    dir_map: list[tuple[str, str]] | None = None,
    secrets_file: str | None = None,
    *,
    tmp_path: str,
) -> None:
    """Run ``.symphony/setup`` inside the sandbox.

    Args:
        workspace_path: Host path to the workspace directory.
        hide_paths: Paths to conceal inside the sandbox.
        on_subprocess: Optional callback invoked with the Popen handle
            immediately after launch, for external cancellation.
        extra_rw_paths: Additional host paths to bind read-write inside the
            sandbox.
        dir_map: Pre-resolved ``(host_source, sandbox_dest)`` bind pairs from
            :func:`ensure_dir_map`; both sides must exist on the host.
        secrets_file: Host path to the per-ticket secrets file installed by
            :func:`ensure_secrets_file`, exported as :data:`SECRETS_ENV_VAR`.
            ``None`` leaves the variable unset.
        tmp_path: Host path to the per-ticket tmp directory, mounted at
            ``/tmp`` inside the sandbox.  Must exist on the host (bwrap
            ``--bind`` is fatal otherwise).

    Raises:
        SetupFailed: If the script exits with a non-zero code or times out.
    """
    setup_path = os.path.join(workspace_path, ".symphony", "setup")
    if not os.path.isfile(setup_path) or not os.access(setup_path, os.X_OK):
        logger.debug("No executable .symphony/setup found at %s – skipping", setup_path)
        return

    logger.info("Running .symphony/setup for workspace %s", workspace_path)

    env = {"HOME": os.environ.get("HOME", str(Path.home()))}
    if secrets_file:
        env[SECRETS_ENV_VAR] = secrets_file

    proc = run_in_sandbox(
        cmd=["./.symphony/setup"],
        workspace_path=workspace_path,
        tmp_path=tmp_path,
        hide_paths=hide_paths,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        extra_rw_paths=extra_rw_paths or [],
        dir_map=dir_map,
    )

    if on_subprocess is not None:
        on_subprocess(proc)

    try:
        stdout_bytes, stderr_bytes = proc.communicate(timeout=SETUP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            _, stderr_bytes = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            stderr_bytes = b"(timed out collecting stderr)"
        stderr_text = (
            stderr_bytes.decode(errors="replace")
            if isinstance(stderr_bytes, bytes)
            else str(stderr_bytes)
        )
        raise SetupFailed(
            f".symphony/setup timed out after {SETUP_TIMEOUT_SECONDS}s\n"
            f"stderr tail:\n{_tail(stderr_text)}"
        )

    stderr_text = stderr_bytes.decode(errors="replace") if stderr_bytes else ""

    if proc.returncode != 0:
        logger.error(
            ".symphony/setup failed (rc=%d) for workspace %s",
            proc.returncode,
            workspace_path,
        )
        raise SetupFailed(
            f".symphony/setup exited with code {proc.returncode}\n"
            f"stderr tail:\n{_tail(stderr_text)}"
        )

    logger.info(
        ".symphony/setup completed successfully for workspace %s", workspace_path
    )


def start_serve(
    workspace_path: str,
    hide_paths: list[str],
    extra_rw_paths: list[str] | None = None,
    dir_map: list[tuple[str, str]] | None = None,
    secrets_file: str | None = None,
    *,
    tmp_path: str,
) -> subprocess.Popen[bytes]:
    """Launch ``.symphony/serve`` inside the sandbox and return the Popen handle.

    Unlike :func:`_run_setup_script`, this function does **not** wait for the
    process to finish — ``.symphony/serve`` is expected to be a long-running
    process.  The caller is responsible for managing the process lifetime
    (draining/closing pipes, killing, waiting).

    Args:
        workspace_path: Host path to the workspace directory.
        hide_paths: Paths to conceal inside the sandbox.
        extra_rw_paths: Additional host paths to bind read-write inside the
            sandbox.
        dir_map: Pre-resolved ``(host_source, sandbox_dest)`` bind pairs from
            :func:`ensure_dir_map`; both sides must exist on the host.
        secrets_file: Host path to the per-ticket secrets file installed by
            :func:`ensure_secrets_file`, exported as :data:`SECRETS_ENV_VAR`.
            ``None`` leaves the variable unset.
        tmp_path: Host path to the per-ticket tmp directory, mounted at
            ``/tmp`` inside the sandbox.  Must exist on the host (bwrap
            ``--bind`` is fatal otherwise).

    Returns:
        A :class:`~subprocess.Popen` instance for the sandboxed serve process.
        Both ``stdout`` and ``stderr`` are :data:`subprocess.PIPE` so the
        caller can capture stderr tail on early failure.

    Raises:
        ServeScriptMissing: If ``.symphony/serve`` is absent or not executable.
        FileNotFoundError: If ``bwrap`` is not available on ``$PATH``.
    """
    serve_path = os.path.join(workspace_path, ".symphony", "serve")
    if not os.path.isfile(serve_path) or not os.access(serve_path, os.X_OK):
        raise ServeScriptMissing(
            f".symphony/serve is missing or not executable at {serve_path}"
        )

    logger.info("Launching .symphony/serve for workspace %s", workspace_path)

    env = {"HOME": os.environ.get("HOME", str(Path.home()))}
    if secrets_file:
        env[SECRETS_ENV_VAR] = secrets_file

    return run_in_sandbox(
        cmd=["./.symphony/serve"],
        workspace_path=workspace_path,
        tmp_path=tmp_path,
        hide_paths=hide_paths,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        extra_rw_paths=extra_rw_paths or [],
        dir_map=dir_map,
    )


def run_stop_script(
    workspace_path: str,
    hide_paths: list[str],
    extra_rw_paths: list[str] | None = None,
    dir_map: list[tuple[str, str]] | None = None,
    secrets_file: str | None = None,
    *,
    tmp_path: str,
) -> tuple[int | None, str] | None:
    """Run ``.symphony/stop`` inside the sandbox and wait for it to finish.

    The counterpart of :func:`start_serve`, with the same mounts and
    environment.  It exists because killing the serve's bwrap only removes
    processes: a serve such as ``docker compose up -d`` starts containers
    outside the sandbox's process tree, which only the repo's own script can
    undo.

    The script is repo code, so it runs inside the sandbox and never on the
    host, exactly like ``.symphony/setup`` and ``.symphony/serve``.

    Args:
        workspace_path: Host path to the workspace directory.
        hide_paths: Paths to conceal inside the sandbox.
        extra_rw_paths: Additional host paths to bind read-write inside the
            sandbox.
        dir_map: Pre-resolved ``(host_source, sandbox_dest)`` bind pairs from
            :func:`ensure_dir_map`; both sides must exist on the host.
        secrets_file: Host path to the per-ticket secrets file installed by
            :func:`ensure_secrets_file`, exported as :data:`SECRETS_ENV_VAR`.
            ``None`` leaves the variable unset.
        tmp_path: Host path to the per-ticket tmp directory, mounted at
            ``/tmp`` inside the sandbox.  Must exist on the host (bwrap
            ``--bind`` is fatal otherwise).

    Returns:
        ``None`` when there is no executable ``.symphony/stop``, which is the
        normal case and not a failure.  Otherwise the exit code and the tail
        of its stderr; the exit code is ``None`` when the script was killed
        at :data:`STOP_TIMEOUT_SECONDS`.

    Raises:
        OSError: If the sandbox could not be started.  Without bwrap that is
            the process launch itself (``bwrap`` missing, or a script with no
            interpreter line); with bwrap the sandbox reports its own failures
            through the exit code instead.
    """
    stop_path = os.path.join(workspace_path, ".symphony", "stop")
    if not os.path.isfile(stop_path) or not os.access(stop_path, os.X_OK):
        logger.debug("No executable .symphony/stop found at %s – skipping", stop_path)
        return None

    logger.info("Running .symphony/stop for workspace %s", workspace_path)

    env = {"HOME": os.environ.get("HOME", str(Path.home()))}
    if secrets_file:
        env[SECRETS_ENV_VAR] = secrets_file

    # Nothing reads the script's stdout and the pipe would fill once the
    # script prints enough, which would hang it until the time limit; only
    # stderr is captured, for the comment on a failed stop.
    proc = run_in_sandbox(
        cmd=["./.symphony/stop"],
        workspace_path=workspace_path,
        tmp_path=tmp_path,
        hide_paths=hide_paths,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        extra_rw_paths=extra_rw_paths or [],
        dir_map=dir_map,
    )

    try:
        _, stderr_bytes = proc.communicate(timeout=STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            _, stderr_bytes = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            stderr_bytes = b"(timed out collecting stderr)"
        stderr_text = stderr_bytes.decode(errors="replace")
        logger.error(
            ".symphony/stop timed out for workspace %s and was killed", workspace_path
        )
        return None, _tail(stderr_text)

    stderr_text = stderr_bytes.decode(errors="replace")
    if proc.returncode == 0:
        logger.info(
            ".symphony/stop completed successfully for workspace %s", workspace_path
        )
    else:
        logger.error(
            ".symphony/stop failed (rc=%s) for workspace %s",
            proc.returncode,
            workspace_path,
        )
    return proc.returncode, _tail(stderr_text)


def _tail(text: str, lines: int = 20) -> str:
    """Return the last *lines* lines of *text*."""
    if not text:
        return "(no stderr)"
    all_lines = text.strip().splitlines()
    return "\n".join(all_lines[-lines:]) if all_lines else "(no stderr)"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _git_switch_branch(
    branch_name: str,
    workspace_path: str,
    hide_paths: list[str],
    *,
    tmp_path: str,
) -> None:
    """Switch to *branch_name*, creating it if it does not exist.

    Tries ``git switch <branch>`` first (which auto-creates from a matching
    remote).  If that fails, falls back to ``git switch -c <branch>``.  Both
    attempts run inside the sandbox: ``git switch`` executes the checkout's
    ``post-checkout`` hook, which the agent can write.

    Raises:
        BranchFailed: If both attempts fail or either times out.
    """
    # Attempt 1: plain switch (works if branch exists locally or on remote).
    # ``--`` terminates option parsing so a branch name beginning with ``-``
    # cannot be interpreted as a git option.
    try:
        result = _run_git_in_sandbox(
            workspace_path,
            ["switch", "--", branch_name],
            hide_paths,
            tmp_path=tmp_path,
        )
    except _SandboxGitTimeout as exc:
        raise BranchFailed(f"git switch {branch_name} timed out: {exc}") from exc
    if result.returncode == 0:
        logger.debug("Switched to existing branch '%s'", branch_name)
        return

    logger.debug(
        "git switch '%s' failed (rc=%d), trying -c: %s",
        branch_name,
        result.returncode,
        result.stderr.strip().splitlines()[-1]
        if result.stderr.strip()
        else "(no stderr)",
    )

    # Attempt 2: create a new branch from HEAD.  ``--`` after the branch name
    # terminates option parsing (``git switch -c -- <name>`` is not valid
    # syntax); the value is already attached to ``-c`` so it is never treated
    # as an option.
    try:
        result = _run_git_in_sandbox(
            workspace_path,
            ["switch", "-c", branch_name, "--"],
            hide_paths,
            tmp_path=tmp_path,
        )
    except _SandboxGitTimeout as exc:
        raise BranchFailed(f"git switch -c {branch_name} timed out: {exc}") from exc
    if result.returncode != 0:
        stderr_tail = result.stderr.strip().splitlines()
        tail = "\n".join(stderr_tail[-5:]) if stderr_tail else "(no stderr)"
        raise BranchFailed(
            f"git switch -c {branch_name} failed (rc={result.returncode}): {tail}"
        )

    logger.debug("Created and switched to new branch '%s'", branch_name)


def _git_failure_summary(command: str, stderr: str) -> str:
    """Build a short dirty summary for a failed *command*.

    Kept small — the summary is destined for a tracker comment.
    """
    stderr_tail = stderr.strip().splitlines()
    tail = "\n".join(stderr_tail[-3:]) if stderr_tail else "(no stderr)"
    return f"Could not verify workspace state (`{command}` failed): {tail}"


def dirty_summary(
    path: str,
    hide_paths: list[str],
    *,
    tmp_path: str,
) -> str | None:
    """Return a short Markdown summary of uncommitted work at *path*.

    Returns ``None`` when there is nothing to protect: *path* is not a
    directory, or the workspace is clean — ``git status --porcelain`` is
    empty, ``git rev-list --ignore-missing HEAD --branches --not --remotes``
    is empty (no local-only commits on any branch or on a detached ``HEAD``)
    and ``git stash list`` is empty.

    Otherwise returns a short human-readable summary suitable for a tracker
    comment: counts of uncommitted files, commits not on any remote and stash
    entries, plus up to 10 ``git status --porcelain`` lines in a fenced block.

    All three commands run inside the sandbox through
    :func:`_run_git_in_sandbox`, because the checkout's ``core.fsmonitor``
    program is agent-writable.  If any command fails or times out (e.g. the
    path is not a repository), the workspace is treated as dirty and the
    summary says so — conservative, since the caller can decide to override.

    Args:
        path: Host path to the checkout being inspected.
        hide_paths: Host paths to conceal inside the sandbox.
        tmp_path: Host path to the per-ticket tmp directory, mounted at ``/tmp``
            inside the sandbox.  Must exist on the host.
    """
    if not os.path.isdir(path):
        return None

    # Check 1: working tree and index.  Pass --untracked-files=normal
    # explicitly so a status.showUntrackedFiles=no config (repo or global)
    # cannot hide untracked work — a false "clean" would let the workspace
    # be deleted.
    try:
        result = _run_git_in_sandbox(
            path,
            ["status", "--porcelain", "--untracked-files=normal"],
            hide_paths,
            tmp_path=tmp_path,
        )
    except Exception as exc:
        logger.debug("git status failed during dirtiness check", exc_info=True)
        return f"Could not verify workspace state (`git status` errored: {exc})."
    if result.returncode != 0:
        return _git_failure_summary("git status", result.stderr)
    dirty_files = [line for line in result.stdout.splitlines() if line.strip()]

    # Check 2: local-only commits.  List every local branch (--branches) plus
    # an explicit HEAD, because the agent may commit to a side branch while
    # HEAD sits on a remote-backed branch, or leave HEAD detached with commits
    # no branch points at.  Compare against ALL remote-tracking refs
    # (--not --remotes), not just the current branch's upstream (@{u}).
    # --ignore-missing keeps the command exit-0 with no output on a repository
    # that has no commit yet, where HEAD does not resolve and rev-list would
    # otherwise fail.  No --tags: a tag on a commit no remote branch holds is
    # deliberate release tooling, not unmirrored work.  In no-push setups
    # local-only commits are the only copy of the agent's work, so every local
    # branch must be considered before we call the workspace clean.
    try:
        result = _run_git_in_sandbox(
            path,
            [
                "rev-list",
                "--ignore-missing",
                "HEAD",
                "--branches",
                "--not",
                "--remotes",
            ],
            hide_paths,
            tmp_path=tmp_path,
        )
    except Exception as exc:
        logger.debug("git rev-list failed during dirtiness check", exc_info=True)
        return f"Could not verify workspace state (`git rev-list` errored: {exc})."
    if result.returncode != 0:
        return _git_failure_summary("git rev-list", result.stderr)
    unpushed_commits = [line for line in result.stdout.splitlines() if line.strip()]

    # Check 3: stash entries.  A stash lives under refs/stash, which rev-list
    # cannot reach through --branches or HEAD, so without this check a
    # checkout whose only work is a stash would be deleted.  One output line
    # is one entry; the count belongs in the summary so the human reading the
    # refusal knows what is at risk.  A stash is not a commit, hence its own
    # count rather than adding to the commit total.
    try:
        result = _run_git_in_sandbox(
            path,
            ["stash", "list"],
            hide_paths,
            tmp_path=tmp_path,
        )
    except Exception as exc:
        logger.debug("git stash list failed during dirtiness check", exc_info=True)
        return f"Could not verify workspace state (`git stash list` errored: {exc})."
    if result.returncode != 0:
        return _git_failure_summary("git stash list", result.stderr)
    stashes = [line for line in result.stdout.splitlines() if line.strip()]

    if not dirty_files and not unpushed_commits and not stashes:
        return None

    n_files = len(dirty_files)
    n_commits = len(unpushed_commits)
    summary = (
        f"{n_files} uncommitted file{'' if n_files == 1 else 's'}, "
        f"{n_commits} commit{'' if n_commits == 1 else 's'} not on any remote."
    )
    if stashes:
        n_stashes = len(stashes)
        summary += f" {n_stashes} stash entr{'y' if n_stashes == 1 else 'ies'}."
    if dirty_files:
        block = "\n".join(dirty_files[:10])
        summary += f"\n\n```text\n{block}\n```"
    return summary


def clone_workspace(
    ticket_identifier: str,
    repo_url: str,
    workspace_root: str,
    sandbox_hide_paths: list[str],
    *,
    tmp_path: str,
) -> str:
    """Clone the repository for *ticket_identifier*.

    1. Compute the workspace path (``<ticket_dir>/repo``, sanitizing the
       identifier) and verify it is within *workspace_root*.
    2. Clone the repository into ``repo/`` if it does not already exist.
    3. If ``repo/`` exists, inspect it with :func:`dirty_summary` inside the
       sandbox.  No unsaved work means the checkout can be deleted and cloned
       again from *repo_url*; any summary (unsaved work, or "could not verify")
       means it is kept unchanged.

    .. note::
       Clone has no ``-b`` — it checks out the remote's default branch.
       Branch selection is performed later by :func:`finalize_workspace`.

    Args:
        ticket_identifier: Human-readable ticket ID (e.g. ``TEAM-42``).
        repo_url: Git clone URL (supports local paths for testing).
        workspace_root: Root directory under which all workspaces live.
        sandbox_hide_paths: Paths to conceal inside the sandbox when an
            existing checkout is inspected with :func:`dirty_summary`.
        tmp_path: Host path to the per-ticket tmp directory, mounted at
            ``/tmp`` inside the sandbox.  Must exist on the host.

    Returns:
        The real path to the cloned workspace.

    Raises:
        PathContainmentError: If the computed workspace path escapes
            *workspace_root*.
        CloneFailed: If *repo_url* begins with ``-`` or ``git clone`` fails
            (initial clone or replacement clone).
    """
    # Reject a repo_url that git would parse as an option.  The URL comes from
    # the tracker's project external link, so it is untrusted input.
    if repo_url.startswith("-"):
        raise CloneFailed(f"Invalid repo_url {repo_url!r}: must not begin with '-'")

    # 1. Compute and validate workspace path
    workspace_path = compute_workspace_path(ticket_identifier, workspace_root)
    real_path = _check_containment(workspace_path, workspace_root)

    # 2. Clone if the workspace does not exist.
    if not os.path.isdir(real_path):
        logger.info("Cloning %s into %s", _redact_url(repo_url), real_path)
        _run_git(
            ["clone", "--", repo_url, real_path],
            description="clone",
        )
        return real_path

    # 3. An existing checkout is not trustworthy even when it looks clean: the
    # agent could have written .git/config (core.fsmonitor) or a hook that a
    # later git command would run, and it may sit on an old default branch.
    # Cloning again is therefore the normal path, not a recovery.  It is also
    # how a corrected .symphony/config.yaml on the remote reaches a ticket that
    # failed with "Invalid project config", because that retry runs the initial
    # pipeline again.  Only unsaved work justifies keeping the old checkout.
    summary = dirty_summary(real_path, sandbox_hide_paths, tmp_path=tmp_path)
    if summary is not None:
        logger.info("Workspace %s has unsaved work — keeping it", real_path)
        return real_path

    logger.info("Workspace %s has no unsaved work — cloning it again", real_path)
    try:
        _rmtree_with_retry(real_path)
    except OSError as exc:
        raise CloneFailed(
            f"Could not delete workspace {real_path} before re-cloning it: {exc}"
        ) from exc
    _run_git(
        ["clone", "--", repo_url, real_path],
        description="clone (replace)",
    )
    return real_path


def finalize_workspace(
    workspace_path: str,
    ticket_identifier: str,
    branch_name: str | None,
    sandbox_hide_paths: list[str],
    on_subprocess: Callable[[subprocess.Popen[bytes]], None] | None = None,
    sandbox_extra_rw_paths: list[str] | None = None,
    sandbox_dir_map: list[tuple[str, str]] | None = None,
    sandbox_secrets_file: str | None = None,
    auto_branch: bool = True,
    *,
    tmp_path: str,
) -> None:
    """Finalize a cloned workspace for *ticket_identifier*.

    1. Determine the target branch name (default: ``symphony/<id_lower>``).
    2. Switch to (or create) the target branch (skipped when ``auto_branch``
       is false — the workspace stays on whatever :func:`clone_workspace`
       checked out).
    3. Run ``.symphony/setup`` inside the sandbox if present and executable.

    This function is idempotent: re-calling it on an existing workspace will
    switch to the right branch (when ``auto_branch`` is true) and re-run setup.

    Args:
        workspace_path: Real path to the cloned workspace (from
            :func:`clone_workspace`).
        ticket_identifier: Human-readable ticket ID (e.g. ``TEAM-42``).
        branch_name: Target branch name.  If ``None``, defaults to
            ``symphony/<identifier_lower>``. Ignored when ``auto_branch`` is
            false.
        sandbox_hide_paths: Paths to conceal inside the sandbox when running
            the setup script.
        on_subprocess: Optional callback invoked with the Popen handle of the
            setup script (if any), for external cancellation.
        sandbox_extra_rw_paths: Additional host paths to bind read-write inside
            the sandbox when running the setup script.
        sandbox_dir_map: Pre-resolved ``(host_source, sandbox_dest)`` bind
            pairs from :func:`ensure_dir_map` for the setup script's sandbox.
        sandbox_secrets_file: Host path to the per-ticket secrets file from
            :func:`ensure_secrets_file`, exported to the setup script's
            sandbox as :data:`SECRETS_ENV_VAR`.  ``None`` leaves it unset.
        auto_branch: If true (default), switch to a per-ticket branch after
            cloning. If false, skip the branch switch entirely and leave the
            workspace on the cloned default branch.
        tmp_path: Host path to the per-ticket tmp directory, mounted at
            ``/tmp`` inside the sandbox.  Must exist on the host (bwrap
            ``--bind`` is fatal otherwise).

    Raises:
        BranchFailed: If ``git switch`` fails.
        SetupFailed: If ``.symphony/setup`` fails or times out.
    """
    # Determine the target branch name (only relevant when auto_branch is on).
    if branch_name is None:
        branch_name = f"{_DEFAULT_BRANCH_PREFIX}{ticket_identifier.lower()}"

    # 1. Switch to (or create) the target branch — unless disabled.
    if auto_branch:
        logger.info("Switching to branch '%s' in %s", branch_name, workspace_path)
        _git_switch_branch(
            branch_name,
            workspace_path,
            sandbox_hide_paths,
            tmp_path=tmp_path,
        )
    else:
        logger.info(
            "auto_branch disabled — staying on cloned default branch in %s",
            workspace_path,
        )

    # 2. Run setup script if present
    _run_setup_script(
        workspace_path,
        sandbox_hide_paths,
        on_subprocess=on_subprocess,
        extra_rw_paths=sandbox_extra_rw_paths,
        dir_map=sandbox_dir_map,
        secrets_file=sandbox_secrets_file,
        tmp_path=tmp_path,
    )


def prepare(
    ticket_identifier: str,
    repo_url: str,
    branch_name: str | None,
    workspace_root: str,
    sandbox_hide_paths: list[str],
    on_subprocess: Callable[[subprocess.Popen[bytes]], None] | None = None,
    sandbox_extra_rw_paths: list[str] | None = None,
    sandbox_dir_map: list[tuple[str, str]] | None = None,
    sandbox_secrets_file: str | None = None,
    auto_branch: bool = True,
) -> str:
    """Prepare a workspace for *ticket_identifier*.

    Thin wrapper that calls :func:`clone_workspace` followed by
    :func:`finalize_workspace`.  See those functions for full documentation
    of each step.

    Also creates the per-ticket attachments and tmp directories at
    ``<workspace_root>/<sanitized_identifier>/{attachments,tmp}/`` with
    mode 0700.  The tmp directory is created **before** the clone runs,
    because the sandboxed git checks in :func:`clone_workspace` and the setup
    script both bind it at ``/tmp``.

    Returns:
        The real path to the prepared workspace.

    Raises:
        PathContainmentError: If the computed workspace path escapes
            *workspace_root*.
        CloneFailed: If ``git clone`` fails (initial or replacement clone).
        BranchFailed: If ``git switch`` fails.
        SetupFailed: If ``.symphony/setup`` fails or times out.
    """
    # The tmp dir must exist before both the sandboxed git checks and the setup
    # script run — bwrap --bind is fatal when the source is missing.
    tmp_path = ensure_tmp_dir(ticket_identifier, workspace_root)

    real_path = clone_workspace(
        ticket_identifier,
        repo_url,
        workspace_root,
        sandbox_hide_paths,
        tmp_path=tmp_path,
    )

    finalize_workspace(
        workspace_path=real_path,
        ticket_identifier=ticket_identifier,
        branch_name=branch_name,
        sandbox_hide_paths=sandbox_hide_paths,
        on_subprocess=on_subprocess,
        sandbox_extra_rw_paths=sandbox_extra_rw_paths,
        sandbox_dir_map=sandbox_dir_map,
        sandbox_secrets_file=sandbox_secrets_file,
        auto_branch=auto_branch,
        tmp_path=tmp_path,
    )

    # Ensure the per-ticket attachments directory exists.
    ensure_attachments_dir(ticket_identifier, workspace_root)

    return real_path


def _chmod_dirs_below(fd: int) -> None:
    """Add owner read/write/execute to every real directory below *fd*.

    *fd* is an open directory descriptor.  Children are opened relative to
    their parent with ``O_NOFOLLOW``, so a symlink — including one swapped in
    during the walk — is never followed and nothing outside the tree is
    touched.  Only directories are chmodded, never files.  A failure on one
    entry is skipped; the caller's retried ``rmtree`` surfaces anything that
    still matters.
    """
    try:
        with os.scandir(fd) as entries:
            for entry in entries:
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if not is_dir:
                    continue
                try:
                    child_fd = os.open(
                        entry.name,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=fd,
                    )
                except OSError:
                    continue
                try:
                    os.fchmod(
                        child_fd,
                        stat.S_IMODE(os.fstat(child_fd).st_mode)
                        | stat.S_IRUSR
                        | stat.S_IWUSR
                        | stat.S_IXUSR,
                    )
                    _chmod_dirs_below(child_fd)
                except OSError:
                    continue
                finally:
                    try:
                        os.close(child_fd)
                    except OSError:
                        pass
    except OSError:
        return


def _make_tree_dirs_owner_writable(ticket_dir: str) -> None:
    """Make every directory in *ticket_dir* owner-writable, without symlinks.

    Used before retrying a ``shutil.rmtree`` that hit a read-only tree (for
    example a Go module cache with mode ``0555``).  The tree is walked by file
    descriptor: the root is opened with ``O_NOFOLLOW`` and every child is
    opened relative to its parent, so neither path-based lookups nor symlinks
    can lead outside *ticket_dir*.  Files are left untouched, and permissions
    are not restored because the tree is about to be deleted.

    Individual failures are skipped; if the tree cannot be opened at all the
    function returns quietly and the caller's retried ``rmtree`` reports the
    real error.
    """
    try:
        root_fd = os.open(ticket_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        try:
            os.fchmod(
                root_fd,
                stat.S_IMODE(os.fstat(root_fd).st_mode)
                | stat.S_IRUSR
                | stat.S_IWUSR
                | stat.S_IXUSR,
            )
        except OSError:
            pass
        _chmod_dirs_below(root_fd)
    finally:
        try:
            os.close(root_fd)
        except OSError:
            pass


def _rmtree_with_retry(path: str) -> None:
    """Remove *path* recursively, retrying once after granting owner access.

    Agents leave read-only directories behind (a Go module cache is mode
    ``0555``), and an ignored cache does not make a checkout dirty, so both
    ``remove`` and the re-clone of a clean checkout can meet one.  The retry
    walks by descriptor with ``O_NOFOLLOW``, so a symlink is unlinked rather
    than followed (see :func:`_make_tree_dirs_owner_writable`).
    """
    try:
        shutil.rmtree(path, ignore_errors=False)
    except PermissionError:
        logger.info(
            "Ticket directory %s contains read-only directories; granting "
            "owner access and retrying",
            path,
        )
        _make_tree_dirs_owner_writable(path)
        shutil.rmtree(path)


def remove(
    ticket_identifier: str,
    workspace_root: str,
) -> None:
    """Delete the per-ticket directory (repo, attachments, tmp) for
    *ticket_identifier*.

    Idempotent — no error if the ticket directory is already gone.  Read-only
    directory trees inside the ticket dir are made writable as needed so a
    failed removal does not orphan the directory (the orchestrator has already
    dropped the state entry by the time it calls this).

    Args:
        ticket_identifier: Human-readable ticket ID.
        workspace_root: Root directory for workspaces.

    Raises:
        PathContainmentError: If the computed path escapes *workspace_root*.
        OSError: If the tree still cannot be removed.
    """
    ticket_dir = compute_ticket_dir(ticket_identifier, workspace_root)

    # Verify containment before removing anything.
    _check_containment(ticket_dir, workspace_root)

    if os.path.isdir(ticket_dir):
        logger.info("Removing ticket directory %s", ticket_dir)
        _rmtree_with_retry(ticket_dir)
        logger.info("Ticket directory %s removed", ticket_dir)
    else:
        logger.debug(
            "Ticket directory %s does not exist – nothing to remove", ticket_dir
        )
