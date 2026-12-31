"""Tests for the built-in local tracker backend and its on-disk store."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from symphony_linear.attachments import (
    extract_attachment_refs,
    process_attachments,
)
from symphony_linear.db import (
    LegacyImportError,
    WorkspaceDatabase,
    database_path,
)
from symphony_linear.local_tracker import (
    REPLY_FIELDS_CONVERSION_NAME,
    STATE_DONE,
    STATE_DRAFT,
    STATE_IN_PROGRESS,
    STATE_NEEDS_INPUT,
    STATE_PARKED,
    STATE_QA,
    LocalFile,
    LocalTicket,
    LocalTicketStore,
    ProjectConflictError,
    LocalTracker,
    QuestionAnswer,
    QueuedReplyError,
    ReplyAnswers,
    ReplyNote,
    ReplyNotes,
    SearchSegment,
    image_content_type,
    legacy_import,
    markdown_link_text,
    project_selection_error,
    reply_fields_conversion,
    stored_file_name,
)
from symphony_linear.presence import ACTIVE_WINDOW_SECONDS, TicketPresence
from symphony_linear.tracker import (
    AttachmentDownloadError,
    ReplyFiles,
    ReplyMetadata,
    TrackerError,
    TrackerNotFoundError,
    TransitionTarget,
    TurnEnd,
    is_bot_comment,
    model_for_issue,
)
from symphony_linear.webpush import WebPushStore


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def tracker(tmp_path: Path) -> LocalTracker:
    return LocalTracker(tmp_path)


@pytest.fixture
def store(tracker: LocalTracker) -> LocalTicketStore:
    return tracker.store


def _new_triggered(tracker: LocalTracker, description: str = "work") -> str:
    """Create a draft and move it to In Progress, returning its id."""
    ticket = tracker.store.create_draft(description=description)
    tracker.store.set_state(ticket.id, STATE_IN_PROGRESS)
    return ticket.id


def _ticket_repo_url(store: LocalTicketStore, ticket: LocalTicket) -> str:
    """The repository URL a ticket stands for now, through its project."""
    if ticket.project_id is not None:
        project = store.get_project(ticket.project_id)
        assert project is not None
        return project.url
    return ticket.new_project_url


# ---------------------------------------------------------------------------
# Protocol conformance and issue conversion
# ---------------------------------------------------------------------------


class TestProtocolConformance:
    def test_triggered_states_are_listed(self, tracker: LocalTracker) -> None:
        store = tracker.store
        ids = [
            store.create_draft(description=description).id
            for description in ("one", "two")
        ]
        store.set_state(ids[0], STATE_IN_PROGRESS)
        store.set_state(ids[1], STATE_NEEDS_INPUT)

        triggered = tracker.list_triggered_issues()

        assert [issue.id for issue in triggered] == ids
        assert all(tracker.is_still_triggered(issue) for issue in triggered)
        assert all(
            issue.state in {STATE_IN_PROGRESS, STATE_NEEDS_INPUT} for issue in triggered
        )

    def test_get_issue_carries_ticket_fields(self, tracker: LocalTracker) -> None:
        store = tracker.store
        ticket = store.create_draft(
            title="A title",
            description="A **body**",
            repo="https://github.com/acme/widgets.git",
        )
        store.set_state(ticket.id, STATE_IN_PROGRESS)

        issue = tracker.get_issue(ticket.id)

        assert issue.id == ticket.id
        assert issue.identifier == ticket.id
        assert issue.title == "A title"
        assert issue.description == "A **body**"
        assert issue.state == STATE_IN_PROGRESS
        assert issue.comments == []

    def test_get_issue_unknown_raises(self, tracker: LocalTracker) -> None:
        with pytest.raises(TrackerNotFoundError):
            tracker.get_issue("SYM-404")

    def test_model_becomes_label_and_resolves(self, tracker: LocalTracker) -> None:
        store = tracker.store
        ticket = store.create_draft(description="x", model="Strong")
        store.set_state(ticket.id, STATE_IN_PROGRESS)

        issue = tracker.get_issue(ticket.id)

        assert issue.labels == ["Model: Strong"]
        assert (
            model_for_issue(issue, {"strong": "anthropic/claude-opus-5"})
            == "anthropic/claude-opus-5"
        )


# ---------------------------------------------------------------------------
# Persistence and id allocation
# ---------------------------------------------------------------------------


class TestPersistence:
    def test_reload_from_disk(self, tmp_path: Path) -> None:
        tracker = LocalTracker(tmp_path)
        ticket = tracker.store.create_draft(
            title="Persisted",
            description="Body",
            repo="owner/name",
            model="Strong",
        )
        tracker.store.add_human_comment(ticket.id, "a human reply")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)

        reloaded = LocalTracker(tmp_path)
        restored = reloaded.store.get(ticket.id)

        assert restored is not None
        assert restored.title == "Persisted"
        assert restored.description == "Body"
        assert _ticket_repo_url(reloaded.store, restored) == "owner/name"
        assert restored.model == "Strong"
        assert restored.state == STATE_NEEDS_INPUT
        assert [c.body for c in restored.comments] == ["a human reply"]

        issue = reloaded.get_issue(ticket.id)
        assert issue.title == "Persisted"
        assert issue.state == STATE_NEEDS_INPUT

    def test_ids_are_never_reused_after_draft_deletion(self, tmp_path: Path) -> None:
        tracker = LocalTracker(tmp_path)
        first = tracker.store.create_draft(description="first")
        assert first.id == "SYM-1"

        tracker.store.delete_draft(first.id)
        second = tracker.store.create_draft(description="second")
        assert second.id == "SYM-2"

        reloaded = LocalTracker(tmp_path)
        third = reloaded.store.create_draft(description="third")
        assert third.id == "SYM-3"

    def test_counter_survives_a_lost_counter_row(self, tmp_path: Path) -> None:
        """If the counter row disappears, existing ids still can't be reused."""
        tracker = LocalTracker(tmp_path)
        tracker.store.create_draft(description="first")
        with WorkspaceDatabase(database_path(tmp_path)).transaction() as connection:
            connection.execute("DELETE FROM local_counter")

        reloaded = LocalTracker(tmp_path)
        second = reloaded.store.create_draft(description="second")

        assert second.id == "SYM-2"

    def test_a_stale_counter_cannot_hand_out_an_existing_id(
        self, tmp_path: Path
    ) -> None:
        tracker = LocalTracker(tmp_path)
        first = tracker.store.create_draft(description="first")
        with WorkspaceDatabase(database_path(tmp_path)).transaction() as connection:
            connection.execute(
                "UPDATE local_counter SET next_id = 1 WHERE singleton = 1"
            )

        second = tracker.store.create_draft(description="second")

        assert (first.id, second.id) == ("SYM-1", "SYM-2")
        stored = tracker.store.get("SYM-1")
        assert stored is not None and stored.description == "first"

    def test_create_uses_an_insert_so_a_forced_collision_cannot_overwrite(
        self, tmp_path: Path
    ) -> None:
        tracker = LocalTracker(tmp_path)
        first = tracker.store.create_draft(description="first")
        with WorkspaceDatabase(database_path(tmp_path)).transaction() as connection:
            connection.execute(
                "UPDATE local_counter SET next_id = 1 WHERE singleton = 1"
            )
        tracker.store._next_id = 1

        with pytest.raises(sqlite3.IntegrityError):
            tracker.store.create_draft(description="second")

        stored = tracker.store.get(first.id)
        assert stored is not None and stored.description == "first"

    def test_concurrent_creates_get_unique_ids(self, store: LocalTicketStore) -> None:
        ids: list[str] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def worker() -> None:
            try:
                ticket = store.create_draft(description="concurrent")
                with lock:
                    ids.append(ticket.id)
            except BaseException as exc:  # pragma: no cover - reported below
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert errors == []
        assert len(ids) == 20
        assert len(set(ids)) == 20
        assert len(store.list_tickets()) == 20

    def test_a_failed_create_does_not_consume_a_ticket_number(
        self, store: LocalTicketStore
    ) -> None:
        with patch.object(store, "_insert_ticket", side_effect=OSError("disk full")):
            with pytest.raises(OSError):
                store.create_draft(description="doomed")

        ticket = store.create_draft(description="next")

        assert ticket.id == "SYM-1"


# ---------------------------------------------------------------------------
# Legacy JSON import
# ---------------------------------------------------------------------------


def _legacy_ticket_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": "SYM-3",
        "title": "Legacy",
        "description": "Body",
        "repo": "owner/name",
        "state": "Needs Input",
        "created_at": "2026-01-02T03:04:05+00:00",
        "updated_at": "2026-01-02T03:04:05+00:00",
        "state_changed_at": "2026-01-02T03:04:05+00:00",
    }
    payload.update(overrides)
    return payload


class TestLegacyImport:
    def test_the_whole_legacy_store_is_imported_unchanged(self, tmp_path: Path) -> None:
        tickets = tmp_path / "tickets"
        tickets.mkdir()
        payload = _legacy_ticket_payload(
            reply_draft="half typed",
            reply_draft_saved_at="2026-01-02T04:00:00+00:00",
            reply_answers={
                "comment_id": "c1",
                "questions": [
                    {"question_index": 0, "selected": [1], "other_chosen": False}
                ],
            },
            reply_notes={
                "base_comment_id": "c1",
                "notes": [
                    {
                        "id": "n1",
                        "comment_id": "c1",
                        "quote": "quoted",
                        "text": "note",
                        "occurrence": 2,
                    }
                ],
            },
            seen_comment_id="c1",
            accepted_send_tokens=["token"],
            files=[{"name": "abc-chart.png", "original_name": "chart.png", "size": 3}],
            comments=[
                {
                    "id": "c1",
                    "body": "reply",
                    "kind": "final",
                    "summary": "a summary",
                    "idempotency_key": "key",
                    "consumed_composer": True,
                }
            ],
            unknown_from_a_newer_daemon={"kept": True},
        )
        raw = json.dumps(payload)
        (tickets / "SYM-3.json").write_text(raw)
        (tickets / "counter.json").write_text(json.dumps({"next_id": 7}))
        (tickets / "repos.json").write_text(
            json.dumps({"repos": [{"url": "owner/name", "name": "Widgets"}]})
        )

        store = LocalTicketStore(tickets)

        ticket = store.get("SYM-3")
        assert ticket is not None
        assert ticket.title == "Legacy"
        assert ticket.reply_draft == "half typed"
        assert ticket.reply_answers is not None
        assert ticket.reply_answers.questions[0].selected == [1]
        assert ticket.reply_notes is not None
        assert ticket.reply_notes.notes[0].occurrence == 2
        assert ticket.seen_comment_id == "c1"
        assert ticket.accepted_send_tokens == ["token"]
        assert ticket.files[0].name == "abc-chart.png"
        assert ticket.comments[0].summary == "a summary"
        assert ticket.comments[0].idempotency_key == "key"
        assert ticket.comments[0].consumed_composer is True
        assert ticket.model_extra == {"unknown_from_a_newer_daemon": {"kept": True}}
        assert [(entry.url, entry.name) for entry in store.list_repos()] == [
            ("owner/name", "Widgets")
        ]
        assert store.create_draft(description="new").id == "SYM-7"

        # The legacy files are an operator's record, not a fallback: they are
        # left exactly as they were.
        assert (tickets / "SYM-3.json").read_text() == raw
        assert not (tickets / "SYM-7.json").exists()

    def test_unknown_nested_fields_survive_an_edit_without_accepting_new_ones(
        self, tmp_path: Path
    ) -> None:
        tickets = tmp_path / "tickets"
        tickets.mkdir()
        payload = _legacy_ticket_payload(
            id="SYM-6",
            files=[
                {
                    "name": "abc-ticket.png",
                    "original_name": "ticket.png",
                    "size": 3,
                    "future_file": {"at": "ticket"},
                }
            ],
            pending_files=[
                {
                    "name": "abc-pending.txt",
                    "original_name": "pending.txt",
                    "size": 1,
                    "future_file": {"at": "pending"},
                }
            ],
            comments=[
                {
                    "id": "c1",
                    "body": "reply",
                    "kind": "final",
                    "future_comment": {"at": "comment"},
                    "files": [
                        {
                            "name": "abc-comment.txt",
                            "original_name": "comment.txt",
                            "size": 1,
                            "future_file": {"at": "comment"},
                        }
                    ],
                }
            ],
            reply_notes={
                "base_comment_id": "c1",
                "future_notes": {"at": "notes"},
                "notes": [
                    {
                        "id": "n1",
                        "comment_id": "c1",
                        "quote": "quoted",
                        "text": "note",
                        "future_note": {"at": "note"},
                    }
                ],
            },
            reply_answers={
                "comment_id": "c1",
                "future_answers": {"at": "answers"},
                "questions": [
                    {
                        "question_index": 0,
                        "selected": [1],
                        "future_question": {"at": "question"},
                    }
                ],
            },
        )
        (tickets / "SYM-6.json").write_text(json.dumps(payload))
        store = LocalTicketStore(tickets)

        notes = ReplyNotes.model_validate(
            {
                "base_comment_id": "c1",
                "notes": [
                    {
                        "id": "n1",
                        "comment_id": "c1",
                        "quote": "quoted",
                        "text": "edited",
                        "untrusted": "nope",
                    }
                ],
                "untrusted": "nope",
            }
        )
        answers = ReplyAnswers.model_validate(
            {
                "comment_id": "c1",
                "questions": [
                    {
                        "question_index": 0,
                        "selected": [1],
                        "untrusted": "nope",
                    }
                ],
                "untrusted": "nope",
            }
        )
        assert "untrusted" not in notes.model_dump_json()
        assert "untrusted" not in answers.model_dump_json()

        store.set_reply_draft("SYM-6", "edited", answers=answers, notes=notes)

        with WorkspaceDatabase(database_path(tmp_path)).transaction() as connection:
            raw = connection.execute(
                "SELECT payload FROM local_tickets WHERE ticket_id = 'SYM-6'"
            ).fetchone()[0]
        stored = json.loads(raw)
        assert stored["files"][0]["future_file"] == {"at": "ticket"}
        assert stored["pending_files"][0]["future_file"] == {"at": "pending"}
        assert stored["comments"][0]["future_comment"] == {"at": "comment"}
        assert stored["comments"][0]["files"][0]["future_file"] == {"at": "comment"}
        assert stored["reply_notes"]["future_notes"] == {"at": "notes"}
        assert stored["reply_notes"]["notes"][0]["future_note"] == {"at": "note"}
        assert stored["reply_answers"]["future_answers"] == {"at": "answers"}
        assert stored["reply_answers"]["questions"][0]["future_question"] == {
            "at": "question"
        }
        assert "untrusted" not in raw

        sent = store.add_human_comment_once(
            "SYM-6", "sent", token="send-1", consume_composer=True
        )
        assert sent is not None
        with WorkspaceDatabase(database_path(tmp_path)).transaction() as connection:
            raw = connection.execute(
                "SELECT payload FROM local_tickets WHERE ticket_id = 'SYM-6'"
            ).fetchone()[0]
        moved = json.loads(raw)["comments"][-1]["files"]
        assert moved == [
            {
                "name": "abc-pending.txt",
                "original_name": "pending.txt",
                "size": 1,
                "future_file": {"at": "pending"},
            }
        ]

    def test_reply_answer_extras_do_not_follow_a_different_comment(
        self, tmp_path: Path
    ) -> None:
        tickets = tmp_path / "tickets"
        tickets.mkdir()
        (tickets / "SYM-6.json").write_text(
            json.dumps(
                _legacy_ticket_payload(
                    id="SYM-6",
                    comments=[
                        {"id": "c1", "body": "first", "kind": "final"},
                        {"id": "c2", "body": "second", "kind": "final"},
                    ],
                    reply_answers={
                        "comment_id": "c1",
                        "future_answers": {"at": "old answer"},
                        "questions": [
                            {
                                "question_index": 0,
                                "selected": [0],
                                "future_question": {"at": "old question"},
                            }
                        ],
                    },
                )
            )
        )
        store = LocalTicketStore(tickets)
        answers = ReplyAnswers.model_validate(
            {"comment_id": "c2", "questions": [{"question_index": 0, "selected": [1]}]}
        )

        store.set_reply_draft("SYM-6", "", answers=answers)

        with WorkspaceDatabase(database_path(tmp_path)).transaction() as connection:
            raw = connection.execute(
                "SELECT payload FROM local_tickets WHERE ticket_id = 'SYM-6'"
            ).fetchone()[0]
        stored = json.loads(raw)["reply_answers"]
        assert stored["comment_id"] == "c2"
        assert stored["questions"][0]["question_index"] == 0
        assert stored["questions"][0]["selected"] == [1]
        assert "future_answers" not in stored
        assert "future_question" not in stored["questions"][0]

    def test_the_import_runs_once_through_the_shared_database(
        self, tmp_path: Path
    ) -> None:
        tickets = tmp_path / "tickets"
        tickets.mkdir()
        (tickets / "SYM-1.json").write_text(
            json.dumps(_legacy_ticket_payload(id="SYM-1", title="First"))
        )
        database = WorkspaceDatabase(database_path(tmp_path))

        assert database.import_legacy([legacy_import(tickets)]) == ("tickets",)
        store = LocalTicketStore(tickets, database=database)
        first = store.get("SYM-1")
        assert first is not None
        assert first.title == "First"

        (tickets / "SYM-1.json").write_text(
            json.dumps(_legacy_ticket_payload(id="SYM-1", title="Changed"))
        )
        reloaded = LocalTicketStore(tickets, database=database)

        restored = reloaded.get("SYM-1")
        assert restored is not None
        assert restored.title == "First"
        assert database.import_legacy([legacy_import(tickets)]) == ()

    def test_an_invalid_legacy_ticket_raises_and_changes_nothing(
        self, tmp_path: Path
    ) -> None:
        tickets = tmp_path / "tickets"
        tickets.mkdir()
        (tickets / "SYM-1.json").write_text(
            json.dumps(_legacy_ticket_payload(id="SYM-2"))
        )
        database = WorkspaceDatabase(database_path(tmp_path))

        with pytest.raises(LegacyImportError):
            database.import_legacy([legacy_import(tickets)])

        with database.transaction() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM local_tickets").fetchone()[0]
                == 0
            )
            assert (
                connection.execute("SELECT COUNT(*) FROM legacy_imports").fetchone()[0]
                == 0
            )

    def test_a_malformed_counter_raises(self, tmp_path: Path) -> None:
        tickets = tmp_path / "tickets"
        tickets.mkdir()
        (tickets / "counter.json").write_text('{"next_id": 0}')

        with pytest.raises(LegacyImportError):
            LocalTicketStore(tickets)

    def test_a_non_regular_ticket_file_rolls_back_and_retries(
        self, tmp_path: Path
    ) -> None:
        tickets = tmp_path / "tickets"
        tickets.mkdir()
        (tickets / "SYM-1.json").mkdir()
        database = WorkspaceDatabase(database_path(tmp_path))

        with pytest.raises(LegacyImportError):
            database.import_legacy([legacy_import(tickets)])
        with database.transaction() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM legacy_imports").fetchone()[0]
                == 0
            )

        (tickets / "SYM-1.json").rmdir()
        (tickets / "SYM-1.json").write_text(
            json.dumps(_legacy_ticket_payload(id="SYM-1"))
        )
        assert database.import_legacy([legacy_import(tickets)]) == ("tickets",)

    def test_a_fifo_ticket_file_is_refused_before_reading(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tickets = tmp_path / "tickets"
        tickets.mkdir()
        os.mkfifo(tickets / "SYM-1.json")
        read_attempted = False

        def no_read(*_args: object, **_kwargs: object) -> str:
            nonlocal read_attempted
            read_attempted = True
            raise AssertionError("a legacy ticket file was read")

        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_text", no_read)
            with pytest.raises(LegacyImportError):
                WorkspaceDatabase(database_path(tmp_path)).import_legacy(
                    [legacy_import(tickets)]
                )

        assert read_attempted is False

    def test_a_ticket_path_that_is_not_a_directory_rolls_back_and_retries(
        self, tmp_path: Path
    ) -> None:
        tickets = tmp_path / "tickets"
        tickets.write_text("not a directory")
        database = WorkspaceDatabase(database_path(tmp_path))

        with pytest.raises(LegacyImportError):
            database.import_legacy([legacy_import(tickets)])
        with database.transaction() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM legacy_imports").fetchone()[0]
                == 0
            )

        tickets.unlink()
        tickets.mkdir()
        (tickets / "SYM-1.json").write_text(
            json.dumps(_legacy_ticket_payload(id="SYM-1"))
        )
        assert database.import_legacy([legacy_import(tickets)]) == ("tickets",)
        assert LocalTicketStore(tickets, database=database).get("SYM-1") is not None

    def test_a_dangling_ticket_directory_symlink_is_not_absent(
        self, tmp_path: Path
    ) -> None:
        tickets = tmp_path / "tickets"
        tickets.symlink_to(tmp_path / "missing")
        database = WorkspaceDatabase(database_path(tmp_path))

        with pytest.raises(LegacyImportError):
            database.import_legacy([legacy_import(tickets)])

        (tmp_path / "missing").mkdir()
        assert database.import_legacy([legacy_import(tickets)]) == ("tickets",)

    @pytest.mark.parametrize("name", ["counter.json", "repos.json"])
    def test_a_non_regular_counter_or_repos_path_rolls_back(
        self, tmp_path: Path, name: str
    ) -> None:
        tickets = tmp_path / "tickets"
        tickets.mkdir()
        (tickets / name).mkdir()
        database = WorkspaceDatabase(database_path(tmp_path))

        with pytest.raises(LegacyImportError):
            database.import_legacy([legacy_import(tickets)])
        with database.transaction() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM legacy_imports").fetchone()[0]
                == 0
            )

        (tickets / name).rmdir()
        assert database.import_legacy([legacy_import(tickets)]) == ("tickets",)

    def test_a_dangling_counter_symlink_is_not_missing(self, tmp_path: Path) -> None:
        tickets = tmp_path / "tickets"
        tickets.mkdir()
        (tickets / "counter.json").symlink_to(tmp_path / "gone")
        database = WorkspaceDatabase(database_path(tmp_path))

        with pytest.raises(LegacyImportError):
            database.import_legacy([legacy_import(tickets)])

        (tmp_path / "gone").write_text('{"next_id": 4}')
        assert database.import_legacy([legacy_import(tickets)]) == ("tickets",)
        created = LocalTicketStore(tickets, database=database).create_draft(
            description="new"
        )
        assert created.id == "SYM-4"

    def test_an_unreadable_ticket_directory_is_not_treated_as_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tickets = tmp_path / "tickets"
        tickets.mkdir()
        database = WorkspaceDatabase(database_path(tmp_path))

        def denied(_path: object) -> None:
            raise PermissionError("denied")

        with monkeypatch.context() as patch:
            patch.setattr(os, "scandir", denied)
            with pytest.raises(LegacyImportError):
                database.import_legacy([legacy_import(tickets)])

        with database.transaction() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM legacy_imports").fetchone()[0]
                == 0
            )
        assert database.import_legacy([legacy_import(tickets)]) == ("tickets",)


