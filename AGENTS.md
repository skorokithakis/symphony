# AGENTS.md

Orientation for AI agents working on this repo. Pair this with `README.md`
(the pitch and the web UI quick start), `docs/` (the end-user reference) and
the source itself — the code is the source of truth.

## What this is

`symphony-agent` is a single-process Python daemon that orchestrates AI work on
Linear issues, GitHub issues, or tickets in its own built-in tracker (one
tracker backend and coding-agent CLI per daemon instance). The loop:

1. Poll the tracker for issues with the trigger signal (a label, a project
   field, or a workflow state, depending on backend).
2. For each new issue: clone the ticket's repo into a per-ticket workspace,
   switch to the ticket branch, optionally run `.symphony/setup`, then run
   the configured coding-agent CLI inside a bubblewrap sandbox with the ticket
   title + description as the prompt.
3. Post the AI's final message as a comment and transition the ticket
   to the configured "needs input" state.
4. When a human comments, resume the coding-agent session with the new comment
   as user input, post the result, repeat.

There is no external database server. State lives in `<workspace>/symphony.db`,
one SQLite database shared by execution state, the built-in tracker and its Web
Push store; uploaded ticket files stay under `<workspace>/tickets/files/`. The
legacy JSON files are imported once and never written again.
The external services are the issue tracker (Linear or GitHub, accessed via
GraphQL, or none with the built-in backend), the optional Anthropic Messages
API for automatic titles, and the selected coding agent (launched as a
subprocess inside `bwrap`). The only HTTP servers are the optional web UI for
the built-in backend and the optional Linear webhook receiver.

## Stack

- Python 3.11+, packaged with `hatchling` (see `pyproject.toml`).
- `uv` for dependency management (`uv.lock` is committed). The venv is at
  `.venv/` — use `.venv/bin/python` and `.venv/bin/pytest` directly.
- Runtime deps: `pyyaml`, `pydantic` v2, `httpx`, plus `jinja2`,
  `markdown-it-py` and `ruamel-yaml` (the last three only for the built-in
  backend's web UI).
- Dev deps: `pytest`.
- External binaries required at runtime: `bwrap`, `git`, and the selected
  coding-agent CLI (`opencode`, `omp`, `pi`, or `claude`). `bwrap` is optional
  in one case only, the unsandboxed trial described under the invariants
  below.
- CLI entry point: `symphony-agent` → `symphony_linear.cli:main`. The
  `symphony-linear` console script is a kept alias for the same entry point,
  and the PyPI distribution is `symphony-agent`.
- Backends: the orchestrator talks to a `Tracker` protocol (see `tracker.py`).
  Concrete implementations exist for Linear (`linear_tracker.py`), GitHub
  Projects v2 (`github_tracker.py`) and the built-in tracker
  (`local_tracker.py`, SQLite-backed, whose pages are served by `webui/`).
  Exactly one backend is active per daemon, selected at config time.
- Coding-agent adapters: OpenCode (`opencode.py`), the pi family: OMP
  (`omp.py`) and pi (`pi.py`), sharing `pi_protocol.py`, and Claude Code
  (`claude.py`), which parses its own stream-JSON format. Exactly one
  coding-agent CLI is active per daemon, selected at config time.

## Layout

```
symphony_linear/
  cli.py            argparse + wiring; loads config, builds Orchestrator, runs it
  first_run.py      the terminal-only ~/symphony fallback: agent detection and a generated config
  config.py         YAML + pydantic config; ~ and ${VAR} expansion; token fallback
  db.py             The shared versioned workspace database (symphony.db): transactions and
                    the one-time legacy JSON import
  state.py          TicketState model + StateManager (SQLite transactions, shared database)
  tracker.py        Tracker-neutral protocol, errors, and enums (the seam for orchestrator)
  linear.py         Linear GraphQL client (httpx, sync); typed exceptions; Issue/Comment/Project models
  linear_tracker.py Linear backend adapter implementing the Tracker protocol
  github.py         GitHub GraphQL client (httpx, sync); typed exceptions
  github_tracker.py GitHub Projects v2 backend adapter implementing the Tracker protocol
  local_tracker.py  Built-in tracker: SQLite-backed ticket store and managed projects;
                    uploaded files under <workspace>/tickets/files/, fixed workflow states
  webpush.py        Web Push for the built-in tracker: VAPID pair + subscriptions in the
                    workspace database, and the Needs Input sender
  presence.py       In-memory viewer presence shared by the web UI and the local tracker (Needs Input push gate)
  turn_activity.py  In-memory record of each running turn's last output and steps, shown live on the ticket page
  webui/            Web UI for the built-in tracker: server.py (the single dispatch choke point),
                    routes.py (route table), api.py (JSON endpoints), uploads.py (the streamed
                    upload core shared by both APIs), views.py / editor.py /
                    ticket.py (list, editor and ticket pages), files.py (uploaded-file serving),
                    markdown.py (safe Markdown), title.py (optional Anthropic
                    titles), summary.py (optional stored reply summaries, one-line
                    and spoken),
                    secrets_page.py (the per-project secrets page),
                    sentry.py (the Sentry issue alert webhook: HMAC
                    verification and ticket creation),
                    settings.py / settings_page.py (the config.yaml editor and
                    its page), agent_api.py + agent_api.md (the
                    bearer-authenticated /api/v1 API and its guide),
                    mcp.py (the MCP server, a tool table over that API),
                    templates/ and static/
  sandbox.py        run_in_sandbox() → builds the bwrap argv and returns a Popen; also the process-wide
                    switch that makes it start the command directly when the trial run has no bwrap
  agent_runner.py   Shared sandbox process runner; drains pipes and enforces turn watchdogs
  opencode.py       OpenCode adapter: run_initial / run_resume; parses OpenCode NDJSON
  pi_protocol.py    Shared pi-family JSON parser for OMP and pi
  omp.py            OMP adapter: run_initial / run_resume; shared pi-family parser
  pi.py             pi adapter: run_initial / run_resume; shared pi-family parser
  claude.py         Claude Code adapter: run_initial / run_resume; own stream-JSON parser
  workspace.py      prepare() / remove(): clone, branch switch, .symphony/setup; path-containment check
  secrets_file.py   Line-by-line set, remove, name listing and moving for a per-repo secrets
                    file (the secrets page and project URL edits are the callers)
  orchestrator.py   The brain: poll loop, per-ticket pipelines, ThreadPoolExecutor, cancellation
  webhook.py        Optional webhook receiver; wakes poll loop on Linear updates. Absent config means polling only.
  logging.py        stderr logging setup
docs/               End-user reference, one file per topic; docs/images/ holds the screenshots
site/               Public project page: plain HTML and CSS, no build step, linking the fonts,
                    icon and docs/images by symbolic link
misc/screenshots.py Regenerates the fifteen web UI screenshots in docs/images/ from fake tickets:
                    editor-desktop, images-desktop, notes-desktop, steps-desktop, queued-mobile, two
                    voice-mode phone frames and four phone demo frames join the four
                    shots of the ticket list and a ticket
misc/og-image.html  Source of site/og.png, the project page's OpenGraph image; the
                    headless Chrome command that renders it is in its comment
tests/              pytest, mostly unit with mocks; integration tests marked `integration` (shell out to `bwrap`/`git` — they never call the real `opencode`, `omp`, `pi` or `claude` binary or any LLM)
```

`site/` is the public project page at https://symphony.stavros.io. It is plain
HTML and CSS with no build step, and it reaches the stylesheet fonts, the web
UI icon and the documentation screenshots through symbolic links, which
`upload-pages-artifact` dereferences when it builds the artifact.
`.github/workflows/pages.yml` deploys it on a push to `master` that touches
`site/` or one of those linked paths, so a new linked source must be added to
that workflow's `paths` filter.

The flow worth knowing: `orchestrator._tick()` is called every
`poll_interval_seconds`. It fans out work via `_schedule_task()` onto a
10-worker `ThreadPoolExecutor`, with per-ticket serialization (a ticket only
gets one task in flight at a time). Subprocesses are tracked in
`_subprocesses` so they can be killed when a ticket is cleaned up (daemon
shutting down, or the ticket is no longer triggered — see `_is_still_triggered`).

## Key invariants and gotchas

- **TicketStatus is daemon-internal**, distinct from Linear workflow states.
  Don't conflate `TicketStatus.needs_input` (in the `state_tickets` table) with the Linear
  state named "Needs Input". The same applies to GitHub, where the internal
  status is separate from the project's Status field value, and to the web UI
  backend, whose *tracker* states are named `Draft`, `In Progress`,
  `Needs Input`, `QA`, `Parked` and `Done` (fixed strings in `local_tracker.py`)
  but are still a different thing from the internal status.
- **Durable data lives in one SQLite database, and the legacy JSON is a
  one-time import.** `<workspace>/symphony.db` (`db.py`) holds every store:
  `state_*` for `TicketState` and `SessionRecord`, `local_*` for the built-in
  tracker's tickets, projects and counter, and `push_*` for the VAPID pair
  and subscriptions. A ticket stays one JSON document per row, with its
  comments, drafts, notes, answers, file metadata and unknown fields inside it.
  Each store keeps its in-memory cache and serialises its own writes under its
  lock; the database is the durable copy, and the cache stays the fast path.
  Every transaction uses `BEGIN IMMEDIATE` on
  its own connection, and a read that feeds a write must happen inside the
  same transaction. `PRAGMA user_version` is the schema version; a newer
  schema is refused before the journal mode changes, and a failed migration
  rolls back in full. The database and its `-wal`/`-shm` sidecars sit in the
  workspace root, so the computed root mask covers them; uploaded bytes stay
  under `<workspace>/tickets/files/`.
  Startup (`cli._prepare_database`) imports the legacy `state.json` in one
  transaction before any service starts. For the built-in backend the same
  transaction also imports `tickets/*.json` with `counter.json` and
  `repos.json`, and `webpush.json`. A missing file imports as
  nothing and still records its marker; a malformed one raises, rolls every
  store back and stops startup with only the source name in the error.
  `legacy_imports` is permanent, so a restart never reimports a changed file.
  The JSON files are never rewritten or deleted, and there is no dual write:
  after the marker, edits to them are invisible. `--validate-config` must
  never create the database. A store built without the shared database
  (tests, scripts) imports through the same marker, so the two paths cannot
  import twice. Backups need the database with its sidecars; rolling back to a
  pre-SQLite version loses everything written after the migration. The
  user-facing limits are in `docs/running.md#workspace-storage`.
- **The daemon polls tickets in `in_progress_state`, `needs_input_state`, and
  (if configured) `qa_state`** (see `_fetch_triggered_issues`). The built-in
  backend has no such config: `LocalTracker` always polls `In Progress`,
  `Needs Input` and `QA`, and never `Draft`, `Parked` or `Done`. When a human
  comments on a `needs_input` ticket, `_resume_pipeline` transitions it back
  to `in_progress` itself — users don't need to do that manually. Human
  comments on a ticket in `qa_state` also trigger the normal resume pipeline:
  the ticket is transitioned to `in_progress_state`, the agent runs, the
  ticket lands in `needs_input_state`, and the existing `_reconcile_serve`
  logic kills the active serve on the next tick because its owner left QA. This
  still holds when a ticket enters QA mid-turn: `_reconcile_serve` cancels the
  in-flight turn and, for a `working` or `bootstrapping` state entry, parks the
  daemon status at `TicketStatus.needs_input` with one `qa`-kind
  reply-to-continue comment while deliberately leaving the tracker ticket in
  QA. That notice becomes the new `last_seen_comment_id`, and the old anchor is
  kept in `replay_from_comment_id` (when unset), so the notice does not start a
  turn but the next turn started by a human reply still reads the comments that
  fed the cancelled turn. Tick step 4 repairs a stale `working` + in-QA entry
  to `TicketStatus.needs_input` instead of skipping it, posting a `qa`-kind
  restart notice and anchoring `last_seen_comment_id` to it while keeping the
  old anchor in `replay_from_comment_id` the same way. The repair starts no
  turn, so the normal comment-gated resume pipeline runs on the following tick
  when a session id is available; without one, the existing fresh-start branch
  handles the reply. Either way only a human comment posted after the notice
  resumes work, so the serve survives across ticks until then.
- **The bot's own comments are filtered out** via a visible Markdown footer
  of the form `*Symphony · {kind}*` appended at the tracker-adapter layer
  from a `kind` string supplied by the caller (e.g. `"workspace"`, `"final"`,
  `"error"`, `"context: 37,074 tokens"`). Detection uses the helper
  `is_bot_comment(body)` in `tracker.py`, which checks for the substring
  `*Symphony · ` (middle dot is U+00B7). New "human" comments = comments
  whose body does *not* contain the marker. There is no longer a separate
  bot identity; the daemon can run with the user's personal API token or a
  dedicated bot account — it doesn't care. The `bot_user_email` config field
  has been removed.
- **State entry exists ⟹ workspace exists (not the reverse).** `orchestrator._tick`
  step 3 fires cleanup (cancel subprocesses, remove state entry, remove workspace)
  whenever a tracked ticket is no longer *triggered* — i.e. the trigger label
  is absent, the Linear state is no longer an active state, the ticket is
  archived, or the ticket was deleted. With `linear.trigger_label: null`, the
  trigger instead requires an active state and a project `Repo` external link,
  with its label compared case-insensitively after stripping whitespace.
  **Dirty workspaces are never deleted without a second move.** When step 3
  cleans up an untriggered ticket it checks once (`_is_task_in_flight`) whether
  a task is in flight and stops it, telling the human in the same `cleanup`
  comment: on a clean workspace a `cleanup` comment naming the current tracker
  state is posted where cleanup used to be silent, and on a dirty workspace the
  stop line is appended to whichever receipt is posted. On the first cleanup
  of a dirty workspace (per
  `workspace.dirty_summary`), the daemon refuses: it stops any in-flight turn
  (before the transition) and posts a comment, transitions
  the ticket back to Needs Input, and sets `TicketState.cleanup_refused_state`
  to the workflow state the ticket was left in (Needs Input if the transition
  succeeded, the state it was already in if it failed). When the stopped turn
  had left the entry in `working`/`bootstrapping`, the refusal also parks it at
  `TicketStatus.needs_input` and moves `last_seen_comment_id` to the newest
  existing comment before the transition and comment post (the shared
  `_park_stopped_turn`), keeps the old anchor in `replay_from_comment_id`, and
  then anchors `last_seen_comment_id` to the refusal comment only if it
  parked, so the notice does not start a turn and a daemon exit before that
  second write still cannot restart the stopped turn; a later human comment
  resumes work and reads the comments that fed the cancelled turn. Without
  this the entry would stay `working` + `cleanup_refused_state`, which
  step 4 skips, and no reply could ever resume it. A later cleanup deletes
  (rmtree) only when the ticket has moved away from that recorded state; if the
  ticket is still in it — human never moved it again, or the refusal transition
  failed — the state entry is dropped but the dirty directory is kept, so a
  workspace may exist with no state entry, and a re-triggered ticket then
  reuses that directory, because `clone_workspace` keeps a checkout with
  unsaved work exactly as it is (see the host-git invariant below). Ticket
  deletion is the exception: the `TrackerNotFoundError` branch cleans up
  unconditionally, dirty or not. `cleanup_refused_state` is cleared
  (set to `None`) when the agent next takes a turn (the pipelines do this
  alongside `TicketStatus.working`), so new work re-arms the guard. A re-trigger
  of the same ticket after cleanup is handled as a fresh `_new_ticket_pipeline`.
- **Path containment is a security invariant.** `workspace._check_containment`
  uses `os.path.realpath` on both sides; never bypass it.
- **State writes are atomic** (`tempfile` + `os.replace`). Don't rewrite
  `StateManager.save()` without preserving that.
- **The sandbox shares the network namespace** (the agent needs internet) but
  unshares user/pid/ipc/uts. Credential dirs (`~/.ssh`, etc.) are hidden via
  `--tmpfs` (dirs) or `--ro-bind /dev/null` (files/sockets). The per-ticket
  `tmp/` dir is bind-mounted read-write at `/tmp` inside the sandbox —
  it is per-ticket, disk-backed, and deleted with the ticket dir.
  `sandbox.dir_map` (sandbox path → host source) adds `--bind` mounts AFTER
  the hide block so an explicit mapping punches through a broad hide:
  relative sources live under the per-ticket `mounts/` dir (deleted with the
  ticket), absolute sources are shared host dirs that survive cleanup and are
  writable by up to 10 concurrent workers. Resolution, containment, and
  `mkdir -p` of both sides happen in `workspace.ensure_dir_map` (bwrap cannot
  create mount points under the read-only root bind); `run_in_sandbox` only
  emits argv from the resolved pairs. `git clone` runs
  *outside* the sandbox using the daemon's credentials; the selected coding
  agent, `.symphony/setup` and every later git command in the checkout run
  *inside* (see the host-git invariant below). OpenCode's session directories,
  the pi family's `~/.omp` and `~/.pi`, and Claude Code's `~/.claude` are
  deliberate read-write binds.
  OpenCode V2 also needs `~/.local/state/opencode/locks` writable (created on
  the host if missing); only `locks/` is bound, because the parent holds
  `service.json`, which host OpenCode clients use to find the background
  server. OMP's
  auth vault and run/daemons directory both live under `~/.omp`;
  `PI_CODING_AGENT_DIR` does not redirect OMP's `run/` path. pi's state lives
  under `~/.pi/agent/` and its credential vault is separate from OMP's —
  authenticating one does not authenticate the other. Upstream pi honours
  `PI_CODING_AGENT_DIR`, but it has no effect here: `run_in_sandbox` passes
  `--clearenv` and the adapters set only `HOME` (plus `PATH`), so a sandboxed
  pi always resolves its state to `~/.pi`, which is why that exact path is the
  one bound read-write. Claude Code's `~/.claude` is read-write for its own
  reason: it holds the session transcripts under
  `~/.claude/projects/<slugified-cwd>/`, and a read-only `~/.claude` is not an
  error to Claude Code — it finishes the turn and saves no transcript, so the
  next resume fails with a session Claude Code does not know. The global
  settings and plugins under it, and the user-scope MCP servers, are loaded on
  purpose: a turn should have the same setup the human has in a shell, and a
  half-configured agent would behave differently from what the human sees.
  Those three binds (`~/.claude`, `~/.pi`, `~/.omp`) are read-write in *every*
  sandbox launch — agent turns, `.symphony/setup` and the QA serve, whichever
  agent the daemon is configured for — so a sandboxed process can edit agent
  settings it never loads itself: a Claude Code hook in
  `~/.claude/settings.json`, `~/.pi/agent/settings.json`, or OMP's
  `~/.omp/agent/config.yml`. The next time the human runs that agent on the
  host, those settings — hooks included — run outside the sandbox. The same
  holds for `~/.cache` and `~/.local/share`, which hold programs the host runs
  (`~/.local/bin/claude` links into `~/.local/share/claude/versions/`). This is
  by design, not an open gap: the sandbox defends against an agent that makes
  a mistake, not against hostile code (README and `docs/how-it-works.md` say
  so), and a hostile process already has the `gh` login, the SSH agent, the
  network and a readable `$HOME`. Narrowing these binds to per-agent
  allowlists was evaluated and rejected as fragile for no real gain (see
  gnosis). `sandbox.py` carries the same note at the bind lines. Do not widen
  them further.
- **`git clone` is the only git command the daemon runs on the host for a
  ticket checkout.** The checkout is bound read-write in the sandbox, so
  `.git/config` and `.git/hooks` are agent-written input, and git starts the
  programs they name: `core.fsmonitor` on `git status`, `post-checkout` on
  `git switch`, `reference-transaction` and `core.sshCommand` on `git fetch`
  (all verified with git 2.47). Git's own manual says a `.git` directory from
  an untrusted source is not safe to run git in. A list of `-c` overrides was
  rejected because the set of such keys has no end (filter drivers have free
  names). So `dirty_summary` (`git status`, `git rev-list`, `git stash list`)
  and `_git_switch_branch` go through `workspace._run_git_in_sandbox`, which
  passes only the hide list and the ticket's `tmp/` (no `extra_rw_paths`,
  `dir_map`, secrets file env or attachments mount) and kills the command
  after `SANDBOX_GIT_TIMEOUT_SECONDS`, because `dirty_summary` runs on the
  poll loop thread; a failure or a time-out reads as "could not verify",
  which callers treat as dirty, and a timed-out `git switch` raises
  `BranchFailed` without the `switch -c` attempt. That sandbox is narrower
  than the agent's only in its write mounts: the ticket's own directory
  (`secrets.env`, `attachments/`) stays readable through the read-only root
  bind, exactly as it is for the agent, so a hook started there reaches
  nothing the agent could not already read. Nothing fetches in an existing
  checkout: fetch needs the daemon's credentials, so it cannot move into the
  sandbox. When `clone_workspace` finds an existing checkout it deletes it
  and clones again if `dirty_summary` reports no unsaved work, and otherwise
  (unsaved work, or a check that could not run) returns it unchanged.
  Because that deletion is routine and has no second move to guard it,
  `dirty_summary` counts more than uncommitted files and local-only branch
  commits: `rev-list` also starts from `HEAD` (a detached one included;
  `--ignore-missing` keeps a repository with no commit from failing the
  check) and any stash entry counts. Commits reachable only from the reflog
  are deliberately not counted: the reflog also holds every amended and
  rebased commit, so nearly every checkout would read as unsaved;
  `_prepare_workspace` first ends QA for a serve that this ticket owns
  (`_end_qa(ticket_id=...)`, one lock acquisition, since this is a
  worker thread racing `_reconcile_serve`), because a serve that dies when
  its checkout is replaced would be reported as "serve died" and move the
  ticket to Needs Input under the new turn. The stop that ends QA there is
  synchronous, so it always finishes before the checkout is replaced.
  `.symphony/config.yaml` is read
  from the checkout's files in
  `_prepare_workspace` only, so once per workspace preparation (a retried
  start or a session-less recovery reads it again, a resume never does). The
  read opens `.symphony` and the file by descriptor with `O_NOFOLLOW`, so no
  symbolic link is followed, and refuses a non-regular or oversized file (a
  FIFO would block the worker). Its `turn_timeout_seconds` override is stored
  in `TicketState.turn_timeout_seconds` (`None` means the global value); the
  resume pipeline never reads the file, because the agent could then change
  its own limit or block its own ticket with a broken file. On a checkout
  that was kept because of unsaved work, a repeated preparation reads the
  agent's copy of the file; that is accepted. Accepted consequences: a change
  to the file on the remote takes effect only on a new clone (a new ticket,
  or a repeated start whose checkout was clean), the daemon no longer refreshes `origin/*`
  before a turn, and the output of the sandboxed git commands is
  agent-controlled (the agent can make its own checkout look clean). Do not
  add a host-side `subprocess` call with a ticket checkout as its working
  directory, and do not read a checkout file on the host in a way that
  follows a symbolic link out of the checkout. `checkout.py` is not covered:
  it inspects the daemon's own package checkout, which the sandbox mounts
  read-only. In the unsandboxed trial mode none of this holds.
