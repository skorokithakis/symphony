# Development

```bash
git clone https://github.com/skorokithakis/symphony.git
cd symphony
uv sync
.venv/bin/pytest                              # full suite
.venv/bin/pytest -m "not integration"         # unit only
```

Integration tests shell out to `bwrap` and `git` but never to the real
`opencode`, `omp`, `pi` or `claude` binary or any LLM. See `AGENTS.md` for an
orientation to the codebase.

## Workspace storage

The daemon keeps its durable data in `<workspace>/symphony.db`, a SQLite
database managed by `symphony_linear/db.py`. The schema has three groups:
`state_*` for execution state, `local_*` for the built-in tracker, and `push_*`
for Web Push. `PRAGMA user_version` is the schema version; a newer version is
refused rather than opened, and a failed migration rolls back in full.

Every store opens its own connection per transaction, using `BEGIN IMMEDIATE`.
Do not add a second write path or a second search index. The stores keep their
in-memory caches and write through the database; the cache is not the source
of truth.

The old JSON files (`state.json`, `tickets/*.json`, `webpush.json`) are
imported once, in one transaction, before any service starts. For the built-in
tracker, `project_secrets_import` runs after `project_ids_conversion` in
that transaction. Keep `local_projects.secrets` out of `RepoEntry` so
serialising a project can't disclose its values.
`legacy_imports` is the permanent marker. Never read a legacy file again after
its marker is set, and never write one. See
[Workspace storage](running.md#workspace-storage) for the backup and rollback
limits users need to know.

## Future work

Retiring the Linear and GitHub backends is planned, not started, and it is
tracked in the ticket tracker. Until that work lands, leave the external
tracker clients, the webhook receiver, remote label provisioning and the
`Tracker` abstraction in place. The storage migration deliberately changed
none of them, and a later retirement will need its own design and its own
migration rather than reusing the JSON import.

## Auto-restart on checkout changes

When the daemon runs from a git checkout — an editable install or
`uv run symphony-agent` — it notices when that checkout's `HEAD` moves
(`git pull`, `jj new`, `jj rebase`, ...) and restarts itself in place so new
work runs the new code. It checks only between poll ticks and waits until no
ticket is being worked on, so a running turn is never cut short. Before
re-execing it runs `--validate-config` in a fresh interpreter; if that fails it
logs the error and keeps running the old code until `HEAD` moves again.

Uncommitted edits do not trigger a restart: they do not move `HEAD`, by
design. This is a development convenience, not a deployment mechanism. It
requires running from a git checkout where the package itself is tracked (an
editable install or `uv run`). A wheel/site-packages install is not a tracked
checkout — including one installed into the repository's own `.venv` — so the
feature is off.

The restart uses `os.execv`, so it keeps the same PID — systemd (and anything
else supervising the process) needs no changes.