# ---------------------------------------------------------------------------
# One-time reply-field conversion
# ---------------------------------------------------------------------------


class TestReplyFieldsConversion:
    """Stored reply kinds are converted to comment fields exactly once."""

    @staticmethod
    def _write_ticket(tickets: Path, comments: list[dict[str, object]]) -> None:
        tickets.mkdir(exist_ok=True)
        payload = _legacy_ticket_payload(comments=comments)
        (tickets / "SYM-3.json").write_text(json.dumps(payload))

    def test_all_four_kind_forms_become_fields(self, tmp_path: Path) -> None:
        tickets = tmp_path / "tickets"
        self._write_ticket(
            tickets,
            [
                {"id": "c1", "body": "plain", "kind": "final"},
                {"id": "c2", "body": "model", "kind": "final · model: provider/x"},
                {"id": "c3", "body": "count", "kind": "context: 37,074 tokens"},
                {
                    "id": "c4",
                    "body": "both",
                    "kind": "context: 5 tokens · model: provider/y",
                },
                {"id": "c5", "body": "human context: 1 tokens", "kind": None},
                {"id": "c6", "body": "notice", "kind": "error"},
            ],
        )

        store = LocalTicketStore(tickets)

        ticket = store.get("SYM-3")
        assert ticket is not None
        fields = [
            (
                comment.id,
                comment.context_tokens,
                comment.requested_model,
                comment.used_model,
            )
            for comment in ticket.comments
        ]
        assert fields == [
            ("c1", None, None, None),
            ("c2", None, "provider/x", None),
            ("c3", 37_074, None, None),
            ("c4", 5, "provider/y", None),
            # A human comment and a notice never carry reply fields, even when
            # their body or kind happens to look like a final reply.
            ("c5", None, None, None),
            ("c6", None, None, None),
        ]
        # The conversion fills fields only: kind and body are untouched.
        assert [comment.kind for comment in ticket.comments] == [
            "final",
            "final · model: provider/x",
            "context: 37,074 tokens",
            "context: 5 tokens · model: provider/y",
            None,
            "error",
        ]
        assert [comment.body for comment in ticket.comments] == [
            "plain",
            "model",
            "count",
            "both",
            "human context: 1 tokens",
            "notice",
        ]

    def test_the_marker_stops_it_running_again(self, tmp_path: Path) -> None:
        tickets = tmp_path / "tickets"
        self._write_ticket(
            tickets,
            [{"id": "c1", "body": "a", "kind": "context: 5 tokens"}],
        )
        database = WorkspaceDatabase(database_path(tmp_path))

        assert database.import_legacy(
            [legacy_import(tickets), reply_fields_conversion()]
        ) == ("tickets", REPLY_FIELDS_CONVERSION_NAME)

        # A later change to a kind string must not be re-read: the marker is
        # permanent, exactly like a legacy import's.
        with database.transaction() as connection:
            row = connection.execute("SELECT payload FROM local_tickets").fetchone()
            payload = json.loads(row["payload"])
            payload["comments"][0]["kind"] = "context: 9,999 tokens"
            connection.execute(
                "UPDATE local_tickets SET payload = ? WHERE ticket_id = 'SYM-3'",
                (json.dumps(payload),),
            )

        assert database.import_legacy([reply_fields_conversion()]) == ()

        with database.transaction() as connection:
            payload = json.loads(
                connection.execute("SELECT payload FROM local_tickets").fetchone()[
                    "payload"
                ]
            )
        assert payload["comments"][0]["context_tokens"] == 5

    def test_a_malformed_count_rolls_the_whole_import_back(
        self, tmp_path: Path
    ) -> None:
        tickets = tmp_path / "tickets"
        self._write_ticket(
            tickets,
            [{"id": "c1", "body": "a", "kind": "context: many tokens"}],
        )
        database = WorkspaceDatabase(database_path(tmp_path))

        with pytest.raises(LegacyImportError, match=REPLY_FIELDS_CONVERSION_NAME):
            database.import_legacy([legacy_import(tickets), reply_fields_conversion()])

        with database.transaction() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM local_tickets").fetchone()[0]
                == 0
            )
            assert (
                connection.execute("SELECT COUNT(*) FROM legacy_imports").fetchone()[0]
                == 0
            )


# ---------------------------------------------------------------------------
# Managed repository list
# ---------------------------------------------------------------------------


def _write_ticket_file(directory: Path, ticket: LocalTicket) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{ticket.id}.json").write_text(ticket.model_dump_json())


class TestRepos:
    def test_seeded_from_existing_tickets_listed_by_name(self, tmp_path: Path) -> None:
        tickets = tmp_path / "tickets"
        for ticket_id, repo, updated_at in (
            ("SYM-1", "old/repo", "2026-11-19T10:00:00+00:00"),
            (
                "SYM-2",
                "https://example.com/team/new.git",
                "2026-11-21T10:00:00+00:00",
            ),
            ("SYM-3", "old/repo", "2026-11-20T10:00:00+00:00"),
        ):
            _write_ticket_file(
                tickets,
                LocalTicket(id=ticket_id, repo=repo, updated_at=updated_at),
            )

        repos = LocalTracker(tmp_path).store.list_repos()

        assert [(entry.url, entry.name) for entry in repos] == [
            ("old/repo", "old/repo"),
            ("https://example.com/team/new.git", "team/new"),
        ]
        # The migration is one-way: the legacy directory keeps only what it
        # already held, and the seeded list lives in the database.
        assert not (tickets / "repos.json").exists()

    def test_an_empty_list_is_not_reseeded(self, tmp_path: Path) -> None:
        tracker = LocalTracker(tmp_path)
        assert tracker.store.list_repos() == []

        tracker.store.create_draft(description="x", repo="owner/name")
        tracker.store.add_repo("extra/repo", "Extra")

        reloaded = LocalTracker(tmp_path)
        assert [(entry.url, entry.name) for entry in reloaded.store.list_repos()] == [
            ("extra/repo", "Extra")
        ]

    def test_add_strips_the_url_and_derives_an_empty_name(self, tmp_path: Path) -> None:
        store = LocalTracker(tmp_path).store

        entry = store.add_repo("  https://example.com/team/project.git  ")

        assert entry.url == "https://example.com/team/project.git"
        assert entry.name == "team/project"
        assert LocalTracker(tmp_path).store.list_repos()[0].name == "team/project"

    def test_add_with_the_same_url_is_a_no_op(self, tmp_path: Path) -> None:
        store = LocalTracker(tmp_path).store
        first = store.add_repo("owner/name", "First")

        second = store.add_repo(" owner/name ", "Second")

        assert second.url == first.url
        assert second.name == "First"
        assert [entry.url for entry in store.list_repos()] == ["owner/name"]

    def test_add_rejects_an_empty_url(self, store: LocalTicketStore) -> None:
        with pytest.raises(ValueError):
            store.add_repo("   ")

    def test_archive_leaves_tickets_unchanged(self, tmp_path: Path) -> None:
        tracker = LocalTracker(tmp_path)
        project = tracker.store.add_repo("owner/name")
        ticket = tracker.store.create_draft(description="x", repo="owner/name")

        tracker.store.archive_project(project.id)

        assert tracker.store.list_repos() == []
        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert _ticket_repo_url(tracker.store, stored) == "owner/name"

    def test_rename_keeps_the_url_and_leaves_tickets_unchanged(
        self, tmp_path: Path
    ) -> None:
        tracker = LocalTracker(tmp_path)
        project = tracker.store.add_repo("owner/name", "Old")
        ticket = tracker.store.create_draft(description="x", repo="owner/name")

        entry = tracker.store.rename_project(project.id, name="New")

        assert entry.url == "owner/name"
        assert entry.name == "New"
        assert [
            (saved.url, saved.name)
            for saved in LocalTracker(tmp_path).store.list_repos()
        ] == [("owner/name", "New")]
        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert _ticket_repo_url(tracker.store, stored) == "owner/name"

    def test_rename_of_an_unknown_project_raises(self, store: LocalTicketStore) -> None:
        with pytest.raises(TrackerNotFoundError):
            store.rename_project(999, name="New")

    def test_a_refused_start_does_not_add_the_new_repository(
        self, tmp_path: Path
    ) -> None:
        tracker = LocalTracker(tmp_path)
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_IN_PROGRESS)

        with pytest.raises(ValueError):
            tracker.store.start_draft(
                ticket.id,
                title="",
                description="x",
                repo="owner/name",
                repo_name="Widgets",
                model=None,
            )

        assert tracker.store.list_repos() == []

    def test_a_failed_ticket_write_leaves_the_repository_list_untouched(
        self, tmp_path: Path
    ) -> None:
        tracker = LocalTracker(tmp_path)
        ticket = tracker.store.create_draft(description="x")

        with patch.object(tracker.store, "_persist", side_effect=OSError("disk full")):
            with pytest.raises(OSError):
                tracker.store.start_draft(
                    ticket.id,
                    title="",
                    description="x",
                    repo="owner/new",
                    repo_name="Widgets",
                    model=None,
                )

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert stored.state == STATE_DRAFT
        assert tracker.store.list_repos() == []

    def test_a_failed_ticket_create_leaves_the_repository_list_untouched(
        self, tmp_path: Path
    ) -> None:
        tracker = LocalTracker(tmp_path)

        with patch.object(
            tracker.store, "_insert_ticket", side_effect=OSError("disk full")
        ):
            with pytest.raises(OSError):
                tracker.store.create_started_draft(
                    description="x",
                    repo="owner/new",
                    repo_name="Widgets",
                )

        assert tracker.store.list_tickets() == []
        assert tracker.store.list_repos() == []


# ---------------------------------------------------------------------------
# Ticket repo -> project id conversion and project resolution
# ---------------------------------------------------------------------------