- **Without bwrap the daemon runs unsandboxed, but only as a trial.**
  `cli._configure_sandbox_for_missing_bwrap` runs after the config loads
  (the rule needs the tracker type) and before the `--validate-config`
  return. With `bwrap` on the daemon's `PATH` it does nothing. With `bwrap`
  missing it allows the run only when the tracker is the built-in web UI
  *and* `sys.stdin.isatty()`; anything else (a Linear or GitHub config, a
  supervised service) exits with the install hints, exactly as before. The
  two conditions are deliberate: the first run generates a web UI config, so
  "a config exists" cannot tell a trial from a real install, while Linear and
  GitHub configs hold live API tokens and a service must fail loudly instead
  of adapting. A non-empty `sandbox.dir_map` is a startup error in that mode,
  because a mapping cannot be honoured without a mount. There is no config
  key or flag that turns the sandbox off, on purpose: with `bwrap` installed
  the sandbox is always used. Do not add one. The mode is the module-level
  switch in `sandbox.py` (`disable_sandbox()` / `is_sandboxed()`, default
  sandboxed), set once by `cli.main` and never persisted; a re-exec decides
  again from scratch. It is a switch rather than a parameter because the
  parameter would pass through every adapter, `agent_runner`, `workspace`
  and orchestrator signature; both fail closed, since a call site that
  ignores the switch tries to start `bwrap`. When it is off,
  `run_in_sandbox` starts the command directly: cwd is the ticket's repo,
  the environment is the same clean one plus `TMPDIR=<ticket>/tmp`, and
  `hide_paths`, `extra_rw_paths`, `attachments_path` and `dir_map` are
  ignored. None of the masking invariants in this file hold in that mode:
  the agent reads `config.yaml`, `symphony.db`, sibling tickets, the secrets
  source dir and `tickets/` as plain files, as it does any legacy
  `state.json` or `webpush.json` an old workspace still holds. The command is
  started in its own session and returned as `_ProcessGroupPopen`, whose
  `kill()` signals the whole process group, so none of the existing
  `proc.kill()` call sites changed. That override exists only for this mode:
  under bwrap `--unshare-pid` already removes every descendant, and without
  it a surviving QA dev server keeps its port and a surviving tool process
  can write to the repo during the next turn. Accepted gaps: there is no
  `--die-with-parent` equivalent, a process that starts its own session
  leaves the group, and descendants left behind by a leader that exited by
  itself are not signalled (the guard that avoids signalling a recycled pid
  forbids it). Attachment paths in prompts name the host attachments dir
  instead of `/tmp/symphony-attachments` (`_attachment_mount` in
  `orchestrator.py`), because that mount exists only inside bwrap.
- **The daemon workspace root is masked from the sandbox**, with only the
  current ticket's own dir bound back. Because `run_in_sandbox` binds the whole
  host filesystem read-only at `/` and the agent's cwd is
  `<workspace_root>/<ticket>/repo`, `config.yaml` (live Linear/GitHub tokens),
  `symphony.db`, `tickets/` and every sibling ticket dir were readable with a
  plain `cat ../../config.yaml`.
  `Orchestrator._sandbox_hide_paths_for` appends the workspace root itself to
  the configured `sandbox.hide_paths`, and all five sandbox launch points use
  it (initial turn, resume turn, `.symphony/setup`, QA serve, `.symphony/stop`), as does
  `workspace._run_git_in_sandbox` and every other `run_in_sandbox` caller that
  passes that list. A hide path that strictly contains the checkout's ticket
  directory is treated by `run_in_sandbox` as a whole-subtree mask: one
  `--tmpfs <path>`, then `--ro-bind <ticket_dir> <ticket_dir>`, and only then
  the checkout's read-write bind.
  The whole-subtree mask, rather than a mount per root entry, is load-bearing:
  a file hidden with `--ro-bind /dev/null` becomes readable again once the host
  replaces it with `os.replace` (the kernel detaches the mount — the settings
  page now rewrites `config.yaml` while turns run), and an entry created in the
  root after launch is visible through the read-only root bind. A `tmpfs` over
  the directory has neither hole. The ticket directory is bound back read-only
  (not read-write) because it holds `secrets.env`, `attachments/` and the
  dir_map sources in `mounts/`; only `repo/` and the `/tmp` mount are writable.
  Position in the argv is load-bearing too: the mask comes after the `/tmp`
  bind (so a workspace root under the host `/tmp` is not shadowed by it) and
  after the tool-state and `extra_rw_paths` binds (so neither can re-expose a
  root that lives under one of them); the ticket-dir rebind comes before the
  repo's read-write bind so the repo stays writable; and only `dir_map`'s
  explicit binds follow it. Hiding the ticket directory itself fails closed
  with `WorkspaceError`: only an ancestor mask emits the rebind, so masking the
  ticket dir would start a sandbox whose cwd, `secrets.env` and `tmp/` are
  gone; a hide path *inside* the checkout (`repo/.git`, say) is still an
  ordinary mask, because it does not take the checkout with it.
  `_sandbox_hide_paths_for` lists the root, and a root it cannot list raises
  `WorkspaceError` and aborts the launch rather than masking without the
  symlink targets. It lists the root for one reason only: a top-level
  entry that is a symbolic link is hidden by the root `tmpfs`, but its
  *target* is not, so the resolved target of every top-level symlink whose
  target lies outside the root is appended to the hide list as well (the
  per-entry mask this replaced resolved each entry and so covered the target —
  `config.yaml` or `secrets/` symlinked out of the root would otherwise stay
  readable at the target's real path; note the daemon refuses to write through
  a symlinked `config.yaml` on the settings page, but a terminal can create
  one). A target inside the root needs nothing, because the root mask covers
  it. `DEFAULT_HIDE_PATHS` deliberately does **not**
  cover the root, because masking is computed, not configured. An absolute
  `dir_map` value can still punch through, by design and without a containment
  check, so mapping the workspace root — or any ancestor of it, which is the
  likelier accident — re-exposes `config.yaml`. `_warn_if_dir_map_exposes_config`
  logs that once from `run()` at startup. It warns rather than blocks on
  purpose: exposing the workspace has legitimate uses, such as running Symphony
  on Symphony where the agent needs a real workspace database (`symphony.db`).
- **Per-repo secrets are copied, not mounted.** Before four of the five
  sandbox launches (all but `.symphony/stop`, which reuses the path the
  serve was given, kept on `_ActiveServe`), `workspace.ensure_secrets_file` maps the repo URL to
  `<secrets_dir>/<host>/<path>.env` (default `<workspace>/secrets`) and copies
  it to `<ticket_dir>/secrets.env` (0600), or deletes a stale copy; the path
  is passed as `SYMPHONY_SECRETS_FILE`. That path is built from the
  *canonical* ticket directory (`os.path.realpath`), because the sandbox masks
  the workspace root and binds the ticket directory back at its canonical
  path: a path built from a workspace root reached through a symlink would
  name an alias that is gone inside the sandbox. The values are never parsed
  or put into the env. When a file was installed, both pipelines append
  `SECRETS_FILE_NOTE` (`orchestrator.py`) to the turn's message, before the
  question-format note, because nothing else tells the agent the file exists
  and the base prompt warns it away from secret files. A file bind was
  rejected because editors save by rename and a bind keeps the old inode.
  The repo URL comes from the tracker and is untrusted, so the realpath
  containment check in `repo_secrets_path` is the security boundary. The
  default source dir is covered by the workspace-root masking; a custom
  `secrets_dir` is appended to the hide list by `_sandbox_hide_paths_for`; if
  it is or contains the ticket dir, the launch fails closed with
  `WorkspaceError`. `.` and `..` URL components are rejected outright,
  because a `..` that stays inside `secrets_dir` would still select another
  repo's file. On the web UI backend the same file is also written from the
  browser (`GET /projects/secrets?url=` and its two POSTs,
  `webui/secrets_page.py`) and from the bearer-authenticated agent API
  (`GET`, `PUT` and `DELETE /api/v1/projects/secrets` in
  `webui/agent_api.py`, also exposed as `list_secrets`, `set_secret` and
  `delete_secret` MCP tools). Both resolve the path through the page's
  `secrets_path` (which calls the same `resolve_secrets_dir`, `_clone_url`
  and `repo_secrets_path`) and its `read_names`, and both edit through
  `secrets_file.py`, so the page, the API and the sandbox always name one
  file and share one lock. Values are write-only on both: no response, an
  error re-render or API error included, carries a stored or submitted value,
  and both list names only. The API answers 404 for a project outside the
  managed list, 409 for a project with no usable file (`secrets_path` or
  `read_names` is `None`), and 400 for a bad name or value, an omitted or
  null PUT `value` (an explicit `""` is allowed), or an invalid DELETE
  `name`; a valid but absent name stays an idempotent 200. A write takes
  effect on the next agent turn, `.symphony/setup` or QA serve launch for
  the project, and `.symphony/stop` reuses the serve's existing copy. Names
  come from lines matching `^\s*(export\s+)?NAME=`; every other line is kept
  byte for byte, a set replaces the first defining line and drops later ones,
  and a remove that leaves only comments and blanks deletes the file. Writes
  go through one process-wide lock and `os.replace` (mode 0600). Only a
  project in the store's projects (active or archived) has a page (otherwise
  404). A project
  whose mapping raises, or whose mapped path exists but is not a regular file
  (a directory, a FIFO or a symlink), is "not available" for that project
  alone: a plain Secrets link and the page's note, never a failed Projects
  page. The file is
  only ever read through one `os.open` with `O_NOFOLLOW|O_NONBLOCK` followed
  by an `fstat` of that descriptor that must say regular file; do not check a
  path and open it afterwards, and never open a FIFO without `O_NONBLOCK`.
- **The OpenCode session id is captured from the first NDJSON event** that
  includes `sessionID`; that value is the main session and any event whose
  top-level `sessionID` differs is subagent chatter. The final assistant
  message is assembled differently per path: a *successful* turn is trimmed
  to the closing reply of every response in the run (`_assemble_final_reply`:
  subagent-session events are dropped, events are split into responses at each
  main-session `step_finish` whose `part.reason` is `"stop"`, each response
  keeps only the `"text"` segments after its last `tool_use` event, and the
  surviving replies are joined in stream order with a horizontal rule without
  deduplication; an empty result falls back to the full assembly). One
  `opencode run` process can hold several responses because the main agent
  goes idle while background jobs run and is woken for another response when
  one finishes. The *timeout*
  path keeps the full `_assemble_message` trace — every `"text"` segment
  plus one `*tool title*` line per tool call — because it is the only
  diagnostic on a killed turn. Other event types are intentionally ignored.
  `AgentCancelled` carries a parsed session id when available, and the
  orchestrator salvages it (plus the current agent tag) only into a
  still-present state entry with no session id, without changing its status.
  Thus a killed first turn with a later reply resumes instead of restarting.
  The pi family (OMP and pi) emits a `session` event as its first stdout line
  before any model work, so its id is normally available immediately.
  OpenCode's id first appears on the first event carrying `sessionID`
  (`step_start`); a kill before that produces `None` and follows the existing
  fresh-start path.
- **pi is OMP's upstream and their JSON protocols are byte-compatible.**
  `omp.py` and `pi.py` share `pi_protocol.py`; only their argv differs. Do not
  split the parser.
- **The pi family namespaces sessions by cwd path**, under
  `~/.omp/agent/sessions/<slugified-cwd>/` for OMP and
  `~/.pi/agent/sessions/<slugified-cwd>/` for pi, exactly like OpenCode.
  Moving a repo path therefore breaks resume for all agents; retain the
  per-ticket workspace path across turns.
- **The pi family's prompts are unconditionally prefixed with a newline.** Any
  message argv beginning with `@` is an attachment, so OMP or pi exits 1 with
  "File not found" for ticket text that starts with `@developer`. The prefix
  is applied in both paths even when the prompt already starts with a newline.
- **pi resumes with `--session <id>`, never `-r <id>`.** In pi, `-r` is a
  boolean session *picker* and does not take a value. Measured behaviour of
  `pi -p --mode json -r <id>`: pi opens the interactive picker, writes zero
  bytes to stdout, and exits 0. Under the daemon that yields no `session`
  event at all, so the turn either fails the missing-session-id check or
  stalls until the idle watchdog kills it. `--session <id>` is the only
  resume flag that works; it is verified to carry context across turns.
- **pi must always use `--no-approve`; never pass `-a` or `--approve`.** An
  interactive trust approval inherited from global settings would let a
  checked-out repo load extensions, skills, prompts, and themes;
  `--no-approve` makes daemon behavior deterministic.
