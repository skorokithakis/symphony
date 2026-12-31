"""Versioned SQLite storage shared by the workspace stores.

One database lives at ``<workspace>/symphony.db``, with its WAL sidecars
beside it.  The workspace-root sandbox mask covers all of them.  Creation is
lazy: constructing :class:`WorkspaceDatabase` writes nothing, and
``--validate-config`` must not call :meth:`WorkspaceDatabase.transaction`.
The database is created owner-only with ``O_EXCL``; existing files are
``lstat``-checked and ``chmod``-ed, never opened directly, because closing a
raw descriptor would drop SQLite's POSIX advisory locks.

The schema is one versioned set of tables, grouped by store:

* ``state_*`` holds ``TicketState`` and ``SessionRecord`` JSON documents plus
  ``provisioned_label_name`` and the learned default model in ``state_meta``.
* ``local_*`` holds a complete ``LocalTicket`` JSON document per row, the
  managed project list, and the ticket id counter.  Comments and file
  metadata stay inside the ticket document, preserving order, unknown fields
  and the existing read-modify-write behaviour.  Uploaded bytes stay on disk.
* ``push_*`` holds the VAPID key pair and one row per subscription.
* ``legacy_imports`` records the one-time JSON imports.  A marker is permanent:
  an import with changed semantics needs a new name.

``PRAGMA user_version`` is the schema version.  A newer version is refused,
and a failed migration rolls back in full.

Every :meth:`transaction` opens its own connection, so one
``WorkspaceDatabase`` can be shared by every thread.  Transactions use
``BEGIN IMMEDIATE`` and wait up to ``DEFAULT_BUSY_TIMEOUT_SECONDS``.  A read
that feeds a write must happen inside the same transaction, and no second raw
connection or JSON write path may bypass this one.  A per-store
``threading.Lock`` may stay for the in-memory cache.

:meth:`import_legacy` runs every unmarked importer in one transaction.  A
failure rolls back all rows and markers, and a restart retries the untouched
legacy files; a marked source is never read again.  An importer must use only
the supplied connection, must not commit or roll back, must raise on every
malformed record, must not modify the legacy files, and must never log secret
values.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

#: The one database file in a workspace.  Its WAL and shared-memory sidecars
#: sit beside it with the same permissions and are hidden by the same
#: workspace-root sandbox mask.
DATABASE_FILE_NAME = "symphony.db"

#: Long enough for a worker to wait behind a slow ticket write without a turn
#: watchdog or a web request timing out first.  Every transaction is short, so
#: a longer wait only appears when something is actually stuck.
DEFAULT_BUSY_TIMEOUT_SECONDS = 30.0

#: Serialises file preparation, the journal-mode switch and schema creation
#: during a cold start.  ``PRAGMA journal_mode = WAL`` does not wait on the
#: busy handler when another connection holds the database, so letting two
#: cold-starting threads race produces ``database is locked`` even with a
#: timeout.  Holding it across creation also means the new file's descriptor
#: is closed before any other thread can open a SQLite connection, whose
#: POSIX advisory locks a later close would drop.
_SETUP_LOCK = threading.Lock()

#: Every migration statement, in order, for each version from 1 upwards.
#: ``SCHEMA_VERSION`` is derived from this tuple.  Append one tuple per new
#: version; never edit an existing tuple, because a database already at that
#: version will never run it again.
_MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """
        CREATE TABLE legacy_imports (
            name TEXT NOT NULL PRIMARY KEY,
            imported_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE state_tickets (
            ticket_id TEXT NOT NULL PRIMARY KEY,
            payload TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE state_sessions (
            ticket_id TEXT NOT NULL PRIMARY KEY,
            payload TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE state_meta (
            key TEXT NOT NULL PRIMARY KEY,
            value TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE local_tickets (
            ticket_id TEXT NOT NULL PRIMARY KEY,
            payload TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE local_projects (
            url TEXT NOT NULL PRIMARY KEY,
            name TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE local_counter (
            singleton INTEGER NOT NULL PRIMARY KEY CHECK (singleton = 1),
            next_id INTEGER NOT NULL CHECK (next_id >= 1)
        )
        """,
        """
        CREATE TABLE push_vapid (
            singleton INTEGER NOT NULL PRIMARY KEY CHECK (singleton = 1),
            private_key TEXT NOT NULL,
            public_key TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE push_subscriptions (
            endpoint TEXT NOT NULL PRIMARY KEY,
            p256dh TEXT NOT NULL,
            auth TEXT NOT NULL
        )
        """,
    ),
    (
        """
        CREATE TABLE local_projects_v2 (
            id INTEGER PRIMARY KEY,
            url TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            archived INTEGER NOT NULL DEFAULT 0
        )
        """,
        """
        INSERT INTO local_projects_v2 (url, name, archived)
        SELECT url, name, 0 FROM local_projects ORDER BY rowid
        """,
        "DROP TABLE local_projects",
        "ALTER TABLE local_projects_v2 RENAME TO local_projects",
    ),
    ("ALTER TABLE local_projects ADD COLUMN secrets TEXT NOT NULL DEFAULT '{}'",),
)

#: The schema version this daemon writes and accepts.
SCHEMA_VERSION = len(_MIGRATIONS)


class DatabaseError(Exception):
    """The workspace database cannot be used safely."""


class SchemaVersionError(DatabaseError):
    """The database was written by a newer daemon than this one."""


class LegacyImportError(DatabaseError):
    """One legacy importer failed; the whole import was rolled back."""


class LegacyImportFailure(Exception):
    """An importer failure whose detail is pre-redacted and safe to show.

    Importers use this only for fixed text such as a project id or line
    number.  Any other exception is reported by source name and exception
    type alone, because its message can echo legacy contents.
    """

    def __init__(self, safe_message: str) -> None:
        super().__init__(safe_message)
        self.safe_message = safe_message


@dataclass(frozen=True)
class LegacyImport:
    """One legacy JSON source converted into the database.

    ``name`` is the permanent marker for this source.  ``importer`` runs at
    most once across every restart and receives the import transaction's
    connection.  See the module docstring for the full importer contract.
    """

    name: str
    importer: Callable[[sqlite3.Connection], None]


def database_path(workspace: Path) -> Path:
    """Return the database path for *workspace* without creating anything."""
    return workspace / DATABASE_FILE_NAME


def legacy_path_present(path: Path) -> bool:
    """Return whether anything exists at *path*, without following links.

    Used by a store that owns its database to decide whether to start the
    one-time import.  An absent path is the only thing that returns ``False``;
    a dangling link is present, and the importer refuses it with the same
    wrapped error as any other malformed source.
    """
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def legacy_path_mode(path: Path) -> int | None:
    """Return the mode a legacy path resolves to, or ``None`` if it is absent.

    Only ``FileNotFoundError`` from the path itself means absent.  A dangling
    symbolic link also raises ``FileNotFoundError`` from ``stat``, but the link
    exists, so it is a malformed legacy source and must not be mistaken for one
    a workspace never had.  Every other lookup failure propagates, and the
    import transaction rolls back and stays retryable.
    """
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        try:
            return path.stat().st_mode
        except FileNotFoundError as exc:
            raise ValueError(f"Legacy path {path} is a dangling symbolic link") from exc
    return info.st_mode


def legacy_regular_file(path: Path) -> bool:
    """Return whether *path* is an existing regular file, refusing the rest.

    ``False`` means the path is absent.  Anything that exists but is not a
    regular file, including a FIFO or a directory, raises before a caller can
    block on or open it for reading.
    """
    mode = legacy_path_mode(path)
    if mode is None:
        return False
    if not stat.S_ISREG(mode):
        raise ValueError(f"Legacy path {path} is not a regular file")
    return True


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_schema_version(connection: sqlite3.Connection) -> int:
    return int(connection.execute("PRAGMA user_version").fetchone()[0])


def _ensure_secure_file(path: Path, *, create: bool) -> None:
    """Make an absent-or-existing database path owner-only and safe to use.

    Only a path that does not exist is opened, and then with ``O_EXCL`` and
    mode 0600, so creation itself has no world-readable window.  An existing
    path is checked with ``lstat`` and ``chmod`` only: opening and closing a
    descriptor on a live SQLite database or sidecar can drop the process's
    POSIX advisory locks (SQLite's own ``howtocorrupt.html`` section 2.2), so
    existing files are never opened here.  Symbolic links, non-regular files
    and multiple links are refused because SQLite treats them as unsafe.
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        if not create:
            return
        try:
            descriptor = os.open(
                path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
            )
        except FileExistsError:
            _ensure_secure_file(path, create=False)
            return
        try:
            os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)
        return

    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise DatabaseError(
            f"Database file {path} must be a regular file with a single link"
        )
    try:
        os.chmod(path, 0o600)
    except FileNotFoundError:
        # SQLite removes the -wal and -shm sidecars when its last connection
        # closes, which can happen between the lstat above and this chmod.
        # There is nothing left to secure, and SQLite will create a fresh
        # sidecar with the database's own mode if it needs one again.
        return


class WorkspaceDatabase:
    """One workspace's versioned SQLite database.

    Constructing the object has no filesystem side effect; the file and its
    schema are created by the first :meth:`transaction`.  Callers that must
    not write during validation should therefore only construct it after the
    validation path has returned.
    """

    def __init__(
        self,
        path: Path,
        *,
        busy_timeout_seconds: float = DEFAULT_BUSY_TIMEOUT_SECONDS,
    ) -> None:
        self._path = path
        self._busy_timeout_seconds = busy_timeout_seconds

    @property
    def path(self) -> Path:
        """The database file this object uses."""
        return self._path

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Yield one immediate write transaction and commit it on success.

        The connection is opened for the calling thread, configured, and
        closed when the block ends.  An exception rolls the whole transaction
        back.  Any read whose result is written must happen inside this block;
        doing it before the block loses concurrent updates.
        """
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        finally:
            connection.close()

    def import_legacy(self, imports: Sequence[LegacyImport]) -> tuple[str, ...]:
        """Import every unmarked legacy source in one atomic transaction.

        Returns the names imported by this call; a name that was already
        marked is skipped without calling its importer.  If an importer
        raises, the failure is reported as a :class:`LegacyImportError` naming
        the source and exception type, with no chained traceback. Only a
        :class:`LegacyImportFailure` can add redacted detail, because other
        importer errors can echo secrets.  The transaction is rolled
        back and no marker is written, so the next startup retries every source
        that was not already marked.
        """
        if not imports:
            return ()

        names = [item.name for item in imports]
        if any(not name for name in names):
            raise ValueError("Legacy import names must not be empty")
        if len(set(names)) != len(names):
            raise ValueError("Legacy import names must be unique")

        imported: list[str] = []
        with self.transaction() as connection:
            marked = {
                row[0] for row in connection.execute("SELECT name FROM legacy_imports")
            }
            for item in imports:
                if item.name in marked:
                    continue
                try:
                    item.importer(connection)
                except Exception as exc:
                    # Only the source and exception type are safe here, unless
                    # the importer marked its detail pre-redacted: a validation
                    # error can echo push keys or legacy contents.  ``from
                    # None`` keeps the sensitive exception out of the printed
                    # traceback chain.
                    message = (
                        f"Legacy import {item.name!r} failed ({type(exc).__name__})"
                    )
                    if isinstance(exc, LegacyImportFailure):
                        message = f"{message}: {exc.safe_message}"
                    raise LegacyImportError(message) from None
                connection.execute(
                    "INSERT INTO legacy_imports (name, imported_at) VALUES (?, ?)",
                    (item.name, _utc_now()),
                )
                imported.append(item.name)
        return tuple(imported)

    # ------------------------------------------------------------------
    # Connection setup
    # ------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        with _SETUP_LOCK:
            _ensure_secure_file(self._path, create=True)
            # SQLite adopts the database file's mode for new sidecars, but an
            # existing sidecar keeps its own mode.  Check and repair them
            # without opening what SQLite may already be writing.
            for suffix in ("-wal", "-shm"):
                _ensure_secure_file(Path(f"{self._path}{suffix}"), create=False)
            connection = sqlite3.connect(
                str(self._path),
                timeout=self._busy_timeout_seconds,
                isolation_level=None,
            )
            try:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA foreign_keys = ON")
                # Refuse a newer database before touching its journal mode; a
                # refusal must not upgrade or reconfigure what it cannot read.
                self._check_schema_version(connection)
                self._enable_wal(connection)
                self._ensure_schema(connection)
            except BaseException:
                connection.close()
                raise
            return connection

    @staticmethod
    def _enable_wal(connection: sqlite3.Connection) -> None:
        current = connection.execute("PRAGMA journal_mode").fetchone()[0]
        if str(current).lower() != "wal":
            connection.execute("PRAGMA journal_mode = WAL").fetchone()

    def _check_schema_version(self, connection: sqlite3.Connection) -> int:
        version = _read_schema_version(connection)
        if version > SCHEMA_VERSION:
            raise SchemaVersionError(
                f"Database {self._path} has schema version {version}, but this "
                f"daemon only understands version {SCHEMA_VERSION}. Upgrade "
                "Symphony or use a new workspace."
            )
        return version

    def _ensure_schema(self, connection: sqlite3.Connection) -> None:
        version = self._check_schema_version(connection)
        if version == SCHEMA_VERSION:
            return

        # Another thread or process may be creating the schema at the same
        # time.  The write lock serialises them; re-reading inside it makes
        # the loser skip instead of running the migration twice.
        connection.execute("BEGIN IMMEDIATE")
        try:
            version = self._check_schema_version(connection)
            for target in range(version + 1, SCHEMA_VERSION + 1):
                for statement in _MIGRATIONS[target - 1]:
                    connection.execute(statement)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