class TestProjectIds:
    def test_conversion_keeps_list_entries_active_and_archives_orphans(
        self, tmp_path: Path
    ) -> None:
        database = WorkspaceDatabase(database_path(tmp_path))
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                ("owner/name", "Widgets"),
            )
            connection.execute(
                "INSERT INTO local_tickets (ticket_id, payload) VALUES (?, ?)",
                (
                    "SYM-1",
                    json.dumps(
                        _legacy_ticket_payload(
                            id="SYM-1", repo="owner/name", state="In Progress"
                        )
                    ),
                ),
            )
            connection.execute(
                "INSERT INTO local_tickets (ticket_id, payload) VALUES (?, ?)",
                (
                    "SYM-2",
                    json.dumps(
                        _legacy_ticket_payload(
                            id="SYM-2", repo="orphan/repo", state="In Progress"
                        )
                    ),
                ),
            )
            connection.execute(
                "INSERT INTO local_tickets (ticket_id, payload) VALUES (?, ?)",
                (
                    "SYM-3",
                    json.dumps(
                        _legacy_ticket_payload(id="SYM-3", repo="", no_project=True)
                    ),
                ),
            )

        store = LocalTicketStore(tmp_path / "tickets", database=database)

        active = store.list_projects()
        all_projects = store.list_projects(include_archived=True)
        assert [(entry.url, entry.archived) for entry in active] == [
            ("owner/name", False)
        ]
        assert sorted((entry.url, entry.archived) for entry in all_projects) == [
            ("orphan/repo", True),
            ("owner/name", False),
        ]
        first = store.get("SYM-1")
        second = store.get("SYM-2")
        third = store.get("SYM-3")
        assert first is not None and second is not None and third is not None
        assert first.project_id == active[0].id
        orphan = next(entry for entry in all_projects if entry.url == "orphan/repo")
        assert second.project_id == orphan.id
        assert third.project_id is None and third.no_project is True
        # Every converted ticket's project resolves to its exact former URL.
        with database.transaction() as connection:
            for ticket_id, expected in (
                ("SYM-1", "owner/name"),
                ("SYM-2", "orphan/repo"),
            ):
                payload = json.loads(
                    connection.execute(
                        "SELECT payload FROM local_tickets WHERE ticket_id = ?",
                        (ticket_id,),
                    ).fetchone()[0]
                )
                assert "repo" not in payload
                row = connection.execute(
                    "SELECT url FROM local_projects WHERE id = ?",
                    (payload["project_id"],),
                ).fetchone()
                assert row[0] == expected

    def test_conversion_validates_every_ticket_and_rolls_everything_back(
        self, tmp_path: Path
    ) -> None:
        database = WorkspaceDatabase(database_path(tmp_path))
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                ("owner/name", "Widgets"),
            )
            connection.execute(
                "INSERT INTO local_tickets (ticket_id, payload) VALUES (?, ?)",
                (
                    "SYM-1",
                    json.dumps(
                        _legacy_ticket_payload(
                            id="SYM-1", repo="owner/name", state="In Progress"
                        )
                    ),
                ),
            )
            connection.execute(
                "INSERT INTO local_tickets (ticket_id, payload) VALUES (?, ?)",
                (
                    "SYM-2",
                    json.dumps(
                        _legacy_ticket_payload(
                            id="SYM-2",
                            repo="orphan/repo",
                            no_project=True,
                            state="In Progress",
                        )
                    ),
                ),
            )

        with pytest.raises(LegacyImportError):
            LocalTicketStore(tmp_path / "tickets", database=database)

        with database.transaction() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM legacy_imports").fetchone()[0]
                == 0
            )
            assert [
                tuple(row)
                for row in connection.execute(
                    "SELECT url, archived FROM local_projects ORDER BY id"
                )
            ] == [("owner/name", 0)]
            for ticket_id in ("SYM-1", "SYM-2"):
                payload = json.loads(
                    connection.execute(
                        "SELECT payload FROM local_tickets WHERE ticket_id = ?",
                        (ticket_id,),
                    ).fetchone()[0]
                )
                assert "repo" in payload
                assert "project_id" not in payload

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param(
                _legacy_ticket_payload(id="SYM-3", repo=123),
                id="non-string-repo",
            ),
            pytest.param(
                _legacy_ticket_payload(id="SYM-3", repo="", project_id=999),
                id="unknown-project-id",
            ),
            pytest.param(
                _legacy_ticket_payload(id="SYM-3", repo="other/url", project_id=1),
                id="repo-differs-from-project-id-url",
            ),
        ],
    )
    def test_conversion_rejects_an_invalid_repo_or_project_id(
        self, tmp_path: Path, payload: dict[str, object]
    ) -> None:
        database = WorkspaceDatabase(database_path(tmp_path))
        raw = json.dumps(payload)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                ("owner/name", "Widgets"),
            )
            connection.execute(
                "INSERT INTO local_tickets (ticket_id, payload) VALUES (?, ?)",
                ("SYM-3", raw),
            )

        with pytest.raises(LegacyImportError):
            LocalTicketStore(tmp_path / "tickets", database=database)

        with database.transaction() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM legacy_imports").fetchone()[0]
                == 0
            )
            assert [
                tuple(row)
                for row in connection.execute(
                    "SELECT url, archived FROM local_projects ORDER BY id"
                )
            ] == [("owner/name", 0)]
            stored = connection.execute(
                "SELECT payload FROM local_tickets WHERE ticket_id = 'SYM-3'"
            ).fetchone()[0]
        assert stored == raw

    def test_conversion_accepts_repo_and_project_id_that_agree(
        self, tmp_path: Path
    ) -> None:
        database = WorkspaceDatabase(database_path(tmp_path))
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                ("owner/name", "Widgets"),
            )
            project_id = connection.execute(
                "SELECT id FROM local_projects WHERE url = 'owner/name'"
            ).fetchone()[0]
            connection.execute(
                "INSERT INTO local_tickets (ticket_id, payload) VALUES (?, ?)",
                (
                    "SYM-3",
                    json.dumps(
                        _legacy_ticket_payload(
                            id="SYM-3",
                            repo="owner/name",
                            project_id=project_id,
                            state="In Progress",
                        )
                    ),
                ),
            )

        store = LocalTicketStore(tmp_path / "tickets", database=database)

        ticket = store.get("SYM-3")
        assert ticket is not None and ticket.project_id == project_id
        with database.transaction() as connection:
            payload = json.loads(
                connection.execute(
                    "SELECT payload FROM local_tickets WHERE ticket_id = 'SYM-3'"
                ).fetchone()[0]
            )
        assert "repo" not in payload
        assert payload["project_id"] == project_id

    def test_conversion_matches_and_stores_the_original_repo_string(
        self, tmp_path: Path
    ) -> None:
        database = WorkspaceDatabase(database_path(tmp_path))
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                (" owner/name ", "Widgets"),
            )
            connection.execute(
                "INSERT INTO local_tickets (ticket_id, payload) VALUES (?, ?)",
                (
                    "SYM-1",
                    json.dumps(
                        _legacy_ticket_payload(
                            id="SYM-1", repo=" owner/name ", state="In Progress"
                        )
                    ),
                ),
            )
            connection.execute(
                "INSERT INTO local_tickets (ticket_id, payload) VALUES (?, ?)",
                (
                    "SYM-2",
                    json.dumps(
                        _legacy_ticket_payload(
                            id="SYM-2", repo="orphan/repo ", state="In Progress"
                        )
                    ),
                ),
            )
            connection.execute(
                "INSERT INTO local_tickets (ticket_id, payload) VALUES (?, ?)",
                (
                    "SYM-3",
                    json.dumps(
                        _legacy_ticket_payload(
                            id="SYM-3", repo="   ", state="In Progress"
                        )
                    ),
                ),
            )

        store = LocalTicketStore(tmp_path / "tickets", database=database)

        projects = store.list_projects(include_archived=True)
        assert sorted((entry.url, entry.archived) for entry in projects) == [
            (" owner/name ", False),
            ("orphan/repo ", True),
        ]
        matched = next(entry for entry in projects if entry.url == " owner/name ")
        orphan = next(entry for entry in projects if entry.url == "orphan/repo ")
        first = store.get("SYM-1")
        second = store.get("SYM-2")
        third = store.get("SYM-3")
        assert first is not None and first.project_id == matched.id
        assert second is not None and second.project_id == orphan.id
        assert third is not None and third.project_id is None

    def test_a_restart_does_not_convert_again(self, tmp_path: Path) -> None:
        tickets = tmp_path / "tickets"
        tickets.mkdir()
        (tickets / "SYM-1.json").write_text(
            json.dumps(_legacy_ticket_payload(id="SYM-1", repo="owner/name"))
        )
        (tickets / "repos.json").write_text(
            json.dumps({"repos": [{"url": "owner/name", "name": "Widgets"}]})
        )
        store = LocalTicketStore(tickets)
        project = store.list_projects()[0]

        with WorkspaceDatabase(database_path(tmp_path)).transaction() as connection:
            connection.execute(
                "INSERT INTO local_tickets (ticket_id, payload) VALUES (?, ?)",
                (
                    "SYM-2",
                    json.dumps(
                        _legacy_ticket_payload(
                            id="SYM-2", repo="later/orphan", state="In Progress"
                        )
                    ),
                ),
            )

        reloaded = LocalTicketStore(tickets)

        later = reloaded.get("SYM-2")
        assert later is not None and later.project_id is None
        assert [
            (entry.url, entry.archived)
            for entry in reloaded.list_projects(include_archived=True)
        ] == [("owner/name", False)]
        assert reloaded.get_project(project.id) == project
        with WorkspaceDatabase(database_path(tmp_path)).transaction() as connection:
            payload = json.loads(
                connection.execute(
                    "SELECT payload FROM local_tickets WHERE ticket_id = 'SYM-2'"
                ).fetchone()[0]
            )
        assert payload["repo"] == "later/orphan"

    def test_a_fresh_workspace_imports_a_legacy_repo_as_a_project(
        self, tmp_path: Path
    ) -> None:
        tickets = tmp_path / "tickets"
        tickets.mkdir()
        (tickets / "SYM-3.json").write_text(
            json.dumps(_legacy_ticket_payload(repo="owner/name"))
        )
        (tickets / "repos.json").write_text(
            json.dumps({"repos": [{"url": "owner/name", "name": "Widgets"}]})
        )

        store = LocalTicketStore(tickets)

        project = store.list_projects()[0]
        ticket = store.get("SYM-3")
        assert ticket is not None
        assert ticket.project_id == project.id
        assert (project.url, project.name, project.archived) == (
            "owner/name",
            "Widgets",
            False,
        )

    def test_a_fresh_workspace_archives_a_ticket_url_missing_from_repos(
        self, tmp_path: Path
    ) -> None:
        tickets = tmp_path / "tickets"
        tickets.mkdir()
        (tickets / "SYM-3.json").write_text(
            json.dumps(_legacy_ticket_payload(repo="orphan/repo"))
        )
        (tickets / "repos.json").write_text(json.dumps({"repos": []}))

        store = LocalTicketStore(tickets)

        archived = store.list_projects(include_archived=True)
        assert [(entry.url, entry.archived) for entry in archived] == [
            ("orphan/repo", True)
        ]
        ticket = store.get("SYM-3")
        assert ticket is not None and ticket.project_id == archived[0].id

    def test_resolve_matches_canonical_forms_to_one_project(
        self, tmp_path: Path
    ) -> None:
        store = LocalTracker(tmp_path).store

        first = store.resolve_project("owner/name", "Widgets")
        for url in (
            "git@github.com:owner/name.git",
            "https://github.com/owner/name",
            "https://github.com/owner/name.git",
            "ssh://git@github.com/owner/name.git",
        ):
            assert store.resolve_project(url).id == first.id
        assert [
            (entry.id, entry.url, entry.name) for entry in store.list_projects()
        ] == [(first.id, "owner/name", "Widgets")]

    def test_canonical_key_keeps_ports_and_non_github_path_case(
        self, tmp_path: Path
    ) -> None:
        store = LocalTracker(tmp_path).store

        port_22 = store.resolve_project("ssh://git@example.com:22/Team/Repo")
        port_2222 = store.resolve_project("ssh://git@example.com:2222/Team/Repo")
        assert port_22.id != port_2222.id

        lowercase = store.resolve_project("https://example.com/team/repo")
        uppercase = store.resolve_project("https://EXAMPLE.com/Team/Repo")
        assert uppercase.id != lowercase.id
        # The host is lowercased, so the same URL in another case finds it.
        assert store.resolve_project("https://example.com/team/repo").id == lowercase.id

        github = store.resolve_project("https://github.com/Owner/Name")
        assert store.resolve_project("owner/name").id == github.id

    def test_saving_a_draft_url_for_an_archived_project_keeps_it_pending(
        self, tmp_path: Path
    ) -> None:
        store = LocalTracker(tmp_path).store
        project = store.resolve_project("owner/name", "Widgets")
        store.archive_project(project.id)

        created = store.create_draft(description="x", repo="owner/name")
        assert created.project_id is None
        assert created.new_project_url == "owner/name"

        draft = store.create_draft(description="y")
        updated = store.update_draft(
            draft.id, title="", description="y", repo="owner/name", model=None
        )
        assert updated.project_id is None
        assert updated.new_project_url == "owner/name"
        assert store.list_projects() == []

        started = store.start_draft_stored(created.id)
        assert started.project_id == project.id
        restored = store.get_project(project.id)
        assert restored is not None and restored.archived is False
        assert [entry.id for entry in store.list_projects()] == [project.id]

    def test_resolve_creates_with_a_short_name_and_restores_an_archived_project(
        self, tmp_path: Path
    ) -> None:
        store = LocalTracker(tmp_path).store
        created = store.resolve_project("https://example.com/team/project.git")
        assert (created.name, created.archived) == ("team/project", False)

        archived = store.archive_project(created.id)
        assert archived.archived is True
        assert store.get_project(created.id) == archived
        assert store.list_projects() == []
        assert store.list_projects(include_archived=True) == [archived]

        restored = store.resolve_project("https://example.com/team/project")
        assert restored.id == created.id
        assert restored.archived is False
        assert store.list_projects() == [restored]

    def test_archive_and_restore_by_id(self, tmp_path: Path) -> None:
        store = LocalTracker(tmp_path).store
        project = store.resolve_project("owner/name")

        archived = store.archive_project(project.id)
        assert archived.id == project.id and archived.archived is True
        restored = store.restore_project(project.id)
        assert restored.archived is False
        with pytest.raises(TrackerNotFoundError):
            store.archive_project(999)

    def test_a_renamed_or_edited_project_url_is_what_repo_url_for_reads(
        self, tracker: LocalTracker
    ) -> None:
        project = tracker.store.resolve_project("owner/old")
        ticket = tracker.store.create_draft(description="x", project_id=project.id)
        tracker.store.set_state(ticket.id, STATE_IN_PROGRESS)
        assert (
            tracker.repo_url_for(tracker.get_issue(ticket.id))
            == "git@github.com:owner/old.git"
        )


class TestProjectSecrets:
    def test_legacy_files_import_for_active_archived_and_missing_projects(
        self, tmp_path: Path
    ) -> None:
        tickets = tmp_path / "tickets"
        tickets.mkdir()
        (tickets / "SYM-1.json").write_text(
            json.dumps(
                _legacy_ticket_payload(
                    id="SYM-1", repo="owner/name", state="In Progress"
                )
            )
        )
        (tickets / "SYM-2.json").write_text(
            json.dumps(
                _legacy_ticket_payload(
                    id="SYM-2", repo="orphan/repo", state="In Progress"
                )
            )
        )
        (tickets / "repos.json").write_text(
            json.dumps(
                {
                    "repos": [
                        {"url": "owner/name", "name": "Widgets"},
                        {
                            "url": "https://example.com/team/no-file.git",
                            "name": "No file",
                        },
                    ]
                }
            )
        )
        active_file = tmp_path / "secrets" / "github.com" / "owner" / "name.env"
        active_file.parent.mkdir(parents=True)
        original = (
            "# a comment\n\nTOKEN=old\n  export OTHER='keep me'\nQUOTED=\"it's\"\n"
        )
        active_file.write_text(original)
        orphan_file = tmp_path / "secrets" / "github.com" / "orphan" / "repo.env"
        orphan_file.parent.mkdir(parents=True)
        orphan_file.write_text("ORPHAN='yes'\n")

        store = LocalTicketStore(tickets)

        projects = {
            entry.url: entry for entry in store.list_projects(include_archived=True)
        }
        assert store.project_secrets(projects["owner/name"].id) == {
            "TOKEN": "old",
            "OTHER": "keep me",
            "QUOTED": "it's",
        }
        assert projects["orphan/repo"].archived is True
        assert store.project_secrets(projects["orphan/repo"].id) == {"ORPHAN": "yes"}
        assert (
            store.project_secrets(projects["https://example.com/team/no-file.git"].id)
            == {}
        )
        assert active_file.read_text() == original
        with WorkspaceDatabase(database_path(tmp_path)).transaction() as connection:
            markers = {
                row[0] for row in connection.execute("SELECT name FROM legacy_imports")
            }
        assert "project_secrets" in markers

        # Restart never reimports a changed legacy file.
        active_file.write_text("TOKEN='changed'\n")
        reloaded = LocalTicketStore(tickets)
        assert reloaded.project_secrets(projects["owner/name"].id)["TOKEN"] == "old"
        assert active_file.read_text() == "TOKEN='changed'\n"

    def test_import_reads_the_configured_secrets_directory(
        self, tmp_path: Path
    ) -> None:
        tickets = tmp_path / "tickets"
        tickets.mkdir()
        (tickets / "SYM-1.json").write_text(
            json.dumps(
                _legacy_ticket_payload(
                    id="SYM-1", repo="owner/name", state="In Progress"
                )
            )
        )
        (tickets / "repos.json").write_text(
            json.dumps({"repos": [{"url": "owner/name", "name": "Widgets"}]})
        )
        custom = tmp_path / "elsewhere"
        (custom / "github.com" / "owner" / "name.env").parent.mkdir(parents=True)
        (custom / "github.com" / "owner" / "name.env").write_text("KEY='custom'\n")

        store = LocalTicketStore(tickets, secrets_dir=str(custom))

        project = store.list_projects()[0]
        assert store.project_secrets(project.id) == {"KEY": "custom"}
        assert not (tmp_path / "secrets").exists()

    @pytest.mark.parametrize(
        "invalid",
        [b"$(secret-command)", b"secret\x00value", b"secret\rvalue", b"secret\xff"],
    )
    def test_ambiguous_syntax_rolls_back_atomically_without_exposing_values(
        self, tmp_path: Path, invalid: bytes
    ) -> None:
        database = WorkspaceDatabase(database_path(tmp_path))
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                ("https://example.com/acme/good.git", "Good"),
            )
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                ("https://example.com/acme/bad.git", "Bad"),
            )
        good_file = tmp_path / "secrets" / "example.com" / "acme" / "good.env"
        bad_file = tmp_path / "secrets" / "example.com" / "acme" / "bad.env"
        good_file.parent.mkdir(parents=True)
        good_file.write_text("GOOD='value'\n")
        original = b"# comment\nOK=a\xe2\x80\xa8b\nBAD=" + invalid + b"\n"
        bad_file.write_bytes(original)

        with pytest.raises(LegacyImportError) as caught:
            LocalTicketStore(
                tmp_path / "tickets",
                database=database,
                secrets_dir=str(tmp_path / "secrets"),
            )

        assert "secret" not in str(caught.value).replace("project_secrets", "")
        assert "project 2" in str(caught.value)
        assert "line 3" in str(caught.value)
        with database.transaction() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM legacy_imports").fetchone()[0]
                == 0
            )
            rows = [
                tuple(row)
                for row in connection.execute(
                    "SELECT secrets FROM local_projects ORDER BY id"
                )
            ]
        assert rows == [("{}",), ("{}",)]
        assert good_file.read_text() == "GOOD='value'\n"
        assert bad_file.read_bytes() == original

    @pytest.mark.parametrize("kind", ["directory", "fifo", "symlink", "escape"])
    def test_an_existing_non_regular_legacy_path_rolls_back_and_can_retry(
        self, tmp_path: Path, kind: str
    ) -> None:
        database = WorkspaceDatabase(database_path(tmp_path))
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                ("https://example.com/acme/good.git", "Good"),
            )
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                ("https://example.com/acme/bad.git", "Bad"),
            )
        good_file = tmp_path / "secrets" / "example.com" / "acme" / "good.env"
        bad_path = tmp_path / "secrets" / "example.com" / "acme" / "bad.env"
        good_file.parent.mkdir(parents=True)
        good_file.write_text("GOOD='value'\n")
        if kind == "directory":
            bad_path.mkdir()
        elif kind == "fifo":
            os.mkfifo(bad_path)
        elif kind == "symlink":
            bad_path.symlink_to(good_file)
        else:
            target = tmp_path / "elsewhere.env"
            target.write_text("KEY='value'\n")
            bad_path.symlink_to(target)

        with pytest.raises(LegacyImportError):
            LocalTicketStore(
                tmp_path / "tickets",
                database=database,
                secrets_dir=str(tmp_path / "secrets"),
            )

        with database.transaction() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM legacy_imports").fetchone()[0]
                == 0
            )
            rows = [
                tuple(row)
                for row in connection.execute(
                    "SELECT secrets FROM local_projects ORDER BY id"
                )
            ]
        assert rows == [("{}",), ("{}",)]
        assert good_file.read_text() == "GOOD='value'\n"

        if kind == "directory":
            bad_path.rmdir()
        else:
            bad_path.unlink()
        retried = LocalTicketStore(
            tmp_path / "tickets",
            database=database,
            secrets_dir=str(tmp_path / "secrets"),
        )
        projects = {entry.url: entry for entry in retried.list_projects()}
        assert retried.project_secrets(
            projects["https://example.com/acme/good.git"].id
        ) == {"GOOD": "value"}
        assert (
            retried.project_secrets(projects["https://example.com/acme/bad.git"].id)
            == {}
        )

    def test_dangling_parent_aborts_import_until_repaired(self, tmp_path: Path) -> None:
        database = WorkspaceDatabase(database_path(tmp_path))
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                ("https://example.com/team/subgroup/repo.git", "Repo"),
            )
        host = tmp_path / "secrets" / "example.com"
        host.mkdir(parents=True)
        target = host / "shared"
        (host / "team").symlink_to(target)

        with pytest.raises(LegacyImportError):
            LocalTicketStore(tmp_path / "tickets", database=database)
        with database.transaction() as connection:
            assert (
                connection.execute("SELECT name FROM legacy_imports").fetchall() == []
            )

        source = target / "subgroup" / "repo.env"
        source.parent.mkdir(parents=True)
        source.write_text("TOKEN=restored\n")
        store = LocalTicketStore(tmp_path / "tickets", database=database)
        (project,) = store.list_projects()
        assert store.project_secrets(project.id) == {"TOKEN": "restored"}

    def test_a_containment_reject_rolls_back_and_can_retry_safely(
        self, tmp_path: Path
    ) -> None:
        database = WorkspaceDatabase(database_path(tmp_path))
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                ("https://example.com/acme/good.git", "Good"),
            )
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                ("git@github.com:../evil/x.git", "Evil"),
            )
        good_file = tmp_path / "secrets" / "example.com" / "acme" / "good.env"
        good_file.parent.mkdir(parents=True)
        good_file.write_text("GOOD='value'\n")

        with pytest.raises(LegacyImportError):
            LocalTicketStore(
                tmp_path / "tickets",
                database=database,
                secrets_dir=str(tmp_path / "secrets"),
            )
        with database.transaction() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM legacy_imports").fetchone()[0]
                == 0
            )
            rows = [
                tuple(row)
                for row in connection.execute(
                    "SELECT secrets FROM local_projects ORDER BY id"
                )
            ]
            connection.execute(
                "UPDATE local_projects SET url = ? WHERE id = 2",
                ("https://example.com/acme/other.git",),
            )
        assert rows == [("{}",), ("{}",)]

        retried = LocalTicketStore(
            tmp_path / "tickets",
            database=database,
            secrets_dir=str(tmp_path / "secrets"),
        )
        projects = {entry.url: entry for entry in retried.list_projects()}
        assert retried.project_secrets(
            projects["https://example.com/acme/good.git"].id
        ) == {"GOOD": "value"}
        assert (
            retried.project_secrets(projects["https://example.com/acme/other.git"].id)
            == {}
        )

    def test_project_secrets_survive_edits_and_are_isolated(
        self, tmp_path: Path
    ) -> None:
        store = LocalTracker(tmp_path).store
        first = store.resolve_project("acme/first", "First")
        second = store.resolve_project("acme/second", "Second")
        store.set_project_secret(first.id, "TOKEN", "one")

        store.rename_project(first.id, name="Renamed", new_url="acme/moved")
        store.archive_project(first.id)
        store.restore_project(first.id)
        store.resolve_project("acme/moved")
        store.set_project_secret(second.id, "OTHER", "two")

        assert store.project_secrets(first.id) == {"TOKEN": "one"}
        assert store.project_secrets(second.id) == {"OTHER": "two"}
        reloaded = LocalTracker(tmp_path).store
        assert reloaded.project_secrets(first.id) == {"TOKEN": "one"}
        assert reloaded.project_secrets(second.id) == {"OTHER": "two"}
        with WorkspaceDatabase(database_path(tmp_path)).transaction() as connection:
            stored = [
                row[0]
                for row in connection.execute(
                    "SELECT secrets FROM local_projects ORDER BY id"
                )
            ]
        assert json.loads(stored[0]) == {"TOKEN": "one"}
        assert json.loads(stored[1]) == {"OTHER": "two"}

    def test_shared_legacy_secrets_paths_copy_independently(
        self, tmp_path: Path
    ) -> None:
        database = WorkspaceDatabase(database_path(tmp_path))
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                ("ssh://git@example.com:22/team/repo", "First"),
            )
            connection.execute(
                "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                ("ssh://git@example.com:2222/team/repo", "Second"),
            )
            ids = [
                int(row[0])
                for row in connection.execute(
                    "SELECT id FROM local_projects ORDER BY id"
                )
            ]
        shared = tmp_path / "secrets" / "example.com" / "team" / "repo.env"
        shared.parent.mkdir(parents=True)
        shared.write_text("SHARED='yes'\n")

        store = LocalTicketStore(
            tmp_path / "tickets",
            database=database,
            secrets_dir=str(tmp_path / "secrets"),
        )

        assert store.project_secrets(ids[0]) == {"SHARED": "yes"}
        assert store.project_secrets(ids[1]) == {"SHARED": "yes"}
        store.set_project_secret(ids[0], "ONLY_FIRST", "1")
        assert store.project_secrets(ids[0]) == {
            "SHARED": "yes",
            "ONLY_FIRST": "1",
        }
        assert store.project_secrets(ids[1]) == {"SHARED": "yes"}
        assert shared.read_text() == "SHARED='yes'\n"

    def test_an_already_migrated_v2_database_adds_the_column_and_imports(
        self, tmp_path: Path
    ) -> None:
        import symphony_linear.db as db_module

        path = database_path(tmp_path)
        raw = sqlite3.connect(path)
        try:
            for migration in db_module._MIGRATIONS[:2]:
                for statement in migration:
                    raw.execute(statement)
            raw.execute("PRAGMA user_version = 2")
            for url, name in (("owner/name", "Widgets"),):
                raw.execute(
                    "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
                    (url, name),
                )
            for marker in (
                "tickets",
                "reply_comment_fields",
                "ticket_project_ids",
            ):
                raw.execute(
                    "INSERT INTO legacy_imports (name, imported_at) VALUES (?, 'x')",
                    (marker,),
                )
            raw.commit()
        finally:
            raw.close()
        (tmp_path / "secrets" / "github.com" / "owner" / "name.env").parent.mkdir(
            parents=True
        )
        (tmp_path / "secrets" / "github.com" / "owner" / "name.env").write_text(
            "KEY='old'\n"
        )

        store = LocalTicketStore(tmp_path / "tickets")

        project = store.list_projects()[0]
        assert store.project_secrets(project.id) == {"KEY": "old"}
        with WorkspaceDatabase(path).transaction() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 3