- **OpenCode is V2 only, and `--standalone` is a security requirement.** Both
  turns run `opencode run --standalone --format json --auto --print-logs`
  (V1 flags `--dir` and `--dangerously-skip-permissions` are gone; the
  sandbox's `--chdir` supplies the cwd). Without `--standalone`, V2 connects
  to the user's shared background OpenCode server over localhost TCP — the
  sandbox shares the host network — and the agent's tools then run on the
  host outside bwrap. Verified empirically; `tests/test_opencode.py` asserts
  the flag in both argvs. There is no `OPENCODE_PERMISSION` env: V2 has no
  subagent permission hang, defaults `external_directory` to allow, and has
  no `doom_loop` permission. V2 reports failures as a stdout NDJSON
  `{"type":"error","error":{"message":...}}` event with exit code 1 and empty
  stderr; `_execute` includes those messages in the `OpenCodeError`.
- **OMP and pi need no permission-env equivalent.** OMP's
  `--auto-approve` setting lets a task-tool subagent run to completion; pi has
  no tool-approval gate.
- **Claude Code is decided by `is_error`, never by `subtype`, and its argv
  order is load-bearing.** `claude.py` runs `claude -p --output-format
  stream-json --verbose --dangerously-skip-permissions`, then `--model` when
  the ticket overrides one, then `--` and the prompt. `--verbose` is required
  for stream-json in print mode. `--dangerously-skip-permissions` is the only
  way an unattended turn runs at all: the sandbox is the boundary and no human
  is there to answer a confirmation, so every tool call must be pre-approved.
  The leading `--` stops a prompt that begins with `-` from being read as
  another flag. An unknown `--model` exits 1 with `subtype: "success"` and
  `is_error: true`, so the outcome comes from `is_error` and the return code
  only. A resume passes `--resume <id>`, and an empty id is rejected rather
  than launching an unrelated new session. `claude -p` has no positional
  attachment argument, so `_with_files` names the files at the end of the
  prompt text instead.
- **Turns have an idle watchdog on top of the absolute timeout.** `_execute`
  drains stdout/stderr with one thread per stream and kills the process when
  neither produced output for `turn_idle_timeout_seconds` (default 1200s) or
  after `turn_timeout_seconds` in total; the tracker comment says which limit
  fired (`AgentTimeout.reason`). Load-bearing for OpenCode: `--print-logs` (which
  only emits server logs with `--standalone`) in both
  `run_initial` and `run_resume` mirrors OpenCode's internal log to stderr —
  the parent's NDJSON stdout is silent while a subagent task runs, so without
  the flag stdout alone is no liveness signal. Do not filter out the hourly
  `cleanup prune` log line; it resets the watchdog, and that is accepted.
  OMP and pi need no `--print-logs` equivalent: both emit
  `tool_execution_update` roughly once a second on the parent stream while a
  subagent runs, so stdout alone is a real liveness signal.
- **Do not trust pi-family JSON-mode exit codes for mid-turn failures.**
  `_validate_final_turn` must inspect the last `turn_end`'s
  `message.stopReason` because auto-retry emits several; treat `error` and
  `aborted` as failures and surface `message.errorMessage`. pi and OMP can exit
  0 after an API failure. Check `returncode < 0` first so a signal kill remains
  a cancellation.
- **Sessions are tagged with the agent that created them.** `TicketState.agent`
  and `SessionRecord.agent` persist the tag; `None` is a pre-change record and
  reads as `opencode`. Because session IDs are adapter-specific, a mismatch
  with the configured agent discards the live session and durable snapshot and
  starts a fresh session rather than attempting a resume.
- **Restart recovery re-runs the interrupted turn, capped.** When the daemon
  restarts (or a pipeline thread dies) mid-turn, the ticket stays in
  `TicketStatus.working` and tick step 4 calls `_rerun_interrupted_turn`,
  which re-runs the interrupted turn instead of bouncing the ticket to Needs
  Input: with a session id and pending human comments it resumes the session;
  without a session id it restarts the initial pipeline (carrying any pending
  comments into the prompt); with a session id but nothing pending it parks
  the ticket in `needs_input` with a "reply to continue" comment. Each re-run
  increments `TicketState.interrupted_turns` (persisted before the re-run
  starts), and after `_MAX_INTERRUPTED_TURNS` (3) consecutive interruptions
  the daemon posts a give-up comment, advances `last_seen_comment_id`
  best-effort, and parks the ticket in Needs Input without resetting the
  counter. The give-up advance moves `last_seen_comment_id` past the
  triggering comment, so that comment is deliberately not replayed — the
  human must reply again. The counter is reset to 0 only when a turn starts
  from genuinely new input (the pipelines do this alongside
  `status = working`), and the recovery re-run only fires for tickets that are
  still in the tick's trigger list and not cleanup-refused, so untriggered
  tickets and dirty-workspace refusals are left alone.
- **A stopped turn's input is kept for the next turn.**
  `TicketState.replay_from_comment_id` records the anchor a stop notice moved
  `last_seen_comment_id` past, and the next turn reads human comments from it
  when set. It is set only where a stop notice is anchored: the three paths are
  `_park_cancelled_turn` (Stop, left In Progress, QA entry, untriggered
  projectless stop), the dirty-workspace refusal park in tick step 3, and the
  tick step 4 repair of a stale `working` ticket found in QA after a restart.
  All three park through `_park_stopped_turn`, which in one save moves the
  status to `needs_input`, records `replay_from_comment_id` and moves
  `last_seen_comment_id` to the newest existing comment before the notice
  posts. `_park_cancelled_turn` and the QA repair then call
  `_anchor_stop_notice`; the dirty refusal makes its own post-comment write,
  anchoring `last_seen_comment_id` to the refusal comment only if it parked.
  After a successful baseline fetch the notice and earlier comments cannot by
  themselves start a turn even if the daemon exits between the notice post and
  that second write, while a later human reply still replays the stopped
  turn's input. A failed baseline fetch still parks but leaves the cursor
  where it was.
  It is written only when it is `None`, so repeated stops keep the oldest
  anchor; `REPLAY_FROM_START` (the empty string) is stored when the old anchor
  was `None`, because `None` in the field means "no stopped turn left input
  behind" and the empty string carries "read from the start of the thread".
  The trigger gate still measures from `last_seen_comment_id` (only a human
  comment after the stop notice starts a turn); `_resume_pipeline`, the tick
  step 4 no-session fresh-start path (the pending input it hands
  `_new_ticket_pipeline`) and `_rerun_interrupted_turn` read input from
  `replay_from_comment_id` when set, else `last_seen_comment_id`.
  `_prepare_workspace` carries the field onto the fresh state entry a retried
  or recovery initial pipeline creates, so two stops in a row still keep the
  oldest anchor. Pipelines clear it to `None` wherever they advance
  `last_seen_comment_id` at turn end (success and error paths), so a daemon
  restart mid-turn still replays the carried comments; a turn cancelled before
  its end leaves it for recovery. A stop that parked the entry while the final
  or error post was in flight keeps its anchor (the late write checks the live
  entry under `_state_lock`), `_park_interrupted_turn` clears it when recovery
  gives up and advances `last_seen_comment_id`, and a replay anchor comment
  deleted on the tracker falls back to the post-notice comments. `SessionRecord`
  does not carry it.
- **Auto-restart on checkout change is detection only.** `CheckoutWatcher`
  (in `checkout.py`) stores the package checkout's `HEAD` at `run()` startup
  and, each loop iteration *before* `_tick`, re-reads it. A change counts only
  when `_active_tasks` is empty under `_task_lock` — only `_tick` schedules
  tasks, so nothing can start between the check and the shutdown handler — and
  the new checkout must pass `python -m symphony_linear --validate-config
  --workspace <ws>` (`validate_checkout`, 60s timeout), and its `HEAD` is
  re-read after validation so a move during the minute-long subprocess defers
  to the next tick. On success `run()`
  breaks the loop with `True`, so `_shutdown_handler` runs normally (webhook
  stop, subprocess/serve kill, state save), after which `run()` reports a
  restart only if no signal set `_shutdown` during cleanup, and `cli.main`
  then re-execs the original command line with `os.execv`, keeping the same
  PID. On validation
  failure the baseline advances to the new `HEAD` so it is not retried every
  tick, and the old code keeps running until the next move. If the package
  directory is not a checkout, git is unavailable, or
  `symphony_linear/__init__.py` is not tracked (`git ls-files --error-unmatch`)
  — e.g. a wheel installed into the repo's own `.venv` — the watcher is
  `disabled`, logs once at INFO, and `read_head` is never called again. An
  enabled watcher logs its baseline `HEAD` once at startup, and a move seen
  while tasks are in flight logs one INFO deferral per new `HEAD` (not once per
  tick) until the tasks finish. A
  running QA serve never blocks a restart; it is relaunched after. Uncommitted
  edits do not move `HEAD`, so they never trigger it, and `execv` lives in
  `cli.py` (not the orchestrator) to keep the latter testable.
- **A restart can also be asked for, and then it is not detection.** Another
  thread (the web UI's settings page, after it has written and validated
  `config.yaml`) calls `Orchestrator.request_restart()`, which sets a
  `threading.Event` and calls `wake()` so the sleeping loop notices at once.
  `run()` checks `_requested_restart_due()` before `_checkout_restart_due()` on
  each iteration and breaks with the same empty-`_active_tasks` rule, returning
  True so `cli.main` re-execs; a request deferred by in-flight tasks logs one
  INFO line per request, not one per tick, and `is_restart_pending()` stays
  True (that is the settings page's banner) until the request is acted on. The
  request path does not skip checkout validation unconditionally: the caller
  validated the config it saved, but if the package checkout's `HEAD` differs
  from the `HEAD` `run()` recorded at startup, `_requested_restart_checkout_ok`
  runs the same `validate_checkout` a checkout change runs, at most once per
  new `HEAD` (`_restart_validation_failed_head`), because a failure leaves the
  request pending and re-running a one-minute subprocess every tick would be
  pointless. That memo is cleared by `request_restart` itself, so a *new*
  request (another save on the settings page, even with an unchanged form)
  validates the same `HEAD` again: the earlier failure may have been fixed, and
  the human is explicitly asking for the restart. A failed or re-moved checkout
  logs an error and keeps the old process running with the request pending; a
  disabled watcher means there is no checkout to check. Note the comparison is
  against the startup `HEAD`, not
  `CheckoutWatcher.head`: the watcher advances its baseline even after a failed
  validation, and restarting into the revision validation refused is the one
  outcome this guard exists to prevent. The settings page asks for the restart
  after every successful save, even one whose text did not change, which is why
  its button says Save and restart.
- **The `~/symphony` default workspace is created by an interactive run only.**
  `cli._resolve_workspace` keeps an explicit `--workspace` and a current
  directory holding `config.yaml` first (neither is ever created), and only
  when `sys.stdin.isatty()` falls back to `~/symphony`, where
  `first_run.ensure_default_workspace` writes `agent: <first of opencode, omp,
  pi, claude on the sandbox PATH>` plus a `webui` block on port 27149 with a
  random password, mode 0600 because the file is the password's only home. No
  agent found means nothing is created and the error names all four.
  `--validate-config` never takes the fallback even from a terminal, because
  the checkout watcher runs it unattended on every update; without a terminal
  a bad `WorkingDirectory` still fails loudly instead of adopting
  `~/symphony`. A restart re-resolves the same workspace: `_reexec` replays
  the original argv, which still has no `--workspace`, and the config the
  first run wrote is now present.
- **Mid-turn comments are explicitly discarded, not queued.** A human
  comment posted while a turn is genuinely running (a task is in flight in
  `_active_tasks`) is never consumed by that turn, so tick step 4 posts one
  "I did not read this" notice; the following ticks stay silent. The
  warning is read-only with respect to persisted state: it never touches
  `last_seen_comment_id` or the workspace database, because that id is the anchor
  `_rerun_interrupted_turn` replays from after a restart — a turn that
  completes normally already advances it past the warned comment via its
  end-of-turn write, so a mid-turn write is redundant, and in the sequence
  resume-consumes-H1 / human-posts-H2 / daemon-restarts it would leave
  recovery nothing to replay (parking the ticket with "reply to continue"
  instead of replaying H1 and H2). The in-flight lookup
  (`_is_task_in_flight`, same `_active_tasks` map and `_task_lock` that
  `_schedule_task` dedups with) is the signal, not the `working` status: a
  ticket stuck in `working` with no task in flight is an interrupted turn,
  and `_rerun_interrupted_turn` must still receive the pending comments as
  replay input — warning there would swallow them. The check sits after the
  untriggered / cleanup-refused / in-QA guards, which never warn, and is
  re-run after the warning's comment fetch: a turn that finishes while that
  fetch blocks gets no notice (its final reply already went out). "Pending"
  is measured from the per-turn `_turn_input_marker` (in-memory, guarded by
  `_task_lock`; key present = the running turn's input is fixed), never from
  `last_seen_comment_id` — no pipeline advances that marker until the turn
  ends, so measuring from it would accuse the comment that *started* the
  turn. Each pipeline writes the marker when it fixes its input
  (`_new_ticket_pipeline` and the replay path take a fresh
  baseline via `_baseline_comment_id`; the normal resume path reuses the
  newest id of the comments it already fetched), and a warning advances the
  marker past the comments it warned about, so each comment is warned at
  most once per turn; `_task_wrapper` pops it with the task. Tracker errors
  are swallowed: a failed comment fetch leaves the markers untouched and the
  next tick retries, while a failed warning post still advances the turn
  marker — a failing post must not cause per-tick spam. Presence-gating
  is deliberate: while the key is absent (input not yet fixed), a pending
  comment cannot be told apart from the triggering one, so the daemon stays
  silent — better a silent discard in that window than a false accusation.
  Timestamps were rejected because tracker server time versus daemon local
  time makes a comment posted moments before the turn starts exactly the one
  that misclassifies. The marker is in-memory by design: on restart the map
  is empty, nothing warns, and recovery behaves exactly as it does today.
  Accepted consequence of the read-only warning: on a turn path that returns
  without an end-of-turn `last_seen_comment_id` write (`AgentCancelled` or an
  `_is_cancelled` early return), a warned comment remains pending. In the QA
  case, `_reconcile_serve` parks the cancelled `working`/`bootstrapping` entry
  at `TicketStatus.needs_input` and advances `last_seen_comment_id` to its
  reply-to-continue notice while keeping the old anchor in
  `replay_from_comment_id`, so the next turn, started by a later human comment,
  reads the comments that fed the cancelled turn (including any warned
  mid-turn comment) together with that reply; the notice alone starts no turn.
  An untriggered ticket is left alone; preserving restart recovery is worth
  more than suppressing that late read.
- **No auto-retry on failure.** A failed ticket goes to `TicketStatus.failed`
  and only retries if the user comments (resume path) or if there's no
  session id yet (re-runs the initial pipeline). The internal status and the
  tracker state are deliberately decoupled: every failure path that ends in
  `TicketStatus.failed` with a tracker comment also transitions the tracker
  ticket to its Needs Input state — before posting the error comment (a
  comment without a state change self-amplifies through the webhook) and only
  when the ticket is not cancelled (a human may have moved it to QA
  mid-turn) — via `_transition_failed_to_needs_input`. The internal status
  stays `failed` so the retry routes above keep working. Interrupted turns
  are the exception: they are re-run by the restart-recovery invariant above.
- **A mid-turn move out of In Progress stops the turn.** Tick step 4, before
  its normal per-status handling, looks at each tracked ticket that is still in
  the trigger list whose tick-list state is neither the in-progress state name
  (`transition_name_for(TransitionTarget.in_progress)`) nor QA and that has a
  registered subprocess entry (`_subprocesses[tid]`; covers an agent turn and
  `.symphony/setup`). It re-fetches the issue with `get_issue` *before*
  checking process liveness (`returncode is None`), and when the fresh issue is
  still neither In Progress nor QA it stops the turn: `_cancel_ticket`, then
  the shared `_park_cancelled_turn` helper — the same park/notice/anchor logic
  `_reconcile_serve` uses for a QA winner — which, for a `working` or
  `bootstrapping` entry, sets `TicketStatus.needs_input` and moves
  `last_seen_comment_id` to the newest existing comment before posting one
  `cleanup`-kind notice naming the current state, keeps the old anchor in
  `replay_from_comment_id`, and anchors `last_seen_comment_id` to that notice
  afterwards, deliberately leaving the tracker state alone. The
  rest of step 4 is then skipped for that ticket (no mid-turn warning, no
  scheduling); a `TrackerError` on the re-fetch is logged and the ticket is
  skipped until the next tick. "Task in flight" is not the signal — the daemon
  leaves the ticket in Needs Input at turn start (before its In Progress
  transition) and turn end (after its Needs Input transition), and re-reading
  the issue before checking liveness avoids both: a live process implies the
  In Progress transition already ran. Accepted risk: if that transition failed,
  the next tick stops the turn. A cancel that kills `.symphony/setup` makes
  `run_setup` raise `SetupFailed`; `_prepare_workspace`'s finalize failure path
  checks `_is_cancelled` first and returns quietly (no error comment, no
  `failed` state, no sticky `setup_error`), so it cannot clobber the parked
  entry. As with the QA path, the notice anchors `last_seen_comment_id` while
  `replay_from_comment_id` keeps the old anchor, so only a later human reply
  resumes and that turn reads the comments that fed the stopped turn too.
- **Setup errors are sticky.** `setup_error` is set when project/repo-link/
  workspace prep fails, and is cleared only when the user comments on the
  ticket. Don't clear it elsewhere. A failed `.symphony/setup` in the
  new-ticket pipeline does not set it: `_prepare_workspace(...,
  tolerate_setup_failure=True)` returns the error in
  `_PreparedWorkspace.setup_failure`, the pipeline posts a `setup`-kind notice
  and the first turn's prompt carries the error so the agent can fix it. The
  QA setup pipeline leaves the flag off and still blocks, because it has no
  turn to hand the error to.
- **QA serve is a global singleton, in-memory only.** When `linear.qa_state`
  (or `github.qa_status`) is configured and a ticket enters that state — for
  the built-in backend QA is always enabled, `LocalTracker.qa_enabled` is
  true — `_reconcile_serve` runs the repo's `.symphony/serve` script in the
  sandbox and stores the Popen in `Orchestrator._active_serve` (an
  `_ActiveServe` dataclass). At most one serve runs across the whole daemon.
  When QA is enabled, the initial prompt (only, not resumes) ends its body
  with `QA_SCRIPTS_NOTE` (`orchestrator.py`), one sentence naming `setup`,
  `serve` and `stop`, because the agent never sees Symphony's docs.
  The newest QA entrant always wins — QA ends for incumbents (kill, then
  stop) and they are bumped back to
  `needs_input_state`. When a winner has an in-flight agent turn,
  `_reconcile_serve` cancels it before starting the serve. For a `working` or
  `bootstrapping` state entry, the cancellation parks the internal status at
  `TicketStatus.needs_input` and moves `last_seen_comment_id` to the newest
  existing comment before posting one `qa`-kind comment telling the human to
  reply to continue, then advances `last_seen_comment_id` to that comment, so
  earlier comments cannot start a turn on their own even if the post fails
  (a later human reply still replays them); it deliberately
  leaves the tracker ticket in QA.
  Nothing about the serve is persisted to the workspace database; on daemon restart the
  reconciliation loop sees the ticket still in `qa_state` and relaunches the
  serve naturally. A serve that dies (within or after the 10s watchdog window)
  gets a tracker comment with the rc and a stdout/stderr tail, and the ticket
  is transitioned back to `needs_input_state` to avoid a respawn loop — except
  clean exits within 10s, which are silent (the script is assumed to have
  daemonized a child). A clean exit is not an end of QA: the watchdog marks
  the record `daemonised` and keeps it, so the ticket stays the QA owner and
  the next tick does not start the serve again. (Clearing the record there, as
  this used to, started the serve once more per poll for as long as the
  ticket stayed in QA.) A winner with
  **no state entry and no session snapshot**
  is a ticket that never worked, so `_reconcile_serve` schedules a background
  setup task (`_qa_setup_pipeline`) that runs the shared `_prepare_workspace`
  helper — clone, project config, branch, `.symphony/setup` — instead of
  refusing it; the ticket ids of in-flight setup tasks live in the in-memory
  `_qa_setup_tasks` set (guarded by `_task_lock`), and `_reconcile_serve`
  returns early for a winner in that set so the task is never cancelled and no
  comment is posted. The task parks the entry at `needs_input` with no session
  and a comment baseline and posts the workspace metadata comment, but leaves
  the tracker in QA, so the next tick starts the serve. A no-state winner that
  *does* have a session snapshot keeps the refusal below (`_bail_qa_no_workspace`):
  re-cloning it would serve base-branch code, since the agent's commits lived
  only in the deleted local clone (gnosis zqgxcm).
  **Every end of QA goes through `_end_qa`**, the only way a record leaves
  `_active_serve`. There are five: the owner left QA or a newer ticket won
  (`_reconcile_serve`); the serve failed (the watchdog and the post-watchdog
  reconcile both call it, so stop runs after a failed serve too, because what
  the serve started before it failed is still out there); the ticket was
  cancelled (`_cancel_ticket`, which the tick calls for an untriggered ticket
  and `_reconcile_serve` for a winner with an agent turn in flight); its
  checkout is about to be replaced (`_prepare_workspace`); and daemon
  shutdown. The record is
  selected by identity (`av`: a no-op unless it is still the active one, so a
  late watcher of a serve that was already ended, or replaced by a newer serve
  of the same ticket, never ends that one) or by `ticket_id` (`None` selects
  whichever record is active), and the ownership test and the detach share
  one `_serve_lock` acquisition, so a serve replaced between a caller's own
  check and the call is never ended twice or killed by mistake, and stop
  runs exactly once per serve. After the detach `intentional_kill` is set and
  the process is killed if it is still alive, which is what suppresses the
  failure comment in the watchdog and the reconcile. Stop then runs for
  every record, even one whose process already exited: killing bwrap removes
  processes only, and a serve such as `docker compose up -d` leaves its work
  in containers. A `daemonised` record is not an exception — it is ended by
  the same five paths, and killing its exited process is a no-op.
  The watchdog is the only classifier of an exit inside its 10s window: it
  sets `watchdog_done` when it returns, on the still-alive path too, and the
  post-watchdog check in `_reconcile_serve` skips a record whose watchdog has
  not finished. Without that, a reconcile between a clean exit and
  `daemonised = True` reported the serve as dead, moved the ticket to Needs
  Input and ran stop on what `docker compose up -d` had just started.
  `workspace.run_stop_script` gives it the mounts the serve had (`dir_map`,
  the secrets file path and `tmp/` are kept on the record; the hide paths are
  rebuilt, as every launch rebuilds them). It skips silently at debug level
  when the repo has no executable `.symphony/stop`, logs and skips when the
  checkout is gone, and posts one `qa`-kind comment, never a state change,
  when the script exits non-zero, is killed at `STOP_TIMEOUT_SECONDS`
  (`workspace.py`, 120), or cannot be launched at all (`WorkspaceError`,
  a missing bwrap, or any other `OSError`, such as the interpreter-less
  script the unsandboxed trial cannot exec). A launch failure is caught in
  `_run_stop_script` because the record is already detached when it runs: an
  exception there would abort the cleanup or the shutdown that ended QA.
  The script's stdout goes to `DEVNULL`; only stderr is captured, for that
  comment. Nothing about a pending stop is persisted: a daemon
  crash means the stop never runs, and the docs tell repos to write serve so
  it copes with what it left behind.
  **`_qa_lock` is held for the whole of a stop and for a serve start**:
  `_end_qa` takes it, and `_reconcile_serve` launches the serve and publishes
  the record under it. It exists because every checkout is `<ticket>/repo`,
  so a tool that names its resources after the working directory (docker
  compose's default project name is `repo`) gives every ticket the same
  name: a stop for ticket A that ran after ticket B's serve started would
  tear down B's resources. With the lock a stop finishes before the next
  serve starts and none can begin between the two. It is separate from
  `_serve_lock` on purpose: that one guards the record pointer and stays
  short, and it is never held across a stop. Stop is synchronous, on
  whichever thread calls `_end_qa`: the poll loop thread (`_reconcile_serve`,
  `_cancel_ticket` from the tick, and shutdown), the serve watchdog thread,
  and worker threads (`_prepare_workspace`). A tick can therefore stall
  for `STOP_TIMEOUT_SECONDS` (120, plus up to 10 more to collect stderr
  after the kill), and a shutdown for the same on top of its kill wait; both
  are accepted, because a cleanup path that removes the workspace right
  after must never remove it under a running stop.
- **Model override via `Model: <value>` labels, two tiers.** Resolved per
  turn from the freshly fetched issue by `model_for_issue` in `tracker.py`:
  the issue's own labels first, then `issue.project.labels` (a `None`
  project leaves only the issue tier), so precedence is issue label >
  project label > the agent's own default. Both tiers go through the same
  `model_from_labels` (case-insensitive prefix match; value looked up in the
  top-level `models:` alias map case-insensitively, passed through verbatim
  on a miss), so alias handling and the empty-value / multiple-label
  warnings behave identically either way. The resolved id becomes `--model`
  for the primary agent's turns, initial and resume; subagents are
  unaffected. Nothing is persisted — changing or removing either label takes
  effect on the next turn. The final-comment footer kind appends
  `· model: <id>` when overridden (the middle dot is the U+00B7 footer
  separator, so `is_bot_comment` still matches); it does not say which tier
  won. Each configured alias is provisioned on Linear at startup alongside
  the trigger label as *two* labels, one per namespace: `IssueLabel` and
  `ProjectLabel` are unrelated objects and neither applies where the other
  belongs (`provision_model_labels`, no state caching — unlike the trigger
  label it re-checks every start, so two API calls per alias per start).
  The labels must be flat and named exactly `Model: <alias>`: a Linear label
  *group* named `Model` with children such as `Strong` does not work,
  because Linear reports only the child's own name in every
  `labels { nodes { name } }` selection, at either tier. That is reachable
  only by hand-creating a group; the provisioned ones are flat.
  The GitHub backend ignores the list and has no project tier
  at all — Projects v2 has no project labels (`ProjectV2` has no `labels`
  field and does not implement `Labelable`), and its issue labels are
  per-repository while a project spans repos.
  The override alone is what the final comment's `model:` segment names; the
  value sent to the harness is a separate variable. A harness session keeps
  its last `--model` and has no call that clears it, so
  `TicketState.model_override` records that a turn on the ticket started with
  an override: both pipelines set it before the harness starts (a killed turn
  may already have pinned the session), and a new-session turn with no
  override clears it. A session snapshot carries the mark on
  `SessionRecord.model_override` and the rehydrating pipeline copies it back,
  so a restored session still sends the learned default. The daemon learns the
  agent's own default only from a
  successful initial turn that reported a model with no override and did not
  fall back to another model mid-turn, storing it
  with the configured agent name as `StateStore.learned_default`, one JSON
  `state_meta` value holding the model and the agent (no schema change), and
  replacing any earlier value. A resume with no override and the mark set
  sends it, but only while the stored agent still matches the configured one;
  otherwise it sends nothing and logs one INFO line. A resume with no override
  and no mark sends nothing, because that session already follows the agent's
  configuration. A no-override initial turn logs nothing about models, and a
  failed or cancelled turn neither learns nor sends.
- **Every adapter reports the model each turn really ran on, through
  `on_model`.** The optional keyword callback on `run_initial`/`run_resume`
  is called at most once, after a successful turn only (never after a
  failure, timeout or cancellation), with one string in exactly the form the
  same harness accepts back as `--model`; the orchestrator uses it to learn
  the agent default above and to store the reply's used model. pi and OMP
  take the last assistant message's `provider` and `model` from the stream
  and report `provider/id`; neither reports a thinking level, so neither
  adds the `:<level>` suffix pi's `--model` also takes. Claude Code reports
  the newest top-level assistant message's `message.model`, because that is
  what really ran when a fallback model took over mid-turn, and falls back to
  the `system`/`init` model only when no assistant message names one; subagent
  events are ignored. Only Claude Code can also say a fallback happened: its
  callback takes `fell_back=True` when the init model exists and differs from
  the reported assistant model, and the initial pipeline then stores the reply's
  used model but learns no default from that turn, because the fallback is not
  the agent's configured model. With no init model or no assistant model there
  is no proof of a fallback. OpenCode's
  stream has no model, so a successful turn makes one extra sandboxed
  `opencode api --standalone GET /api/session/<id>/message` (same mounts and
  hide paths as the turn; `--standalone` is the same security requirement),
  reads the first page, which is newest first (its cursor is descending),
  and reports `provider/id` plus `#variant`, which a real resume accepted
  back including `#default`. A failed report must never fail the finished
  turn: a missing model, a non-zero exit, the 30-second deadline and unusable
  JSON each mean one warning and no callback. Do not change the return
  tuples, and do not add a real-harness test.
- **A stored agent reply carries its token count and models as fields, not in
  its footer.** `LocalComment` has `context_tokens`, `requested_model` (the
  override, `None` on Default) and `used_model` (what the adapter reported for
  the turn). The orchestrator still composes the footer kind exactly as before
  on every backend; only when `Tracker.stores_reply_metadata` is True (the
  built-in tracker alone) does `_post_final_message` also build a
  `ReplyMetadata` and `LocalTracker.post_comment` store it. The ticket page's
  header count, model dot, Context row and Last ran on row read those fields,
  never a kind string. Old comments are converted once at startup
  by `local_tracker.reply_fields_conversion()`, a `LegacyImport` added to
  `cli._prepare_database` after the ticket import (web UI config only) and to
  the store's own import call, so the marker guarantees the conversion ran
  before any read. The parsing rules live in that conversion alone; it leaves
  `kind` and body untouched and sets no `used_model`. The footer text,
  `is_bot_comment` and `/api/v1`'s `kind` stay exactly as they were, and a
  failed conversion rolls the joint import back and stops startup.
- **The web UI is a third tracker backend, not an addition to Linear or
  GitHub.** `AppConfig._exactly_one_tracker` allows exactly one of `linear`,
  `github`, `webui`, and `cli._create_tracker` builds a `LocalTracker` for the
  third. Web UI tickets are invisible to Linear and GitHub, and theirs are
  invisible to the web UI, so using both means two daemons with separate
  workspace directories. `LocalTracker` implements the `Tracker` protocol over
  `LocalTicketStore`, which keeps the tickets, managed projects and
  counter in `<workspace>/symphony.db`, loads every ticket into memory at
  startup and writes each change through SQLite. Uploaded bytes stay under
  `<workspace>/tickets/files/`. Both paths deliberately live under the
  workspace root: the computed workspace-root masking (one `tmpfs` over the
  whole root in `run_in_sandbox`) then covers the database and its sidecars.
  Move the database out of the root and agents can read every ticket.
- **Tickets reference projects by integer id; projects are archived, never
  deleted.** `local_projects` rows have `id`, unique `url`, `name` and
  `archived`; `LocalTicket.project_id` points at one, or is null for No project
  or a Draft's pending new URL. Every repo-URL input goes through
  `LocalTicketStore.resolve_project` and its `project_canonical_key`: host plus
  explicit port plus path, lowercasing the host and only the `github.com` path,
  `owner/name` as github.com, scp/scheme forms alike, scheme and credentials
  dropped, trailing slash and `.git` stripped; an archived match is restored
  and no match creates an active project. A Draft never creates a project on
  Save: an active match links by id, while an unknown or archived URL stays in
  `new_project_url` until Start resolves it inside the ticket's transaction.
  Removing a project archives it; archived projects still run their tickets
  and keep their secrets, and adding the URL again restores them. Startup runs
  `project_ids_conversion`, a permanent `LegacyImport` after the ticket import
  that validates every ticket, rewrites `repo` to `project_id` by exact URL
  string, and makes each unmatched ticket URL an archived project. Changing a
  project's URL runs the whole edit under the `secrets_file.py` lock: refuses
  a canonical collision or a source/destination secrets path another project
  maps to, moves the file first with a no-overwrite `os.link`/`os.unlink`
  (refusing an existing target), and rolls the move back if the DB write
  fails; secret set/remove resolve the path under the same lock, and project
  creation takes that lock so no new mapping appears during the edit.
- **The web layer reads the orchestrator's state but never writes it.**
  Handlers receive the shared `StateManager` and copy `state.tickets` for
  lookups; they never call `save`/`upsert`/`remove` and never write the state
  rows. The ticket store is the only thing a web action mutates. Send
  is the sharp case: `api_reply`/`post_reply` append a human comment and call
  `on_wake()`, exactly like a comment on Linear or GitHub, and deliberately do
  not change the tracker state — the orchestrator's resume pipeline moves the
  ticket to In Progress when it picks the comment up. A Send that also
  transitioned would move a ticket no turn is running for. Likewise the
  `Send to QA` action is a pure transition and never posts the composer text: a
  fresh human comment would be seen as pending input, resume the agent, and
  pull the ticket out of QA before the serve starts.
- **Search is an in-memory scan, not an index.** `LocalTicketStore.search`
  walks the loaded tickets on every query: there is no full-text index and no
  second store, on purpose, because the ticket documents in the workspace
  database stay the only source of truth. It skips the daemon's own notices
  (workspace, cleanup, error
  and QA) and strips the bot footer from agent replies before matching.
  `GET /search` is read-only, like every GET: the view builds rows and never
  writes the store, the workspace database or the seen marker.
- **Web Push for the built-in backend is always on, with no config.** When a
  ticket reaches Needs Input, `LocalTracker.transition_to` sends one encrypted
  push per stored subscription, behind the presence gate (see below). The
  signing pair and subscriptions live in the `push_*` tables of
  `<workspace>/symphony.db` (`webpush.py`). The VAPID P-256 pair is generated
  on first use, and each subscription stores its endpoint + `p256dh` + `auth`.
  The database must stay in the workspace root: the computed sandbox masking
  already hides the whole root with one `tmpfs`, so agents cannot read the
  subscriptions or the signing key. Writes go through one SQLite transaction
  under one `threading.RLock`, because the web
  server thread adds subscriptions while the orchestrator thread removes
  them. `cli._create_tracker` builds the single store and exposes it as
  `LocalTracker.webpush`; the web server must use that exact instance.
  Messages are `aes128gcm` (RFC 8291, `http-ece`) with a per-message ephemeral
  key, authenticated by a 12-hour ES256 VAPID JWT (`aud` = endpoint origin,
  `sub` = `webui.public_url` only when set). The payload is
  `{title: "Needs Input", body: "<identifier>: <display title>",
  url: "/tickets/<id>", tag: <ticket id>}`; the URL stays relative for the
  service worker, and the icon is not in the payload. `add_subscription`
  rejects a non-https endpoint (it is a bearer capability) and malformed key
  material, and dedupes by endpoint, replacing the keys because that is what
  a browser re-subscribe looks like. HTTP 404/410 deletes that subscription;
  every other failure is one WARNING with no retry. The daemon's own logs never
  include an endpoint, for the same reason they are https-only (client
  libraries may log the URL themselves at debug level; that is outside this
  module).
  The browser half is `webui/push.py` plus `static/sw.js` and `static/push.js`.
  `cli.main` passes `tracker.webpush` to `WebUIServer`, which resolves the VAPID
  public key once at construction because generating the pair writes the
  workspace database and a page GET must never write persisted state. Every page's
  header renders a bell (`push_bell` in `_macros.html`) only when that store
  exists; `push.js` registers `/sw.js` on every page load and reveals the bell
  only when the browser can subscribe and has not yet. It also re-POSTs an
  existing subscription on every load (the store dedupes by endpoint, so a save
  that failed earlier repairs itself), and a notification click focuses a window
  already at exactly that URL and otherwise opens a new one, never navigating
  an existing tab because it may hold unsaved text. A new window gets
  `?from=notification`, which `ticket.js` strips on load and answers with one
  `CloseWatcher` whose close replaces the page with `/`, so the first Android
  Back goes to the list instead of leaving the app (a `pushState` trick fails:
  Chrome skips entries added without a user tap). `POST
  /api/push-subscriptions` takes the browser's `PushSubscription.toJSON()`
  shape (`keys.p256dh` / `keys.auth`) and the CSP needs `worker-src 'self'`,
  which `default-src 'none'` would otherwise block. `/sw.js` is a root route
  rather than `/static/sw.js` because a worker's scope is its own directory.
  Its response alone widens `img-src` to `PUBLIC_ICON_URL`'s origin through
  `Response.csp` (the notification service fetches the icon without Basic
  credentials, and every other response's policy is unchanged); `PUBLIC_ICON_URL`
  (in `webui/push.py`) must stay equal to the `ICON_URL` hard-coded in
  `static/sw.js`, and `tests/test_webui_server.py` asserts it appears there. The
  Needs Input body is capped at 200 code points in the sender, because a push
  service takes one 4096-byte record.
- **The Needs Input push is suppressed while the ticket's page is watched.**
  The ticket page's 3-second poll adds `active=1` while the tab is visible,
  the window has focus (`document.hasFocus()`) and the user interacted
  (keydown, pointerdown, touchstart, wheel) within the last 10
  minutes. `api_ticket` records that in a process-local `TicketPresence`
  (`presence.py`: monotonic timestamps, thread-safe, never persisted), and
  `cli.main` builds one instance shared by `LocalTracker` and `WebUIServer`.
  `LocalTracker.transition_to` skips every Needs Input Web Push, with one INFO
  line, when that ticket saw a signal in the last 15 seconds (five poll
  intervals). Only the page of the ticket that changed
  counts; home and other ticket pages do not. Recording presence is a GET with an
  in-memory side effect only — no ticket store, workspace database or seen marker
  is touched, so it stays within the read-only GET rule. `TicketPresence` is
  optional on both constructors, so a tracker or server built without one
  behaves exactly as before (tests, or a tracker with no web UI attached).
- **The ticket page's "last output" age is a per-turn in-memory record.**
  `agent_runner.run` takes an optional `on_output` callback, invoked from the
  stdout and stderr drain threads on every chunk — the idle watchdog's own
  signal, which is why a turn that streams only logs still looks alive.
  Threaded through `run_initial`/`run_resume`/`_execute` of all three adapters;
  `Orchestrator._output_callback` binds it to the ticket id and records into
  `TurnActivity` (`turn_activity.py`: monotonic timestamps, thread-safe, never
  persisted). Only agent turns report (initial and resume, not
  `.symphony/setup` or the QA serve), and `_task_wrapper` clears the ticket's
  entry when its task ends so the next turn never shows the previous one's
  age. `cli.main` builds one instance shared by the `Orchestrator` and
  `WebUIServer`; both params default to `None`, so the Linear and GitHub
  backends and every test run exactly as before. The page shows the age only
  in In Progress and only after the first chunk, formatted like `working_for`
  (seconds under a minute, then minutes). Home rows deliberately do not show
  it: their poll fingerprint would change every tick.
- **A running turn's steps are recorded in the same in-memory record.** Every
  adapter's `run_initial`/`run_resume`/`_execute` takes an optional `on_step`
  next to `on_output`, and `Orchestrator._step_callback` binds it to the
  ticket id (again `None` without a `TurnActivity`, so Linear and GitHub
  behave as before). Adapters turn a stdout line into zero or one
  `turn_activity.AgentStep` and report it through `turn_activity.report_step`,
  which catches `Exception` because it runs on the stdout drain thread on
  agent-controlled JSON: an unanticipated shape must cost one step, not stall
  the turn until the idle watchdog fires. OpenCode reuses its existing
  `on_stdout_line` hook (the `background_wait` grace behaviour is unchanged);
  the pi family passes `pi_protocol._step_line_hook`, only when `on_step` is
  given, and never returns a delay. Its pre-filter looks for `"text_end"` and
  `"tool_execution_start"`, because every token delta is a `message_update`
  line too. Claude Code passes `claude._step_line_hook`, whose pre-filter looks
  for `"assistant"` because only assistant events are steps, and whose
  `_step_from_line` takes the event's last content block: observed stream-json
  output carries one content block per assistant event, so the last block is
  the only block there, and taking the last one still behaves if a version
  emits several. An event with a non-null `parent_tool_use_id` is a subagent's
  and is not a step. `TurnActivity.record_step` mints a random turn identifier
  on the first step after a clear, keeps the last 200 numbered steps, and cuts
  text at 2000 characters with a `…`; `read_steps(ticket_id, cursor)` returns a
  `StepPage` of `(turn_identifier, steps, total_steps, replace)` where a
  missing cursor, a different identifier, or a cursor older than the oldest
  kept step minus one means replace. `tool_step_summary` is the one summary
  rule for all tools and agents: the input object's string values in its own
  order, collapsed to one line and cut at 120 characters; no string values
  gives `""`, so the page shows the tool name alone. OMP's `intent`, when
  present, replaces that summary and gets the same collapse and cut.
  Nothing is persisted and no config key controls it. On the page,
  `snapshot` returns `steps_html` (list items only; the empty block is in the
  template), `steps_turn`, `steps_last`, `steps_total` and `steps_replace`,
  and takes the page's `turn`/`step` query parameters as its cursor. Only an
  In Progress ticket gets any steps, so a ticket that leaves In Progress drops
  them with its working line. Text steps go through `render_markdown` and
  never `render_markdown_sections`: a step must not become a question card,
  because `questions.js` attaches answer controls to cards. Tool lines are
  escaped plain text (`<name>: <summary>`, or `<name>`), never marked safe. The
  page removes every tool item that is directly followed by another, so a run
  of consecutive tool calls shows only its newest call (text ends the run);
  the stylesheet then shows the last five of the remaining items, and the
  "Show all N steps" control counts the items on the page, so a replaced call
  is neither counted nor revealed. Entries, the block and the working line sit
  in that order, so appended entries land above the steps; the cursor still
  follows the server's step numbers, because the removal is display only.
  With OpenCode a tool line appears only when the tool ends, nothing appears
  while a subagent works, and a `background_wait` event adds one `waiting`
  tool step naming the kind and title of each job the run waits on (each
  label is cut at 60 characters, so a long shell command cannot hide a later
  subagent; the list as a whole only meets the 2000-character step cut); pi
  and OMP report a tool when it starts.
- **A reply has two stored summaries.** `LocalComment.spoken_summary` holds
  the listening script; the post hook writes it on a second thread, so either
  request can fail alone. Read or create it only through
  `summary.get_or_generate_spoken_summary`, which makes concurrent callers for
  one comment share a single request. Speech POSTs use it, so a reply without
  a script (an older one, or a failed background request) gets one on demand
  and keeps it; GETs never generate. `POST
  /api/v1/tickets/{ticket_id}/comments/{comment_id}/spoken-summary` (MCP
  `get_spoken_summary`) reads or creates it the same way, needs only
  `webui.anthropic_api_key` (501 without it), and answers 502 without storing
  anything when generation fails, so the next call retries. `/api/v1` comments
  carry both fields, `null` for anything but an agent reply.
- **The one-line summary is generated only from the post path.** With
  `webui.anthropic_api_key` set, `cli._create_tracker` passes
  `webui/summary.py`'s `agent_reply_hook` as `LocalTracker`'s optional
  `on_agent_reply`, which fires only from `post_comment` for agent-reply
  kinds (`is_agent_kind` in `tracker.py`). The hook starts a daemon thread
  that asks the Messages API (through `symphony_linear/anthropic.py`, shared
  with titles) for one line and stores it on `LocalComment.summary` through
  `LocalTicketStore.set_comment_summary`; a deleted ticket or comment is a
  no-op and `updated_at` is untouched. `webui/views.py` shows it only on a
  non-failed Needs Input row, and only for the latest agent reply. The ticket
  page uses it too, as the outline label (`data-outline` on the reply's
  article, `Entry.label` in `webui/ticket.py`) of the agent reply it belongs
  to: a reply whose summary has not landed yet is labelled by the first
  non-empty line of its plain text, and because the summary arrives after the
  reply, the ticket poll's snapshot carries `reply_anchor` and
  `reply_summary` (empty without a stored summary) for the newest agent reply
  alone, so the page can replace that one fallback. It is never sent as a
  notification, and a GET never generates one.
- **Reading an agent reply aloud needs both keys and takes a comment id.** With
  both `webui.anthropic_api_key` and `webui.soniox_api_key` set,
  `POST /api/tickets/<ticket>/comments/<comment>/speech` starts generation and
  `GET` on the same path streams the audio; both are registered, and every
  agent reply with a body gets a speaker button. Both views re-check the gate,
  so a bypassed route table still cannot reach either paid API. They take a
  comment id, never text, and accept only an agent comment with a body, so the
  daemon cannot be used as a general speech service, and generation is a POST
  because each uncached call costs money: a GET is not same-origin checked, so
  another site could otherwise trigger one. The reply's stored listening
  script (one Anthropic call, made only if none is stored) goes to one Soniox
  request that synthesises it. The
  prompt asks for at most about 250 words, which was 97 seconds with this voice
  in a test. Soniox documents a two-minute cut on one request, but it was not
  observed: a 362 word script returned 144 seconds. The 250-word target keeps
  the summary well inside that, and a longer script is not split. Splitting
  the script and joining the audio stays deferred until a cut-off reply is
  actually seen.
  The POST waits only for Soniox's status and headers, creates a cache entry,
  starts one daemon producer thread that copies the body into it, and answers
  at once with a small JSON body; an existing entry for the same comment and
  body, complete or still filling, answers without calling either API. A
  refusal before the audio starts (a non-success status, a non-audio content
  type, a transport error) is a 502 with the readable message and leaves no
  entry. The GET never calls either API and never creates an entry: it sends
  the entry's bytes as `audio/mpeg` from the start, waits for each new chunk as
  the producer appends it, and ends when the producer is done or has failed.
  Soniox generates at about 1.2 times real time with the first bytes in under a
  second, which is why the page streams: it starts sound a few seconds after
  the click while the rest downloads, instead of waiting for the whole clip.
  No entry, or an entry made from a different body, is a 404, so a GET costs
  nothing and writes nothing. HEAD runs the GET view, but the server never
  consumes the chunk iterator for it, so it sends the headers and no body.
  `Response.body_chunks` is the only streamed body: no `Content-Length`, one
  write and flush per chunk, and because the handler speaks HTTP/1.0 the
  connection closing ends the body; there is no chunked transfer encoding. The
  GET sends `Cache-Control: no-store`, because the media element cannot ask
  for a cache mode and a stored partial body would be replayed on the next
  listen. A broken pipe or reset ends that one response quietly and leaves the
  background producer to complete the entry, so a second listen is immediate.
  The socket's 10-second timeout is per operation: a reader waiting between
  chunks does no socket operation and is never cut, while a stalled client's
  write fails after it instead of pinning the handler thread forever.
  A cache entry holds the body, the chunks so far, a done flag, a failed flag
  and one condition variable shared by the producer and every reader. A
  producer that fails mid-stream (Soniox drops the connection) removes the
  entry, wakes the readers so their responses end, and the next click
  generates again. The mp3 lives in `WebUIApp.speech_cache` (in memory, newest
  50, keyed by a prefixed id and body) and is never written to disk; a restart
  regenerates it from the stored script. Every entry also carries a random,
  opaque clip id created
  with it (`SpeechEntry.clip_id`), which is the only name the agent API uses:
  `POST /api/v1/speech` returns it and `GET /api/v1/speech/<clip id>` streams
  it, looking the entry up by that id rather than re-deriving the source. The
  three clip rules and both upstream calls live in `webui/clips.py`, shared by
  the ticket-page views, voice mode and the agent API, so the two front ends
  make the same cache entries: a reply the browser generated answers the API's
  POST with 200 instead of a second paid generation, and the reverse. The API's
  speech routes answer 501 when the keys are unset, because they are always
  registered; the browser's routes stay conditional and answer 404.
  `POST /api/v1/dictation-keys` mints through `webui/dictation.py`, the same
  core as the browser's `/api/soniox-key`, and reports `TRANSCRIPTION_MODEL`
  from there, whose literal `static/dictation.js` must keep in step. The voice
  guide is `webui/agent_voice.md`, served at `GET /api/v1/voice`.
  `static/speech.js` drives the button through one page-wide
  `Audio` element: the click starts that element with a short silent `data:`
  clip before the POST, which is what makes the later `play()` allowed on
  iPhone Safari, and a media element is used rather than Web Audio because Web
  Audio is silent with the ringer switch off. After the POST the element's
  `src` becomes the GET address and `play()` is called; the busy state lasts
  until the element's `playing` event, and stopping pauses the element, removes
  its `src` and calls `load()`, which closes the GET. If the element reports an
  error or its `play()` rejects before any sound, the script fetches the same
  GET in full and plays it from a `blob:` URL, once; that covers a browser that
  will not send Basic credentials on a media request and one that will not play
  audio of unknown length. The same fallback runs when no `playing` event has
  arrived eight seconds after `play()` was called on the streamed source
  (`STREAM_START_TIMEOUT_MS`), because iPhone Safari may accept the stream and
  never play it; that deadline is cleared on `playing`, on any cancel or stop,
  on an error, and whenever the fallback starts. A click on a speaker button
  during a preparation cancels it with `AbortController`: the same button goes
  back to idle, another reply's starts that reply. Every continuation checks
  that its button is still the pending one, so a late answer from a cancelled
  request changes nothing. A failure shows on the button until the next click.
  The CSP gains `media-src`'s `blob:` and `data:` sources only under the same
  gate: `'self'` is always there for uploaded audio, `blob:` for the page's
  fallback and `data:` for the unlock clip.
  Every Soniox URL comes from `symphony_linear/soniox.py`'s region mapping —
  `webui.soniox_region`, one of `us` (default), `eu`, `jp` or `in`, where `us`
  keeps the bare hosts and the others insert the label before `soniox.com` —
  for the temporary key, the dictation WebSocket and the speech request alike,
  and no other file may hold a Soniox host string: a key works only on the
  hosts of its own project region and is otherwise refused with "Incorrect API
  key provided". The temporary-key answer carries the WebSocket URL so the
  page holds no host, and `_build_csp` takes the region for its dictation
  origin. An unknown region is rejected by the config model.
  Voice mode adds two more clips and one page behind the same gate.
  `GET /voice` is the page shell and `GET /api/voice/queue` lists the tickets to
  read — the home page's Needs Input group, in its order, without failed
  tickets and keeping only a ticket whose newest agent reply is unread by the
  seen marker — each item naming that comment and the POST URLs the page needs.
  Both are read-only GETs. `?ticket=<id>` pins one ticket to the front of that
  list without the unread check and without a duplicate, for the ticket page's
  Voice mode link: the ticket must be in Needs Input or QA and have an agent
  reply, and anything else leaves the parameter ignored. It is the one way a QA
  ticket reaches the queue, which is why each item carries the ticket's state;
  `voice.js` drops the parameter from later queue requests and from the address
  (`history.replaceState`) as soon as a ticket starts reading, so a reload does
  not replay the pinned reply. `POST /api/tickets/<ticket>/title-speech` speaks
  `Project: <name>. Ticket: <display title>` with no Anthropic call and takes
  only the ticket id; `<name>` is the project label after its last `/`, and a
  ticket with no project drops that prefix. The read-back endpoint is the one
  exception to "a comment id, never text": `POST /api/speech/text` takes `{"text": ...}` capped at 2000
  characters, behind Basic auth and the same-origin check like every write, and
  answers with `GET /api/speech/text/<sha256>` so the address carries a hash of
  the text rather than the text itself. All three kinds share
  `speech_cache`, so only a comment id is an unprefixed cache key; the title
  and read-back entries are prefixed `title:` and `text:` and can never collide
  with one.
  If the page was hidden for any part of a read or a listen — `visibilityState`
  not `visible` at its start or at any moment during it — a clip that fails,
  stalls or is paused from outside, and a listen that ends with no text, keep
  the ticket instead of skipping it: the page stays on that ticket in Reading,
  a failed read is tried again once when the page becomes visible, and a kept
  empty listen waits for Answer now, because the microphone must never restart
  on its own. A listen with text still goes to Review, a reply that played to
  the end is still marked seen at that moment, and a step the page watched
  throughout behaves exactly as before, which includes the retry: if it fails
  with the page visible the whole time, the ticket is skipped. Voice mode is
  still designed for a screen that stays on.
- **Every web UI request goes through one dispatch choke point.**
  `_WebUIHandler.handle_one_request` parses the request and `_dispatch` does,
  in order: authentication (Basic for the browser routes, including static
  assets and error responses; only the password is compared, with one
  constant-time `hmac.compare_digest`, because the username is ignored: any
  username including an empty one is accepted, while a decoded value with no
  colon is rejected; bearer for `/api/v1` — see the next bullet);
  same-origin enforcement on every non-GET/HEAD method; route
  resolution; the per-route body cap (1 MiB by default) and body read.
  `end_headers` adds the CSP, `X-Content-Type-Options: nosniff`,
  `X-Frame-Options: DENY` and `X-Symphony-Build` to every response, error
  responses included. The
  Origin check requires the Origin netloc to equal `Host` and rejects an
  absent Origin; an `http` Origin is rejected when `X-Forwarded-Proto` says
  `https`, which is why a proxy must forward the original Host. A new page is
  an entry in `routes.py`; never add a `do_*` method or a second server that
  skips this. GET and HEAD are not same-origin checked and HEAD runs the GET
  view, so a GET view must never write the store, the workspace database or the seen
  marker: saves, state actions and the seen marker are POSTs.
- **A page reloads itself when a new daemon process is behind it.**
  `webui/build.py` makes one random `BUILD_ID` per process; `end_headers`
  sends it as `X-Symphony-Build` and `templates/base.html` renders it as
  `<meta name="symphony-build">`, and the two must stay equal (the test
  `test_page_build_id_matches_the_response_header`; a mismatch would reload
  every tab on every request).  `app.js` reads the meta once and its
  `fetchJSON` compares the header on every response; a missing header or meta
  does nothing, and a mismatch only asks the page's registered
  `Sym.setCanReload` check, again on every later JSON response.  A page without
  a registration never auto-reloads: the editor, settings and voice pages
  deliberately do not register, and a page that does not poll (the search page
  included) simply gets the new version on its next load.  `home.js` (home,
  archive and parked) always allows it.
  `ticket.js` allows it only when the reply has no unsaved text, no draft save,
  Send, Retry or state action is in flight, no upload, dictation or speech is
  active, no text field has focus and no failed upload waits to be retried;
  `speech.js` exposes `Sym.speech.isActive()` for the speech flag, and it is
  true while the audio is still being prepared as well as while it plays.  The
  id is per process on purpose: Python-only changes alter the API too, so one
  reload per tab after a settings save is accepted.
- **`/api/v1` is the one bearer-authenticated namespace.** It is the JSON API
  for the user's personal agent, which runs outside the sandbox and cannot use
  the browser's Basic credentials (`webui/agent_api.py`, guide text in
  `webui/agent_api.md`). The credential is `webui.api_token` in
  `config.yaml`, not a header a proxy supplies, because the sandbox shares the
  host network and can forge headers; `config.yaml` is masked from it
  (gnosis uwxghy). The namespace is exactly `/api/v1` and `/api/v1/...`,
  matched on the raw percent-encoded path — the same string the route
  patterns see — so a percent-encoded alias falls through to Basic auth.
  `_dispatch` checks this before Basic auth: with no token configured,
  `/api/v1` answers 404 (an unknown route, not a 401 that confirms the API
  exists); a missing or wrong `Authorization: Bearer` gets a JSON 401 of the
  shape `{"error": str, "hint": str}`. Two routes are anonymous. The first
  is a GET or HEAD of the exact path `/api/v1`, the Markdown guide: an agent
  can learn the API's shape before anyone hands it the key, and the guide
  carries no ticket data. The second is a POST to a one-time upload URL,
  `/api/v1/uploads/{token}`, the one non-GET exception: the path segment is
  itself a single-use credential minted by an authenticated call, so requiring
  the bearer token as well would defeat the route's purpose, letting a `curl`
  command send a file without the API token appearing in it. Both exceptions
  sit in `_agent_api_refusal`, after the no-token 404 and after the OPTIONS
  preflight, before the bearer comparison. The guide one matches the raw path
  exactly, so `/api/v1/`, `/api/v1/tickets` and percent-encoded aliases are
  not exempt. The upload one matches the literal `/api/v1/uploads/` prefix and
  then exactly one raw path segment, so a percent-encoded alias of the prefix
  is not exempt, while any single path segment after it, encoded or not,
  reaches the view, which refuses it unless it is a minted token; it is
  restricted to POST. The guide exception also decides the 401 hint, which
  points at the anonymous guide. The upload view spends its token at the top,
  before any byte is read, so a request that reaches it burns the token even
  when the upload then fails; a refusal in `_dispatch` — a missing, malformed
  or oversized `Content-Length`, a chunked body, no route — happens first and
  leaves the token valid until it expires. `server._loggable` redacts the
  token from the request-line and view-failure log sites. A matching token
  skips both the Basic check and the same-origin check, because browsers never
  attach a bearer token by themselves, so a cross-site request has no ambient
  credential to ride. Basic credentials are deliberately not accepted on
  `/api/v1`, and the bearer token is not accepted anywhere else. The body cap,
  socket timeout and security headers still apply, and the server stays the
  only choke point: no `do_*` methods, no second server. Routing and body
  errors in the namespace are JSON too, including the 404 for an unknown path
  (its hint points at `GET /api/v1`), because the callers are programs. The
  ticket endpoints reuse `editor.validation_errors` and
  `ticket.state_action_target` rather than restating the rules, and every
  ticket's `allowed_actions` is derived from those same functions.
  `unread` on tickets and comments comes from `views.is_unread` /
  `views.unread_comments`, the same rule as the browser's New badge, and
  `POST .../seen` advances the store's marker without waking the agent. A reply
  posted with an `idempotency_key` stores that key on the comment
  (`LocalComment.idempotency_key`, never exposed by any API or page), so a
  repeat returns the first comment with 200 instead of appending a second.
  Speech clips, temporary dictation keys and the second guide (the voice guide
  at `GET /api/v1/voice`, `webui/agent_voice.md`) are reachable with the bearer
  token as well.
  With a token configured, the whole namespace is CORS-open to any origin:
  `end_headers` adds `Access-Control-Allow-Origin: *` from a per-request flag
  that `_dispatch` sets before any refusal, so no error path can miss it, and
  `_agent_api_refusal` answers an unauthenticated `OPTIONS` preflight with one
  route-agnostic 204 (same answer for every path, so the real request still
  gets its JSON 404/405). The preflight exception sits after the no-token 404
  and before the bearer check, because a browser never sends `Authorization`
  on a preflight. The wildcard is safe for the same reason the same-origin
  exemption is: the namespace accepts only credentials a caller states
  explicitly, the bearer token or a one-time upload URL's path token, never
  Basic credentials or cookies, so a hostile page has no ambient credential
  to borrow. A forward-auth proxy in front must let unauthenticated `OPTIONS`
  under `/api/v1` through, and an unauthenticated `POST` to a one-time upload
  URL, or neither the preflight nor the token upload reaches the daemon.
  Without a token the namespace still answers 404 with no CORS header. Agent
  replies expose their parsed questions there: the `questions` list comes from
  the same `parse_questions` the page renders, each option reports the
  `(recommended)` marker as its `recommended` flag, and `label` has the marker
  removed.
  Ticket endpoints also upload one raw-body file to a Draft's description
  (`POST .../files?name=`), mint a one-time upload URL for a shell command
  (`POST .../upload-urls`), delete a description file
  (`DELETE .../files/<name>`) and download any registered file
  (`GET .../files/<name>`). The detail object carries `files` on the ticket and
  on every comment, each entry's `url` being that bearer path. The upload
  reuses the browser route's streaming core in `webui/uploads.py` and the
  download reuses `webui/files.py`'s `media_type_and_disposition`, so the two
  APIs share one upload implementation and one inline/attachment rule. Files
  cannot be attached to an API comment, and `start: true` cannot carry them;
  the guide says to create a Draft, upload, then start.
  The project secrets endpoints (`GET`, `PUT` and `DELETE
  /api/v1/projects/secrets`) reuse the secrets page's `find_project`,
  `secrets_path` and `read_names` plus `secrets_file.py`'s `set_secret` and
  `remove_secret`, so the page and the API edit one file under one lock. Their
  values are write-only: no response, error responses included, carries a
  stored or submitted value, and no log line can contain one either — the
  request-line and view-failure sites in `server.py` log only the method,
  path and traceback, never the body, and the PUT value travels in the body.
  A missing `repo_url` or `name` is 400, a project outside the managed
  projects (archived included) is 404, a project with no usable file is 409,
  and a bad name or value is 400 from `InvalidSecretError`. PUT is in the
  preflight's allowed methods.
- **The MCP endpoint is a tool table over the route table, not a second API.**
  `webui/mcp.py` serves `POST /api/v1/mcp` as MCP's Streamable HTTP transport in
  its stateless JSON-only form: one JSON-RPC message per POST, one
  `application/json` body back, a notification answered `202` with no body, and
  no SSE stream and no `Mcp-Session-Id`, because this server keeps no
  per-client state for a session to carry and a streamed body would need
  chunked encoding it does not speak. The whole surface is the `_TOOLS` table:
  each row is a name, an HTTP method and a path into `/api/v1`. A call becomes
  an internal `Request` resolved through `resolve_route` on the same route
  table the server uses, and the ordinary view answers it, so a tool returns
  exactly what its HTTP call returns and a view's `{"error", "hint"}` refusal
  becomes `isError` content carrying that text. Never put ticket or project
  logic in this layer, and never give it a route table of its own;
  `tests/test_webui_mcp.py::test_every_tool_names_a_real_agent_api_route` fails
  if a row names a route that does not exist. Arguments travel in the JSON body
  for POST, PUT and PATCH and in the query string otherwise, and a path
  placeholder must be a required argument, because it fills one path segment.
  Speech and dictation deliberately have no tools. `upload_file` wraps the mint
  route and answers with the URL and the command to run, never with the bytes,
  because the file must not pass through the model's context; `delete_file`
  wraps the description-file delete. The secrets tools wrap the three project
  secrets routes, so `set_secret` sends its arguments in the PUT body and
  `delete_secret` sends its in the query string. Authentication, CORS,
  the body cap and the security headers come from the `/api/v1` choke point, so
  the namespace's no-token 404 and bearer 401 cover this route too. `get_guide`
  returns the same Markdown guide, which documents the endpoint.
- **The Sentry webhook is an anonymous auth exception whose only credential is
  the HMAC.** `POST /hooks/sentry` is exempt from Basic auth and the
  same-origin check in `_dispatch` only when the request's parsed, still
  percent-encoded path equals `/hooks/sentry` (so a trailing slash or a
  percent-encoded alias does not match), only for POST, and only while
  `webui.sentry` is configured; every other request goes through the ordinary
  guards. The route is registered
  conditionally in `routes_for`. The view (`webui/sentry.py`) verifies
  `Sentry-Hook-Signature` as the hex HMAC-SHA256 of the raw request body bytes
  with `webui.sentry.client_secret` using `hmac.compare_digest` before parsing
  JSON; missing or wrong is 401. Only `Sentry-Hook-Resource: event_alert` is
  acted on; other resources and unmapped project ids answer 200 and create
  nothing, and a malformed payload after a valid signature is 400. `start`
  defaults to false because the payload is attacker-controlled text that a
  started ticket sends to the agent, and `webui.sentry` is not on the settings
  page. Never log the client secret or the signature.
- **The settings page is the only web UI path that writes `config.yaml`.**
  `webui/settings.py` is the core (reading, checking, saving) and
  `webui/settings_page.py` the `GET /settings` and `POST /settings` handlers;
  the editable set is fixed in `_FIELD_SPECS`, and `webui.port` and
  `webui.host` are deliberately absent, because a wrong port removes the page
  that would fix it. Writing uses ruamel.yaml's round-trip loader, so a save
  rewrites only the fields whose typed value differs from what the form
  displayed: comments, quoting, key order and every untouched key survive, and
  an unchanged form writes nothing. What the form displays and compares comes
  from pyyaml (`_startup_document`), the parser `load_config` itself uses, not
  the round-trip loader's YAML 1.2 view, and booleans are shown with the
  coercion pydantic then applies: `auto_branch: yes` shows as on, and so does
  the *quoted* `auto_branch: "yes"` (a string to pyyaml, `True` to the model),
  so editing another field cannot rewrite either to `false`. A new string is
  emitted as a `DoubleQuotedScalarString` when pyyaml would read the plain
  scalar as a boolean, null or number (`yes`, `on`, `null`, `0123`), so a
  password typed that way survives the restart the save triggers. A field the
  file holds as `${VAR}` is rendered read-only with its variable names and
  ignores any submitted value, for the same reason the daemon, not the browser,
  expands references; a `models:` id that is a reference is kept whatever the
  POST says (removed, replaced, or submitted with a blank id), and the map is
  updated entry by entry so untouched entries keep their comments and quoting.
  `config.yaml` must be a regular file and is opened with `O_NOFOLLOW`: a
  symbolic link or any non-regular file is refused with a `SettingsFileError`,
  because the page replaces the file rather than writing through it. The form
  carries the sha256 of the text it was built from and a mismatched
  fingerprint is a 409 rather than an overwrite of an edit made meanwhile
  (another tab, or a terminal); one process-wide lock serialises saves. A
  save checks the whole result with `config.parse_config_text`, the function
  `load_config` itself runs, plus `sandbox_path.agent_binary_error`, so the
  page cannot store a config the daemon would refuse to start with — including
  one whose referenced variable is unset and expands to an empty required
  value; on failure it lists `ConfigError.errors` and leaves both files
  alone. The same checks run when the submit changed nothing, before the
  restart is requested, because an unchanged form can still hold a value that
  no longer loads. A successful save writes the replaced text to
  `config.yaml.previous` through a temp file and `os.replace` (0600), then
  replaces `config.yaml` the same way, both files mode 0600, and then calls
  `Orchestrator.request_restart` (see the restart-request invariant) and
  answers 303 to `/settings`. The GET writes nothing, every rendered response
  is `Cache-Control: no-store` (it shows live secrets, behind the password
  inputs' Show toggle), the page sits behind the ordinary Basic auth with the
  same-origin check on its POST, and it is not a `/api/v1` route.
- **Only registered uploads are readable, and only allowlisted image, audio
  and video types are inline.** `LocalTicketStore.read_file` serves a name only
  when it appears in
  the ticket's `files`, its `pending_files` or a comment's `files`;
  `_contained_file` realpath-checks the ticket directory and rejects symlinks,
  and `/files/<ticket>/<stored-name>` is matched against the raw canonical
  string only, so percent-encoded aliases, queries, fragments and absolute
  URLs are not served. Only the browser's `/files/...` and the `/api/v1`
  download, through `files.media_type_and_disposition`, decide the type from
  the stored name's extension: the `.png`, `.jpg`, `.jpeg`, `.gif` and `.webp`
  images, the `.mp3`, `.m4a`, `.aac`, `.ogg`, `.oga`, `.opus`, `.wav`, `.flac`
  and `.weba` audio types, and the `.mp4`, `.m4v`, `.webm`, `.mov` and `.ogv`
  video types are inline, everything else is
  `application/octet-stream` with `Content-Disposition: attachment`, because
  inline HTML or SVG from this origin would run with the user's Basic
  credentials. `LocalTracker.download_attachment`, the agent-attachment path,
  returns only the allowlisted image type or `application/octet-stream`, audio
  and video included; it never serves the audio or video media types.
  `/files/...` honours one `Range: bytes=a-b`/`a-`/`-n` on inline audio and
  video with a 206 and `Content-Range`, answers a start past the end
  with 416 and `Content-Range: bytes */<size>`, and sends the whole file for a
  malformed or multi-range request; every inline audio or video response
  carries `Accept-Ranges: bytes`. The `/api/v1` download and images ignore
  `Range`. The client's file name is display metadata only; the stored
  name is random-prefixed and sanitised by `stored_file_name`.
  An audio or video file is shown as a player, never a download chip:
  `FileChip.audio` and `FileChip.video` mark it, and `_macros.html`'s
  `audio_player` and `video_player` (both used by `file_list`) render
  `<audio controls preload="metadata">` and
  `<video controls preload="metadata" playsinline>`, the original name and an
  `<a download>`, while `markdown._render_media_players` replaces a link or
  image whose target matches `upload_path` and whose name is an inline audio or
  video type with the same `.audio` / `.audio-name` / `.audio-dl` or `.video` /
  `.video-name` / `.video-dl` markup (label from the link text or alt, else the
  stored name). That is a token replacement made after parsing, so `html=False`
  still holds and only the renderer emits the media element; the URL is matched
  with the same strict rule the serving view uses, so an absolute or encoded
  alias stays an ordinary link. `ticket._file_chips` hides an audio or video
  chip whose `src` is already in the rendered HTML (under `<audio>` or
  `<video>` respectively), like an image chip, and the lightbox handler matches
  only `.md img`, so it never hijacks a player. The page's CSP allows media
  from this origin alone (`media-src 'self'`).
- **Text documents and 3D models open in a viewer page, and one rule decides
  which.**
  `files.view_kind` maps the stored name's extension to `markdown` (`.md`,
  `.markdown`), `diff` (`.diff`, `.patch`), `text` (`.txt`, `.log`, `.py`,
  `.js`, `.json`, `.yaml`, `.yml`, `.toml`, `.csv`) or `model` (`.glb`,
  `.stl`); `None` means the file is only ever a download, and HTML and SVG are
  deliberately not viewable. The
  viewer's two routes (`webui/viewer.py`) read through `store.read_file`, so
  they get the same registration and containment checks as `/files/`, and
  they swap their `/view/` or `/raw/` prefix for `/files/` and match the raw
  request path with `upload_path`, so there is one strict rule and a
  percent-encoded alias is a 404. (`server._split_target` has already taken
  any query and authority off the path, so a `/view/...?x` or absolute-form
  target reaches the same canonical path and is served; nothing on these
  pages depends on the query.)
  `GET /view/<ticket>/<stored-name>` renders the page: Markdown
  through `render_markdown` (never `render_markdown_sections`, so a document
  gains no folded sections or question cards) and marked safe as the only
  `|safe` value; diff and text as Jinja-escaped `<pre>` content, one
  `<span>` per diff line classed `add`, `del`, `hunk` or `file-header`.
  A model page reads none of the file's bytes: it stats the
  containment-checked path for the size line and points a `<model-viewer>`
  element at the `/files/` URL, which the component fetches (a `fetch()`
  ignores the `attachment` disposition, so `.glb` and `.stl` deliberately stay
  `application/octet-stream` and are never added to the inline types). An STL
  is not given to the component directly: the page carries the URL on
  `data-stl-src` and `static/model.js` fetches it, converts it to a GLB in the
  browser (reusing the same `glbFile` writer the grid uses) and sets the
  component's `src` to a `blob:` URL; on any parse or fetch failure it sets
  `src` to the original `/files/` URL, so the page is the component's normal
  load-failure state. The conversion reads vertices as millimetres (scale
  0.001 to glTF metres), rotates STL's Z-up axes to glTF's Y-up, ignores the
  stored facet normals in favour of a computed flat normal per triangle with
  unindexed vertices, and gives the mesh one light neutral grey PBR material.
  Binary is recognised by its exact size `84 + 50 * count`, so a binary
  header starting with `solid` is still binary. No CSP widening is needed
  because `blob:` is already in `connect-src` and `img-src`; the server still
  reads no model bytes, and the Download link serves the original STL. The
  element fills a `min(60dvh, 640px)` box at every width, `camera-controls`
  gives orbit and zoom and the component frames the model on load. The box is
  light grey in both themes on purpose: the grid's greys are chosen to read
  on it. The model is lit by `static/studio.hdr`, a committed equirectangular
  environment written by `misc/studio-hdr.py` (one key light high above the
  model and to its right, a weak fill low on the left and dim ambient), because
  the component's neutral default lights
  every face about equally and flattens a cream model until its grille and
  engraved text vanish; its URL must stay out of `static_url`, since the
  `?v=` query defeats the component's `/\.hdr(\.js)?$/` loader test and the
  whole scene then fails to render. There is deliberately no
  `shadow-intensity`: the component casts no shadow of its own, and turning
  the ground shadow on drew a dark blurred band across the grid and, in
  tests, also kept the grid from appearing at all. That
  grid is `static/model.js`, a module loaded only on the model page and after
  the component's own module: on the first `load` it reads `getDimensions()`
  and `getBoundingBoxCenter()`, builds a GLB in JavaScript and appends it as
  an `<extra-model>` through a `blob:` URL. The footprint is
  `max(dimensions.x, dimensions.z)`, the cell is
  `10^ceil(log10(footprint / 20))` metres (2 to 20 cells across the model),
  a heavy line falls every 5 cells, and the floor is
  `2 * ceil(7 * footprint / (10 * cell))` heavy cells on a side (about 7x the
  footprint, with an even count so a heavy line passes through the centre).
  Minor and heavy lines are flat unlit quads (`KHR_materials_unlit`,
  doubleSided) with different widths and greys; every line is split per cell
  into a quad carrying a `COLOR_0` VEC4 whose alpha fades to zero at the
  edge (a square falloff, full alpha out to 45% of the half-extent). That is
  why the indices are Uint32 (5125) and the material is
  `alphaMode: "BLEND"`. The camera deliberately stays framed on the model,
  with the floor running out past the frame and fading: that relies on the
  pinned 4.4.0's baked-shadow heuristic, which takes a large, flat, transparent
  mesh for a ground shadow and leaves it out of the scene bounds. Do not make
  the floor opaque or give the mesh height without replacing that exclusion
  deliberately. Adding an extra
  model makes the component reload the scene and fire `load` a second time;
  that event reveals the file line's hidden `.vgrid` span (`Grid <n> <unit>`,
  millimetres below 1 cm, centimetres below 1 m, metres from 1 m up); the
  camera has already re-framed the model alone, so no framing call is made.
  The whole
  thing sits in one try/catch: a grid is a nicety, and a degenerate footprint
  or a refused extra model leaves the page exactly as it was. It needs no new
  policy: the page's existing `blob:` in `img-src` and `connect-src` covers
  the generated GLB, so do not widen `_model_csp` for it. That page
  is the only one whose script comes from a CDN: it loads the pinned
  `@google/model-viewer@4.4.0` from jsDelivr with a pinned SRI hash,
  `crossorigin="anonymous"` and `referrerpolicy="no-referrer"`. Its response
  is also the only one with a derived policy: `_model_csp` takes
  `request.app.csp` and adds `https://cdn.jsdelivr.net` to `script-src`, the
  sha256 of the component's one shadow `<style>` block to `style-src`
  (without it the model draws outside its empty box; recompute it with the SRI
  hash on any version change), and `blob:` to `img-src` and `connect-src`
  (three.js decodes a GLB's embedded textures through `createObjectURL`), the
  same pattern as
  `push._service_worker_csp`, so every other response's policy is byte for
  byte unchanged. Accepted limits: the viewing browser needs internet access,
  and a Draco- or KTX2-compressed GLB fails because its decoder comes from
  gstatic, which the policy does not allow. A model has no Raw, Copy or Wrap
  control and no size limit, and `GET /raw/` answers 404 for a `.glb` or
  `.stl`.
  `GET /raw/<ticket>/<stored-name>` sends the same bytes as
  `text/plain; charset=utf-8` with no size limit. Both answer 404 for a file
  the viewer does not show, and both send `Cache-Control: private, no-store`
  and write nothing. The text is decoded as UTF-8 with undecodable bytes
  replaced and a leading byte order mark dropped (`utf-8-sig`; `/raw/` keeps
  the bytes), and above `MAX_VIEW_BYTES` (2 MiB) the page shows a size notice
  with the Raw and Download links instead of a body, as does a diff of more
  than `MAX_DIFF_LINES` (20,000) lines. No body means no copy buttons: the
  toolbar then holds Raw and Download only. A diff or text page also offers a
  Wrap toggle (`#view-wrap`, a `button[aria-pressed]` rendered `hidden` and
  revealed by `static/viewer.js`, included without `defer` right after the
  toolbar and only on the pages that have the button, so the remembered
  choice is applied before the body is laid out and the page does not jump;
  a refused `localStorage` only means the default). Lines wrap by default;
  the script sets `data-wrap` on `<main class="viewer">` from one remembered
  choice (`localStorage` key `symphony.viewer.wrap`, shared by every diff
  and text page on the device, nothing on the server) and the stylesheet
  reads it:
  `off` makes the `<pre>` the horizontal scroller and a diff a grid whose
  one column is as wide as its longest line, so every row's colour spans the
  full scrolled width. The `<pre>` is focusable (`tabindex="0"`, labelled
  with the file's name) so the keyboard can scroll it. From the rail layout
  up those two pages drop the `--measure` cap (`viewer--wide`); Markdown
  keeps it and never gets the toggle. A `FileChip` for a viewable file has
  a `/view/` `url`, and `markdown._rewrite_view_links`
  rewrites a link whose target matches `upload_path` and names a viewable
  file to the same `/view/` URL, in the same token pass as the audio rule;
  because the two produce the same string, `ticket._file_chips` still hides
  the chip beside a rewritten link. The toolbar's Copy buttons join the one
  delegated copy handler in `app.js` through `data-view-copy` (hidden unless
  `html.has-clipboard`, like every copy button): Copy on a Markdown page
  makes one `navigator.clipboard.write` with a `ClipboardItem` holding the
  rendered body as `text/html` (a clone, minus the code blocks' copy buttons)
  and the Markdown source as `text/plain`, falling back to `writeText` of the
  source where `ClipboardItem` is missing; Copy raw and Copy on any other
  kind are a `writeText`. The text is read from the page at click time, never
  fetched, because iPhone Safari drops the user gesture after an awaited
  request.
- **The agent's reply outbox is read by the daemon on the host, and the open
  flags are the security boundary.** On the web UI backend only, every turn is
  told to save files for its final reply in `<ticket_dir>/tmp/symphony-outbox`
  (the sandbox sees it at `/tmp/symphony-outbox`) through
  `LocalTracker.reply_files_note`; the path rides in the user message,
  re-sent every turn, and the question-format note stays last.
  `Orchestrator._with_reply_files_note` returns the `ReplyFiles` only when
  that note is not `None`, and `_post_final_message` passes it only then, so
  Linear and GitHub prompts and comments stay byte-identical.  The daemon
  never creates the outbox: the note tells the agent to create the directory
  if it is missing, so an agent-made regular file or symlink at that path
  cannot fail a turn.  The store pins the outbox directory with one
  `os.open(..., O_RDONLY|O_DIRECTORY|O_NOFOLLOW)` descriptor and does every
  later operation through it: `os.listdir(fd)` and `os.open(name, ...,
  dir_fd=fd)`.  Pinning, rather than a path check followed by a path use,
  matters because the QA serve shares the outbox's `/tmp` and can race the
  daemon; the ticket dir and `tmp/` themselves are not agent-writable, so only
  the outbox component needs it.  A missing outbox, and one that is not a
  directory (`ENOENT`, `ENOTDIR` or `ELOOP` from that open), is treated as
  empty.  Each top-level entry is opened with
  `O_RDONLY|O_NOFOLLOW|O_NONBLOCK` relative to
  the pinned descriptor and judged with `fstat`: only `S_ISREG` with
  `st_nlink == 1` and `size <= MAX_UPLOAD_BYTES` (50 MB, moved to
  `local_tracker.py` so it must not import the web layer) are accepted.  A
  symbolic link or hard link to `config.yaml` would otherwise post live tokens
  as a comment, and `O_NONBLOCK` is what stops a FIFO hanging the posting
  worker.  At most 20 files per reply, sorted by name; one line says how many
  were left in the outbox, and a reference to a deferred file is not also
  reported as missing.  Accepted files are copied into `files/<ticket>/` under
  a `stored_file_name` *before* the store lock is taken, so a large reply does
  not block web threads; only the comment's persist and registration hold the
  lock.  If the persist fails, the copies are deleted and the outbox is left
  untouched; after a successful persist each outbox entry is `os.stat`'ed
  again through the pinned descriptor and unlinked only while its
  `st_dev`/`st_ino` still match the descriptor that was copied, so a file a
  live process swapped in meanwhile survives.  A crash between the persist and
  the unlinks can attach a file twice later, which is accepted.  Links are
  rewritten by exact text match on `](<prefix>/<name>)` to
  `](/files/<ticket>/<stored-name>)`, never by Markdown parsing.  The prefix
  is the sandbox path the agent was told to use, plus two aliases of the same
  directory: the host outbox path (`ReplyFiles.host_dir`) and that path with
  only its parent resolved, because inside bwrap the ticket directory is also
  visible at its real host path (the outbox's own name is not resolved: the
  agent controls it and may make it a symlink).  Each skipped file and each
  distinct unresolved name under any of those prefixes gets one plain line
  appended (link text is left as written).
  Any other link target that is a local path gets one line,
  `<target>: not attached, only outbox files are`: an absolute one (`/`, not
  `//`) unless its first path segment is a web UI route
  (`WEB_UI_ROUTE_SEGMENTS`, a deliberate copy of the route table's first
  segments, since `local_tracker` must not import the web layer), and a
  relative one (`docs/x.png`, `./x.png`, `../x.png`), because the page
  resolves it against its own address where no repository file is served.  The
  absolute targets come from the raw `](` scan, which reads the destination
  with balanced parentheses and drops a link title; the relative ones come from
  parsing the reply with `markdown_it` (`_relative_link_targets`), so a
  Markdown example in a code span or a fenced block is not reported, an
  angle-bracket destination is unwrapped, and a reference-style link or image
  resolves to its definition.  That parser overrides `normalizeLink` to report
  the target as the agent wrote it rather than percent-encoded.  A target with
  a URL scheme (`https:`, `mailto:`), a `//` target and a `#` or `?` target are
  not local paths and get nothing; the daemon never opens such a path to check.
  Only
  `_post_final_message` collects: error,
  notice and QA comments never do, and a failed or stopped turn's files wait in
  the outbox for the next final reply.  Do not loosen the pinned descriptor,
  the open flags or the nlink check.
- **The bot footer still marks a bot comment, and uploads cannot forge it.**
  `LocalTracker.post_comment` appends the same `\n\n*Symphony · <kind>*`
  footer as the Linear and GitHub adapters, so `is_bot_comment` and the
  orchestrator's "new human comments" logic keep working. A file name is
  untrusted, so `markdown_link_text` escapes `\`, `[`, `]`, `(` and `)` and
  replaces `*` with U+2217: a file called `*Symphony · final*` must not make a
  human reply look like a bot comment. Do not build upload link text anywhere
  else.
- **Markdown is rendered with raw HTML off, and only that output is marked
  safe.** `webui/markdown.py` runs markdown-it-py with `html=False`, plus
  tables and linkify with its fuzzy modes off (an `http:`, `https:` or
  `mailto:` URL links; a bare domain, file name or email stays text, and the
  protocol-neutral `//` and `ftp:` schemas are removed) and no syntax
  highlighting; link destinations go through markdown-it's default
  `validateLink`, and section titles are escaped plain text.
  `render_markdown` / `render_markdown_sections` are the only producers of
  `|safe` HTML the templates use; everything else is escaped by Jinja
  (`autoescape=True`, `StrictUndefined`). Do not add a second renderer or mark
  user data safe. Every rendered code block carries a copy control. The
  `fence` and `code_block` rules wrap markdown-it's own output, so escaping
  and the `language-*` class stay its, in
  `<div class="code"><button class="icon-btn code-copy" type="button"
  data-copy-code aria-label="Copy the code">…</button><pre><code>…`. The
  button holds no value: `app.js`'s one delegated copy handler reads the
  sibling `<pre>`'s `textContent`, and duplicating the source into an
  attribute would double the payload. The wrapper, not the `<pre>`, carries
  the block's ground and insets the `<pre>` by the button's column: padding on
  the scrolling `<pre>` does not keep a long line from passing under the
  button. `render_markdown(text,
  copy_buttons=False)` turns the control off through the markdown-it env, and
  `ticket.step_view` passes it, because a step is live output the poll
  replaces. Every copy button is hidden by the stylesheet and
  revealed by `html.has-clipboard`, which `app.js` sets only when
  `navigator.clipboard` exists: the API is absent outside a secure context,
  and a button that could only fail must not flash on plain http. On a
  hover-capable device the code button stays hidden until its block is
  hovered or holds focus. In the agent-reply path only, a top-level
  `> [!QUESTION] ...` callout renders as a question card instead of a quote:
  `<div class="qcard" data-kind="choose-one|choose-many|free-text"
  data-question-index="N">` holding `<p class="qcard-q" data-text="...">`, an
  optional `<div class="qcard-prose">` and an optional `<ul class="qcard-opts">`
  of `<li class="qcard-opt" data-text="...">`. An option's first
  `(recommended)` (any case) in a plain text token is removed from its label
  and `data-text`; that `li` then carries `data-recommended` and a
  `<span class="qcard-rec">recommended</span>` between the label and the
  detail. A `(recommended)` inside a URL's text is part of the address and is
  left alone. An option's `data-text` is the whole option, label and detail
  (`**Redis**: fast` gives `Redis: fast`), because it is both what a pick
  sends and what the pencil edits; while an option is edited or being
  edited, CSS hides its detail. A code span holding the same words is
  literal text, and an option left empty falls back to a quote; the tag is
  display only. The `data-text` forms are single-line plain text with `*`
  replaced by U+2217; they are also
  escaped so they stay literal Markdown at the start of a line (no link
  definitions, headings, fences, emphasis, block markers or lists), because a
  later stage copies them into a human comment and `*Symphony · ` is the bot
  footer marker. A URL's own text is the one exception: it is copied intact, so
  the copied comment links to the same address, because escaping its `&` would
  put a backslash in the href.
  `render_markdown_sections` takes the reply entry's anchor and gives each
  card `id="<anchor>-q<index>"`, with the same index in
  `data-question-index`; without an anchor the HTML is unchanged. When the
  reply's cards form two or more groups, it also emits
  `<nav class="qlist" aria-label="Questions"><ol>` of
  `<li data-question-index="N"><a href="#<anchor>-qN">` items after all other
  reply HTML, following the closing `secs` wrapper. An item's text is the
  visible question, escaped as plain text.
  A group is a run of `question_card` tokens with no other token between them;
  `buildGroups` in `static/questions.js` joins direct element siblings, and
  the two rules must stay identical, because a mismatch would make the list
  link to a card the tabs consider part of another group. `buildGroups` keeps
  a card's server id when it mounts a panel (it only assigns one when absent),
  so those links keep their target. `questions.js` appends a
  `.qlist-check` to an item from `answerOf` alone, refreshed whenever the
  answers change, and a list click selects the card's tab with the
  existing `showTab` and then lets the anchor's own scroll run; it never moves
  focus into a field. Only the newest reply's list gets marks; older replies
  keep the server-rendered links.
  A section holding a card renders open. A malformed callout, a callout nested
  in a list or quote, and every callout in a human message or notice stay a
  quote.
- **Question-card answers live beside the reply draft and are assembled in the
  browser at Send.** `LocalTicket.reply_answers` is a `ReplyAnswers` model: the
  agent comment id it belongs to and, per question, selected option indexes,
  per-option edited text, the "Other" text and whether it is chosen. The "Other"
  chosen bit is separate from the text, so text kept after choosing a listed
  option stays visible but does not answer. The draft endpoint writes it only
  when the `answers` key is present, and the store keeps it only while its
  comment is the newest agent reply with no human comment after it, so a late
  save from a stale tab cannot restore consumed answers or overwrite the
  answers saved for a newer reply; a consuming Send clears it with
  `reply_draft`. The page receives it as escaped JSON in a data attribute.
  The page sends the snapshot only after a card change since the reply became
  active; a text-only autosave omits the key and leaves the stored snapshot
  alone. The snapshot covers every question, including one the human left
  empty. Nothing is preselected: the `(recommended)` marker is a tag only, and
  a choose-one tap on a listed option sets that option as the answer and moves
  to the next tab, while a tap on the option that already answers clears it
  (`selected = []`) and stays on the question. A tap on Other (holding text) in
  a choose-one card chooses it and moves on; a tap on the already chosen Other
  clears `otherChosen` and stays, keeping its text. Every card
  of a tabbed panel except its last carries a **Next** button under its options,
  which moves to the next question without answering the current one (any card
  kind, inert during a Send).
  `static/questions.js` adds
  controls to the cards of the newest agent reply only while no human entry
  follows it (never on Done, which has no composer), saves the snapshot through
  the same debounced draft autosave, and exposes a small `window.SymQuestions`
  interface to `ticket.js`. That interface retires only the answers of the
  reply a committed body carried, so a duplicate response for an older send
  cannot discard a newer reply's unsent answers, and it makes the cards inert
  while a Send is in flight. The composer text and the answers stay separate
  until Send: `ticket.js` still compares the textarea's own text when deciding
  whether it may clear it, while the posted body is the assembled comment
  (quoted question, answers, then the text). Adjacent live cards with nothing
  between them are one tabbed panel; a panel opens on its first question
  without an answer, or on its first question when every one has an answer.
  Digits `1`-`0` and
  Left/Right act on the target group (the last clicked or typed-in group, else
  the first visible one with an unanswered question, falling back to the first
  visible group), and app.js arbitrates those keys through
  `SymQuestions.handleKey` so the `s`/`g` prefix sequences and type-to-reply
  keep priority. Every `qcard-field` finishes typing on a bare Enter (focusing
  the card's **Next** button when it has one, otherwise blurring, which closes
  an Other or pencil input), Shift+Enter keeps only the free-text textarea's
  newline, and Ctrl/Meta+Enter is swallowed so it neither sends nor inserts.
- **Notes on a passage of an agent reply are stored beside the draft too, and
  assembled in the browser at Send after the answers.** `LocalTicket.reply_notes`
  is a `ReplyNotes` model: `base_comment_id`, the newest comment the page had
  when it saved, and `notes`, one `ReplyNote` per note (`id` minted by the page
  so a reload restores the same card, the `comment_id` of the reply the passage
  came from, `quote` as plain selected text, `text`, and `occurrence`, the
  match of a repeated quote the note was written on). Notes belong to no
  single reply, so a newer agent reply does not make them stale; the guard is a
  human comment newer than `base_comment_id`, which refuses the whole snapshot
  and keeps the stored list, because a consuming Send posts exactly such a
  comment and a tab that missed it must not restore what the Send carried. The
  poll also names the comments in its delta that consumed the composer
  (`LocalComment.consumed_composer`), and the page clears its in-memory notes
  and closes an open editor for one; a Retry or agent-API reply never consumes,
  so it is never named and never clears notes. That clear drops the local copy
  without marking it changed, so a later autosave never writes an empty
  snapshot. A Send clears `reply_notes` with `reply_draft` and `reply_answers`,
  and a duplicate Send also clears stored notes stale past their
  `base_comment_id` (a human comment follows it), using the same predicate as
  the draft guard, so a snapshot a Send already consumed cannot reappear on
  reload; a newer snapshot based on the Send's own comment is kept.
  The draft endpoint writes the snapshot only when the `notes` key is present:
  absent leaves the stored list alone, so the text-only autosave and an older
  client keep working, and present replaces it whole, an empty list included,
  with the same 400 for a bad shape and 413 for oversize as the answers. Its
  response carries `notes_saved`, false when the store refused the snapshot, so
  the page shows its unsaved state instead of "Saved". The page gets it
  as escaped JSON in `data-reply-notes`, and `static/notes.js` owns the notes
  themselves, the floating Comment button, the inline editor, and re-anchoring:
  it captures the quote by walking the selection with the same visible-text
  filter it re-anchors by, so a drag across a section preview, a question card,
  another note or a closed section's body is refused rather than quoted. It
  finds the quote in the reply's rendered body with whitespace collapsed, at
  the stored `occurrence` (falling back to the first match), and a miss leaves
  the card at the end of that reply; the section that holds the anchored card's
  block (the end of the selection) opens. The passage is painted with the CSS
  Custom Highlight API, so the rendered Markdown is never touched and a
  browser without the API shows no highlight. `ticket.js` resolves
  `window.SymNotes` once into a do-nothing fallback like `Sym.outline`, because
  a checkout update serves the old template with the new script; it takes the
  snapshot for the autosave only after a note change on this page, appends the
  notes' blocks after the answers' and before the typed text (each quote line
  prefixed `> `, a blank line, then the note, with `*` in the quote replaced by
  U+2217 by the bot-footer rule), and enables a notes-only Send through
  `questions.js`'s `formnovalidate` (which asks `SymNotes.canSend()`, so an
  editor with text counts before it is saved). It commits an open note editor
  before building the body and locks the notes for the Send. A committed Send
  clears every note, like the answers, and clears the store's copy in the same
  transaction; a non-duplicate response names the new comment's id, and exactly
  that id is skipped if a later poll reports it (an id a poll already rendered
  arms no skip, and a duplicate arms none), so another tab's Send still clears.
  A note written in that window saves under the stale base, is refused, and the
  poll that brings the Send's own comment retries it under the new base.
  A retry whose first attempt actually committed therefore loses a note edited
  between the attempts, the same consequence the answers accept. The draft
  response's `notes_saved` is how the page tells a refusal from a save: it
  shows the unsaved state, and `Sym.flushDraft` returns false for it so leaving
  the page does not act as if it saved. An open editor blocks the auto-reload.
  The notes models ignore unknown keys, like every ticket model.
- **A queued reply is explicit, single, and tied to one In Progress stint.**
  Mid-turn comments are still discarded; only `LocalTicketStore.queue_reply`
  queues anything. The turn is named by the ticket's `state_changed_at`, and
  every state change drops `queued_reply` while keeping the draft. While it is
  queued the store refuses draft and reply-attachment changes. Both pipelines
  take the turn from `Tracker.current_turn` right after the In Progress
  transition and, once the final reply is posted, end it with `finish_turn`.
  `LocalTicketStore.finish_turn` moves to Needs Input and posts the queued
  reply in one write: two writes would let a reply be queued in between and
  dropped. A delivery sends no push, drops the turn's input marker first so no
  "ignored" notice names it, and wakes the poll loop once the task has ended.
  `last_seen_comment_id` stays on the final reply, so the normal resume reads
  the delivered one. Linear and GitHub answer `TurnEnd.unhandled`.
  A daemon that stops after that write and before its own leaves the entry
  `working` with the old marker; `_rerun_interrupted_turn` sees the comment's
  `delivered_from_queue` flag (`delivered_reply_anchor`), records the finished
  turn and replays nothing itself.
- **The web UI server is wired in `cli.py`, not the orchestrator.**
  `cli.main` builds `WebUIServer` from the `LocalTracker`'s store and the
  shared `StateManager`, starts it just before `orchestrator.run()`, and stops
  it in a `finally` before any `os.execv` restart (so requests in flight end
  cleanly and the port is free when the new process binds it). The orchestrator
  holds no reference to the server and stays tracker-agnostic; keep it that
  way so it can be tested without one.
- **Metrics live on prometheus_client's default registry and are served only
  by the web UI.** `symphony_linear/metrics.py` declares every metric at module
  level; there is one daemon per process, so no registry is passed around and
  nothing else may construct a second `CollectorRegistry`. The orchestrator
  records turns through `record_turn` (kind `initial` or `resume`; an
  `AgentTimeout.reason` becomes `idle_timeout` or `total_timeout`, every other
  exception `failed`, a kill `cancelled`) and the tick through `record_tick`,
  which sets `symphony_last_tick_timestamp_seconds` only when the tick did not
  raise. `GET /metrics` is an ordinary entry in `ROUTES`, so Basic auth, the
  body cap and the security headers apply by construction, and as a GET view it
  must never write anything; the Linear and GitHub backends record the same
  metrics but have no server to scrape them. There are no per-ticket labels:
  the series would never be removed and the cardinality is unbounded. The three
  state gauges are sampled at the end of each completed tick, never through a
  callback gauge, because a callback would bind a module-level metric to one
  orchestrator instance and the default registry rejects a second constructor
  in the same process (tests build several). Staleness of up to one poll
  interval and a reset to zero after a restart are accepted; counters are
  in-memory by design.
- **The conversation outline is built in the browser from the thread DOM.**
  From 1504 px up the ticket page's header column carries `nav.outline`
  between the project name and Details, filled by `static/outline.js` (loaded
  on the ticket page only, before `ticket.js`). It lists one item per stop
  (the same `.entry--user` / `.entry--agent` selector the Alt+Up/Down arrows
  use), reading who, the formatted `<time>`, the New badge and the entry's
  `data-outline` label straight from each entry, and never from a poll
  fragment: the poll appends entries without re-rendering, so a
  server-rendered outline would be a second source of truth. Only the current
  item lists the section titles of its reply as sub-items, and only the active
  reply (the newest agent reply while `questions.js` keeps its cards live)
  shows an answered / not answered state per section, taken from
  `SymQuestions.isAnswered`, the same `answerOf` rule the question list's marks
  use. The reading position is ticket.js's: `Sym.stops` exposes the stop list,
  the current stop and the clamped, instant jump, so the item marked
  `aria-current` is the one the arrows would act on and an outline click lands
  a stop on the same edge, with one deliberate exception that lives in
  outline.js (`readingIndex`) and not in ticket.js: at the end of the thread
  the last stop is current, because the page opens there and the newest reply
  is often too short to reach the reading edge. The arrows keep the edge rule,
  since a jump must not select a stop it cannot reach, and the section mark
  keeps it too. The sub-items are always refreshed against the stop their item
  was built from (`currentStop` beside `currentItem`), never against
  whichever stop is current when a poll's update lands, because a scroll and
  a poll can arrive in either order. A click on a section sub-item opens the
  section first. The current item is kept in view by scrolling the outline's
  own box (`overflow-y: auto`, heading included, inside a sticky header capped
  at the window and tightened by the script to the composer's top; the cap is
  removed again when the window leaves the column layout); when the column
  cannot fit even with the outline at its minimum height, Details open on a
  short window, the header column itself scrolls. It is revealed again
  whenever the box may have shrunk under it without the reading position
  moving: when the cap changes (the composer grew, the window changed) and
  when Details toggles. `scrollIntoView` is never used because it would
  scroll `<main>` too. outline.js measures nothing while the column is not
  displayed and never takes focus. `ticket.js` calls the outline's
  `update()` after the opening scroll, after every poll (which is also what
  replaces the newest reply's fallback label with the poll's `reply_summary`),
  when an answer changes and on a resize, and queues one placement per
  animation frame while `<main>` scrolls. It must keep working without an
  outline: during a checkout update the daemon serves the old template (no
  outline.js tag, no `nav.outline`) with the new `ticket.js` from disk, so
  ticket.js resolves `Sym.outline` once into a local that falls back to
  do-nothing functions. An unguarded call would throw before the first poll
  is scheduled and the page would never poll again. The New badge in the
  outline is hidden with the `hidden` attribute, which needs its entry in
  the `[hidden]` override list because `.new` sets `display`.
  In the column layout Details (`details.tmeta`) starts closed with its
  summary visible; the template still renders it open and the script closes
  it at load when the column is active, reading the stylesheet rather than
  the window width, and a resize across the breakpoint is deliberately not
  tracked. Below 1504 px the outline is `display: none` and Details is exactly
  as before. The large composer hides the outline again, because its thread
  cannot scroll.
- **The compact header bar (`#thead-compact`) covers every layout below
  1504 px, over the scroll container's thread column only.** It is a fixed
  copy of the header's top row (back link, title, state tag) revealed by a
  gesture's worth of upward scrolling and hidden by any downward scroll, and
  `ticket.js` reads the position from whichever element scrolls: the window
  below 800 px, `<main>` from there up. A position is only compared with the
  previous one read from the same container, and a viewport resize is not a
  gesture; the resize handler also applies the one rule the scroll handler
  ends with, that no bar is shown while the real header is on screen. From
  1504 px the header stays in view in its own column and the stylesheet hides
  the bar (`display: none`). Between 800 px and 1503 px the bar starts at the
  rail's edge (`--rail-width`) and pads itself to the thread's column, reserving
  the same stable scrollbar gutter as `<main>` so the two right edges match;
  question cards get `scroll-margin-top: var(--tap)` there, because a link to
  a card above the reader scrolls up and reveals the bar over the card. The
  arrows and Alt+Up/Down already measured against it (`viewTop`,
  `landingTop`, `coversThread`) and reserve its height on an upward jump.
  `misc/screenshots.py` ends every ticket framing with a two-pixel
  up-then-down scroll of the page's scroll container, so the captures never
  show the bar.
- **A turn stopped before the harness returns is reported on the next
  resume.** `TicketState.previous_turn_unfinished` (default `False`, no schema
  change; on `TicketState` only, not `SessionRecord`) is set in the working
  write of both pipelines, so it stays set after `AgentCancelled`,
  `AgentTimeout`, `AgentError` and a daemon restart mid-turn. It is cleared by
  `Orchestrator._clear_previous_turn_unfinished` (a live-entry write under
  `_state_lock`, never an upsert) once a harness call returns normally. The
  resume pipeline reads it while building the message, on the normal and the
  restart-recovery replay path, and appends `PREVIOUS_TURN_STOPPED_NOTE`
  (`orchestrator.py`), which tells the agent that the background jobs and
  subagents the stopped turn started were stopped with it, before the
  question-format note, which stays last; a normal turn then clears it so the
  sentence is sent once. It is never stored
  in a comment or shown in the UI, and the initial pipeline never sends it
  because a new session has nothing to be wrong about. Accepted gaps: the
  OpenCode shell-only grace stop is not covered (that turn's response did
  finish), a turn cancelled between the working write and the harness
  launch leaves the flag set, so the sentence is sent once although no agent
  process ran, and in the unsandboxed trial a daemon killed without a clean
  shutdown can leave the agent and its jobs running, so the sentence can be
  false there.
- **The web UI backend asks the agent to format questions, on every message.**
  `LocalTracker.question_format_note` returns `QUESTION_FORMAT_NOTE`, a fixed
  sentence telling the agent to put each question for the human in a
  `> [!QUESTION] text` callout, with `> - a` (choose one) or `> - [ ] a`
  (choose many) options, the recommended one first and marked
  `(recommended)`; the Linear and GitHub adapters return `None`, so their
  prompts stay byte-identical. The page turns that marker into a small tag on
  the option; nothing is preselected, because the marker is display only.
  `Orchestrator._with_question_format_note` appends it after a blank line as
  the last text of both the initial prompt (after any `extra_context`) and the
  resume message (after attachment rewriting, which also covers the
  restart-recovery replay). It is re-sent on every turn on purpose: sessions
  are long and compaction can drop a one-time instruction, and in-flight
  tickets pick it up on their next turn. It rides in the user message rather
  than a system prompt because `opencode run` has no system-prompt flag while
  OMP and pi do, and every agent must receive identical instructions. The
  note is never stored in a comment, shown in the UI, or returned by
  `/api/v1`. No config option controls the text, and it must stay about one
  sentence long: it costs context on every turn. Its wording is the contract
  the renderer's question cards key on: `[!QUESTION]` and `(recommended)` must
  stay exactly as written, and the two option forms (`> - a` and `> - [ ] a`)
  are what select choose-one and choose-many (a list with any `[ ]` item is
  choose-many, so a mixed list still renders a card).

## Running and testing

```bash
.venv/bin/pytest                              # full suite (unit + integration)
.venv/bin/pytest -m "not integration"         # unit only
.venv/bin/pytest tests/test_orchestrator.py   # one file
.venv/bin/python -m symphony_linear --validate-config --workspace <dir>
```

`README.md` is also the PyPI project page, and PyPI does not resolve relative
paths. Every image and link in it must be an absolute
`raw.githubusercontent.com` or `github.com/.../blob/master/` URL; files under
`docs/` link to each other with relative paths. After a visible web UI change,
run `./misc/screenshots.py` to refresh the README screenshots (it needs Google
Chrome installed; it drives the system browser and downloads none): it seeds a
temporary workspace and starts only the web server, never the orchestrator, so
the fake In Progress tickets cannot start a clone or an agent.

A `pre-commit` config runs `ruff` (lint + format) and `mypy` on every commit,
so there's no need to invoke them manually. There is no Makefile. If you add
tooling, update this file.

Tests heavily use `unittest.mock`. Look at `tests/test_orchestrator.py` for
the patterns — fake `LinearClient`, mocked `run_initial`/`run_resume`,
`tmp_path` fixtures for state files. Integration tests under the
`integration` marker shell out to `bwrap` and `git`; they do **not** invoke
the real `opencode`, `omp`, `pi` or `claude` binary or any LLM. Don't add
tests that do — they're flaky (model nondeterminism), costly (API calls), and
exercise the agent's behaviour, not ours. The NDJSON parsers are unit-tested
against fixtures.

## Conventions

- When a piece of work is done, commit it and push it to `origin/master` by
  default. Don't do this when the user says otherwise, or when there is a
  reason not to (for example, tests or pre-commit fail, the work is only half
  done, or upstream has moved and the rebase conflicts).
- This repo is managed with jj (jujutsu): git HEAD is detached by design.
  Don't try to "fix" it or expect a checked-out branch.
- Code style follows what's there: explicit `from __future__ import annotations`,
  PEP 604 unions (`str | None`), module-level `logger = logging.getLogger(__name__)`,
  typed exceptions per module (`LinearError`, `OpenCodeError`, `WorkspaceError`
  hierarchies). Don't reach for new frameworks.
- Pydantic v2 models for any structured data crossing module boundaries.
- Keep `sandbox.py` and `workspace.py` boring and side-effect-explicit. They're
  the security-sensitive parts.
- Logging is to `stderr` only, via the format set in `logging.py`. Don't add
  `print()` calls.
- Commit messages MUST follow Conventional Commits (https://www.conventionalcommits.org/),
  with the description starting with a capital letter (e.g. `feat: Add new
  feature`, not `feat: add new feature`). Common prefixes: `feat:`, `fix:`,
  `chore:`, `docs:`, `refactor:`, `test:`, `ci:`, `build:`, `perf:`, `style:`.
  Breaking changes: append `!` after type (`feat!: ...`) or add
  `BREAKING CHANGE:` footer. Release Please uses these to compute the next
  version. While the version is below 1.0.0, `fix:` → patch and both
  `feat:` and breaking (`feat!:`) → minor (`bump-minor-pre-major` in
  `release-please-config.json`). From 1.0.0 on, `fix:` → patch, `feat:` →
  minor, breaking → major.

## Knowledge and tickets

- **Gnosis (`gn` CLI)** records cross-cutting "why" knowledge. Run
  `gn help plan` before starting non-trivial work and `gn help review` after.
  Entries live in `.gnosis/entries.jsonl`. Prefer code comments when the
  context attaches to a specific line.
- **Tickets (`tk` CLI)** track work items in `.tickets/`. Statuses are
  `open`, `in_progress`, `closed` — there is no "needs input" status; that's a
  Linear concept, not a `tk` one. Use `tk ready` to see unblocked tickets and
  `tk dep tree <id>` to inspect dependencies.

## Things not to do

- Don't push when the user said not to, or when there is a reason not to (see
  the commit-and-push convention above). The sandbox does not stop a push:
  `~/.ssh` and `~/.gnupg` are in `DEFAULT_HIDE_PATHS`, so the private key
  *files* are not readable, but the sandbox runs as the same user and does not
  unshare the network or block socket access, so the host's SSH agent and the
  `gh` token are both still reachable.
- Don't add `~/.config/gh` or git credential files to `DEFAULT_HIDE_PATHS`.
  Their absence is deliberate, not an oversight: the agent is meant to be able
  to use the `gh` binary and check repositories out. The default list covers
  credentials the agent has no use for, not every credential on the host.
- Don't widen the sandbox to bind extra host paths unless there's a clear
  reason; the credential-hiding logic depends on the current mount layout.
- Don't add retries/backoff to tracker API calls without thinking through the
  poll loop — the loop itself is the retry mechanism.
- Don't change `TicketStatus` values without a migration story for existing
  databases and imported `state.json` files.
