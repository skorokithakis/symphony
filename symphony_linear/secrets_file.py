"""Line-by-line edits of a per-repo secrets file.

The web UI's secrets page is the caller.  It never shows a value, so it only
needs the names a file defines and three edits: list, set and remove.  This
module owns the rules, outside the web layer, so that nothing about the file
depends on how a page renders.

The file is read as bytes and decoded with ``surrogateescape`` so that every
line the page does not edit is written back byte for byte: a hand-written file
may hold comments, ``export`` lines or bytes that are not UTF-8, and none of
that is this module's business.

Only a line matching ``^\\s*(export\\s+)?NAME=`` defines ``NAME``.  Anything
more elaborate (a multi-line quoted value, ``NAME+=x``) is left alone and is
not recognised, which is accepted: the page cannot remove what it does not
see.
"""

from __future__ import annotations

import errno
import os
import re
import stat
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager

#: A valid secret name, the same set of characters ``sh`` accepts for one.
SECRET_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_VALUE_FORBIDDEN_RE = re.compile(r"[\n\r\x00]")

# A line that starts a definition: optional leading white space, an optional
# ``export``, the name and ``=``.  The name is captured, so one expression
# finds every definition in a file, whatever the name.
_NAME_PREFIX_RE = re.compile(r"^\s*(?:export\s+)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)=")

# One re-entrant lock for the whole process: the web server handles requests on
# a thread each, and two saves for the same project must not interleave their
# read-modify-write.  A URL edit holds it across the project lookup, the
# secrets-file move and the database write, while a secret set or remove holds
# it across resolving the project's path and editing it, so neither can
# interleave with the other.  It is re-entrant because a holder calls the
# locked helpers below.
_LOCK = threading.RLock()


@contextmanager
def secrets_lock() -> Iterator[None]:
    """Hold the process-wide secrets-file lock for a compound operation."""
    with _LOCK:
        yield


class UnusableSecretsFileError(Exception):
    """The mapped path exists but is not a regular file the page can edit.

    A directory, a symbolic link or a FIFO at the path raises this, and
    nothing is read or written.  The caller treats the project as having no
    usable secrets file.
    """


class SecretsMoveError(Exception):
    """A secrets file could not be moved to the project's new path."""


class SecretsTargetExistsError(SecretsMoveError):
    """A file already exists at the secrets path the project is moving to."""


class InvalidSecretError(ValueError):
    """A submitted name or value is not usable.

    ``field`` is ``"name"`` or ``"value"``: the page marks that field as the
    one at fault.  The message never contains the value.
    """

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


def quote_value(value: str) -> str:
    """Return *value* as one single-quoted ``sh`` word.

    Scripts source the file with ``sh``, so single quotes keep every
    character but a single quote literal, and that one ends the word, is
    escaped, and starts a new word.
    """
    return "'" + value.replace("'", "'\\''") + "'"


def validate_secret_name(name: str) -> None:
    """Raise InvalidSecretError when *name* is not a usable secret name."""
    if not SECRET_NAME_RE.fullmatch(name):
        raise InvalidSecretError(
            "name",
            "Name must use letters, digits and underscores, and not start with "
            "a digit.",
        )


def secret_names(path: str) -> tuple[str, ...]:
    """Return the names *path* defines, in file order.

    A missing file defines nothing.  Reading writes nothing.
    """
    return tuple(_definitions(_read_lines(path)))


def _definitions(lines: list[str]) -> dict[str, list[int]]:
    """Map each defined name to the indexes of its defining lines."""
    found: dict[str, list[int]] = {}
    for index, line in enumerate(lines):
        match = _NAME_PREFIX_RE.match(line)
        if match is None:
            continue
        name = match.group("name")
        found.setdefault(name, []).append(index)
    return found


def set_secret(path: str, name: str, value: str) -> None:
    """Write ``NAME='value'`` to *path*, replacing any existing definition.

    The first line that defines *name* is replaced in place and later ones
    are dropped, so a value is defined exactly once.  Without a definition
    the new line is appended.  Every other line is kept as it was.

    Raises:
        InvalidSecretError: The name or value is not usable; nothing is
            written.
    """
    _validate(name, value)
    replacement = f"{name}={quote_value(value)}"
    with _LOCK:
        lines = _read_lines(path)
        defining = _definitions(lines).get(name)
        if defining:
            # The new line always ends with LF, whatever the line it replaced
            # ended with: sh keeps a CR before the LF as part of the value.
            lines[defining[0]] = replacement + "\n"
            for index in reversed(defining[1:]):
                del lines[index]
        else:
            # The last element is empty for a file that ends with a newline;
            # only a line left unterminated needs one added.
            if lines and lines[-1]:
                lines[-1] += "\n"
            lines.append(replacement + "\n")
        _write(path, lines)


def remove_secret(path: str, name: str) -> None:
    """Drop every line that defines *name* from *path*.

    When no line with content is left (content is anything that is neither
    blank nor a ``#`` comment), the file is deleted: an empty file would make
    the daemon keep telling the agent that a secrets file exists.  A name
    the file does not define changes nothing and writes nothing.
    """
    with _LOCK:
        lines = _read_lines(path)
        defining = _definitions(lines).get(name)
        if not defining:
            return
        drop = set(defining)
        kept = [line for index, line in enumerate(lines) if index not in drop]
        if all(_is_blank_or_comment(line) for line in kept):
            os.remove(path)
            return
        _write(path, kept)


