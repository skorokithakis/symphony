"""Tests for state persistence in the workspace database and legacy import."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from symphony_linear.db import (
    LegacyImport,
    LegacyImportError,
    WorkspaceDatabase,
    database_path,
)
from symphony_linear.state import (
    LEGACY_STATE_IMPORT_NAME,
    SessionRecord,
    StateManager,
    TicketState,
    TicketStatus,
    legacy_state_import,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_ticket(ticket_id: str = "1", **overrides: Any) -> TicketState:
    defaults = {
        "ticket_id": ticket_id,
        "ticket_identifier": f"TEAM-{ticket_id}",
        "project_id": None,
        "repo_url": f"https://github.com/org/repo-{ticket_id}.git",
        "session_id": None,
        "workspace_path": f"/tmp/ws/{ticket_id}",
        "branch": f"feature/ticket-{ticket_id}",
        "last_seen_comment_id": None,
        "status": TicketStatus.bootstrapping,
        "metadata_comment_id": None,
    }
    defaults.update(overrides)
    return TicketState(**defaults)


def _legacy_document(
    *,
    tickets: list[dict[str, Any]] | None = None,
    sessions: dict[str, dict[str, Any]] | None = None,
    provisioned_label_name: str | None = None,
) -> dict[str, Any]:
    return {
        "tickets": tickets if tickets is not None else [],
        "sessions": sessions if sessions is not None else {},
        "provisioned_label_name": provisioned_label_name,
    }


def _write_legacy(path: Path, document: dict[str, Any]) -> str:
    text = json.dumps(document)
    path.write_text(text)
    return text


# ---------------------------------------------------------------------------
# StateManager
# ---------------------------------------------------------------------------


class TestStateManager:
    def test_load_nonexistent_creates_empty_without_creating_the_database(
        self, tmp_path: Path
    ) -> None:
        mgr = StateManager(tmp_path / "state.json")
        store = mgr.load()

        assert store.tickets == []
        assert not database_path(tmp_path).exists()

    def test_save_and_reload(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        mgr = StateManager(path)
        mgr.load()
        mgr.upsert(_make_ticket("1"))
        mgr.save()

        assert database_path(tmp_path).exists()
        assert not path.exists()

        mgr2 = StateManager(path)
        mgr2.load()
        assert len(mgr2.tickets) == 1
        assert mgr2.tickets[0].ticket_id == "1"

    def test_save_after_load_never_writes_the_legacy_file(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        legacy_text = _write_legacy(
            path, _legacy_document(tickets=[_make_ticket("1").model_dump(mode="json")])
        )

        mgr = StateManager(path)
        mgr.load()
        mgr.upsert(_make_ticket("2"))
        mgr.save()

        assert path.read_text() == legacy_text

    def test_upsert_insert_and_update(self, tmp_path: Path) -> None:
        mgr = StateManager(tmp_path / "state.json")
        mgr.load()

        mgr.upsert(_make_ticket("1"))
        assert len(mgr.tickets) == 1

        mgr.upsert(_make_ticket("1", status=TicketStatus.working))
        assert len(mgr.tickets) == 1
        assert mgr.tickets[0].status == TicketStatus.working

    def test_get(self, tmp_path: Path) -> None:
        mgr = StateManager(tmp_path / "state.json")
        mgr.load()
        mgr.upsert(_make_ticket("42"))

        ticket = mgr.get("42")
        assert ticket is not None
        assert ticket.ticket_id == "42"
        assert mgr.get("999") is None

    def test_remove(self, tmp_path: Path) -> None:
        mgr = StateManager(tmp_path / "state.json")
        mgr.load()
        mgr.upsert(_make_ticket("1"))
        assert mgr.remove("1") is True
        assert mgr.remove("1") is False
        assert len(mgr.tickets) == 0

    def test_provisioned_label_survives_restart(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        mgr = StateManager(path)
        mgr.load()
        mgr.set_provisioned_label_name("symphony")

        mgr2 = StateManager(path)
        mgr2.load()
        assert mgr2.provisioned_label_name == "symphony"

    def test_learned_default_survives_restart(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        mgr = StateManager(path)
        mgr.load()
        mgr.set_learned_default(model="anthropic/claude-opus-5-5", agent="opencode")

        mgr2 = StateManager(path)
        mgr2.load()
        assert mgr2.learned_default is not None
        assert mgr2.learned_default.model == "anthropic/claude-opus-5-5"
        assert mgr2.learned_default.agent == "opencode"

    def test_a_later_learned_default_replaces_the_stored_one(
        self, tmp_path: Path
    ) -> None:
        mgr = StateManager(tmp_path / "state.json")
        mgr.load()
        mgr.set_learned_default(model="anthropic/claude-opus-5-5", agent="opencode")
        mgr.set_learned_default(model="openai/gpt-5-mini", agent="opencode")

        assert mgr.learned_default is not None
        assert mgr.learned_default.model == "openai/gpt-5-mini"

    def test_ticket_order_is_preserved(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        mgr = StateManager(path)
        mgr.load()
        for ticket_id in ("a", "b", "c"):
            mgr.upsert(_make_ticket(ticket_id))
        mgr.save()

        mgr2 = StateManager(path)
        mgr2.load()
        assert [ticket.ticket_id for ticket in mgr2.tickets] == ["a", "b", "c"]


# ---------------------------------------------------------------------------
# Thread safety
# ---------------------------------------------------------------------------


class TestConcurrentWrites:
    def test_no_corruption_under_concurrent_save(self, tmp_path: Path) -> None:
        """Many threads repeatedly upsert+save; final state must be consistent."""
        path = tmp_path / "state.json"
        mgr = StateManager(path)
        mgr.load()
        num_threads = 8
        ready = threading.Barrier(num_threads + 1)  # +1 for main

        def worker(worker_id: int) -> None:
            ready.wait()
            for i in range(25):
                mgr.upsert(_make_ticket(str(worker_id * 100 + i)))
                mgr.save()

        threads = [
            threading.Thread(target=worker, args=(i,)) for i in range(num_threads)
        ]
        for t in threads:
            t.start()
        ready.wait()
        for t in threads:
            t.join()

        mgr2 = StateManager(path)
        store = mgr2.load()
        assert len(store.tickets) > 0
        for ticket in store.tickets:
            assert ticket.ticket_id
            assert ticket.ticket_identifier
            assert ticket.status in TicketStatus


# ---------------------------------------------------------------------------
# SessionRecord / session accessors
# ---------------------------------------------------------------------------


class TestSessionRecord:
    def test_legacy_record_without_agent_defaults_to_none(self) -> None:
        sr = SessionRecord.model_validate(
            {"session_id": "ses-abc", "last_seen_comment_id": "cmt-42"}
        )
        assert sr.agent is None


class TestStateManagerSessions:
    def test_session_survives_save_load(self, tmp_path: Path) -> None:
        mgr = StateManager(tmp_path / "state.json")
        mgr.load()
        mgr.set_session(
            "ticket-1",
            SessionRecord(session_id="ses-abc", last_seen_comment_id="cmt-42"),
        )
        mgr.save()

        mgr2 = StateManager(tmp_path / "state.json")
        mgr2.load()
        retrieved = mgr2.get_session("ticket-1")
        assert retrieved is not None
        assert retrieved.session_id == "ses-abc"
        assert retrieved.last_seen_comment_id == "cmt-42"

    def test_session_independent_of_tickets(self, tmp_path: Path) -> None:
        """Sessions survive ticket removal from tickets list."""
        mgr = StateManager(tmp_path / "state.json")
        mgr.load()
        mgr.set_session("ticket-1", SessionRecord(session_id="ses-abc"))
        # No ticket in tickets list — sessions are independent.
        assert mgr.get("ticket-1") is None
        assert mgr.get_session("ticket-1") is not None

    def test_removed_session_stays_removed_after_save(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        mgr = StateManager(path)
        mgr.load()
        mgr.set_session("ticket-1", SessionRecord(session_id="ses-abc"))
        mgr.remove_session("ticket-1")
        mgr.save()

        mgr2 = StateManager(path)
        mgr2.load()
        assert mgr2.get_session("ticket-1") is None


# ---------------------------------------------------------------------------
# Backward compatibility of the legacy document
# ---------------------------------------------------------------------------


class TestBackwardCompat:
    def test_old_state_json_without_new_fields_loads(self, tmp_path: Path) -> None:
        """A state.json missing later fields must load with their defaults."""
        old_state: dict[str, Any] = {
            "tickets": [
                {
                    "ticket_id": "42",
                    "ticket_identifier": "TEAM-42",
                    "project_id": None,
                    "repo_url": "https://github.com/org/repo-42.git",
                    "session_id": None,
                    "workspace_path": "/tmp/ws/42",
                    "branch": "feature/ticket-42",
                    "last_seen_comment_id": None,
                    "status": "bootstrapping",
                    "metadata_comment_id": None,
                }
            ]
        }
        path = tmp_path / "state.json"
        _write_legacy(path, old_state)

        mgr = StateManager(path)
        store = mgr.load()
        assert len(store.tickets) == 1
        assert store.provisioned_label_name is None
        assert store.tickets[0].agent is None
        assert store.tickets[0].attachment_count == 0

    def test_legacy_state_json_without_sessions_loads(self, tmp_path: Path) -> None:
        """A state.json without the 'sessions' key loads with sessions={}."""
        path = tmp_path / "state.json"
        _write_legacy(path, {"tickets": []})

        mgr = StateManager(path)
        store = mgr.load()
        assert store.sessions == {}
        assert store.tickets == []


# ---------------------------------------------------------------------------
# Legacy import
# ---------------------------------------------------------------------------


class TestLegacyImport:
    def test_factory_returns_the_state_json_marker(self, tmp_path: Path) -> None:
        imported = legacy_state_import(tmp_path / "state.json")

        assert isinstance(imported, LegacyImport)
        assert imported.name == LEGACY_STATE_IMPORT_NAME == "state.json"

    def test_standalone_load_imports_everything_and_leaves_the_file_alone(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "state.json"
        legacy_text = _write_legacy(
            path,
            _legacy_document(
                tickets=[
                    _make_ticket(
                        "1", session_id="ses-1", status=TicketStatus.needs_input
                    ).model_dump(mode="json")
                ],
                sessions={
                    "1": {
                        "session_id": "ses-1",
                        "agent": "claude",
                        "workspace_path": "/tmp/ws/1/repo",
                    }
                },
                provisioned_label_name="symphony",
            ),
        )

        mgr = StateManager(path)
        store = mgr.load()

        assert path.read_text() == legacy_text
        assert [ticket.ticket_id for ticket in store.tickets] == ["1"]
        assert store.tickets[0].session_id == "ses-1"
        assert store.tickets[0].status == TicketStatus.needs_input
        session = store.sessions["1"]
        assert session.agent == "claude"
        assert session.workspace_path == "/tmp/ws/1/repo"
        assert store.provisioned_label_name == "symphony"

    def test_a_second_load_does_not_reimport_changed_legacy_data(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "state.json"
        _write_legacy(
            path,
            _legacy_document(
                tickets=[_make_ticket("1").model_dump(mode="json")],
            ),
        )

        StateManager(path).load()
        _write_legacy(
            path,
            _legacy_document(
                tickets=[
                    _make_ticket("1").model_dump(mode="json"),
                    _make_ticket("2").model_dump(mode="json"),
                ]
            ),
        )

        store = StateManager(path).load()
        assert [ticket.ticket_id for ticket in store.tickets] == ["1"]

    def test_standalone_import_shares_its_marker_with_the_joint_import(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "state.json"
        _write_legacy(
            path,
            _legacy_document(tickets=[_make_ticket("1").model_dump(mode="json")]),
        )
        StateManager(path).load()

        database = WorkspaceDatabase(database_path(tmp_path))
        assert database.import_legacy([legacy_state_import(path)]) == ()

    def test_missing_legacy_file_marks_nothing_to_do(self, tmp_path: Path) -> None:
        database = WorkspaceDatabase(database_path(tmp_path))
        imported = database.import_legacy(
            [legacy_state_import(tmp_path / "state.json")]
        )

        assert imported == ("state.json",)
        with database.transaction() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM state_tickets").fetchone()[0]
                == 0
            )

    def test_invalid_json_raises_and_rolls_back(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        path.write_text("{not json")

        with pytest.raises(LegacyImportError):
            StateManager(path).load()

        database = WorkspaceDatabase(database_path(tmp_path))
        with database.transaction() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM legacy_imports").fetchone()[0]
                == 0
            )
            assert (
                connection.execute("SELECT COUNT(*) FROM state_tickets").fetchone()[0]
                == 0
            )

        # Fixing the document lets the next start retry the whole import.
        _write_legacy(
            path,
            _legacy_document(tickets=[_make_ticket("1").model_dump(mode="json")]),
        )
        store = StateManager(path).load()
        assert [ticket.ticket_id for ticket in store.tickets] == ["1"]

    def test_invalid_ticket_record_raises(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        _write_legacy(
            path,
            _legacy_document(tickets=[{"ticket_id": "missing-required-fields"}]),
        )

        with pytest.raises(LegacyImportError):
            StateManager(path).load()

    def test_a_non_regular_state_path_rolls_back_and_retries(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "state.json"
        path.mkdir()

        with pytest.raises(LegacyImportError):
            StateManager(path).load()

        path.rmdir()
        _write_legacy(
            path,
            _legacy_document(tickets=[_make_ticket("1").model_dump(mode="json")]),
        )
        store = StateManager(path).load()
        assert [ticket.ticket_id for ticket in store.tickets] == ["1"]

    def test_a_dangling_state_symlink_is_not_absent(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        path.symlink_to(tmp_path / "missing")

        with pytest.raises(LegacyImportError):
            StateManager(path).load()

        _write_legacy(
            path,
            _legacy_document(tickets=[_make_ticket("1").model_dump(mode="json")]),
        )
        store = StateManager(path).load()
        assert [ticket.ticket_id for ticket in store.tickets] == ["1"]


# ---------------------------------------------------------------------------
# Shared database
# ---------------------------------------------------------------------------


class TestSharedDatabase:
    def test_a_shared_database_is_not_imported_by_the_manager(
        self, tmp_path: Path
    ) -> None:
        """Startup owns the joint import; a shared manager must not commit first."""
        path = tmp_path / "state.json"
        _write_legacy(
            path,
            _legacy_document(tickets=[_make_ticket("1").model_dump(mode="json")]),
        )
        database = WorkspaceDatabase(database_path(tmp_path))

        store = StateManager(path, database=database).load()

        assert store.tickets == []
        assert not database.path.exists()

    def test_a_shared_database_is_imported_by_the_joint_import(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "state.json"
        _write_legacy(
            path,
            _legacy_document(
                tickets=[_make_ticket("1").model_dump(mode="json")],
                sessions={"1": {"session_id": "ses-1"}},
            ),
        )
        database = WorkspaceDatabase(database_path(tmp_path))
        database.import_legacy([legacy_state_import(path)])

        store = StateManager(path, database=database).load()

        assert [ticket.ticket_id for ticket in store.tickets] == ["1"]
        assert store.sessions["1"].session_id == "ses-1"

    def test_managers_sharing_a_database_see_each_others_saves(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "state.json"
        database = WorkspaceDatabase(database_path(tmp_path))
        database.import_legacy([legacy_state_import(path)])

        first = StateManager(path, database=database)
        first.load()
        first.upsert(_make_ticket("1"))
        first.set_session("1", SessionRecord(session_id="ses-1"))
        first.save()

        second = StateManager(path, database=database)
        second.load()
        assert second.get("1") is not None
        assert second.get_session("1") is not None