# ---------------------------------------------------------------------------
# Draft editing API
# ---------------------------------------------------------------------------


class TestDraftEditing:
    def test_update_draft_replaces_fields_and_persists(
        self, tmp_path: Path, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="old")

        updated = store.update_draft(
            ticket.id,
            title="New",
            description="New body",
            repo="acme/widgets",
            model="Cheap",
        )

        assert updated.title == "New"
        assert updated.description == "New body"
        assert _ticket_repo_url(store, updated) == "acme/widgets"
        assert updated.model == "Cheap"
        assert updated.created_at == ticket.created_at

        reloaded = LocalTicketStore(tmp_path / "tickets")
        assert reloaded.get(ticket.id) == updated

    def test_update_draft_fields_changes_only_the_supplied_ones(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(
            title="Old", description="Body", repo="acme/widgets", model="Cheap"
        )

        updated = store.update_draft_fields(ticket.id, {"description": "New body"})

        assert updated.title == "Old"
        assert updated.description == "New body"
        assert _ticket_repo_url(store, updated) == "acme/widgets"
        assert updated.model == "Cheap"

    def test_update_draft_fields_rejects_unknown_keys(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")

        with pytest.raises(ValueError):
            store.update_draft_fields(ticket.id, {"state": STATE_DONE})

    def test_start_draft_stored_keeps_the_stored_fields(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(title="Old", description="Body", repo="owner/name")
        store.update_draft_fields(ticket.id, {"title": "New"})

        started = store.start_draft_stored(ticket.id)

        assert started.title == "New"
        assert started.state == STATE_IN_PROGRESS
        assert [entry.url for entry in store.list_repos()] == ["owner/name"]

    def test_update_started_ticket_raises(self, tracker: LocalTracker) -> None:
        ticket_id = _new_triggered(tracker)

        with pytest.raises(ValueError):
            tracker.store.update_draft(
                ticket_id, title="", description="", repo="", model=None
            )

    def test_delete_started_ticket_raises(self, tracker: LocalTracker) -> None:
        ticket_id = _new_triggered(tracker)

        with pytest.raises(ValueError):
            tracker.store.delete_draft(ticket_id)

    def test_unknown_ticket_raises(self, store: LocalTicketStore) -> None:
        with pytest.raises(TrackerNotFoundError):
            store.update_draft("SYM-404", title="", description="", repo="", model=None)
        with pytest.raises(TrackerNotFoundError):
            store.delete_draft("SYM-404")


# ---------------------------------------------------------------------------
# Explicit No project
# ---------------------------------------------------------------------------


class TestNoProject:
    def test_old_tickets_and_broken_repo_data_never_default_to_no_project(
        self, tmp_path: Path
    ) -> None:
        old = LocalTicket.model_validate_json('{"id": "SYM-1", "repo": ""}')
        broken = LocalTicket.model_validate_json('{"id": "SYM-2", "repo": "https://["}')
        project = LocalTicket.model_validate_json(
            '{"id": "SYM-3", "repo": "owner/name"}'
        )

        assert old.no_project is False
        assert broken.no_project is False
        assert project.no_project is False
        assert project.model_extra == {"repo": "owner/name"}

        tracker = LocalTracker(tmp_path)
        created = tracker.store.create_draft(description="x")
        reloaded = LocalTracker(tmp_path)
        restored = reloaded.store.get(created.id)
        assert restored is not None
        assert restored.no_project is False
        assert restored.project_id is None
        assert restored.new_project_url == ""
        assert reloaded.get_issue(created.id).no_project is False

    def test_no_project_survives_restart_and_reaches_the_tracker_issue(
        self, tmp_path: Path
    ) -> None:
        tracker = LocalTracker(tmp_path)
        ticket = tracker.store.create_draft(
            title="No project", description="Body", no_project=True
        )
        started = tracker.store.start_draft(
            ticket.id,
            title="No project",
            description="Body",
            repo="",
            model=None,
            no_project=True,
        )

        reloaded = LocalTracker(tmp_path)
        restored = reloaded.store.get(ticket.id)
        issue = reloaded.get_issue(ticket.id)

        assert started.state == STATE_IN_PROGRESS
        assert restored is not None
        assert restored.no_project is True
        assert restored.project_id is None
        assert restored.new_project_url == ""
        assert issue.no_project is True
        with pytest.raises(TrackerError, match="No project"):
            reloaded.repo_url_for(issue)

    def test_draft_edits_and_start_carry_no_project(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(title="Old", description="Body", repo="owner/old")

        updated = store.update_draft(
            ticket.id,
            title="New",
            description="Body",
            repo="",
            model=None,
            no_project=True,
        )
        saved = store.update_draft_fields(ticket.id, {"title": "Newer"})
        started = store.start_draft(
            ticket.id,
            title="Newer",
            description="Body",
            repo="",
            model=None,
            no_project=True,
        )

        assert updated.no_project is True
        assert updated.project_id is None and updated.new_project_url == ""
        assert saved.no_project is True
        assert started.no_project is True
        assert started.project_id is None and started.new_project_url == ""
        assert store.list_repos() == []

    def test_create_started_draft_and_stored_start_carry_no_project(
        self, store: LocalTicketStore
    ) -> None:
        created = store.create_started_draft(
            title="Direct", description="Body", no_project=True
        )
        draft = store.create_draft(title="Stored", description="Body", no_project=True)
        started = store.start_draft_stored(draft.id)

        assert created.no_project is True
        assert created.project_id is None and created.new_project_url == ""
        assert started.no_project is True
        assert started.state == STATE_IN_PROGRESS
        assert store.list_repos() == []

    def test_a_draft_can_switch_modes_explicitly(self, store: LocalTicketStore) -> None:
        ticket = store.create_draft(description="Body", no_project=True)

        updated = store.update_draft_fields(
            ticket.id, {"no_project": False, "repo": "owner/name"}
        )
        switched_back = store.update_draft_fields(
            ticket.id, {"no_project": True, "repo": ""}
        )

        assert updated.no_project is False
        assert updated.new_project_url == "owner/name"
        assert switched_back.no_project is True
        assert switched_back.project_id is None
        assert switched_back.new_project_url == ""

    def test_a_repository_combined_with_no_project_is_rejected(
        self, store: LocalTicketStore
    ) -> None:
        with pytest.raises(ValueError):
            store.create_draft(description="x", repo="owner/name", no_project=True)
        with pytest.raises(ValueError):
            store.create_started_draft(
                description="x", repo="owner/name", no_project=True
            )
        with pytest.raises(ValueError):
            store.create_started_draft(
                description="x",
                repo="owner/name",
                no_project=True,
            )
        with pytest.raises(ValueError):
            LocalTicket(id="SYM-1", new_project_url="owner/name", no_project=True)

        project = store.create_draft(description="x", repo="owner/name")
        with pytest.raises(ValueError):
            store.update_draft(
                project.id,
                title="",
                description="x",
                repo="owner/name",
                model=None,
                no_project=True,
            )
        with pytest.raises(ValueError):
            store.update_draft_fields(project.id, {"no_project": True})
        with pytest.raises(ValueError):
            store.start_draft(
                project.id,
                title="",
                description="x",
                repo="owner/name",
                model=None,
                no_project=True,
            )

        projectless = store.create_draft(description="x", no_project=True)
        with pytest.raises(ValueError):
            store.update_draft_fields(projectless.id, {"repo": "owner/name"})
        with pytest.raises(ValueError):
            store.start_draft(
                projectless.id,
                title="",
                description="x",
                repo="owner/name",
                model=None,
                no_project=True,
            )
        with pytest.raises(ValueError):
            store.start_draft(
                projectless.id,
                title="",
                description="x",
                repo="owner/name",
                model=None,
                no_project=True,
            )
        unchanged = store.get(projectless.id)
        assert unchanged is not None
        assert unchanged.state == STATE_DRAFT
        assert unchanged.no_project is True
        assert unchanged.project_id is None
        assert unchanged.new_project_url == ""

    def test_started_tickets_cannot_switch_modes(self, store: LocalTicketStore) -> None:
        projectless = store.create_started_draft(description="x", no_project=True)
        with pytest.raises(ValueError):
            store.update_draft(
                projectless.id,
                title="",
                description="x",
                repo="owner/name",
                model=None,
                no_project=False,
            )
        with pytest.raises(ValueError):
            store.update_draft_fields(
                projectless.id, {"repo": "owner/name", "no_project": False}
            )
        stored = store.get(projectless.id)
        assert stored is not None
        assert stored.no_project is True
        assert stored.project_id is None
        assert stored.new_project_url == ""

        project = store.create_started_draft(description="x", repo="owner/name")
        with pytest.raises(ValueError):
            store.update_draft(
                project.id,
                title="",
                description="x",
                repo="",
                model=None,
                no_project=True,
            )
        with pytest.raises(ValueError):
            store.update_draft_fields(project.id, {"repo": "", "no_project": True})
        stored_project = store.get(project.id)
        assert stored_project is not None
        assert stored_project.no_project is False
        assert _ticket_repo_url(store, stored_project) == "owner/name"

    def test_project_selection_errors_distinguish_incomplete_from_explicit(
        self,
    ) -> None:
        assert project_selection_error("", False) is not None
        assert project_selection_error("", True) is None
        assert project_selection_error("owner/name", False) is None
        assert project_selection_error("owner/name", True) is not None

    def test_projectless_ticket_cannot_transition_to_qa(
        self, tracker: LocalTracker
    ) -> None:
        ticket = tracker.store.create_started_draft(
            title="No project", description="Body", no_project=True
        )
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)

        tracker.transition_to(ticket.id, TransitionTarget.qa)
        assert (
            tracker.store.set_state_if(
                ticket.id, frozenset({STATE_NEEDS_INPUT}), STATE_QA
            )
            is False
        )
        with pytest.raises(ValueError, match="No project"):
            tracker.store.set_state(ticket.id, STATE_QA)

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert stored.state == STATE_NEEDS_INPUT
        issue = tracker.get_issue(ticket.id).model_copy(update={"state": STATE_QA})
        assert tracker.is_in_qa(issue) is False

    def test_partial_edit_conflict_is_typed_and_leaves_ticket_unchanged(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="Body", repo="owner/name")

        with pytest.raises(ProjectConflictError):
            store.update_draft_fields(ticket.id, {"no_project": True})

        stored = store.get(ticket.id)
        assert stored is not None
        assert _ticket_repo_url(store, stored) == "owner/name"
        assert stored.no_project is False


# ---------------------------------------------------------------------------
# Comments
# ---------------------------------------------------------------------------


class TestComments:
    def test_bot_comment_has_footer_and_kind(
        self, tracker: LocalTracker, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")

        comment = tracker.post_comment(ticket.id, "hello", "final")

        expected = "hello\n\n*Symphony · final*"
        assert comment.body == expected
        assert is_bot_comment(comment.body)

        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.comments[0].body == expected
        assert stored.comments[0].kind == "final"
        assert stored.comments[0].created_at == comment.created_at

    def test_reply_metadata_is_stored_beside_an_unchanged_footer(
        self, tracker: LocalTracker, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        kind = "context: 37,074 tokens · model: provider/asked"

        tracker.post_comment(
            ticket.id,
            "Done.",
            kind,
            reply_metadata=ReplyMetadata(
                context_tokens=37_074,
                requested_model="provider/asked",
                used_model="provider/real",
            ),
        )

        stored = store.get(ticket.id)
        assert stored is not None
        comment = stored.comments[0]
        assert (
            comment.context_tokens,
            comment.requested_model,
            comment.used_model,
        ) == (37_074, "provider/asked", "provider/real")
        # The footer and the kind are the only thing a human or another
        # backend sees; storing the fields must not change either.
        assert comment.kind == kind
        assert comment.body == f"Done.\n\n*Symphony · {kind}*"

    def test_human_comment_has_no_footer_and_named_author(
        self, tracker: LocalTracker, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")

        stored_comment = store.add_human_comment(ticket.id, "please fix")
        comments = tracker.list_comments_since(ticket.id, None)

        assert stored_comment.kind is None
        assert stored_comment.body == "please fix"
        assert not is_bot_comment(stored_comment.body)
        assert comments[0].user_id == "user"
        assert comments[0].body == "please fix"

    def test_list_comments_since_is_positional(
        self, tracker: LocalTracker, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        first = tracker.post_comment(ticket.id, "one", "update")
        second = store.add_human_comment(ticket.id, "two")
        third = tracker.post_comment(ticket.id, "three", "final")

        all_comments = tracker.list_comments_since(ticket.id, None)
        after_first = tracker.list_comments_since(ticket.id, first.id)
        after_second = tracker.list_comments_since(ticket.id, second.id)

        assert [c.id for c in all_comments] == [first.id, second.id, third.id]
        assert [c.id for c in after_first] == [second.id, third.id]
        assert [c.id for c in after_second] == [third.id]

    def test_list_comments_since_unknown_anchor_is_empty(
        self, tracker: LocalTracker, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        tracker.post_comment(ticket.id, "one", "update")

        assert tracker.list_comments_since(ticket.id, "c-missing") == []

    def test_edit_comment_rewrites_body_and_kind(
        self, tracker: LocalTracker, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        comment = tracker.post_comment(ticket.id, "first", "update")

        tracker.edit_comment(comment.id, "second", "workspace")

        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.comments[0].body == "second\n\n*Symphony · workspace*"
        assert stored.comments[0].kind == "workspace"
        assert stored.comments[0].id == comment.id

    def test_edit_unknown_comment_raises(self, tracker: LocalTracker) -> None:
        with pytest.raises(TrackerNotFoundError):
            tracker.edit_comment("c-missing", "body", "update")

    def test_comments_on_unknown_ticket_raise(self, tracker: LocalTracker) -> None:
        with pytest.raises(TrackerNotFoundError):
            tracker.post_comment("SYM-404", "body", "update")
        with pytest.raises(TrackerNotFoundError):
            tracker.list_comments_since("SYM-404", None)
        with pytest.raises(TrackerNotFoundError):
            tracker.store.add_human_comment("SYM-404", "body")

    def test_add_human_comment_once_ignores_a_used_token(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        store.set_state(ticket.id, STATE_NEEDS_INPUT)

        first = store.add_human_comment_once(ticket.id, "hello", token="t1")
        second = store.add_human_comment_once(ticket.id, "hello again", token="t1")
        third = store.add_human_comment_once(ticket.id, "different", token="t2")

        assert first is not None
        assert second is None
        assert third is not None
        stored = store.get(ticket.id)
        assert stored is not None
        assert [comment.body for comment in stored.comments] == ["hello", "different"]
        assert stored.accepted_send_tokens == ["t1", "t2"]

    def test_add_human_comment_once_stores_a_chosen_model(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x", model="opus")
        store.set_state(ticket.id, STATE_NEEDS_INPUT)
        store.set_reply_draft(ticket.id, "still writing")
        _put_file(store, ticket.id, "shot.png", b"png", target="reply")

        comment = store.add_human_comment_once(
            ticket.id,
            "Retry.",
            token="t1",
            consume_composer=False,
            model="sonnet",
            set_model=True,
        )

        assert comment is not None
        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.model == "sonnet"
        # Retry must not take the reply the human is still writing.
        assert stored.reply_draft == "still writing"
        assert [item.original_name for item in stored.pending_files] == ["shot.png"]
        assert comment.files == []

        # An explicit Default (the empty model field) clears the stored alias.
        store.add_human_comment_once(
            ticket.id,
            "Retry.",
            token="t2",
            consume_composer=False,
            model=None,
            set_model=True,
        )
        cleared = store.get(ticket.id)
        assert cleared is not None
        assert cleared.model is None

    def test_add_human_comment_once_leaves_the_model_alone_without_a_choice(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x", model="opus")
        store.set_state(ticket.id, STATE_NEEDS_INPUT)

        store.add_human_comment_once(ticket.id, "hello", token="t1")

        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.model == "opus"

    def test_add_human_comment_once_retry_only_requires_needs_input(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        store.set_state(ticket.id, STATE_QA)

        with pytest.raises(ValueError):
            store.add_human_comment_once(
                ticket.id, "Retry.", token="t1", retry_only=True
            )

        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.comments == []

    def test_add_human_comment_once_retry_only_accepts_a_duplicate_token(
        self, store: LocalTicketStore
    ) -> None:
        """The first attempt did the work; the window closing afterwards is not
        an error for a retry whose response was lost."""
        ticket = store.create_draft(description="x")
        store.set_state(ticket.id, STATE_NEEDS_INPUT)
        first = store.add_human_comment_once(
            ticket.id, "Retry.", token="t1", retry_only=True
        )
        store.set_state(ticket.id, STATE_QA)

        duplicate = store.add_human_comment_once(
            ticket.id, "Retry.", token="t1", retry_only=True
        )

        assert first is not None
        assert duplicate is None
        stored = store.get(ticket.id)
        assert stored is not None
        assert [comment.body for comment in stored.comments] == ["Retry."]

    def test_add_human_comment_once_is_safe_under_concurrency(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        store.set_state(ticket.id, STATE_NEEDS_INPUT)
        created: list[object] = []
        barrier = threading.Barrier(8)

        def attempt() -> None:
            barrier.wait()
            created.append(
                store.add_human_comment_once(ticket.id, "retry", token="same")
            )

        threads = [threading.Thread(target=attempt) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        stored = store.get(ticket.id)
        assert stored is not None
        assert len(stored.comments) == 1
        assert sum(result is not None for result in created) == 1


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


class TestSearch:
    def test_every_word_must_appear_somewhere_across_fields(
        self, store: LocalTicketStore
    ) -> None:
        matching = store.create_draft(
            title="Fix login", description="the parser drops tokens"
        )
        store.create_draft(title="Fix login", description="nothing about parsers")

        hits = store.search("LOGIN tokens")

        assert [hit.ticket.id for hit in hits] == [matching.id]
        assert hits[0].field == "title"

    def test_human_comments_match(self, store: LocalTicketStore) -> None:
        ticket = store.create_draft(title="Unrelated", description="nothing here")
        store.add_human_comment(ticket.id, "the flibbertigibbet broke")

        hits = store.search("flibbertigibbet")

        assert [(hit.ticket.id, hit.field) for hit in hits] == [(ticket.id, "comment")]

    def test_empty_query_finds_nothing(self, store: LocalTicketStore) -> None:
        store.create_draft(title="Anything", description="at all")

        assert store.search("") == []
        assert store.search("   \n\t ") == []

    def test_notices_never_match(
        self, tracker: LocalTracker, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(title="Unrelated", description="nothing here")
        tracker.post_comment(ticket.id, "workspace at /tmp/abc", "workspace")
        tracker.post_comment(ticket.id, "a cleanup happened", "cleanup")

        assert store.search("workspace") == []
        assert store.search("cleanup") == []

    def test_agent_footer_never_matches_but_reply_body_does(
        self, tracker: LocalTracker, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(title="Unrelated", description="nothing here")
        tracker.post_comment(ticket.id, "the flibbertigibbet broke", "final")

        assert store.search("symphony") == []
        assert store.search("final") == []
        assert store.search("flibbertigibbet")[0].field == "comment"

    def test_excerpt_collapses_whitespace_and_marks_every_word(
        self, store: LocalTicketStore
    ) -> None:
        store.create_draft(
            title="Unrelated",
            description="first line\nsecond line with needle inside\nthird",
        )

        hits = store.search("line needle")

        assert hits[0].field == "description"
        assert hits[0].excerpt == [
            SearchSegment(text="first "),
            SearchSegment(text="line", is_match=True),
            SearchSegment(text=" second "),
            SearchSegment(text="line", is_match=True),
            SearchSegment(text=" with "),
            SearchSegment(text="needle", is_match=True),
            SearchSegment(text=" inside third"),
        ]

    def test_overlapping_matches_are_highlighted_as_one_run(
        self, store: LocalTicketStore
    ) -> None:
        store.create_draft(title="Unrelated", description="aba")

        hits = store.search("ab ba")

        assert hits[0].excerpt == [SearchSegment(text="aba", is_match=True)]

    def test_excerpt_is_cut_with_ellipses_around_the_match(
        self, store: LocalTicketStore
    ) -> None:
        store.create_draft(
            title="Unrelated",
            description="a" * 200 + " needle " + "b" * 200,
        )

        hits = store.search("needle")

        assert hits[0].excerpt == [
            SearchSegment(text="…"),
            SearchSegment(text="a" * 59 + " "),
            SearchSegment(text="needle", is_match=True),
            SearchSegment(text=" " + "b" * 59),
            SearchSegment(text="…"),
        ]

    def test_results_are_newest_first_and_include_done(
        self, store: LocalTicketStore
    ) -> None:
        older = store.create_draft(title="Shared word", description="older")
        store.set_state(older.id, STATE_DONE)
        newer = store.create_draft(title="Shared word", description="newer")

        hits = store.search("shared")

        assert [hit.ticket.id for hit in hits] == [newer.id, older.id]


# ---------------------------------------------------------------------------
# Workflow states
# ---------------------------------------------------------------------------


class TestStates:
    def test_qa_is_always_enabled(self, tracker: LocalTracker) -> None:
        assert tracker.qa_enabled is True

    def test_same_state_transition_keeps_state_changed_at(
        self, tracker: LocalTracker, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        store.set_state(ticket.id, STATE_IN_PROGRESS)
        first = store.get(ticket.id)
        assert first is not None

        tracker.transition_to(ticket.id, TransitionTarget.in_progress)
        second = store.get(ticket.id)
        assert second is not None

        assert second.state_changed_at == first.state_changed_at
        assert second.updated_at == first.updated_at

    def test_done_and_draft_are_not_triggered(self, tracker: LocalTracker) -> None:
        ticket_id = _new_triggered(tracker)

        for state in (STATE_DONE, STATE_DRAFT):
            tracker.store.set_state(ticket_id, state)
            issue = tracker.get_issue(ticket_id)
            assert tracker.is_still_triggered(issue) is False
            assert tracker.list_triggered_issues() == []

    def test_invalid_state_is_rejected(self, tracker: LocalTracker) -> None:
        ticket = tracker.store.create_draft(description="x")

        with pytest.raises(ValueError, match="Unknown ticket state"):
            tracker.store.set_state(ticket.id, "Archive")

    def test_set_state_if_refuses_the_wrong_current_state(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")

        assert (
            store.set_state_if(ticket.id, frozenset({STATE_NEEDS_INPUT}), STATE_QA)
            is False
        )
        assert store.get(ticket.id).state == STATE_DRAFT  # type: ignore[union-attr]

        assert store.set_state_if(ticket.id, frozenset({STATE_DRAFT}), STATE_QA) is True
        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.state == STATE_QA

    def test_set_state_if_changed_reports_only_a_write(
        self, store: LocalTicketStore
    ) -> None:
        """The notification gate must not fire for a refused or no-op move."""
        ticket = store.create_draft(description="x")

        assert (
            store.set_state_if_changed(
                ticket.id, frozenset({STATE_NEEDS_INPUT}), STATE_QA
            )
            is False
        )
        assert (
            store.set_state_if_changed(ticket.id, frozenset({STATE_DRAFT}), STATE_QA)
            is True
        )
        # Already in the target state: set_state_if says the action won, but
        # nothing was written and there is nothing to notify about.
        assert (
            store.set_state_if_changed(ticket.id, frozenset({STATE_QA}), STATE_QA)
            is False
        )
        assert store.set_state_if(ticket.id, frozenset({STATE_QA}), STATE_QA) is True


# ---------------------------------------------------------------------------
# Repository and unsupported operations
# ---------------------------------------------------------------------------


class TestRepoAndAttachments:
    @pytest.mark.parametrize(
        ("repo", "expected"),
        [
            ("acme/widgets", "git@github.com:acme/widgets.git"),
            ("acme/widgets.git", "git@github.com:acme/widgets.git"),
            (
                "https://github.com/acme/widgets.git",
                "https://github.com/acme/widgets.git",
            ),
            (
                "git@gitlab.example.com:acme/widgets.git",
                "git@gitlab.example.com:acme/widgets.git",
            ),
            (
                "ssh://git@example.com/acme/widgets.git",
                "ssh://git@example.com/acme/widgets.git",
            ),
        ],
    )
    def test_repo_url_maps_shorthand_to_github_ssh_and_passes_urls_through(
        self, tracker: LocalTracker, repo: str, expected: str
    ) -> None:
        ticket = tracker.store.create_draft(description="x", repo=repo)

        assert tracker.repo_url_for(tracker.get_issue(ticket.id)) == expected

    def test_empty_repo_raises_user_facing_error(self, tracker: LocalTracker) -> None:
        ticket = tracker.store.create_draft(description="x")

        with pytest.raises(TrackerError, match="No project"):
            tracker.repo_url_for(tracker.get_issue(ticket.id))

    def test_repo_for_unknown_ticket_raises(self, tracker: LocalTracker) -> None:
        ticket = tracker.store.create_draft(description="x", repo="acme/widgets")
        issue = tracker.get_issue(ticket.id)
        tracker.store.delete_draft(ticket.id)

        with pytest.raises(TrackerNotFoundError):
            tracker.repo_url_for(issue)

    def test_attachments_are_unsupported(self, tracker: LocalTracker) -> None:
        assert tracker.is_upload_url("https://uploads.linear.app/x") is False
        with pytest.raises(AttachmentDownloadError):
            tracker.download_attachment("https://uploads.linear.app/x")


class TestReplyDraftAndSeenMarker:
    def test_a_reply_draft_round_trips_and_is_not_activity(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        before = store.get(ticket.id)
        assert before is not None

        updated = store.set_reply_draft(ticket.id, "a note\nsecond line")

        assert updated.reply_draft == "a note\nsecond line"
        assert updated.reply_draft_saved_at is not None
        # The Home list orders by updated_at; typing a note must not reorder it.
        assert updated.updated_at == before.updated_at

    def test_sending_clears_the_reply_draft(self, store: LocalTicketStore) -> None:
        ticket = store.create_draft(description="x")
        store.set_state(ticket.id, STATE_NEEDS_INPUT)
        store.set_reply_draft(ticket.id, "will be sent")

        store.add_human_comment_once(ticket.id, "will be sent", token="tok")

        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.reply_draft == ""
        assert stored.reply_draft_saved_at is None

    def test_answers_are_saved_beside_the_draft_and_cleared_only_on_send(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        store.set_state(ticket.id, STATE_NEEDS_INPUT)
        agent = store.add_comment(ticket.id, "agent reply", kind="final")
        answers = ReplyAnswers(
            comment_id=agent.id,
            questions=[
                QuestionAnswer(
                    question_index=0,
                    selected=[1],
                    edits={0: "Redis only"},
                    other="",
                )
            ],
        )
        store.set_reply_draft(ticket.id, "a note", answers)

        # A text-only save, and a reply that does not consume the composer
        # (the agent API or Retry), leave the answers alone.
        store.set_reply_draft(ticket.id, "a longer note")
        store.add_human_comment_once(
            ticket.id, "posted elsewhere", token="other", consume_composer=False
        )
        kept = store.get(ticket.id)
        assert kept is not None
        assert kept.reply_answers == answers

        store.add_human_comment_once(ticket.id, "sent", token="send")
        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.reply_answers is None
        assert stored.reply_draft == ""

    def test_a_late_answers_save_does_not_restore_consumed_answers(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        store.set_state(ticket.id, STATE_NEEDS_INPUT)
        agent = store.add_comment(ticket.id, "agent reply", kind="final")
        answers = ReplyAnswers(comment_id=agent.id)
        store.set_reply_draft(ticket.id, "", answers)
        store.add_human_comment_once(ticket.id, "sent", token="tok")

        # A tab that never saw the response still holds reply A's cards.
        store.set_reply_draft(ticket.id, "late", answers)

        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.reply_answers is None
        assert stored.reply_draft == "late"

    def test_a_save_for_an_older_reply_does_not_overwrite_a_newer_one(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        store.set_state(ticket.id, STATE_NEEDS_INPUT)
        older = store.add_comment(ticket.id, "first reply", kind="final")
        older_answers = ReplyAnswers(comment_id=older.id)
        store.set_reply_draft(ticket.id, "", older_answers)

        newer = store.add_comment(ticket.id, "second reply", kind="final")
        newer_answers = ReplyAnswers(
            comment_id=newer.id,
            questions=[QuestionAnswer(question_index=0, selected=[1])],
        )
        store.set_reply_draft(ticket.id, "", newer_answers)

        store.set_reply_draft(ticket.id, "late", older_answers)

        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.reply_answers == newer_answers
        assert stored.reply_draft == "late"

    def test_notes_are_saved_beside_the_draft_and_cleared_only_on_send(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        store.set_state(ticket.id, STATE_NEEDS_INPUT)
        agent = store.add_comment(ticket.id, "agent reply", kind="final")
        notes = ReplyNotes(
            base_comment_id=agent.id,
            notes=[
                ReplyNote(
                    id="n1",
                    comment_id=agent.id,
                    quote="the passage",
                    text="my note",
                )
            ],
        )
        store.set_reply_draft(ticket.id, "a note", notes=notes)

        # A text-only save, and a reply that does not consume the composer,
        # leave the notes alone.
        store.set_reply_draft(ticket.id, "a longer note")
        store.add_human_comment_once(
            ticket.id, "posted elsewhere", token="other", consume_composer=False
        )
        kept = store.get(ticket.id)
        assert kept is not None
        assert kept.reply_notes == notes

        store.add_human_comment_once(ticket.id, "sent", token="send")
        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.reply_notes is None
        assert stored.reply_draft == ""

    def test_a_late_notes_save_does_not_restore_consumed_notes(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        store.set_state(ticket.id, STATE_NEEDS_INPUT)
        agent = store.add_comment(ticket.id, "agent reply", kind="final")
        notes = ReplyNotes(
            base_comment_id=agent.id,
            notes=[ReplyNote(id="n1", comment_id=agent.id, quote="q", text="t")],
        )
        store.set_reply_draft(ticket.id, "", notes=notes)

        # Notes can sit on any reply, so a new agent reply must not make the
        # page's snapshot stale.
        newer = store.add_comment(ticket.id, "another reply", kind="final")
        newer_notes = ReplyNotes(
            base_comment_id=newer.id,
            notes=[ReplyNote(id="n2", comment_id=newer.id, quote="q2", text="t2")],
        )
        store.set_reply_draft(ticket.id, "", notes=newer_notes)
        kept = store.get(ticket.id)
        assert kept is not None
        assert kept.reply_notes == newer_notes

        # A Send consumes the notes and posts a human comment, which is what
        # makes a tab still holding them stale.
        store.add_human_comment_once(ticket.id, "sent", token="tok")
        store.set_reply_draft(ticket.id, "late", notes=newer_notes)

        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.reply_notes is None
        assert stored.reply_draft == "late"

    def test_a_duplicate_send_clears_only_stale_notes(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        store.set_state(ticket.id, STATE_NEEDS_INPUT)
        agent = store.add_comment(ticket.id, "agent reply", kind="final")
        stale = ReplyNotes(
            base_comment_id=agent.id,
            notes=[ReplyNote(id="n1", comment_id=agent.id, quote="q", text="t")],
        )
        store.set_reply_draft(ticket.id, "", notes=stale)

        # A non-consuming first accept posts a human comment and leaves the
        # notes; they are now stale past their base.
        first = store.add_human_comment_once(
            ticket.id, "first", token="dup", consume_composer=False
        )
        assert first is not None
        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.reply_notes == stale

        # The duplicate Send clears the stale snapshot; a reload must not
        # bring the notes a Send already consumed back.
        duplicate = store.add_human_comment_once(
            ticket.id, "again", token="dup", consume_composer=True
        )
        assert duplicate is None
        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.reply_notes is None

        # A snapshot saved after the Send, based on its own comment, is
        # current and a later duplicate keeps it.
        newer = ReplyNotes(
            base_comment_id=first.id,
            notes=[ReplyNote(id="n2", comment_id=agent.id, quote="q2", text="t2")],
        )
        store.set_reply_draft(ticket.id, "", notes=newer)
        store.add_human_comment_once(
            ticket.id, "again", token="dup", consume_composer=True
        )
        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.reply_notes == newer

    def test_seen_marker_only_moves_forward(self, store: LocalTicketStore) -> None:
        ticket = store.create_draft(description="x")
        first = store.add_human_comment(ticket.id, "one")
        second = store.add_human_comment(ticket.id, "two")
        third = store.add_human_comment(ticket.id, "three")

        store.set_seen_comment(ticket.id, second.id)
        store.set_seen_comment(ticket.id, first.id)  # a stale tab

        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.seen_comment_id == second.id

        store.set_seen_comment(ticket.id, third.id)
        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.seen_comment_id == third.id

    def test_seen_marker_rejects_a_foreign_comment(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        other = store.create_draft(description="y")
        foreign = store.add_human_comment(other.id, "not here")

        with pytest.raises(ValueError):
            store.set_seen_comment(ticket.id, foreign.id)

    def test_seen_marker_is_not_reordered_as_activity(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        comment = store.add_human_comment(ticket.id, "one")
        before = store.get(ticket.id)
        assert before is not None

        store.set_seen_comment(ticket.id, comment.id)

        after = store.get(ticket.id)
        assert after is not None
        assert after.updated_at == before.updated_at

    def test_an_old_ticket_file_loads_with_the_new_fields_defaulted(
        self, tmp_path: Path
    ) -> None:
        directory = tmp_path / "tickets"
        directory.mkdir()
        (directory / "SYM-1.json").write_text(
            '{"id": "SYM-1", "title": "Old", "state": "Needs Input"}'
        )

        store = LocalTicketStore(directory)
        ticket = store.get("SYM-1")

        assert ticket is not None
        assert ticket.reply_draft == ""
        assert ticket.reply_draft_saved_at is None
        assert ticket.seen_comment_id is None
        assert ticket.comments == []


# ---------------------------------------------------------------------------
# Automatic titles
# ---------------------------------------------------------------------------


class TestAutomaticTitle:
    def test_set_title_if_empty_writes_and_persists(
        self, tmp_path: Path, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="First line\nrest")
        store.set_state(ticket.id, STATE_IN_PROGRESS)

        assert store.set_title_if_empty(ticket.id, "Generated title") is True

        restored = LocalTracker(tmp_path).store.get(ticket.id)
        assert restored is not None
        assert restored.title == "Generated title"

    def test_set_title_if_empty_never_replaces_an_existing_title(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(title="Mine", description="Body")

        assert store.set_title_if_empty(ticket.id, "Generated title") is False

        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.title == "Mine"

    def test_set_title_if_empty_rejects_an_unknown_ticket(
        self, store: LocalTicketStore
    ) -> None:
        with pytest.raises(TrackerNotFoundError):
            store.set_title_if_empty("SYM-404", "Generated title")

    def test_the_issue_title_falls_back_to_the_first_line(
        self, tracker: LocalTracker
    ) -> None:
        """The orchestrator must not receive an empty prompt heading."""
        ticket_id = _new_triggered(tracker, "\n  First line  \nsecond")

        issue = tracker.get_issue(ticket_id)

        assert issue.title == "First line"


# ---------------------------------------------------------------------------
# Uploaded files
# ---------------------------------------------------------------------------


def _put_file(
    store: LocalTicketStore,
    ticket_id: str,
    original_name: str,
    data: bytes,
    *,
    target: str = "description",
) -> LocalFile:
    """Write one file through the same reserve/write/register path the web UI uses."""
    upload = store.new_upload(ticket_id, original_name, target=target)
    upload.path.write_bytes(data)
    return store.register_file(upload, len(data))


class TestUploadedFiles:
    def test_is_upload_url_accepts_only_own_relative_paths(
        self, tracker: LocalTracker
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        record = _put_file(tracker.store, ticket.id, "shot.png", b"png")

        assert tracker.is_upload_url(f"/files/{ticket.id}/{record.name}") is True
        assert tracker.is_upload_url("https://uploads.linear.app/x.png") is False
        assert tracker.is_upload_url(f"http://evil/files/{ticket.id}/x.png") is False
        assert tracker.is_upload_url("/files/../x.png") is False
        assert tracker.is_upload_url("/files/SYM-1") is False

    def test_download_returns_the_image_type_from_the_stored_extension(
        self, tracker: LocalTracker
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        png = _put_file(tracker.store, ticket.id, "shot.png", b"png-bytes")
        archive = _put_file(tracker.store, ticket.id, "notes.zip", b"zip-bytes")

        data, content_type = tracker.download_attachment(
            f"/files/{ticket.id}/{png.name}"
        )
        assert data == b"png-bytes"
        assert content_type == "image/png"

        data, content_type = tracker.download_attachment(
            f"/files/{ticket.id}/{archive.name}"
        )
        assert data == b"zip-bytes"
        assert content_type == "application/octet-stream"

    def test_download_rejects_unknown_and_escaping_paths(
        self, tracker: LocalTracker
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        record = _put_file(tracker.store, ticket.id, "a.txt", b"a")

        for url in (
            "https://uploads.linear.app/x.png",
            f"/files/{ticket.id}/../../{ticket.id}.json",
            f"/files/../{ticket.id}/{record.name}",
            f"/files/{ticket.id}/missing.txt",
            "/files/SYM-404/a.txt",
        ):
            with pytest.raises(AttachmentDownloadError):
                tracker.download_attachment(url)

    def test_the_body_refs_are_built_fresh_and_not_stored(
        self, tracker: LocalTracker
    ) -> None:
        ticket = tracker.store.create_draft(description="Ticket text")
        record = _put_file(tracker.store, ticket.id, "notes.zip", b"zip")

        issue = tracker.get_issue(ticket.id)

        assert issue.description == (
            f"Ticket text\n\n[notes.zip](/files/{ticket.id}/{record.name})"
        )
        # Reading the issue again must not have appended a second copy.
        assert tracker.get_issue(ticket.id).description == issue.description
        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert stored.description == "Ticket text"

    def test_odd_names_still_round_trip_through_the_link_regexes(
        self, tracker: LocalTracker
    ) -> None:
        ticket = tracker.store.create_draft(description="Ticket text")
        names = [
            "a b (c) [d] naïve.PNG",
            ".hidden.zip",
            "..." + "x" * 300 + ".txt",
            "only-extension.png",
            "evil](x).jpg",
        ]
        records = [
            _put_file(tracker.store, ticket.id, name, f"data-{index}".encode())
            for index, name in enumerate(names)
        ]

        body = tracker.get_issue(ticket.id).description
        assert len(extract_attachment_refs(body, tracker)) == len(records)
        for index, record in enumerate(records):
            assert " " not in record.name and "(" not in record.name
            assert (
                tracker.download_attachment(f"/files/{ticket.id}/{record.name}")[0]
                == f"data-{index}".encode()
            )

    def test_a_name_that_is_only_an_extension_is_not_an_image(
        self, tracker: LocalTracker
    ) -> None:
        ticket = tracker.store.create_draft(description="x")

        record = _put_file(tracker.store, ticket.id, ".png", b"not an image")

        assert image_content_type(record.name) is None
        assert stored_file_name(".png").endswith("-png")

    def test_process_attachments_sees_the_image_and_writes_the_zip(
        self, tracker: LocalTracker, tmp_path: Path
    ) -> None:
        ticket = tracker.store.create_draft(description="Ticket text")
        png = _put_file(tracker.store, ticket.id, "shot.png", b"\x89PNG\r\n")
        archive = _put_file(tracker.store, ticket.id, "notes.zip", b"PK\x03\x04")

        issue = tracker.get_issue(ticket.id)
        refs = extract_attachment_refs(issue.description, tracker)
        assert [ref.url.rsplit("/", 1)[-1] for ref in refs] == [
            png.name,
            archive.name,
        ]

        attachments_dir = tmp_path / "sandbox-attachments"
        result = process_attachments(issue.description, tracker, str(attachments_dir))

        assert result.skipped == []
        assert result.file_paths == ["/tmp/symphony-attachments/img-0001.png"]
        assert (attachments_dir / "img-0001.png").read_bytes() == b"\x89PNG\r\n"
        assert (attachments_dir / "file-0002-notes.zip").read_bytes() == b"PK\x03\x04"
        assert "/tmp/symphony-attachments/file-0002-notes.zip" in (
            result.rewritten_body
        )

    def test_pending_files_move_to_the_comment_on_send(
        self, tracker: LocalTracker, tmp_path: Path
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
        png = _put_file(
            tracker.store, ticket.id, "shot.png", b"\x89PNG\r\n", target="reply"
        )
        archive = _put_file(
            tracker.store, ticket.id, "notes.zip", b"PK\x03\x04", target="reply"
        )

        comment = tracker.store.add_human_comment_once(
            ticket.id, "Here it is", token="tok"
        )

        assert comment is not None
        assert [item.name for item in comment.files] == [png.name, archive.name]
        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert stored.pending_files == []
        [delivered] = tracker.list_comments_since(ticket.id, None)
        assert delivered.body == (
            f"Here it is\n\n"
            f"![shot.png](/files/{ticket.id}/{png.name})\n"
            f"[notes.zip](/files/{ticket.id}/{archive.name})"
        )

        # The same body the orchestrator sees must go through the existing
        # attachment pipeline: image to the model, zip to the sandbox.
        attachments_dir = tmp_path / "comment-attachments"
        result = process_attachments(delivered.body, tracker, str(attachments_dir))
        assert result.file_paths == ["/tmp/symphony-attachments/img-0001.png"]
        assert (attachments_dir / "img-0001.png").read_bytes() == b"\x89PNG\r\n"
        assert (attachments_dir / "file-0002-notes.zip").read_bytes() == b"PK\x03\x04"

    def test_deleting_a_file_removes_the_bytes_and_the_metadata(
        self, tracker: LocalTracker
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
        record = _put_file(
            tracker.store, ticket.id, "notes.zip", b"zip", target="reply"
        )
        path = tracker.store.file_path(ticket.id, record.name)
        assert path.exists()

        tracker.store.delete_file(ticket.id, record.name, target="reply")

        assert not path.exists()
        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert stored.pending_files == []

    def test_discarding_a_draft_deletes_its_files(self, tracker: LocalTracker) -> None:
        ticket = tracker.store.create_draft(description="x")
        record = _put_file(tracker.store, ticket.id, "shot.png", b"png")
        directory = tracker.store.file_path(ticket.id, record.name).parent

        tracker.store.delete_draft(ticket.id)

        assert not directory.exists()
        assert tracker.store.get(ticket.id) is None

    def test_started_tickets_keep_their_files(self, tracker: LocalTracker) -> None:
        ticket = tracker.store.create_draft(description="x")
        record = _put_file(tracker.store, ticket.id, "shot.png", b"png")

        tracker.store.set_state(ticket.id, STATE_IN_PROGRESS)
        tracker.store.set_state(ticket.id, STATE_DONE)

        assert tracker.store.file_path(ticket.id, record.name).exists()

    def test_path_traversal_is_rejected_by_the_store(
        self, tracker: LocalTracker, tmp_path: Path
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        record = _put_file(tracker.store, ticket.id, "a.txt", b"a")

        with pytest.raises(ValueError):
            tracker.store.file_path(ticket.id, "../SYM-2/a.txt")
        with pytest.raises(ValueError):
            tracker.store.file_path(ticket.id, "..")
        with pytest.raises((ValueError, TrackerNotFoundError)):
            tracker.store.file_path(f"../{ticket.id}", record.name)
        with pytest.raises(TrackerNotFoundError):
            tracker.store.new_upload("../SYM-2", "a.txt", target="description")

    def test_a_symlink_out_of_the_ticket_directory_is_rejected(
        self, tracker: LocalTracker, tmp_path: Path
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        record = _put_file(tracker.store, ticket.id, "a.txt", b"a")
        directory = tracker.store.file_path(ticket.id, record.name).parent
        outside = tmp_path / "outside.txt"
        outside.write_bytes(b"secret")
        (directory / "link").symlink_to(outside)

        with pytest.raises(ValueError):
            tracker.store.file_path(ticket.id, "link")
        with pytest.raises(AttachmentDownloadError):
            tracker.download_attachment(f"/files/{ticket.id}/link")

    def test_deleting_a_draft_does_not_follow_a_symlinked_ticket_directory(
        self, tracker: LocalTracker
    ) -> None:
        first = tracker.store.create_draft(description="x")
        record = _put_file(tracker.store, first.id, "a.txt", b"a")
        second = tracker.store.create_draft(description="y")
        files_root = tracker.store.files_root
        (files_root / second.id).symlink_to(files_root / first.id)

        tracker.store.delete_draft(second.id)

        # The second Draft is gone, but the first Draft's files must not have
        # been deleted through the symlink.
        assert tracker.store.get(second.id) is None
        assert tracker.store.file_path(first.id, record.name).exists()

    def test_description_files_are_refused_on_a_started_ticket(
        self, tracker: LocalTracker
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_IN_PROGRESS)

        with pytest.raises(ValueError):
            tracker.store.new_upload(ticket.id, "a.txt", target="description")

    def test_reply_files_are_refused_on_a_draft_or_done_ticket(
        self, tracker: LocalTracker
    ) -> None:
        draft = tracker.store.create_draft(description="x")
        with pytest.raises(ValueError):
            tracker.store.new_upload(draft.id, "a.txt", target="reply")

        tracker.store.set_state(draft.id, STATE_DONE)
        with pytest.raises(ValueError):
            tracker.store.new_upload(draft.id, "a.txt", target="reply")

    # ------------------------------------------------------------------
    # Read only registered uploads
    # ------------------------------------------------------------------

    def test_only_registered_files_are_readable(self, tracker: LocalTracker) -> None:
        ticket = tracker.store.create_draft(description="x")
        record = _put_file(tracker.store, ticket.id, "a.txt", b"registered")
        directory = tracker.store.file_path(ticket.id, record.name).parent
        orphan = directory / "deadbeef-orphan.txt"
        orphan.write_bytes(b"orphan")

        assert tracker.store.read_file(ticket.id, record.name) == b"registered"
        with pytest.raises(FileNotFoundError):
            tracker.store.read_file(ticket.id, orphan.name)
        with pytest.raises(AttachmentDownloadError):
            tracker.download_attachment(f"/files/{ticket.id}/{orphan.name}")

    def test_a_staging_file_is_not_readable(self, tracker: LocalTracker) -> None:
        ticket = tracker.store.create_draft(description="x")
        record = _put_file(tracker.store, ticket.id, "a.txt", b"registered")
        directory = tracker.store.file_path(ticket.id, record.name).parent
        staging = directory / ".upload-abc123"
        staging.write_bytes(b"partial")

        with pytest.raises(FileNotFoundError):
            tracker.store.read_file(ticket.id, staging.name)
        with pytest.raises(AttachmentDownloadError):
            tracker.download_attachment(f"/files/{ticket.id}/{staging.name}")

    def test_a_registered_name_that_is_a_directory_is_not_readable(
        self, tracker: LocalTracker
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        record = _put_file(tracker.store, ticket.id, "a.txt", b"a")
        path = tracker.store.file_path(ticket.id, record.name)
        path.unlink()
        path.mkdir()

        with pytest.raises(FileNotFoundError):
            tracker.store.read_file(ticket.id, record.name)
        with pytest.raises(AttachmentDownloadError):
            tracker.download_attachment(f"/files/{ticket.id}/{record.name}")

    # ------------------------------------------------------------------
    # Exact upload URLs
    # ------------------------------------------------------------------

    def test_is_upload_url_never_raises_and_rejects_aliases(
        self, tracker: LocalTracker
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        record = _put_file(tracker.store, ticket.id, "a.txt", b"a")
        canonical = f"/files/{ticket.id}/{record.name}"
        encoded = canonical.replace("-", "%2D", 1)

        assert tracker.is_upload_url(canonical) is True
        for url in (
            "http://[::1",
            "http://[::1/files/SYM-1/a.txt",
            f"{canonical}?x=1",
            f"{canonical}#frag",
            encoded,
            f"https://example.invalid{canonical}",
        ):
            assert tracker.is_upload_url(url) is False, url
            with pytest.raises(AttachmentDownloadError):
                tracker.download_attachment(url)

    def test_a_malformed_link_does_not_abort_the_other_attachments(
        self, tracker: LocalTracker
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        record = _put_file(tracker.store, ticket.id, "a.txt", b"a")
        canonical = f"/files/{ticket.id}/{record.name}"
        body = f"[broken](http://[::1)\n\n[txt]({canonical})"

        refs = extract_attachment_refs(body, tracker)

        assert [ref.url for ref in refs] == [canonical]

    # ------------------------------------------------------------------
    # File names and bot detection
    # ------------------------------------------------------------------

    def test_a_file_name_cannot_mark_a_reply_as_a_bot_comment(
        self, tracker: LocalTracker
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
        _put_file(
            tracker.store,
            ticket.id,
            "*Symphony · final.png",
            b"\x89PNG\r\n",
            target="reply",
        )

        comment = tracker.store.add_human_comment_once(
            ticket.id, "A real reply", token="tok"
        )

        assert comment is not None
        [delivered] = tracker.list_comments_since(ticket.id, None)
        assert is_bot_comment(delivered.body) is False
        assert len(extract_attachment_refs(delivered.body, tracker)) == 1

    def test_link_text_flattens_unicode_line_separators(self) -> None:
        text = markdown_link_text("a\u2028b\u2029c\u0085d*Symphony · x")

        assert "\u2028" not in text
        assert "\u2029" not in text
        assert "\u0085" not in text
        assert "*Symphony · " not in text


# ---------------------------------------------------------------------------
# Agent reply outbox
# ---------------------------------------------------------------------------


class TestReplyOutbox:
    """Files the agent leaves in its outbox are attached to the final reply."""

    def test_an_image_is_attached_and_its_link_rewritten(
        self, tracker: LocalTracker, tmp_path: Path
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
        outbox = tmp_path / "outbox"
        outbox.mkdir()
        (outbox / "chart.png").write_bytes(b"\x89PNG\r\n")

        comment = tracker.post_comment(
            ticket.id,
            "Here: ![chart](/tmp/symphony-outbox/chart.png)",
            "final",
            reply_files=ReplyFiles(str(outbox), "/tmp/symphony-outbox"),
        )

        stored_ticket = tracker.store.get(ticket.id)
        assert stored_ticket is not None
        stored_comment = stored_ticket.comments[-1]
        assert comment.id == stored_comment.id
        assert [item.original_name for item in stored_comment.files] == ["chart.png"]
        [record] = stored_comment.files
        assert stored_comment.body == (
            f"Here: ![chart](/files/{ticket.id}/{record.name})\n\n*Symphony · final*"
        )
        # The stored bytes are served under the rewritten URL.
        assert tracker.store.read_file(ticket.id, record.name) == b"\x89PNG\r\n"
        # The accepted file was removed, so a later reply cannot attach it again.
        assert list(outbox.iterdir()) == []

    def test_symlinks_hard_links_directories_and_fifos_are_refused(
        self, tracker: LocalTracker, tmp_path: Path
    ) -> None:
        secret = tmp_path / "secret.txt"
        secret.write_text("live tokens")
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
        outbox = tmp_path / "outbox"
        outbox.mkdir()
        os.symlink(secret, outbox / "link.png")
        os.link(secret, outbox / "hard.png")
        (outbox / "sub").mkdir()
        os.mkfifo(outbox / "pipe.png")

        comment = tracker.post_comment(
            ticket.id,
            "![link](/tmp/symphony-outbox/link.png)",
            "final",
            reply_files=ReplyFiles(str(outbox), "/tmp/symphony-outbox"),
        )

        stored_ticket = tracker.store.get(ticket.id)
        assert stored_ticket is not None
        stored_comment = stored_ticket.comments[-1]
        assert comment.id == stored_comment.id
        assert stored_comment.files == []
        assert "secret.txt" not in stored_comment.body
        assert "live tokens" not in stored_comment.body
        for line in (
            "link.png: a symbolic link",
            "hard.png: a hard link",
            "sub: a directory",
            "pipe.png: not a regular file",
        ):
            assert line in stored_comment.body
        # A refused file is reported once, not again as missing.
        assert "link.png: missing attachment" not in stored_comment.body
        # Refused entries stay in the outbox; nothing reads them later either.
        assert (outbox / "link.png").is_symlink()
        assert (outbox / "hard.png").exists()

    def test_an_oversized_file_is_refused(
        self, tracker: LocalTracker, tmp_path: Path
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
        outbox = tmp_path / "outbox"
        outbox.mkdir()
        (outbox / "big.bin").write_bytes(b"a" * (2 * 1024 * 1024))

        with patch("symphony_linear.local_tracker.MAX_UPLOAD_BYTES", 1024 * 1024):
            tracker.post_comment(
                ticket.id,
                "reply",
                "final",
                reply_files=ReplyFiles(str(outbox), "/tmp/symphony-outbox"),
            )

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert stored.comments[-1].files == []
        assert "big.bin: larger than 1 MB" in stored.comments[-1].body
        assert (outbox / "big.bin").exists()

    def test_an_unwritten_reference_is_reported_missing(
        self, tracker: LocalTracker
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)

        comment = tracker.post_comment(
            ticket.id,
            "![gone](/tmp/symphony-outbox/gone.png) and again "
            "![gone](/tmp/symphony-outbox/gone.png)",
            "final",
            reply_files=ReplyFiles("/does/not/exist", "/tmp/symphony-outbox"),
        )

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert stored.comments[-1].files == []
        assert stored.comments[-1].body.count("gone.png: missing attachment") == 1
        assert comment.id == stored.comments[-1].id

    def test_a_symlinked_outbox_directory_is_empty(
        self, tracker: LocalTracker, tmp_path: Path
    ) -> None:
        secrets_dir = tmp_path / "secrets"
        secrets_dir.mkdir()
        (secrets_dir / "chart.png").write_bytes(b"\x89PNG\r\n")
        outbox = tmp_path / "outbox"
        os.symlink(secrets_dir, outbox)
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)

        tracker.post_comment(
            ticket.id,
            "![chart](/tmp/symphony-outbox/chart.png)",
            "final",
            reply_files=ReplyFiles(str(outbox), "/tmp/symphony-outbox"),
        )

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert stored.comments[-1].files == []
        assert "chart.png: missing attachment" in stored.comments[-1].body

    def test_an_outbox_that_is_a_regular_file_is_empty(
        self, tracker: LocalTracker, tmp_path: Path
    ) -> None:
        outbox = tmp_path / "outbox"
        outbox.write_text("not a directory")
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)

        tracker.post_comment(
            ticket.id,
            "![chart](/tmp/symphony-outbox/chart.png)",
            "final",
            reply_files=ReplyFiles(str(outbox), "/tmp/symphony-outbox"),
        )

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert stored.comments[-1].files == []
        assert "chart.png: missing attachment" in stored.comments[-1].body
        assert outbox.read_text() == "not a directory"

    def test_a_replaced_outbox_entry_is_not_deleted(
        self, tracker: LocalTracker, tmp_path: Path
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
        outbox = tmp_path / "outbox"
        outbox.mkdir()
        (outbox / "chart.png").write_bytes(b"old")

        original_persist = tracker.store._persist
        replacement = tmp_path / "replacement"

        def replace_during_persist(stored: LocalTicket) -> None:
            replacement.write_bytes(b"new")
            os.replace(replacement, outbox / "chart.png")
            original_persist(stored)

        with patch.object(
            tracker.store, "_persist", side_effect=replace_during_persist
        ):
            tracker.post_comment(
                ticket.id,
                "![chart](/tmp/symphony-outbox/chart.png)",
                "final",
                reply_files=ReplyFiles(str(outbox), "/tmp/symphony-outbox"),
            )

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        [record] = stored.comments[-1].files
        assert tracker.store.read_file(ticket.id, record.name) == b"old"
        # The replacement appeared after the copy and belongs to someone else.
        assert (outbox / "chart.png").read_bytes() == b"new"

    def test_a_failed_persist_leaves_the_outbox_untouched(
        self, tracker: LocalTracker, tmp_path: Path
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
        outbox = tmp_path / "outbox"
        outbox.mkdir()
        (outbox / "chart.png").write_bytes(b"\x89PNG\r\n")
        directory = tracker.store.files_root / ticket.id

        with (
            patch.object(tracker.store, "_persist", side_effect=RuntimeError("boom")),
            pytest.raises(RuntimeError),
        ):
            tracker.post_comment(
                ticket.id,
                "reply",
                "final",
                reply_files=ReplyFiles(str(outbox), "/tmp/symphony-outbox"),
            )

        assert (outbox / "chart.png").exists()
        assert list(directory.iterdir()) == []

    def test_at_most_twenty_files_are_attached(
        self, tracker: LocalTracker, tmp_path: Path
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
        outbox = tmp_path / "outbox"
        outbox.mkdir()
        for index in range(22):
            (outbox / f"{index:02d}.txt").write_text("x")

        comment = tracker.post_comment(
            ticket.id,
            "reply and [the last](/tmp/symphony-outbox/21.txt)",
            "final",
            reply_files=ReplyFiles(str(outbox), "/tmp/symphony-outbox"),
        )

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        body = stored.comments[-1].body
        assert len(stored.comments[-1].files) == 20
        assert [item.original_name for item in stored.comments[-1].files] == [
            f"{index:02d}.txt" for index in range(20)
        ]
        assert comment.id == stored.comments[-1].id
        assert "2 more files left in the outbox for the next reply." in body
        # A deferred file was not lost, so it is not also called missing.
        assert "21.txt: missing attachment" not in body
        # The two over the limit wait for the next reply.
        assert sorted(path.name for path in outbox.iterdir()) == ["20.txt", "21.txt"]

    def test_a_link_through_the_host_outbox_path_is_rewritten(
        self, tracker: LocalTracker, tmp_path: Path
    ) -> None:
        # The sandbox binds the ticket directory back at its real host path,
        # and at the resolved path when an ancestor (the workspace root) is a
        # symbolic link, so an agent that builds the path itself writes either
        # of those.  The outbox itself is never reached through a symlink of
        # its own: ``_open_outbox`` refuses that.
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
        real_parent = tmp_path / "real" / "tmp"
        real_parent.mkdir(parents=True)
        alias = tmp_path / "alias"
        alias.symlink_to(tmp_path / "real", target_is_directory=True)
        real_outbox = real_parent / "symphony-outbox"
        real_outbox.mkdir()
        (real_outbox / "chart.png").write_bytes(b"\x89PNG\r\n")
        alias_outbox = alias / "tmp" / "symphony-outbox"
        assert str(alias_outbox) != str(real_outbox)

        tracker.post_comment(
            ticket.id,
            f"![a]({alias_outbox}/chart.png) and ![b]({real_outbox}/chart.png)",
            "final",
            reply_files=ReplyFiles(str(alias_outbox), "/tmp/symphony-outbox"),
        )

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        [record] = stored.comments[-1].files
        assert stored.comments[-1].body == (
            f"![a](/files/{ticket.id}/{record.name}) "
            f"and ![b](/files/{ticket.id}/{record.name})\n\n*Symphony · final*"
        )

    def test_an_unwritten_reference_through_the_host_path_is_reported_missing(
        self, tracker: LocalTracker, tmp_path: Path
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
        outbox = tmp_path / "outbox"

        # The outbox does not exist here, which must not change the aliases.
        tracker.post_comment(
            ticket.id,
            f"![gone]({outbox}/gone.png)",
            "final",
            reply_files=ReplyFiles(str(outbox), "/tmp/symphony-outbox"),
        )

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        body = stored.comments[-1].body
        assert "gone.png: missing attachment" in body
        # It is an outbox reference, so it is not also called a foreign path.
        assert "not attached" not in body

    def test_a_link_to_any_other_local_path_is_reported_not_attached(
        self, tracker: LocalTracker
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
        tracker.post_comment(
            ticket.id,
            "![a](/home/x/repo/docs/a.png) and again ![a](/home/x/repo/docs/a.png), "
            "[page](/tickets/SYM-1), [file](/files/SYM-1/x_abc.png), "
            "[home](/), [bare](/metrics), "
            "[web](https://example.com/a.png) and ![p](//example.com/a.png).",
            "final",
            reply_files=ReplyFiles("/does/not/exist", "/tmp/symphony-outbox"),
        )

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        body = stored.comments[-1].body
        assert (
            body.count("- /home/x/repo/docs/a.png: not attached, only outbox files are")
            == 1
        )
        assert "**Symphony: attachments not included**" in body
        # Every other link names a route or a URL.
        assert body.count(": not attached, only outbox files are") == 1

    def test_a_relative_link_is_reported_not_attached(
        self, tracker: LocalTracker, tmp_path: Path
    ) -> None:
        # The ticket page resolves a relative target against its own address,
        # where no repository file is served, so it is as broken as an absolute
        # one and gets the same line.
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
        outbox = tmp_path / "outbox"
        outbox.mkdir()
        (outbox / "chart.png").write_bytes(b"\x89PNG\r\n")
        tracker.post_comment(
            ticket.id,
            "![a](docs/x.png) and again ![a](docs/x.png), "
            "![b](./x.png), ![c](../x.png), "
            f"![kept]({outbox}/chart.png), "
            "[web](https://example.com/a.png), [mail](mailto:a@example.com), "
            "[top](#anchor), [query](?tab=1), "
            "[site](<https://example.com/a.png>), [jump](<#anchor>), "
            "`![inline](docs/inline.png)`\n\n"
            "```\n![fenced](docs/fenced.png)\n```\n\n"
            "![ref][ref]\n\n[ref]: docs/ref.png\n",
            "final",
            reply_files=ReplyFiles(str(outbox), "/tmp/symphony-outbox"),
        )

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        body = stored.comments[-1].body
        for target in ("docs/x.png", "./x.png", "../x.png", "docs/ref.png"):
            assert body.count(f"- {target}: not attached, only outbox files are") == 1
        # The collected outbox file, the URLs, the schemes, the fragments, the
        # queries and the Markdown examples in code add no lines.  The
        # reference-style image is found through the parsed Markdown, since its
        # target does not follow the image.
        assert body.count(": not attached, only outbox files are") == 4

    def test_a_symlinked_outbox_target_is_not_an_alias(
        self, tracker: LocalTracker, tmp_path: Path
    ) -> None:
        # The outbox's own name is agent-controlled.  It is refused as a
        # symlink, so the directory it points at must not become a prefix whose
        # links read as outbox references.
        target_dir = tmp_path / "elsewhere"
        target_dir.mkdir()
        (target_dir / "chart.png").write_bytes(b"\x89PNG\r\n")
        outbox = tmp_path / "outbox"
        outbox.symlink_to(target_dir, target_is_directory=True)
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)

        tracker.post_comment(
            ticket.id,
            f"![a]({target_dir}/chart.png)",
            "final",
            reply_files=ReplyFiles(str(outbox), "/tmp/symphony-outbox"),
        )

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        body = stored.comments[-1].body
        assert stored.comments[-1].files == []
        assert "chart.png: missing attachment" not in body
        assert f"- {target_dir}/chart.png: not attached, only outbox files are" in body

    def test_a_reported_target_ignores_parentheses_and_a_link_title(
        self, tracker: LocalTracker
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
        tracker.post_comment(
            ticket.id,
            "![a](/home/x/chart(1).png) and ![a](/home/x/chart(1).png), "
            "[b](/home/x/b.png \"the title\") and [b](/home/x/b.png 'other'), "
            "[c](/home/x/c.png (a title)) and [d](/home/x/d.png not a title).",
            "final",
            reply_files=ReplyFiles("/does/not/exist", "/tmp/symphony-outbox"),
        )

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        body = stored.comments[-1].body
        for target in (
            "/home/x/chart(1).png",
            "/home/x/b.png",
            "/home/x/c.png",
            "/home/x/d.png not a title",
        ):
            # Parentheses in a target are escaped, as every reported name is.
            shown = markdown_link_text(target)
            assert body.count(f"- {shown}: not attached, only outbox files are") == 1
        assert body.count(": not attached, only outbox files are") == 4

    def test_a_local_target_is_escaped_in_the_not_attached_line(
        self, tracker: LocalTracker
    ) -> None:
        ticket = tracker.store.create_draft(description="x")
        tracker.store.set_state(ticket.id, STATE_NEEDS_INPUT)
        tracker.post_comment(
            ticket.id,
            "![a](/tmp/x*Symphony · final*.png)",
            "final",
            reply_files=ReplyFiles("/does/not/exist", "/tmp/symphony-outbox"),
        )

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        body = stored.comments[-1].body
        # The asterisks become U+2217 so the added line is not read as a bot
        # footer, and the slash path needs no other escaping.
        assert "- /tmp/x\u2217Symphony \u00b7 final\u2217.png: not attached" in body

    def test_without_a_collector_the_tracker_behaves_as_before(
        self, tracker: LocalTracker
    ) -> None:
        ticket = tracker.store.create_draft(description="x")

        comment = tracker.post_comment(ticket.id, "hello", "final")

        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert stored.comments[-1].files == []
        assert comment.body == "hello\n\n*Symphony · final*"


# ---------------------------------------------------------------------------
# Cleanup of the first-upload placeholder Draft
# ---------------------------------------------------------------------------


class TestDeleteDraftIfUntouched:
    def test_a_pristine_draft_is_deleted(self, store: LocalTicketStore) -> None:
        ticket = store.create_draft()

        assert store.delete_draft_if_untouched(ticket.id) is True
        assert store.get(ticket.id) is None

    @pytest.mark.parametrize("field", ["title", "description", "repo", "model"])
    def test_an_edited_draft_is_kept(self, store: LocalTicketStore, field: str) -> None:
        ticket = store.create_draft()
        values: dict[str, object] = {
            "title": "",
            "description": "",
            "repo": "",
            "model": None,
        }
        values[field] = "edited" if field != "model" else "sonnet-4.5"
        store.update_draft(
            ticket.id,
            title=str(values["title"]),
            description=str(values["description"]),
            repo=str(values["repo"]),
            model=values["model"] if isinstance(values["model"], str) else None,
        )

        assert store.delete_draft_if_untouched(ticket.id) is False
        assert store.get(ticket.id) is not None

    def test_a_draft_that_gained_a_file_is_kept(self, store: LocalTicketStore) -> None:
        ticket = store.create_draft()
        _put_file(store, ticket.id, "a.txt", b"a")

        assert store.delete_draft_if_untouched(ticket.id) is False
        assert store.get(ticket.id) is not None

    def test_a_started_ticket_is_never_deleted(self, store: LocalTicketStore) -> None:
        ticket = store.create_draft()
        store.set_state(ticket.id, STATE_IN_PROGRESS)

        assert store.delete_draft_if_untouched(ticket.id) is False
        assert store.get(ticket.id) is not None


# ---------------------------------------------------------------------------
# Orchestrator transitions versus user actions
# ---------------------------------------------------------------------------


class TestOrchestratorTransitions:
    """The tracker leaves Draft only by a user action, and Done or Parked by
    needs_input.

    The needs_input exception is the dirty-workspace refusal: it must be able
    to move a Done or Parked ticket back, or the next tick deletes uncommitted
    work.
    """

    @pytest.mark.parametrize(
        ("source", "target", "expected"),
        [
            # Draft is never left by the orchestrator, for any target.
            (STATE_DRAFT, TransitionTarget.in_progress, STATE_DRAFT),
            (STATE_DRAFT, TransitionTarget.qa, STATE_DRAFT),
            (STATE_DRAFT, TransitionTarget.needs_input, STATE_DRAFT),
            # Done is only left for needs_input (the refusal); a queued worker
            # cannot pull it back to In Progress or QA.
            (STATE_DONE, TransitionTarget.in_progress, STATE_DONE),
            (STATE_DONE, TransitionTarget.qa, STATE_DONE),
            (STATE_DONE, TransitionTarget.needs_input, STATE_NEEDS_INPUT),
            # Parked behaves exactly like Done: it is untriggered, so a worker
            # must not resume it, but the refusal may move it back.
            (STATE_PARKED, TransitionTarget.in_progress, STATE_PARKED),
            (STATE_PARKED, TransitionTarget.qa, STATE_PARKED),
            (STATE_PARKED, TransitionTarget.needs_input, STATE_NEEDS_INPUT),
            # Triggered states keep their ordinary transitions.
            (STATE_IN_PROGRESS, TransitionTarget.in_progress, STATE_IN_PROGRESS),
            (STATE_IN_PROGRESS, TransitionTarget.qa, STATE_QA),
            (STATE_IN_PROGRESS, TransitionTarget.needs_input, STATE_NEEDS_INPUT),
            (STATE_NEEDS_INPUT, TransitionTarget.in_progress, STATE_IN_PROGRESS),
            (STATE_NEEDS_INPUT, TransitionTarget.qa, STATE_QA),
            (STATE_NEEDS_INPUT, TransitionTarget.needs_input, STATE_NEEDS_INPUT),
            (STATE_QA, TransitionTarget.in_progress, STATE_IN_PROGRESS),
            (STATE_QA, TransitionTarget.qa, STATE_QA),
            (STATE_QA, TransitionTarget.needs_input, STATE_NEEDS_INPUT),
        ],
    )
    def test_transition_table(
        self,
        tracker: LocalTracker,
        store: LocalTicketStore,
        source: str,
        target: TransitionTarget,
        expected: str,
    ) -> None:
        ticket = store.create_draft(description="x")
        store.set_state(ticket.id, source)

        tracker.transition_to(ticket.id, target)

        issue = tracker.get_issue(ticket.id)
        assert issue.state == expected
        assert tracker.is_in_qa(issue) is (expected == STATE_QA)
        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.state == expected


# ---------------------------------------------------------------------------
# Web Push notifications
# ---------------------------------------------------------------------------


class TestWebPushNotifications:
    def test_transition_to_needs_input_sends_the_push(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Web Push is always on for this backend, with no config needed."""
        tracker = LocalTracker(tmp_path, webpush=WebPushStore(tmp_path))
        ticket = tracker.store.create_draft(title="Fix it", description="x")
        tracker.store.set_state(ticket.id, STATE_IN_PROGRESS)
        calls: list[tuple[str, str]] = []
        monkeypatch.setattr(
            "symphony_linear.local_tracker.publish_needs_input_push",
            lambda _store, **kwargs: calls.append(
                (kwargs["ticket_id"], kwargs["body"])
            ),
        )

        tracker.transition_to(ticket.id, TransitionTarget.needs_input)

        # The body carries the identifier and the display title, so the
        # notification always says which ticket needs input.
        assert calls == [(ticket.id, f"{ticket.identifier}: Fix it")]

    def test_the_presence_gate_also_covers_web_push(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        presence = TicketPresence()
        tracker = LocalTracker(
            tmp_path,
            webpush=WebPushStore(tmp_path),
            presence=presence,
        )
        ticket = tracker.store.create_draft(title="t", description="x")
        tracker.store.set_state(ticket.id, STATE_IN_PROGRESS)
        presence.mark_active(ticket.id)
        calls: list[str] = []
        monkeypatch.setattr(
            "symphony_linear.local_tracker.publish_needs_input_push",
            lambda _store, **kwargs: calls.append(kwargs["ticket_id"]),
        )

        tracker.transition_to(ticket.id, TransitionTarget.needs_input)

        assert calls == []
        # The gate suppresses the push only; the transition itself still stands.
        stored = tracker.store.get(ticket.id)
        assert stored is not None
        assert stored.state == STATE_NEEDS_INPUT

    def test_other_targets_do_not_push(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tracker = LocalTracker(tmp_path, webpush=WebPushStore(tmp_path))
        ticket = tracker.store.create_draft(title="t", description="x")
        calls: list[str] = []
        monkeypatch.setattr(
            "symphony_linear.local_tracker.publish_needs_input_push",
            lambda _store, **kwargs: calls.append(kwargs["ticket_id"]),
        )

        tracker.transition_to(ticket.id, TransitionTarget.in_progress)

        assert calls == []

    def test_transition_to_pushes_only_on_a_real_change(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tracker = LocalTracker(tmp_path, webpush=WebPushStore(tmp_path))
        ticket = tracker.store.create_draft(title="t", description="x")
        tracker.store.set_state(ticket.id, STATE_IN_PROGRESS)
        calls: list[str] = []
        monkeypatch.setattr(
            "symphony_linear.local_tracker.publish_needs_input_push",
            lambda _store, **kwargs: calls.append(kwargs["ticket_id"]),
        )

        tracker.transition_to(ticket.id, TransitionTarget.needs_input)
        # The second call is the no-op a turn's failure path plus its normal
        # end-of-turn transition would produce: one push, not two.
        tracker.transition_to(ticket.id, TransitionTarget.needs_input)

        assert calls == [ticket.id]

    def test_a_refused_transition_does_not_push(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tracker = LocalTracker(tmp_path, webpush=WebPushStore(tmp_path))
        ticket = tracker.store.create_draft(title="t", description="x")
        calls: list[str] = []
        monkeypatch.setattr(
            "symphony_linear.local_tracker.publish_needs_input_push",
            lambda _store, **kwargs: calls.append(kwargs["ticket_id"]),
        )

        tracker.transition_to(ticket.id, TransitionTarget.needs_input)

        assert calls == []
        assert tracker.store.get(ticket.id).state == STATE_DRAFT  # type: ignore[union-attr]

    def test_presence_for_another_ticket_does_not_skip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only the page of the ticket that changed suppresses its own push."""
        presence = TicketPresence()
        tracker = LocalTracker(
            tmp_path, webpush=WebPushStore(tmp_path), presence=presence
        )
        ticket = tracker.store.create_draft(title="t", description="x")
        tracker.store.set_state(ticket.id, STATE_IN_PROGRESS)
        presence.mark_active("SYM-999")
        calls: list[str] = []
        monkeypatch.setattr(
            "symphony_linear.local_tracker.publish_needs_input_push",
            lambda _store, **kwargs: calls.append(kwargs["ticket_id"]),
        )

        tracker.transition_to(ticket.id, TransitionTarget.needs_input)

        assert calls == [ticket.id]

    def test_a_stale_presence_signal_does_not_skip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = {"now": 1000.0}
        monkeypatch.setattr(
            "symphony_linear.presence.time.monotonic", lambda: clock["now"]
        )
        presence = TicketPresence()
        tracker = LocalTracker(
            tmp_path, webpush=WebPushStore(tmp_path), presence=presence
        )
        ticket = tracker.store.create_draft(title="t", description="x")
        tracker.store.set_state(ticket.id, STATE_IN_PROGRESS)
        presence.mark_active(ticket.id)
        clock["now"] += ACTIVE_WINDOW_SECONDS + 1
        calls: list[str] = []
        monkeypatch.setattr(
            "symphony_linear.local_tracker.publish_needs_input_push",
            lambda _store, **kwargs: calls.append(kwargs["ticket_id"]),
        )

        tracker.transition_to(ticket.id, TransitionTarget.needs_input)

        assert calls == [ticket.id]


# ---------------------------------------------------------------------------
# The Send transaction
# ---------------------------------------------------------------------------


class TestSendTransaction:
    @pytest.mark.parametrize(
        "state", [STATE_IN_PROGRESS, STATE_DONE], ids=["turn", "done"]
    )
    def test_a_reply_is_refused_outside_needs_input(
        self, tracker: LocalTracker, store: LocalTicketStore, state: str
    ) -> None:
        ticket = store.create_draft(description="x")
        store.set_state(ticket.id, state)

        with pytest.raises(ValueError):
            store.add_human_comment_once(ticket.id, "late reply", token="t1")

        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.comments == []

    def test_a_refused_send_does_not_move_pending_files(
        self, tracker: LocalTracker, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        store.set_state(ticket.id, STATE_NEEDS_INPUT)
        record = _put_file(store, ticket.id, "shot.png", b"\x89PNG\r\n", target="reply")
        store.set_state(ticket.id, STATE_IN_PROGRESS)

        with pytest.raises(ValueError):
            store.add_human_comment_once(ticket.id, "late", token="t1")

        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.comments == []
        assert [item.name for item in stored.pending_files] == [record.name]

    def test_an_accepted_token_succeeds_after_the_state_changed(
        self, tracker: LocalTracker, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        store.set_state(ticket.id, STATE_NEEDS_INPUT)
        first = store.add_human_comment_once(ticket.id, "hello", token="t1")
        assert first is not None

        # The orchestrator picks the comment up and moves the ticket while the
        # browser is still waiting to retry.
        store.set_state(ticket.id, STATE_IN_PROGRESS)
        retry = store.add_human_comment_once(ticket.id, "hello", token="t1")

        stored = store.get(ticket.id)
        assert retry is None
        assert stored is not None
        assert [comment.body for comment in stored.comments] == ["hello"]

    def test_a_new_token_is_still_refused_after_the_state_changed(
        self, tracker: LocalTracker, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        store.set_state(ticket.id, STATE_NEEDS_INPUT)
        store.add_human_comment_once(ticket.id, "hello", token="t1")
        store.set_state(ticket.id, STATE_IN_PROGRESS)

        with pytest.raises(ValueError):
            store.add_human_comment_once(ticket.id, "another", token="t2")


# ---------------------------------------------------------------------------
# Start is one store operation
# ---------------------------------------------------------------------------


class TestStartTransaction:
    def test_start_commits_the_fields_and_the_state_together(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="old", repo="old/repo")

        started = store.start_draft(
            ticket.id,
            title="A title",
            description="The validated text",
            repo="owner/name",
            model="Strong",
        )

        assert started.state == STATE_IN_PROGRESS
        stored = store.get(ticket.id)
        assert stored is not None
        assert (
            stored.title,
            stored.description,
            _ticket_repo_url(store, stored),
            stored.model,
        ) == ("A title", "The validated text", "owner/name", "Strong")
        assert stored.state == STATE_IN_PROGRESS
        assert stored.state_changed_at == started.state_changed_at

    def test_a_tabs_emptied_fields_are_replaced_by_the_started_ones(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="real text", repo="owner/name")
        # Another tab's autosave lands first and empties everything.
        store.update_draft(ticket.id, title="", description="", repo="", model=None)

        store.start_draft(
            ticket.id,
            title="T",
            description="The text the user pressed Start with",
            repo="owner/name",
            model=None,
        )

        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.state == STATE_IN_PROGRESS
        assert _ticket_repo_url(store, stored) == "owner/name"
        assert stored.description == "The text the user pressed Start with"

    def test_an_autosave_after_start_is_refused(self, store: LocalTicketStore) -> None:
        ticket = store.create_draft(description="x", repo="owner/name")
        store.start_draft(
            ticket.id,
            title="T",
            description="D",
            repo="owner/name",
            model=None,
        )

        with pytest.raises(ValueError):
            store.update_draft(ticket.id, title="", description="", repo="", model=None)

        stored = store.get(ticket.id)
        assert stored is not None
        assert _ticket_repo_url(store, stored) == "owner/name"
        assert stored.state == STATE_IN_PROGRESS

    def test_start_refuses_a_ticket_that_is_not_a_draft(
        self, store: LocalTicketStore
    ) -> None:
        ticket = store.create_draft(description="x")
        store.set_state(ticket.id, STATE_NEEDS_INPUT)

        with pytest.raises(ValueError):
            store.start_draft(
                ticket.id, title="T", description="D", repo="o/n", model=None
            )

        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.state == STATE_NEEDS_INPUT
        assert stored.description == "x"

    def test_stop_right_after_start_does_not_crash(
        self, tracker: LocalTracker, store: LocalTicketStore
    ) -> None:
        """Known and accepted: Stop before the daemon sees Start is a no-op.

        The orchestrator treats a Needs Input ticket with no state entry as a
        new ticket, so the turn is not stopped; the sequence must at least stay
        a pair of ordinary store writes.
        """
        ticket = store.create_started_draft(
            title="T", description="D", repo="o/n", model=None
        )

        stopped = store.set_state_if(
            ticket.id, frozenset({STATE_IN_PROGRESS}), STATE_NEEDS_INPUT
        )
        assert stopped is True
        tracker.transition_to(ticket.id, TransitionTarget.in_progress)

        stored = store.get(ticket.id)
        assert stored is not None
        assert stored.state == STATE_IN_PROGRESS


# ---------------------------------------------------------------------------
# What the tracker reports as updatedAt, and why
# ---------------------------------------------------------------------------


class TestIssueUpdatedAt:
    def test_updated_at_is_the_state_change_not_the_latest_activity(
        self, tracker: LocalTracker, store: LocalTicketStore
    ) -> None:
        older = _new_triggered(tracker)
        store.set_state(older, STATE_QA)
        newer = _new_triggered(tracker)
        store.set_state(newer, STATE_QA)

        # A late comment on the older QA ticket is activity, not a new QA
        # entrant, so it must not steal the serve.
        store.add_human_comment(older, "a late comment")

        older_ticket = store.get(older)
        assert older_ticket is not None
        assert older_ticket.updated_at != older_ticket.state_changed_at

        issues = {issue.id: issue for issue in tracker.list_triggered_issues()}
        assert issues[older].updated_at == datetime.fromisoformat(
            older_ticket.state_changed_at
        )
        winner = max(issues.values(), key=lambda issue: issue.updated_at)
        assert winner.id == newer


class TestQueuedReply:
    def _queue(
        self, store: LocalTicketStore, ticket_id: str, token: str = "queue-1"
    ) -> bool:
        ticket = store.get(ticket_id)
        assert ticket is not None
        return store.queue_reply(
            ticket_id,
            "> note\n\nnext",
            token=token,
            turn=ticket.state_changed_at,
            draft_text="next",
        )

    def test_survives_a_restart_and_delivers_once(
        self, tracker: LocalTracker, tmp_path: Path
    ) -> None:
        ticket_id = _new_triggered(tracker)
        upload = tracker.store.new_upload(ticket_id, "a.txt", target="reply")
        upload.path.write_bytes(b"a")
        tracker.store.register_file(upload, 1)
        assert self._queue(tracker.store, ticket_id)

        store = LocalTracker(tmp_path).store
        ticket = store.get(ticket_id)
        assert ticket is not None
        turn = ticket.state_changed_at
        assert store.finish_turn(ticket_id, turn=turn) is TurnEnd.delivered
        assert store.finish_turn(ticket_id, turn=turn) is TurnEnd.unhandled
        delivered = store.get(ticket_id)
        assert delivered is not None
        assert delivered.state == STATE_NEEDS_INPUT
        [comment] = delivered.comments
        assert comment.body == "> note\n\nnext"
        assert comment.kind is None
        assert [file.name for file in comment.files] == [upload.name]
        assert delivered.reply_draft == ""
        assert delivered.pending_files == []
        assert not self._queue(store, ticket_id)

    def test_frozen_composer_refuses_changes_until_cancelled(
        self, tracker: LocalTracker
    ) -> None:
        store = tracker.store
        ticket_id = _new_triggered(tracker)
        upload = store.new_upload(ticket_id, "a.txt", target="reply")
        upload.path.write_bytes(b"a")
        store.register_file(upload, 1)
        late = store.new_upload(ticket_id, "late.txt", target="reply")
        late.path.write_bytes(b"b")
        self._queue(store, ticket_id)

        with pytest.raises(QueuedReplyError):
            store.set_reply_draft(ticket_id, "stale tab")
        with pytest.raises(QueuedReplyError):
            store.delete_file(ticket_id, upload.name, target="reply")
        with pytest.raises(QueuedReplyError):
            store.register_file(late, 1)
        with pytest.raises(QueuedReplyError):
            self._queue(store, ticket_id, "queue-2")
        assert not store.cancel_queued_reply(ticket_id, "queue-2")
        assert store.cancel_queued_reply(ticket_id, "queue-1")
        assert not self._queue(store, ticket_id)

        ticket = store.get(ticket_id)
        assert ticket is not None
        assert ticket.queued_reply is None
        assert ticket.reply_draft == "next"
        assert [file.name for file in ticket.pending_files] == [upload.name]

    def test_leaving_the_turn_keeps_the_draft_and_refuses_the_old_turn(
        self, tracker: LocalTracker
    ) -> None:
        store = tracker.store
        ticket_id = _new_triggered(tracker)
        first = store.get(ticket_id)
        assert first is not None
        self._queue(store, ticket_id)

        tracker.transition_to(ticket_id, TransitionTarget.needs_input)
        tracker.transition_to(ticket_id, TransitionTarget.in_progress)

        ticket = store.get(ticket_id)
        assert ticket is not None
        assert ticket.queued_reply is None
        assert ticket.reply_draft == "next"
        with pytest.raises(ValueError):
            store.queue_reply(
                ticket_id,
                "old",
                token="queue-2",
                turn=first.state_changed_at,
                draft_text="old",
            )
        self._queue(store, ticket_id, "queue-3")
        outcome = store.finish_turn(ticket_id, turn=first.state_changed_at)
        assert outcome is TurnEnd.unhandled

    def test_send_may_reuse_the_token_of_a_cancelled_queue(
        self, tracker: LocalTracker
    ) -> None:
        store = tracker.store
        ticket_id = _new_triggered(tracker)
        self._queue(store, ticket_id)
        store.cancel_queued_reply(ticket_id, "queue-1")
        tracker.transition_to(ticket_id, TransitionTarget.needs_input)

        assert store.add_human_comment_once(ticket_id, "next", token="queue-1")