def _require_regular_file(path: str) -> bool:
    """Return whether *path* exists as a regular file, refusing the rest.

    ``False`` is only a missing file.  The open flags are the same as
    :func:`_read_lines`: ``O_NOFOLLOW`` refuses a symbolic link and
    ``O_NONBLOCK`` keeps a FIFO from blocking before the descriptor's type is
    checked.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    except OSError as exc:
        if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
            raise
        raise UnusableSecretsFileError(path) from exc
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise UnusableSecretsFileError(path)
    finally:
        os.close(descriptor)
    return True


def move_secrets_file(old_path: str | None, new_path: str | None) -> bool:
    """Move one project's secrets file from *old_path* to *new_path*.

    Returns ``False`` when there is no file to move.  A target that already
    exists, even as a dangling symbolic link, raises
    ``SecretsTargetExistsError`` whether or not there is a source file.  A
    missing old file is otherwise a no-op; an old path that is a symlink or
    not a regular file raises ``UnusableSecretsFileError``.  An existing
    destination is refused before looking for the source, as required for a
    URL change to a path another file already occupies.  The move runs under
    the module lock and uses ``os.link`` then ``os.unlink`` so it can never
    overwrite the target.  The secrets directory is masked from the sandbox
    and only the host user edits it, so no directory pinning is needed here.
    """
    with _LOCK:
        if new_path is not None and new_path != old_path and os.path.lexists(new_path):
            raise SecretsTargetExistsError(
                "A secrets file already exists at the new repo URL."
            )
        if old_path is None or old_path == new_path:
            return False
        if not _require_regular_file(old_path):
            return False
        if new_path is None:
            raise SecretsMoveError(
                "The new repo URL has no remote host to hold the secrets file."
            )
        _make_private_directories(os.path.abspath(os.path.dirname(new_path)))
        try:
            os.link(old_path, new_path)
        except FileExistsError as exc:
            raise SecretsTargetExistsError(
                "A secrets file already exists at the new repo URL."
            ) from exc
        try:
            os.unlink(old_path)
        except OSError:
            try:
                os.unlink(new_path)
            except OSError:
                pass
            raise
        return True


def _validate(name: str, value: str) -> None:
    validate_secret_name(name)
    if _VALUE_FORBIDDEN_RE.search(value) is not None:
        raise InvalidSecretError(
            "value",
            "Value must be one line: it cannot contain a line break or a NUL "
            "character.",
        )


def _read_lines(path: str) -> list[str]:
    """Return the file's lines, each keeping its trailing newline.

    A missing file is an empty list of lines.  Splitting after every newline
    rather than with ``str.splitlines`` keeps exotic separators such as a
    form feed inside the line where they were.

    Raises:
        UnusableSecretsFileError: The path exists but is not a regular file.
    """
    # One open, not a check followed by an open: a FIFO is opened without
    # blocking only because of O_NONBLOCK, and the descriptor is what is
    # checked, so nothing can be swapped in between.  O_NOFOLLOW makes a
    # symbolic link fail with ELOOP instead of opening what it points to.
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return []
    except OSError as exc:
        # ELOOP: a symbolic link.  ENOTDIR: a directory component of the path
        # is a file.  Any other error is a real failure and is raised.
        if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
            raise
        raise UnusableSecretsFileError(path) from exc
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise UnusableSecretsFileError(path)
    with os.fdopen(descriptor, "rb") as handle:
        raw = handle.read()
    text = raw.decode("utf-8", errors="surrogateescape")
    return re.split(r"(?<=\n)", text)


def _make_private_directories(parent: str) -> None:
    """Create *parent* and every missing directory below it, mode ``0700``.

    Each component is made with ``mkdir`` rather than ``makedirs``, which
    applies its mode to the last directory only.  The chmod after it undoes
    a umask that would clear owner bits.  Only directories that are missing
    here are created: one that exists keeps the mode its owner gave it.
    """
    # The walk ends at an existing directory, and only an absolute path is
    # guaranteed to reach one: dirname of "" is "", so a relative path whose
    # first component is missing would never leave the loop.
    missing: list[str] = []
    current = os.path.abspath(parent)
    while not os.path.isdir(current):
        missing.append(current)
        current = os.path.dirname(current)
    for directory in reversed(missing):
        os.mkdir(directory, 0o700)
        os.chmod(directory, 0o700)


def _is_blank_or_comment(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _write(path: str, lines: list[str]) -> None:
    """Replace *path* with *lines*, atomically and readable by the owner only.

    The temporary file is created in the destination's directory so that
    ``os.replace`` is a rename on one filesystem: a reader (the daemon copying
    the file into a ticket) sees either the old file or the new one.  Missing
    directories are created private, because their names (a host, an owner,
    a repo) and the files inside them are not for other users.
    """
    parent = os.path.abspath(os.path.dirname(path))
    _make_private_directories(parent)
    text = "".join(lines)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=parent, prefix=f".{os.path.basename(path)}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            # mkstemp already creates the file 0600; setting it again keeps the
            # rule visible next to the secret bytes being written.
            os.fchmod(handle.fileno(), 0o600)
            handle.write(text.encode("utf-8", errors="surrogateescape"))
        os.replace(temporary_name, path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)
