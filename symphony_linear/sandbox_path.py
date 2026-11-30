"""PATH resolution shared by sandbox execution and startup validation."""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping


_FALLBACK_PATH = "/usr/local/bin:/usr/bin:/bin"


def resolve_sandbox_path(env: Mapping[str, str] | None = None) -> str:
    """Return the PATH that a sandboxed command will receive.

    An explicit ``PATH`` in *env* takes precedence over
    ``SYMPHONY_SANDBOX_PATH``, which in turn takes precedence over the
    daemon's own ``PATH``. The hard-coded fallback is used when none is set.
    """
    if env is not None and "PATH" in env:
        return env["PATH"]
    if "SYMPHONY_SANDBOX_PATH" in os.environ:
        return os.environ["SYMPHONY_SANDBOX_PATH"]
    if "PATH" in os.environ:
        return os.environ["PATH"]
    return _FALLBACK_PATH


def agent_binary_error(agent: str) -> str | None:
    """Return a readable error when *agent* is not on the sandbox PATH.

    The startup check in ``cli.main`` and the web UI settings page's save
    check must agree on which agents the daemon would accept, so the lookup
    lives here once.  ``None`` means the binary was found; anything else is
    the message the caller shows.
    """
    sandbox_path = resolve_sandbox_path()
    if shutil.which(agent, path=sandbox_path) is not None:
        return None
    return (
        f"Configured agent binary {agent!r} was not found on sandbox PATH "
        f"{sandbox_path!r}. Install it there, set SYMPHONY_SANDBOX_PATH, or "
        f"choose another 'agent' value in config.yaml."
    )
