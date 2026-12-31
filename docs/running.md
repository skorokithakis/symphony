# Installing and running

## Installation

Symphony is published on PyPI as `symphony-agent`, and that is also the name
of the command it installs. The distribution used to be called
`symphony-linear`, and its `symphony-linear` command still works as an alias,
so existing units and scripts keep running. If you installed `symphony-linear`
with pip, uninstall it before you install `symphony-agent`. The two
distributions contain the same module, and an in-place upgrade deletes it.

### With uvx (recommended)

`uvx` runs Symphony in a managed virtual environment without touching your
system Python:

```bash
uvx symphony-agent --help
```

This is convenient for casual use and for `--validate-config`. For a
long-running daemon you may prefer to install it once rather than have
`uvx` resolve the environment on every start:

```bash
uv tool install symphony-agent
symphony-agent --help
```

### With pip

If you don't have `uv`, plain `pip` works:

```bash
pip install symphony-agent
symphony-agent --help
```

Use `pipx` or a virtualenv if you'd rather not install into your system
Python.

### From source

```bash
git clone https://github.com/skorokithakis/symphony.git
cd symphony
uv sync
.venv/bin/symphony-agent --help
```

### Runtime dependencies

These are not Python packages and won't be installed for you:

- **bwrap** (bubblewrap): `apt install bubblewrap`, `dnf install bubblewrap`,
  or `pacman -S bubblewrap`. It is Linux only. Without it the daemon refuses
  to start, except for the web UI started from a terminal, which runs with no
  sandbox, on Linux or on a Mac; see
  [Running without bubblewrap](how-it-works.md#running-without-bubblewrap).
- **git**, configured well enough to clone the repos you want the agent to
  work on.
- **OpenCode** (the default; V2 only, V1 is unsupported), **OMP**, **pi** or
  **Claude Code**, installed and authenticated. The daemon invokes the
  selected `opencode`, `omp`, `pi` or `claude` binary inside the sandbox; it
  must be on the sandbox's `$PATH`. By default the sandbox uses the
  daemon's `$PATH`; set `SYMPHONY_SANDBOX_PATH` to use a different one, for
  example under `systemd`.

## Running

```bash
symphony-agent
```

Symphony runs in the foreground and logs to stderr. For interactive use it
is fine to start it in `tmux` or `screen`; for anything more permanent a
`systemd --user` unit is the obvious home.

### Where the workspace lives

The workspace holds `config.yaml`, one `symphony.db` database, and one
directory per ticket. Symphony picks it in this order:

1. `--workspace <path>` if you pass it. It is never created for you.
2. The current directory, if it holds a `config.yaml`.
3. `~/symphony`, when standard input is a terminal. Symphony creates it and
   writes a config there if it is missing.

The third step needs a terminal, so a supervised daemon with a wrong
`WorkingDirectory` fails with the missing-config error instead of quietly
starting a workspace of its own in `~/symphony`. `--validate-config` never
takes the fallback either, and never creates anything.

### Workspace storage

Everything the daemon remembers lives in `<workspace>/symphony.db`, a SQLite
database. Its tables hold execution state, the built-in tracker's tickets and
projects with their secrets, and the Web Push signing pair with its
subscriptions. A Linear or GitHub workspace does not use the built-in
tracker's tables, and a fresh one
leaves them empty. Uploaded files stay under `<workspace>/tickets/files/`, and
ticket checkouts stay under `<workspace>/<identifier>/`; neither path changed.

A workspace from an older Symphony may hold `state.json`, one JSON file per
ticket under `tickets/`, `tickets/counter.json`, `tickets/repos.json` and
`webpush.json`. On the first start after the upgrade, the daemon imports the
state file, and for a built-in-tracker workspace also the ticket files and
`webpush.json`, in one transaction, before it starts the web server, the
webhook receiver or the poll loop. The import either completes as a whole
or leaves no row and no import marker behind. If one file is invalid, the
daemon names the source that failed and exits, and the next start retries the
untouched files.

The old files are left exactly as they are and are never read again. They are
not a fallback, and they are not updated: editing them after the first start
changes nothing the daemon sees.

### Upgrading a workspace with project secrets

**Before starting the new version**, stop Symphony and back up the whole
workspace as described below. Include `sandbox.secrets_dir` separately if
it's outside the workspace. Check that the configured directory is correct
and mounted. A missing directory counts as an empty source.

Before upgrading, check the host paths in `sandbox.dir_map`. Remove or
narrow any mapping that exposes the workspace or one of its parent
directories. After import, that mapping lets agents read every built-in
project's secrets from `symphony.db`, even if the old custom secrets
directory stays hidden.

On the first start, the built-in tracker imports the
[per-repository files](configuration.md#secrets) after assigning project
ids, in the same transaction as the other pending imports. It includes
archived projects. Projects that shared a file get independent copies.
A missing file or a repository with no file mapping gives that project an
empty set of secrets.

If startup fails, fix the source and restart Symphony. A syntax error names
the numeric project id and line number without printing the value. Check the
[accepted syntax](configuration.md#what-the-built-in-tracker-can-import).
The source must be a readable regular file. A directory, named pipe or
symbolic link in its place, a dangling parent link or a path outside the
secrets directory stops the import.

Symphony rolls back the pending imports and their markers together. Keep the
database in place and leave all the source files available for the retry.
Moving a bad file aside would let the next start record an empty result.

After a successful import, Symphony leaves the files untouched and ignores
them, even for projects added later. Edit secrets through
[Projects → Secrets](web-ui.md#project-secrets) or the agent API.
Linear and GitHub continue to read their files at launch.

### Backups and rollback

Treat the database and its backups as credentials. The built-in tracker
stores project secrets in plain text. Protect the old files too.

To back up a workspace, stop the daemon and copy the whole directory. That
includes `config.yaml`, `symphony.db` with its `-wal` and `-shm` sidecars,
`tickets/files/` with every uploaded file, and each ticket's checkout under
`<identifier>/`. A database-only copy, even one taken with SQLite's online
backup command, has the ticket records but not the uploaded bytes or the
commits in the checkouts, so it is not a usable restore.

To roll back, stop the daemon and restore the whole pre-upgrade backup.
Older versions refuse a newer database schema. Any changes since that
backup, including secret rotations, need to be reapplied.
Restoring only the old JSON files is not a rollback: it loses every uploaded
file and every commit made after the migration, and the pre-migration JSON
does not describe them. Do not delete the database from a live workspace. A
database written by a newer Symphony is refused at startup instead of being
opened.

### The first run

With no arguments, no `config.yaml` in the current directory and a terminal,
Symphony configures itself. It looks for a coding agent on the sandbox `PATH`
(`SYMPHONY_SANDBOX_PATH` if set) in the order OpenCode, OMP, pi, Claude Code,
and writes this to `~/symphony/config.yaml`, mode 0600:

```yaml
agent: opencode   # the first of the four found
webui:
  port: 27149
  password: <random>
```

It prints the address and the password to stderr, then starts normally. The
password is random and mandatory, because the sandbox shares the host network
and could otherwise reach the UI; keep the file private. If none of the four
agents is installed, nothing is created and the daemon exits with an error
naming all of them.

A later run in any terminal directory resolves `~/symphony` again, because
its `config.yaml` now exists. Run from a directory with its own
`config.yaml`, or pass `--workspace`, to use a different workspace.

### systemd

A starting point for `~/.config/systemd/user/symphony.service`:

```ini
[Unit]
Description=Symphony daemon
After=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/symphony
# No API key here. Keep it in config.yaml in the WorkingDirectory above —
# see "Where to keep credentials" below for why.
# systemd strips PATH. SYMPHONY_SANDBOX_PATH tells the sandbox (and startup
# validation) where to find the selected coding agent and anything your
# .symphony/setup script calls. Include %h/.local/bin if your setup script uses
# tools installed there, such as uv or uvx.
Environment=SYMPHONY_SANDBOX_PATH=%h/.local/bin:%h/.opencode/bin:/usr/local/bin:/usr/bin:/bin
# The daemon itself runs bwrap and git outside the sandbox, so those must be on
# the daemon's own PATH. Add a plain Environment=PATH= line if they live
# somewhere systemd's default does not cover.
# Point at your SSH agent, or every clone of a private repo over SSH fails
# with "Permission denied (publickey)". A systemd unit inherits nothing from
# your shell. Use %t/gcr/ssh for gnome-keyring, %t/openssh_agent for a plain
# ssh-agent. Drop this line if you clone over HTTPS with a token.
Environment=SSH_AUTH_SOCK=%t/gcr/ssh
ExecStart=%h/.local/bin/symphony-agent
Restart=on-failure

[Install]
WantedBy=default.target
```

Then `systemctl --user daemon-reload && systemctl --user enable --now symphony`.

### Where to keep credentials

The rule: the literal key should only ever be written into a file the agent
cannot read. Earlier versions of the README suggested
`Environment=LINEAR_API_KEY=lin_api_...` in the unit. Don't do that.

The coding agent reads files as you, and the sandbox masks the workspace
directory but not `~/.config`, which it should be able to read for other
reasons. So the same key is unreadable in `config.yaml` and readable in a
systemd unit.

Two options that satisfy the rule. Put the value in `config.yaml` in the
workspace directory, which is masked. Or keep using the environment
variables and load them with `EnvironmentFile=`, pointing at a file in the
workspace directory so the masking covers it too. The daemon's own
environment is never passed into the sandbox, so either is fine.

`${LINEAR_API_KEY}` in `config.yaml`, as used in the examples above, is a
reference rather than a value, so it is safe wherever it appears. What
matters is where the value it resolves to is stored.

Two variables in that sample cause most deployment failures, because both
work by accident when you launch Symphony from a terminal and stop working
under systemd:

- `SYMPHONY_SANDBOX_PATH` is the `PATH` inside the sandbox, and the one the
  startup check searches for the selected coding agent. If it omits that agent,
  the daemon refuses to start. If it omits a directory that `.symphony/setup`
  needs, the setup step exits with code 127 and a `command not found` message.
  It does not affect `bwrap` or `git`, which the daemon runs outside the
  sandbox using its own `PATH`.
- `SSH_AUTH_SOCK` is needed because Symphony clones project repos outside
  the sandbox with your credentials.

Other setup and SSH-agent failures appear later, on the first ticket.

By default the unit starts when you log in. To start it at boot instead,
run `loginctl enable-linger $USER`. Note that a lingering service starts
before you unlock your keyring, so an agent-based `SSH_AUTH_SOCK` is not
ready yet at that point.

### Flags

| Flag                 | Effect                                                              |
|----------------------|---------------------------------------------------------------------|
| `--debug`            | Enable DEBUG-level logging.                                         |
| `--workspace <path>` | Workspace directory. Default: the current directory, or `~/symphony` in a terminal. |
| `--validate-config`  | Load and validate the config, then exit. Never creates files.        |

### Startup behaviour

If the daemon stopped in the middle of a turn, it runs that turn again when
it starts. It resumes the agent's session with the comments it has not
answered yet, or starts the ticket from the beginning if the turn had no session yet.
A turn that has a session but no comment left to replay is not run again: the
ticket goes to the needs-input state with a comment that asks you to reply.

The daemon runs an interrupted turn again at most three times in a row. If
the third run is interrupted too, it stops trying, posts a comment that says
so, and moves the ticket to the needs-input state. Reply to the ticket to
start again.

Execution state is written to `<workspace>/symphony.db`, one SQLite transaction
per save.

### Graceful shutdown

`SIGINT` (Ctrl+C) or `SIGTERM` triggers a clean shutdown: in-flight
subprocesses are killed, state is persisted, and the daemon exits.

If a ticket is in QA, the shutdown also runs the repo's
[`.symphony/stop`](configuration.md#symphonystop) script, which has a
two-minute timeout. The daemon waits for it, so a shutdown can take about
135 seconds longer than usual. systemd gives a service 90 seconds to stop
and then kills it, so a long stop would be cut short. If your repos have a
stop script, add a longer limit to the unit:

```ini
TimeoutStopSec=180
```

## Troubleshooting

### Find the workspace and session id

For every ticket it processes, Symphony posts a small metadata comment in
this shape:

```
**Symphony**
- workspace: `<workspace>/TEAM-42/repo`
- session: `ses_abc123`
```

The workspace path is where the repo was cloned (Linear tickets use the
team key + number like `TEAM-42`; GitHub issues use
`<owner>-<repo>-<number>-<hash>`; the clone itself lives in the `repo/`
subdirectory of the ticket's directory). The session id belongs to the
configured coding agent. Sessions are keyed by the workspace path, so moving
the repo path prevents any agent from resuming its session.

### Resume a session by hand

For an OpenCode session:

```bash
cd <workspace>/TEAM-42/repo
opencode run --standalone --session ses_abc123 -- "Hello, what's the status?"
```

OpenCode session state lives under `~/.opencode/` and
`~/.local/share/opencode/`. These are bind-mounted into the sandbox so
session resumes work both from inside the daemon and from your shell.
OpenCode's lock directory, `~/.local/state/opencode/locks/`, is also
bind-mounted read-write (and created if missing); the rest of
`~/.local/state/opencode/` stays read-only. OMP
sessions live under `~/.omp/agent/sessions/<slugified-cwd>/`; use OMP's resume
command from the same workspace path. `~/.omp` is likewise bind-mounted into
the sandbox for OMP's session, authentication, and run state. pi sessions
live under `~/.pi/agent/sessions/<slugified-cwd>/`, and `~/.pi` is
bind-mounted the same way; resume one with `pi --session <id>` from the same
workspace path. Claude Code sessions live under
`~/.claude/projects/<slugified-cwd>/`, and `~/.claude` is bind-mounted for its
login, settings, plugins and transcripts; resume one with
`claude --resume <id>` from the same workspace path.

### Check daemon state

```bash
sqlite3 <workspace>/symphony.db "SELECT ticket_id, payload FROM state_tickets"
```

Each `payload` is the JSON document for one ticket and shows its status,
workspace path, branch, and session id.
