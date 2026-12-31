"""Tests for the shared versioned workspace database and legacy import."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

import symphony_linear.db as db_module
from symphony_linear.db import (
    DATABASE_FILE_NAME,
    SCHEMA_VERSION,
    DatabaseError,
    LegacyImport,
    LegacyImportError,
    SchemaVersionError,
    WorkspaceDatabase,
    database_path,
)
from symphony_linear.local_tracker import LocalTicketStore
from symphony_linear.local_tracker import legacy_import as legacy_ticket_import
from symphony_linear.state import StateManager, legacy_state_import
from symphony_linear.webpush import WebPushStore
from symphony_linear.webpush import legacy_import as legacy_webpush_import
from tests.test_local_tracker import _legacy_ticket_payload
from tests.test_state import _legacy_document, _make_ticket
from tests.test_webpush import _Subscriber, _legacy_key_pair
from tests.test_webpush import _write_legacy as write_legacy_webpush

_EXPECTED_TABLES = {
    "legacy_imports",
    "state_tickets",
    "state_sessions",
    "state_meta",
    "local_tickets",
    "local_projects",
    "local_counter",
    "push_vapid",
    "push_subscriptions",
}


def _table_names(connection: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }


class TestSchema:
    def test_constructing_the_database_writes_nothing(self, tmp_path: Path) -> None:
        db = WorkspaceDatabase(database_path(tmp_path))

        assert db.path == tmp_path / DATABASE_FILE_NAME
        assert not db.path.exists()

    def test_the_first_transaction_creates_the_versioned_schema(
        self, tmp_path: Path
    ) -> None:
        db = WorkspaceDatabase(database_path(tmp_path))

        with db.transaction() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == (
                SCHEMA_VERSION
            )
            assert _table_names(connection) == _EXPECTED_TABLES
            assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            for suffix in ("", "-wal", "-shm"):
                sibling = Path(f"{db.path}{suffix}")
                assert stat.S_IMODE(sibling.stat().st_mode) == 0o600

        # A database created for the first time is private, like the JSON
        # files the daemon used to write through a 0600 temporary file.
        assert stat.S_IMODE(db.path.stat().st_mode) == 0o600

    def test_an_existing_broad_database_is_made_private_before_use(
        self, tmp_path: Path
    ) -> None:
        path = database_path(tmp_path)
        with WorkspaceDatabase(path).transaction():
            pass
        path.chmod(0o644)

        with WorkspaceDatabase(path).transaction() as connection:
            connection.execute(
                "INSERT INTO state_meta (key, value) VALUES ('written', 'yes')"
            )

        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def test_a_symbolic_link_database_is_refused(self, tmp_path: Path) -> None:
        target = tmp_path / "target"
        target.write_bytes(b"not a database")
        path = database_path(tmp_path)
        path.symlink_to(target)

        with pytest.raises(DatabaseError):
            with WorkspaceDatabase(path).transaction():
                pass

        assert target.read_bytes() == b"not a database"

    def test_a_non_regular_database_is_refused(self, tmp_path: Path) -> None:
        path = database_path(tmp_path)
        path.mkdir()

        with pytest.raises(DatabaseError):
            with WorkspaceDatabase(path).transaction():
                pass

    def test_a_hard_linked_database_is_refused(self, tmp_path: Path) -> None:
        path = database_path(tmp_path)
        with WorkspaceDatabase(path).transaction():
            pass
        os.link(path, tmp_path / "second-name.db")

        with pytest.raises(DatabaseError):
            with WorkspaceDatabase(path).transaction():
                pass

    def test_existing_files_are_not_opened_directly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = database_path(tmp_path)
        with WorkspaceDatabase(path).transaction() as connection:
            connection.execute(
                "INSERT INTO state_meta (key, value) VALUES ('first', 'yes')"
            )

        protected = {str(path), f"{path}-wal", f"{path}-shm"}
        real_open = os.open

        def guarded_open(
            file: str | bytes | os.PathLike[str] | os.PathLike[bytes],
            flags: int,
            *args: Any,
            **kwargs: Any,
        ) -> int:
            if str(file) in protected:
                raise AssertionError(f"raw open of a live SQLite file: {file!r}")
            return real_open(file, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", guarded_open)

        with WorkspaceDatabase(path).transaction() as connection:
            connection.execute(
                "INSERT INTO state_meta (key, value) VALUES ('second', 'yes')"
            )

    def test_a_sidecar_that_vanishes_between_check_and_chmod_is_ignored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = database_path(tmp_path)
        with WorkspaceDatabase(path).transaction():
            pass
        real_chmod = os.chmod

        def vanishing_chmod(
            target: str | bytes | os.PathLike[str] | os.PathLike[bytes],
            mode: int,
            *args: Any,
            **kwargs: Any,
        ) -> None:
            if str(target).endswith(("-wal", "-shm")):
                raise FileNotFoundError(target)
            real_chmod(target, mode, *args, **kwargs)

        monkeypatch.setattr(os, "chmod", vanishing_chmod)

        with WorkspaceDatabase(path).transaction() as connection:
            connection.execute(
                "INSERT INTO state_meta (key, value) VALUES ('survived', 'yes')"
            )

        with WorkspaceDatabase(path).transaction() as connection:
            assert (
                connection.execute(
                    "SELECT value FROM state_meta WHERE key = 'survived'"
                ).fetchone()[0]
                == "yes"
            )

    def test_a_newer_schema_is_refused_and_left_untouched(self, tmp_path: Path) -> None:
        path = database_path(tmp_path)
        with WorkspaceDatabase(path).transaction():
            pass
        raw = sqlite3.connect(path)
        raw.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        raw.commit()
        raw.close()

        with pytest.raises(SchemaVersionError):
            with WorkspaceDatabase(path).transaction():
                pass

        raw = sqlite3.connect(path)
        try:
            assert raw.execute("PRAGMA user_version").fetchone()[0] == (
                SCHEMA_VERSION + 1
            )
            assert _table_names(raw) == _EXPECTED_TABLES
        finally:
            raw.close()

    def test_version_one_projects_migrate_to_ids_in_insertion_order(
        self, tmp_path: Path
    ) -> None:
        path = database_path(tmp_path)
        raw = sqlite3.connect(path)
        try:
            for statement in db_module._MIGRATIONS[0]:
                raw.execute(statement)
            raw.execute("PRAGMA user_version = 1")
            raw.execute(
                "INSERT INTO local_projects (url, name) VALUES (?, ?)",
                ("owner/name", "Widgets"),
            )
            raw.execute(
                "INSERT INTO local_projects (url, name) VALUES (?, ?)",
                ("https://example.com/team/project.git", "team/project"),
            )
            raw.commit()
        finally:
            raw.close()

        with WorkspaceDatabase(path).transaction() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == (
                SCHEMA_VERSION
            )
            assert [
                tuple(row)
                for row in connection.execute(
                    "SELECT id, url, name, archived FROM local_projects ORDER BY id"
                )
            ] == [
                (1, "owner/name", "Widgets", 0),
                (2, "https://example.com/team/project.git", "team/project", 0),
            ]

    def test_a_failed_schema_migration_rolls_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            db_module,
            "_MIGRATIONS",
            (
                (
                    "CREATE TABLE created_before_the_failure (id INTEGER)",
                    "CREATE TABLE broken (",
                ),
            ),
        )
        monkeypatch.setattr(db_module, "SCHEMA_VERSION", 1)
        path = database_path(tmp_path)

        with pytest.raises(sqlite3.OperationalError):
            with WorkspaceDatabase(path).transaction():
                pass

        raw = sqlite3.connect(path)
        try:
            assert raw.execute("PRAGMA user_version").fetchone()[0] == 0
            assert "created_before_the_failure" not in _table_names(raw)
        finally:
            raw.close()


class TestTransactions:
    def test_an_exception_rolls_the_whole_transaction_back(
        self, tmp_path: Path
    ) -> None:
        db = WorkspaceDatabase(database_path(tmp_path))

        with pytest.raises(RuntimeError):
            with db.transaction() as connection:
                connection.execute(
                    "INSERT INTO legacy_imports (name, imported_at) VALUES ('x', 'now')"
                )
                raise RuntimeError("boom")

        with db.transaction() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM legacy_imports").fetchone()[0]
                == 0
            )

    def test_concurrent_workers_serialise_read_modify_write(
        self, tmp_path: Path
    ) -> None:
        db = WorkspaceDatabase(database_path(tmp_path))

        workers = 8
        increments = 5
        barrier = threading.Barrier(workers)

        def increment() -> None:
            barrier.wait()
            for _ in range(increments):
                with db.transaction() as connection:
                    row = connection.execute(
                        "SELECT value FROM state_meta WHERE key = 'counter'"
                    ).fetchone()
                    value = int(row[0]) if row is not None else 0
                    connection.execute(
                        "INSERT INTO state_meta (key, value) VALUES ('counter', ?) "
                        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                        (str(value + 1),),
                    )

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(lambda _: increment(), range(workers)))

        with db.transaction() as connection:
            assert connection.execute(
                "SELECT value FROM state_meta WHERE key = 'counter'"
            ).fetchone()[0] == str(workers * increments)


class TestLegacyImport:
    def test_no_sources_do_not_create_the_database(self, tmp_path: Path) -> None:
        db = WorkspaceDatabase(database_path(tmp_path))

        assert db.import_legacy([]) == ()
        assert not db.path.exists()

    def test_an_import_runs_once_and_survives_a_restart(self, tmp_path: Path) -> None:
        legacy = tmp_path / "state.json"
        legacy_text = '{"tickets": []}'
        legacy.write_text(legacy_text)
        calls: list[str] = []

        def importer(connection: sqlite3.Connection) -> None:
            calls.append("state")
            connection.execute(
                "INSERT INTO state_meta (key, value) VALUES ('imported', 'yes')"
            )

        db = WorkspaceDatabase(database_path(tmp_path))
        imported = db.import_legacy([LegacyImport("state.json", importer)])

        assert imported == ("state.json",)
        assert calls == ["state"]
        assert legacy.read_text() == legacy_text

        restarted = WorkspaceDatabase(database_path(tmp_path))
        assert restarted.import_legacy([LegacyImport("state.json", importer)]) == ()
        assert calls == ["state"]

        with restarted.transaction() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM legacy_imports").fetchone()[0]
                == 1
            )

    def test_a_failing_import_rolls_back_every_source(self, tmp_path: Path) -> None:
        db = WorkspaceDatabase(database_path(tmp_path))

        def first(connection: sqlite3.Connection) -> None:
            connection.execute(
                "INSERT INTO state_meta (key, value) VALUES ('first', 'yes')"
            )

        def broken(connection: sqlite3.Connection) -> None:
            raise ValueError("bad legacy record with secret sk-live-example")

        def good(connection: sqlite3.Connection) -> None:
            pass

        with pytest.raises(LegacyImportError) as error:
            db.import_legacy(
                [
                    LegacyImport("state", first),
                    LegacyImport("push", broken),
                ]
            )

        assert error.value.__cause__ is None
        assert error.value.__suppress_context__ is True
        assert "push" in str(error.value)
        assert "ValueError" in str(error.value)
        assert "bad legacy record" not in str(error.value)
        assert "sk-live-example" not in str(error.value)

        with db.transaction() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM state_meta").fetchone()[0] == 0
            )
            assert (
                connection.execute("SELECT COUNT(*) FROM legacy_imports").fetchone()[0]
                == 0
            )

        # A restart after the failed attempt retries the whole set: the
        # failure left no marker behind.
        restarted = WorkspaceDatabase(database_path(tmp_path))
        assert restarted.import_legacy(
            [
                LegacyImport("state", first),
                LegacyImport("push", good),
            ]
        ) == ("state", "push")

    def test_concurrent_imports_of_one_source_run_it_once(self, tmp_path: Path) -> None:
        db = WorkspaceDatabase(database_path(tmp_path))
        workers = 8
        barrier = threading.Barrier(workers)
        calls: list[int] = []
        calls_lock = threading.Lock()

        def importer(connection: sqlite3.Connection) -> None:
            with calls_lock:
                calls.append(1)
            connection.execute(
                "INSERT INTO state_meta (key, value) VALUES ('imported', 'yes')"
            )

        def import_once(_: int) -> tuple[str, ...]:
            barrier.wait()
            return db.import_legacy([LegacyImport("state", importer)])

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(import_once, range(workers)))

        assert calls == [1]
        assert sorted(result for result in results if result) == [("state",)]


class TestCrossStoreMigration:
    """The three real stores upgrade as one, or not at all."""

    def _imports(self, workspace: Path) -> list[LegacyImport]:
        return [
            legacy_state_import(workspace / "state.json"),
            legacy_ticket_import(workspace / "tickets"),
            legacy_webpush_import(workspace),
        ]

    def _write_state_and_tickets(self, workspace: Path) -> tuple[str, str]:
        state_text = json.dumps(
            _legacy_document(
                tickets=[_make_ticket("1").model_dump(mode="json")],
                provisioned_label_name="Agent",
            )
        )
        (workspace / "state.json").write_text(state_text)
        tickets = workspace / "tickets"
        tickets.mkdir()
        ticket_text = json.dumps(_legacy_ticket_payload())
        (tickets / "SYM-3.json").write_text(ticket_text)
        (tickets / "counter.json").write_text(json.dumps({"next_id": 7}))
        (tickets / "repos.json").write_text(
            json.dumps({"repos": [{"url": "owner/name", "name": "Widgets"}]})
        )
        return state_text, ticket_text

    def test_every_store_upgrades_in_one_transaction(self, tmp_path: Path) -> None:
        state_text, ticket_text = self._write_state_and_tickets(tmp_path)
        subscriber = _Subscriber()
        key_pair = _legacy_key_pair()
        webpush_text = write_legacy_webpush(
            tmp_path,
            key_pair=key_pair,
            subscriptions=[subscriber.entry("https://push.example.com/1")],
        )
        database = WorkspaceDatabase(database_path(tmp_path))

        assert database.import_legacy(self._imports(tmp_path)) == (
            "state.json",
            "tickets",
            "webpush.json",
        )

        with database.transaction() as connection:
            assert [
                tuple(row)
                for row in connection.execute(
                    "SELECT ticket_id FROM state_tickets ORDER BY rowid"
                )
            ] == [("1",)]
            assert (
                connection.execute(
                    "SELECT value FROM state_meta WHERE key = 'provisioned_label_name'"
                ).fetchone()[0]
                == "Agent"
            )
            assert [
                tuple(row)
                for row in connection.execute(
                    "SELECT ticket_id FROM local_tickets ORDER BY rowid"
                )
            ] == [("SYM-3",)]
            assert [
                tuple(row)
                for row in connection.execute(
                    "SELECT url, name FROM local_projects ORDER BY rowid"
                )
            ] == [("owner/name", "Widgets")]
            assert (
                connection.execute(
                    "SELECT next_id FROM local_counter WHERE singleton = 1"
                ).fetchone()[0]
                == 7
            )
            assert (
                connection.execute(
                    "SELECT public_key FROM push_vapid WHERE singleton = 1"
                ).fetchone()[0]
                == key_pair[1]
            )
            assert [
                tuple(row)
                for row in connection.execute("SELECT endpoint FROM push_subscriptions")
            ] == [("https://push.example.com/1",)]

        # Each store sees the migrated rows through the same database, and a
        # restart finds every source marked.
        assert StateManager(tmp_path / "state.json", database=database).load().tickets
        store = LocalTicketStore(tmp_path / "tickets", database=database)
        ticket = store.get("SYM-3")
        assert ticket is not None and ticket.title == "Legacy"
        assert WebPushStore(tmp_path, database=database).public_key() == key_pair[1]
        assert database.import_legacy(self._imports(tmp_path)) == ()

        assert (tmp_path / "state.json").read_text() == state_text
        assert (tmp_path / "tickets" / "SYM-3.json").read_text() == ticket_text
        assert (tmp_path / "webpush.json").read_text() == webpush_text

    def test_one_bad_store_rolls_back_all_of_them_and_retries(
        self, tmp_path: Path
    ) -> None:
        self._write_state_and_tickets(tmp_path)
        (tmp_path / "webpush.json").write_text(
            '{"vapid_private_key": "sk-live-example", "vapid_public_key": "x"}'
        )
        database = WorkspaceDatabase(database_path(tmp_path))

        with pytest.raises(LegacyImportError) as error:
            database.import_legacy(self._imports(tmp_path))

        assert "webpush.json" in str(error.value)
        assert "sk-live-example" not in str(error.value)
        with database.transaction() as connection:
            for table in (
                "state_tickets",
                "state_sessions",
                "state_meta",
                "local_tickets",
                "local_projects",
                "local_counter",
                "push_vapid",
                "push_subscriptions",
                "legacy_imports",
            ):
                assert (
                    connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    == 0
                ), table

        subscriber = _Subscriber()
        write_legacy_webpush(
            tmp_path,
            key_pair=_legacy_key_pair(),
            subscriptions=[subscriber.entry("https://push.example.com/2")],
        )

        assert database.import_legacy(self._imports(tmp_path)) == (
            "state.json",
            "tickets",
            "webpush.json",
        )
