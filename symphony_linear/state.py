"""Per-ticket state persistence in the workspace database.

Execution state lives in the ``state_*`` tables of ``<workspace>/symphony.db``
(see :mod:`symphony_linear.db`).  A legacy ``<workspace>/state.json`` is
imported exactly once through the database's ``legacy_imports`` marker, so a
migration rolls back or completes as a whole and the JSON file is never
written again.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from pydantic import BaseModel, Field

from symphony_linear.db import (
    LegacyImport,
    WorkspaceDatabase,
    database_path,
    legacy_path_present,
    legacy_regular_file,
)

#: The marker name of the legacy execution-state import.  It names the source
#: document, not its absolute path, so a workspace always imports under the
#: same marker however the daemon was started.
LEGACY_STATE_IMPORT_NAME = "state.json"

_STATE_META_PROVISIONED_LABEL = "provisioned_label_name"
_STATE_META_LEARNED_DEFAULT = "learned_default_model"


# ---------------------------------------------------------------------------
# Status enum
# ---------------------------------------------------------------------------


class TicketStatus(str, Enum):
    bootstrapping = "bootstrapping"
    working = "working"
    needs_input = "needs_input"
    failed = "failed"


# ---------------------------------------------------------------------------
# Session record model
# ---------------------------------------------------------------------------


class SessionRecord(BaseModel):
    """Persistent mapping from ticket_id to the last known agent session.

    Survives workspace cleanup so a re-triggered ticket can resume its
    previous session instead of starting a fresh one.
    """

    session_id: str = Field(..., description="Agent session identifier")
    agent: str | None = Field(
        None,
        description="Agent that created the session; None means legacy OpenCode",
    )
    workspace_path: str | None = Field(
        None,
        description="Checkout path the session was created against. Agent "
        "sessions are keyed by path, so a snapshot recorded elsewhere cannot "
        "be resumed. None means a pre-upgrade snapshot with an unknown path.",
    )
    last_seen_comment_id: str | None = Field(
        None,
        description="Last comment ID the bot had seen when the session was snapshotted",
    )
    model_override: bool = Field(
        False,
        description="Whether a turn on the ticket had started with a model "
        "override when the session was snapshotted. A restored session keeps "
        "the mark, so a later no-override resume still sends the learned "
        "default instead of keeping the old override",
    )


# ---------------------------------------------------------------------------
# Learned default model
# ---------------------------------------------------------------------------


class LearnedDefaultModel(BaseModel):
    """The model the configured agent runs on with no override configured.

    It is learned by observation, from a successful new session that ran
    without a ``--model`` flag, and it is only usable while *agent* still
    names the configured agent: session models are agent-specific, so a
    switch of agent makes the stored id meaningless.
    """

    model: str = Field(..., description="Reported model id, in --model form")
    agent: str = Field(..., description="Agent that reported it")


# ---------------------------------------------------------------------------
# Ticket state model
# ---------------------------------------------------------------------------

#: Sentinel stored in :attr:`TicketState.replay_from_comment_id` when a stopped
#: turn's input began at the start of the comment thread (its old
#: ``last_seen_comment_id`` was ``None``).  The field itself uses ``None`` for
#: "no stopped turn left input to replay", so the empty string carries the
#: "from the start" meaning instead; no tracker gives a comment an empty id.
REPLAY_FROM_START = ""


class TicketState(BaseModel):
    """State for a single ticket being processed by the daemon."""

    ticket_id: str = Field(..., description="Linear ticket ID")
    ticket_identifier: str = Field(
        ..., description="Human-readable identifier (e.g. TEAM-42)"
    )
    project_id: str | None = Field(None, description="Linear project ID")
    repo_url: str = Field(..., description="Clone URL of the repository")
    no_project: bool = Field(
        False,
        description="True when the built-in ticket explicitly chose No project; "
        "it runs in a stable projectless working directory with no Git checkout, "
        "project config, scripts or repository secrets",
    )
    session_id: str | None = Field(None, description="Agent session identifier")
    agent: str | None = Field(
        None,
        description="Agent that created the session; None means legacy OpenCode",
    )
    workspace_path: str = Field(..., description="Path to the workspace on disk")
    branch: str = Field(..., description="Git branch name for this ticket")
    last_seen_comment_id: str | None = Field(
        None, description="Last Linear comment ID the bot has seen"
    )
    replay_from_comment_id: str | None = Field(
        None,
        description="Comment id anchor a stopped turn left behind for the next "
        "turn to read its human input from; REPLAY_FROM_START means the old "
        "anchor was None (read from the start of the thread). None means no "
        "stopped turn left input behind",
    )
    status: TicketStatus = TicketStatus.bootstrapping
    metadata_comment_id: str | None = Field(
        None, description="Linear comment ID of the bot's metadata comment"
    )
    setup_error: str | None = Field(
        None, description="Non-null when a setup step failed; prevents re-spam"
    )
    turn_timeout_seconds: int | None = Field(
        None,
        description="Per-project turn timeout override read from .symphony/config.yaml "
        "once at preparation. Holds the override, not the effective value, so a "
        "later change to the global setting still reaches tickets without one. "
        "None means no override (use the global setting)",
    )
    cleanup_refused_state: str | None = Field(
        None,
        description="Non-None when step-3 cleanup was refused because the workspace "
        "is dirty; the workflow state the ticket was in immediately after our "
        "refusal. Cleared (set to None) when the agent next takes a turn",
    )
    interrupted_turns: int = Field(
        0,
        description="Consecutive interruptions of the current turn (daemon restart "
        "or pipeline-thread death). Reset to 0 when a turn starts from "
        "genuinely new input; left alone (or incremented) by recovery re-runs",
    )
    previous_turn_unfinished: bool = Field(
        False,
        description="True when the last agent turn did not return normally "
        "(cancelled, timed out, failed, or the daemon restarted mid-turn). "
        "The resume pipeline appends one sentence telling the agent that the "
        "background jobs and subagents the stopped turn started were stopped "
        "with it; cleared when a harness call returns normally",
    )
    attachment_count: int = Field(
        0, description="Number of attachment files written so far for this ticket"
    )
    model_override: bool = Field(
        False,
        description="True once a turn on this ticket started with a model "
        "override, which the harness session may keep. When such a ticket "
        "returns to no override, the daemon sends its learned default "
        "explicitly so the session stops using the old one",
    )

    # Audit trail (not part of the ticket spec but useful for debugging)
    created_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(),
    )
    updated_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(),
    )


# ---------------------------------------------------------------------------
# State container
# ---------------------------------------------------------------------------


class StateStore(BaseModel):
    """Container that holds all tracked ticket states."""

    tickets: list[TicketState] = Field(default_factory=list)
    provisioned_label_name: str | None = Field(
        None, description="The last trigger label name we successfully provisioned"
    )
    learned_default: LearnedDefaultModel | None = Field(
        None,
        description="The agent's own model, learned from a successful "
        "no-override initial turn; daemon-wide, not per ticket",
    )
    sessions: dict[str, SessionRecord] = Field(
        default_factory=dict,
        description="Per-ticket session snapshots keyed by ticket_id; survive workspace cleanup",
    )


# ---------------------------------------------------------------------------
# Legacy import
# ---------------------------------------------------------------------------


def _dump_model(model: BaseModel) -> str:
    return json.dumps(model.model_dump(mode="json"), ensure_ascii=False)


def legacy_state_import(path: Path) -> LegacyImport:
    """Return the one-time importer for the legacy state document at *path*.

    The importer is a no-op when the file is absent, so a fresh workspace
    completes its joint migration normally.  Any unreadable or invalid
    document raises, which :meth:`WorkspaceDatabase.import_legacy` turns into a
    rollback of every store's migration rather than a silent skip.
    """

    def importer(connection: sqlite3.Connection) -> None:
        if not legacy_regular_file(path):
            return
        store = StateStore.model_validate(json.loads(path.read_text()))
        for ticket in store.tickets:
            connection.execute(
                "INSERT INTO state_tickets (ticket_id, payload) VALUES (?, ?)",
                (ticket.ticket_id, _dump_model(ticket)),
            )
        for ticket_id, record in store.sessions.items():
            connection.execute(
                "INSERT INTO state_sessions (ticket_id, payload) VALUES (?, ?)",
                (ticket_id, _dump_model(record)),
            )
        if store.provisioned_label_name is not None:
            connection.execute(
                "INSERT INTO state_meta (key, value) VALUES (?, ?)",
                (_STATE_META_PROVISIONED_LABEL, store.provisioned_label_name),
            )

    return LegacyImport(name=LEGACY_STATE_IMPORT_NAME, importer=importer)


# ---------------------------------------------------------------------------
# State manager
# ---------------------------------------------------------------------------


class StateManager:
    """Manages loading, saving, and querying per-ticket state.

    Features:

    * **Transactions** – every read and write goes through
      :meth:`WorkspaceDatabase.transaction`, so a save either lands whole or
      not at all.
    * **Thread safety** – a module-level ``threading.Lock`` serialises all
      read and write operations.
    * **In-memory cache** – the orchestrator edits the loaded :class:`StateStore`
      and calls :meth:`save`; SQLite guards the durable rows.

    A manager built with a shared ``database`` does not migrate the legacy
    file itself: startup runs one atomic import for every store, and a second
    import would commit this store ahead of the others.  A manager that owns
    its database (tests, scripts and a standalone ``load_state``) imports
    through the same marker, so the two paths never import twice.
    """

    # Module-level lock shared across all StateManager instances so that even
    # separate instances in different threads are safe.
    _lock = threading.Lock()

    def __init__(
        self,
        path: Path,
        *,
        database: WorkspaceDatabase | None = None,
    ) -> None:
        self._path = path
        self._owns_database = database is None
        self._database = (
            database
            if database is not None
            else WorkspaceDatabase(database_path(path.parent))
        )
        self._store: StateStore = StateStore()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def load(self) -> StateStore:
        """Load state from the database, returning the deserialised store.

        If neither the database nor a legacy document exists, an empty store
        is returned without creating the database.
        """
        with self._lock:
            if self._owns_database and legacy_path_present(self._path):
                self._database.import_legacy([legacy_state_import(self._path)])
            if not self._database.path.exists():
                self._store = StateStore()
                return self._store

            with self._database.transaction() as connection:
                tickets = [
                    TicketState.model_validate(json.loads(row["payload"]))
                    for row in connection.execute(
                        "SELECT payload FROM state_tickets ORDER BY rowid"
                    )
                ]
                sessions = {
                    row["ticket_id"]: SessionRecord.model_validate(
                        json.loads(row["payload"])
                    )
                    for row in connection.execute(
                        "SELECT ticket_id, payload FROM state_sessions"
                    )
                }
                label_row = connection.execute(
                    "SELECT value FROM state_meta WHERE key = ?",
                    (_STATE_META_PROVISIONED_LABEL,),
                ).fetchone()
                learned_row = connection.execute(
                    "SELECT value FROM state_meta WHERE key = ?",
                    (_STATE_META_LEARNED_DEFAULT,),
                ).fetchone()

            self._store = StateStore(
                tickets=tickets,
                sessions=sessions,
                provisioned_label_name=(
                    label_row["value"] if label_row is not None else None
                ),
                learned_default=(
                    LearnedDefaultModel.model_validate_json(learned_row["value"])
                    if learned_row is not None
                    else None
                ),
            )
            return self._store

    def save(self) -> None:
        """Persist the current in-memory store to the database atomically."""
        with self._lock:
            with self._database.transaction() as connection:
                connection.execute("DELETE FROM state_tickets")
                connection.executemany(
                    "INSERT INTO state_tickets (ticket_id, payload) VALUES (?, ?)",
                    [
                        (ticket.ticket_id, _dump_model(ticket))
                        for ticket in self._store.tickets
                    ],
                )
                connection.execute("DELETE FROM state_sessions")
                connection.executemany(
                    "INSERT INTO state_sessions (ticket_id, payload) VALUES (?, ?)",
                    [
                        (ticket_id, _dump_model(record))
                        for ticket_id, record in self._store.sessions.items()
                    ],
                )
                connection.execute(
                    "DELETE FROM state_meta WHERE key = ?",
                    (_STATE_META_PROVISIONED_LABEL,),
                )
                if self._store.provisioned_label_name is not None:
                    connection.execute(
                        "INSERT INTO state_meta (key, value) VALUES (?, ?)",
                        (
                            _STATE_META_PROVISIONED_LABEL,
                            self._store.provisioned_label_name,
                        ),
                    )
                connection.execute(
                    "DELETE FROM state_meta WHERE key = ?",
                    (_STATE_META_LEARNED_DEFAULT,),
                )
                if self._store.learned_default is not None:
                    connection.execute(
                        "INSERT INTO state_meta (key, value) VALUES (?, ?)",
                        (
                            _STATE_META_LEARNED_DEFAULT,
                            self._store.learned_default.model_dump_json(),
                        ),
                    )

    @property
    def tickets(self) -> list[TicketState]:
        """Return the current list of tracked tickets."""
        return self._store.tickets

    def get(self, ticket_id: str) -> TicketState | None:
        """Look up a ticket by its Linear ticket ID.

        Returns ``None`` if the ticket is not tracked.
        """
        for t in self._store.tickets:
            if t.ticket_id == ticket_id:
                return t
        return None

    def upsert(self, ticket: TicketState) -> None:
        """Insert or update a ticket in the store.

        If a ticket with the same ``ticket_id`` already exists, it is
        replaced; otherwise the new ticket is appended.
        """
        for i, t in enumerate(self._store.tickets):
            if t.ticket_id == ticket.ticket_id:
                self._store.tickets[i] = ticket
                return
        self._store.tickets.append(ticket)

    def remove(self, ticket_id: str) -> bool:
        """Remove a ticket from the store.  Returns ``True`` if it was found."""
        for i, t in enumerate(self._store.tickets):
            if t.ticket_id == ticket_id:
                del self._store.tickets[i]
                return True
        return False

    def clear(self) -> None:
        """Remove all tracked tickets from the in-memory store."""
        self._store.tickets.clear()

    # ------------------------------------------------------------------
    # Session mapping accessors
    # ------------------------------------------------------------------

    def get_session(self, ticket_id: str) -> SessionRecord | None:
        """Return the session snapshot for *ticket_id*, or ``None``."""
        return self._store.sessions.get(ticket_id)

    def set_session(self, ticket_id: str, record: SessionRecord) -> None:
        """Store (or overwrite) a session snapshot for *ticket_id*."""
        self._store.sessions[ticket_id] = record

    def remove_session(self, ticket_id: str) -> None:
        """Delete the session snapshot for *ticket_id* (no-op if absent)."""
        self._store.sessions.pop(ticket_id, None)

    @property
    def provisioned_label_name(self) -> str | None:
        """Return the currently provisioned label name, if any."""
        return self._store.provisioned_label_name

    def set_provisioned_label_name(self, name: str) -> None:
        """Record that a trigger label has been provisioned and persist."""
        self._store.provisioned_label_name = name
        self.save()

    @property
    def learned_default(self) -> LearnedDefaultModel | None:
        """Return the learned default model and its agent, if one is stored."""
        return self._store.learned_default

    def set_learned_default(self, *, model: str, agent: str) -> None:
        """Record the agent's own model and persist."""
        self._store.learned_default = LearnedDefaultModel(model=model, agent=agent)
        self.save()


# ---------------------------------------------------------------------------
# Convenience function
# ---------------------------------------------------------------------------


def load_state(
    workspace_dir: Path, *, database: WorkspaceDatabase | None = None
) -> StateManager:
    """Create a StateManager and load existing state from the database.

    Reads ``<workspace_dir>/symphony.db``.  With no *database* supplied, the
    manager owns the database and, on first use, imports the legacy
    ``<workspace_dir>/state.json`` under the shared migration marker.  The
    daemon passes its one workspace database after the joint startup import.

    Returns the manager ready to use.
    """
    mgr = StateManager(
        workspace_dir / LEGACY_STATE_IMPORT_NAME,
        database=database,
    )
    mgr.load()
    return mgr
