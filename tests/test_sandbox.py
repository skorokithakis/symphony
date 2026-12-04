"""Integration tests for the bwrap sandbox wrapper.

These tests require ``bwrap`` to be installed and user namespaces to be
available.  They are marked ``pytest.mark.integration`` so they can be
skipped on CI environments where bwrap is not available:

.. code-block:: bash

    pytest -m "not integration"   # skip integration tests
    pytest -m integration         # run only integration tests
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from symphony_linear.sandbox import run_in_sandbox
from symphony_linear.workspace import WorkspaceError

pytestmark = pytest.mark.integration

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"
SMOKE_SCRIPT = FIXTURE_DIR / "smoke_test.sh"


def _bwrap_available() -> bool:
    return shutil.which("bwrap") is not None


def _require_bwrap() -> None:
    if not _bwrap_available():
        pytest.skip("bwrap not available")


def _make_ticket_tmp(tmp_path: Path) -> Path:
    """Create and return an existing per-ticket tmp dir for sandbox tests.

    bwrap ``--bind`` is fatal when the source dir is missing, so every
    integration test must hand run_in_sandbox a directory that exists.
    """
    ticket_tmp = tmp_path / "ticket-tmp"
    ticket_tmp.mkdir(exist_ok=True)
    return ticket_tmp


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestRunInSandbox:
    """Test the basic sandbox launch and smoke-test fixture."""

    def test_smoke_fixture_passes(self, tmp_path: Path) -> None:
        """Run the smoke-test fixture inside the sandbox and verify it exits 0."""
        _require_bwrap()

        workspace = tmp_path / "workspace"
        workspace.mkdir()

        hide = [
            str(Path("~/.ssh").expanduser()),
            str(Path("~/.gnupg").expanduser()),
            "/run/docker.sock",  # real path after symlink resolution
            "/var/run/docker.sock",  # will be expanded to /run/docker.sock
        ]

        env = {
            "HOME": str(Path.home()),
            "SMOKE_WORKSPACE": str(workspace),
            "SMOKE_HIDE_PATHS": ":".join(hide),
        }

        proc = run_in_sandbox(
            cmd=["bash", str(SMOKE_SCRIPT)],
            workspace_path=str(workspace),
            tmp_path=str(_make_ticket_tmp(tmp_path)),
            hide_paths=hide,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        stdout, stderr = proc.communicate(timeout=60)
        exit_code = proc.returncode

        # Print for debugging on failure
        if exit_code != 0:
            print(f"--- STDOUT ---\n{stdout.decode(errors='replace')}")
            print(f"--- STDERR ---\n{stderr.decode(errors='replace')}")

        assert exit_code == 0, (
            f"Smoke test failed with exit code {exit_code}\n"
            f"stdout:\n{stdout.decode(errors='replace')}\n"
            f"stderr:\n{stderr.decode(errors='replace')}"
        )

    def test_workspace_isolation(self, tmp_path: Path) -> None:
        """Verify the workspace is writable but /etc is not."""
        _require_bwrap()

        workspace = tmp_path / "workspace"
        workspace.mkdir()

        proc = run_in_sandbox(
            cmd=[
                "bash",
                "-c",
                (
                    f'echo ok > "{workspace}/test" && '
                    f'echo fail > /etc/test 2>/dev/null && echo "FAILED" || echo "PASS"'
                ),
            ],
            workspace_path=str(workspace),
            tmp_path=str(_make_ticket_tmp(tmp_path)),
            hide_paths=[],
            env={"HOME": str(Path.home())},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        stdout, stderr = proc.communicate(timeout=30)
        output = stdout.decode(errors="replace").strip()

        assert proc.returncode == 0
        assert "PASS" in output, f"Expected PASS, got: {output}"
        assert (workspace / "test").read_text().strip() == "ok"

    def test_paths_are_masked(self, tmp_path: Path) -> None:
        """Verify that hide_paths are effectively masked inside the sandbox."""
        _require_bwrap()

        # Create a dummy directory and file on the host to test masking
        secret_dir = tmp_path / "secret_dir"
        secret_dir.mkdir()
        (secret_dir / "key.txt").write_text("super-secret")

        secret_file = tmp_path / "secret.txt"
        secret_file.write_text("super-secret")

        workspace = tmp_path / "workspace"
        workspace.mkdir()

        hide = [str(secret_dir), str(secret_file)]

        proc = run_in_sandbox(
            cmd=[
                "bash",
                "-c",
                (
                    # Check directory is empty/doesn't contain our file
                    f'if [[ -f "{secret_dir}/key.txt" ]]; then echo "DIR_VISIBLE"; '
                    f'elif [[ -d "{secret_dir}" ]]; then '
                    f'  count=$(ls -A "{secret_dir}" 2>/dev/null | wc -l); '
                    f'  [[ $count -eq 0 ]] && echo "DIR_EMPTY" || echo "DIR_NONEMPTY"; '
                    f'else echo "DIR_MISSING"; fi; '
                    # Check file is replaced with /dev/null
                    f'if [[ -c "{secret_file}" ]]; then echo "FILE_DEVD"; '
                    f'elif [[ -f "{secret_file}" ]]; then echo "FILE_VISIBLE"; '
                    f'else echo "FILE_MISSING"; fi'
                ),
            ],
            workspace_path=str(workspace),
            tmp_path=str(_make_ticket_tmp(tmp_path)),
            hide_paths=hide,
            env={"HOME": str(Path.home())},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        stdout, stderr = proc.communicate(timeout=30)
        output = stdout.decode(errors="replace").strip()

        assert proc.returncode == 0, f"stderr: {stderr.decode(errors='replace')}"
        assert "DIR_VISIBLE" not in output, f"Secret dir contents visible: {output}"
        assert "FILE_VISIBLE" not in output, f"Secret file contents visible: {output}"
        # Directory should be empty (tmpfs overlaid)
        assert "DIR_EMPTY" in output, f"Expected DIR_EMPTY, got: {output}"
        # File should be a character device (/dev/null)
        assert "FILE_DEVD" in output, f"Expected FILE_DEVD, got: {output}"

    def test_bwrap_not_found_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Verify a clear error when bwrap is not on PATH."""
        # Remove bwrap from PATH entirely
        monkeypatch.setenv("PATH", "/nonexistent")

        with pytest.raises(FileNotFoundError, match="bwrap.*required"):
            run_in_sandbox(
                cmd=["echo", "hello"],
                workspace_path="/tmp",
                tmp_path="/tmp/fake-ticket-tmp",
                hide_paths=[],
                env={},
            )

    def test_only_requested_env_is_passed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The sandbox gets the requested env and nothing from the host."""
        _require_bwrap()

        # Set a unique env var on the host
        monkeypatch.setenv("HOST_ONLY_VAR", "should-not-leak")
        # USER is the one deliberate exception: Claude Code on macOS needs it
        # to find its Keychain login (GitHub issue #26).
        monkeypatch.setenv("USER", "fake-login")

        workspace = tmp_path / "workspace"
        workspace.mkdir()

        proc = run_in_sandbox(
            cmd=[
                "bash",
                "-c",
                'echo "MYVAR=$MYVAR"; echo "USER=$USER";'
                ' echo "HOST_ONLY_VAR=${HOST_ONLY_VAR:-<unset>}"',
            ],
            workspace_path=str(workspace),
            tmp_path=str(_make_ticket_tmp(tmp_path)),
            hide_paths=[],
            env={
                "MYVAR": "hello-world",
                "HOME": str(Path.home()),
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        stdout, stderr = proc.communicate(timeout=30)
        output = stdout.decode(errors="replace").strip()

        assert proc.returncode == 0
        assert "MYVAR=hello-world" in output
        assert "USER=fake-login" in output
        assert "HOST_ONLY_VAR=<unset>" in output, (
            f"Host environment leaked into sandbox: {output}"
        )

    def test_tilde_expansion_in_hide_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Verify that tilde-prefixed hide paths are expanded correctly."""
        _require_bwrap()

        workspace = tmp_path / "workspace"
        workspace.mkdir()

        fake_home = tmp_path / "fake_home"
        fake_home.mkdir()

        # Both host-side expanduser (in sandbox._expand) and bwrap process need
        # HOME set to fake_home for the tilde to resolve correctly.
        monkeypatch.setenv("HOME", str(fake_home))

        # Make a test directory under fake_home to hide
        test_dir = fake_home / ".symphony_smoke_test_dir"
        test_dir.mkdir()
        (test_dir / "secret").write_text("hidden")

        proc = run_in_sandbox(
            cmd=[
                "bash",
                "-c",
                (
                    f'if [[ -f "{test_dir}/secret" ]]; then '
                    f'echo "VISIBLE"; else echo "MASKED"; fi'
                ),
            ],
            workspace_path=str(workspace),
            tmp_path=str(_make_ticket_tmp(tmp_path)),
            hide_paths=["~/.symphony_smoke_test_dir"],
            env={"HOME": str(fake_home)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        stdout, stderr = proc.communicate(timeout=30)
        output = stdout.decode(errors="replace").strip()

        assert proc.returncode == 0
        assert output == "MASKED", f"Expected MASKED, got: {output}"

    def test_opencode_dirs_writable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Verify that ~/.opencode, ~/.local/share/opencode and
        ~/.local/state/opencode/locks are writable inside the sandbox, and
        that the lock dir is created on the host when missing."""
        _require_bwrap()

        workspace = tmp_path / "workspace"
        workspace.mkdir()

        fake_home = tmp_path / "fake_home"
        fake_home.mkdir()

        # Both host-side expanduser (in sandbox.py) and bwrap process need
        # HOME set to fake_home so the --bind-try paths resolve to fake_home.
        monkeypatch.setenv("HOME", str(fake_home))

        # Create OpenCode dirs under fake_home so --bind-try actually binds them.
        opencode_legacy = fake_home / ".opencode"
        opencode_xdg = fake_home / ".local" / "share" / "opencode"
        opencode_legacy.mkdir(parents=True, exist_ok=True)
        opencode_xdg.mkdir(parents=True, exist_ok=True)
        # Deliberately not created: run_in_sandbox must create it.
        opencode_locks = fake_home / ".local" / "state" / "opencode" / "locks"

        proc = run_in_sandbox(
            cmd=[
                "bash",
                "-c",
                (
                    f'touch "{opencode_legacy}/.writetest" 2>&1 && echo "LEGACY_OK" || echo "LEGACY_FAIL";'
                    f'touch "{opencode_xdg}/.writetest" 2>&1 && echo "XDG_OK" || echo "XDG_FAIL";'
                    f'touch "{opencode_locks}/.writetest" 2>&1 && echo "LOCKS_OK" || echo "LOCKS_FAIL";'
                    f'rm -f "{opencode_legacy}/.writetest" "{opencode_xdg}/.writetest" "{opencode_locks}/.writetest"'
                ),
            ],
            workspace_path=str(workspace),
            tmp_path=str(_make_ticket_tmp(tmp_path)),
            hide_paths=[],
            env={"HOME": str(fake_home)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        stdout, stderr = proc.communicate(timeout=30)
        output = stdout.decode(errors="replace").strip()

        assert proc.returncode == 0, (
            f"Sandbox failed: stderr={stderr.decode(errors='replace')}"
        )
        assert "LEGACY_OK" in output, f"~/.opencode not writable: {output}"
        assert "XDG_OK" in output, f"~/.local/share/opencode not writable: {output}"
        assert "LOCKS_OK" in output, (
            f"~/.local/state/opencode/locks not writable: {output}"
        )
        assert opencode_locks.is_dir()

    def test_agent_state_dirs_missing_ok(self, tmp_path: Path) -> None:
        """Verify missing coding-agent state dirs do not fail."""
        _require_bwrap()

        workspace = tmp_path / "workspace"
        workspace.mkdir()

        fake_home = tmp_path / "fake_home"
        fake_home.mkdir()

        # Override HOME so path expansion points to the fake home.
        old_home = os.environ.get("HOME")
        try:
            os.environ["HOME"] = str(fake_home)
            proc = run_in_sandbox(
                cmd=["bash", "-c", "echo 'sandbox-ok'"],
                workspace_path=str(workspace),
                tmp_path=str(_make_ticket_tmp(tmp_path)),
                hide_paths=[],
                env={"HOME": str(fake_home)},
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            stdout, stderr = proc.communicate(timeout=30)
            output = stdout.decode(errors="replace").strip()

            assert proc.returncode == 0, (
                "Sandbox failed when coding-agent state dirs are missing: "
                f"stderr={stderr.decode(errors='replace')}"
            )
            assert output == "sandbox-ok"
        finally:
            if old_home:
                os.environ["HOME"] = old_home

    def test_agent_state_dirs_bind_try_emitted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Emit optional read-write binds for OMP, pi, and Claude state."""
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        fake_home = tmp_path / "fake_home"
        fake_home.mkdir()
        pi_dir = fake_home / ".pi"
        pi_dir.mkdir()
        claude_dir = fake_home / ".claude"
        claude_dir.mkdir()
        monkeypatch.setenv("HOME", str(fake_home))

        with patch(
            "symphony_linear.sandbox.shutil.which", return_value="/usr/bin/bwrap"
        ):
            with patch("symphony_linear.sandbox.subprocess.Popen") as popen_mock:
                run_in_sandbox(
                    cmd=["echo", "hello"],
                    workspace_path=str(workspace),
                    tmp_path=str(_make_ticket_tmp(tmp_path)),
                    hide_paths=[],
                    env={"HOME": str(fake_home)},
                )

        args = popen_mock.call_args[0][0]
        omp_dir = str(fake_home / ".omp")
        assert ("--bind-try", omp_dir, omp_dir) in zip(args, args[1:], args[2:])
        assert ("--bind-try", str(pi_dir), str(pi_dir)) in zip(args, args[1:], args[2:])
        assert ("--bind-try", str(claude_dir), str(claude_dir)) in zip(
            args, args[1:], args[2:]
        )
        # Only OpenCode's locks/ is writable, not ~/.local/state/opencode
        # itself (it holds service.json, which the agent must not rewrite).
        locks_dir = str(fake_home / ".local" / "state" / "opencode" / "locks")
        state_dir = str(fake_home / ".local" / "state" / "opencode")
        assert ("--bind-try", locks_dir, locks_dir) in zip(args, args[1:], args[2:])
        assert state_dir not in args

    def test_extra_rw_paths_writable(self, tmp_path: Path) -> None:
        """Verify that extra_rw_paths are writable inside the sandbox."""
        _require_bwrap()

        extra_dir = tmp_path / "extra_rw"
        extra_dir.mkdir()
        test_file = extra_dir / "test.txt"

        workspace = tmp_path / "workspace"
        workspace.mkdir()

        proc = run_in_sandbox(
            cmd=[
                "bash",
                "-c",
                f'touch "{test_file}" && echo "WRITABLE" || echo "NOT_WRITABLE"',
            ],
            workspace_path=str(workspace),
            tmp_path=str(_make_ticket_tmp(tmp_path)),
            hide_paths=[],
            env={"HOME": str(Path.home())},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            extra_rw_paths=[str(extra_dir)],
        )

        stdout, stderr = proc.communicate(timeout=30)
        output = stdout.decode(errors="replace").strip()

        assert proc.returncode == 0, (
            f"Sandbox failed: stderr={stderr.decode(errors='replace')}"
        )
        assert "WRITABLE" in output, f"Expected WRITABLE, got: {output}"
        assert test_file.exists(), f"File not created: {test_file}"

    def test_tmp_is_per_ticket_dir(self, tmp_path: Path) -> None:
        """/tmp inside the sandbox is the per-ticket tmp dir, not the host /tmp.

        Files written to /tmp inside the sandbox must land in the per-ticket
        tmp dir on the host, and must NOT appear in the host's shared /tmp.
        """
        _require_bwrap()

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        ticket_tmp = _make_ticket_tmp(tmp_path)

        # A unique name so we can be sure the host /tmp is untouched.
        marker = f"sandbox-tmp-marker-{os.getpid()}-{id(workspace)}.txt"

        proc = run_in_sandbox(
            cmd=["bash", "-c", f'echo "per-ticket-tmp" > "/tmp/{marker}"'],
            workspace_path=str(workspace),
            tmp_path=str(ticket_tmp),
            hide_paths=[],
            env={"HOME": str(Path.home())},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        stdout, stderr = proc.communicate(timeout=30)
        assert proc.returncode == 0, (
            f"Sandbox failed: stderr={stderr.decode(errors='replace')}"
        )

        # The file landed in the per-ticket tmp dir...
        assert (ticket_tmp / marker).read_text().strip() == "per-ticket-tmp"
        # ...and not in the host's shared /tmp.
        assert not (Path("/tmp") / marker).exists(), (
            f"Sandbox wrote to the host /tmp: /tmp/{marker} exists"
        )


class TestWorkspaceRootMasking:
    """A hide path that contains the ticket dir masks the whole subtree.

    The daemon uses this to hide its workspace root in one mount, so a root
    entry created or atomically replaced after launch is unreachable.  The
    argument order is load-bearing: the tmpfs must come after the /tmp bind
    and before the ticket dir's read-only rebind, which in turn must come
    before the checkout's read-write bind.
    """

    def _argv(self, tmp_path: Path, hide_paths: list[str]) -> list[str]:
        root = tmp_path / "ws"
        repo = root / "TEAM-1" / "repo"
        repo.mkdir(parents=True)
        (root / "TEAM-1" / "tmp").mkdir()
        with (
            patch(
                "symphony_linear.sandbox.shutil.which", return_value="/usr/bin/bwrap"
            ),
            patch("symphony_linear.sandbox.subprocess.Popen") as popen_mock,
        ):
            run_in_sandbox(
                cmd=["echo", "hello"],
                workspace_path=str(repo),
                tmp_path=str(root / "TEAM-1" / "tmp"),
                hide_paths=hide_paths,
                env={"HOME": str(Path.home())},
            )
        return popen_mock.call_args[0][0]

    def test_root_hide_tmpfs_then_ticket_dir_then_checkout(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "ws"
        ticket = root / "TEAM-1"
        repo = ticket / "repo"

        args = self._argv(tmp_path, [str(root)])
        triples = list(zip(args, args[1:], args[2:]))

        # One tmpfs for the whole root, not one mount per entry.
        assert triples.count(("--tmpfs", str(root), "--ro-bind")) == 1
        assert ("--ro-bind", str(ticket), str(ticket)) in triples
        assert ("--bind", str(repo), str(repo)) in triples
        # /tmp first (a workspace under the host /tmp must not be shadowed),
        # then the root mask, then the read-only rebind, then the rw checkout.
        assert (
            triples.index(("--bind", str(ticket / "tmp"), "/tmp"))
            < triples.index(("--tmpfs", str(root), "--ro-bind"))
            < triples.index(("--ro-bind", str(ticket), str(ticket)))
            < triples.index(("--bind", str(repo), str(repo)))
        )
        assert args[args.index("--chdir") + 1] == str(repo)

    def test_hiding_the_ticket_dir_fails_closed(self, tmp_path: Path) -> None:
        """A hide path that *is* the ticket directory cannot be bound back: the
        rebind only exists for an ancestor mask, so masking it would hide the
        checkout, its ``secrets.env`` and its ``tmp/`` for good.  The launch
        fails instead of starting a sandbox with no cwd."""
        ticket = tmp_path / "ws" / "TEAM-1"

        with pytest.raises(WorkspaceError):
            self._argv(tmp_path, [str(ticket)])
