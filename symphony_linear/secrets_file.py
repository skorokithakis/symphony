"""Literal parsing, validation and rendering of project secrets.

Built-in project secrets live in the workspace database as a name-to-value
map.  A legacy ``.env`` style file is read once at startup for migration, and
a map is rendered as quoted shell assignments only when a sandbox launch
installs the ticket's ``secrets.env``.

The parser accepts only literal assignments: blank and comment lines,
``NAME=value`` or ``export NAME=value``, single or double quoted values and
adjacent shell word segments (including the ``'\\''`` spelling of an
apostrophe produced by the old file editor), and unquoted literal words.
Expansion, command substitution and other shell syntax are refused so a
legacy file can never execute code or mean something different when sourced.
Errors name the line but never repeat a value.
"""

from __future__ import annotations

import errno
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path

#: A valid secret name, the same set of characters ``sh`` accepts for one.
SECRET_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_VALUE_FORBIDDEN_RE = re.compile(r"[\n\r\x00\ud800-\udfff]")

#: One assignment line: optional leading spaces, optional ``export``, a
#: valid shell name, ``=`` and the raw value text.
_ASSIGNMENT_RE = re.compile(
    r"^[ \t]*(?:export[ \t]+)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)=(?P<value>.*)$"
)

_UNQUOTED_FORBIDDEN = frozenset("$`;&|<>()")
_DOUBLE_QUOTE_ESCAPES = frozenset('"\\$`')


class UnusableSecretsFileError(Exception):
    """The mapped path exists but is not a regular file the importer can read.

    A directory, a symbolic link or a FIFO aborts the import before any read.
    """


class SecretsSyntaxError(ValueError):
    """A legacy secrets file contains unsupported or ambiguous syntax.

    The message carries only the line number and what kind of syntax was
    refused, never the line or any value from it.
    """

    def __init__(self, line_number: int, message: str) -> None:
        super().__init__(f"line {line_number}: {message}")
        self.line_number = line_number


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

    Scripts source the rendered file with ``sh``, so single quotes keep every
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


def validate_secret_value(value: str) -> None:
    """Raise InvalidSecretError when *value* cannot be rendered on one line."""
    if _VALUE_FORBIDDEN_RE.search(value) is not None:
        raise InvalidSecretError(
            "value",
            "Value must be one line and valid UTF-8: it cannot contain a line "
            "break, a NUL character or an unpaired surrogate.",
        )


def validate_secret(name: str, value: str) -> None:
    """Validate both halves of one secret without exposing *value*."""
    validate_secret_name(name)
    validate_secret_value(value)


def render_secrets(secrets: Mapping[str, str]) -> str:
    """Render *secrets* as shell assignments, one per line, in map order."""
    lines: list[str] = []
    for name, value in secrets.items():
        validate_secret(name, value)
        lines.append(f"export {name}={quote_value(value)}\n")
    return "".join(lines)


def _parse_value(raw: str, line_number: int) -> str:
    """Parse one assignment's literal shell word, refusing shell syntax."""
    parts: list[str] = []
    index = 0
    length = len(raw)

    while index < length:
        character = raw[index]
        if character in " \t":
            break
        if character == "'":
            closing = raw.find("'", index + 1)
            if closing == -1:
                raise SecretsSyntaxError(line_number, "unterminated single quote")
            parts.append(raw[index + 1 : closing])
            index = closing + 1
        elif character == '"':
            index += 1
            quoted: list[str] = []
            while index < length:
                char = raw[index]
                if char == '"':
                    index += 1
                    break
                if char == "\\":
                    index += 1
                    if index >= length:
                        raise SecretsSyntaxError(line_number, "unterminated escape")
                    escaped = raw[index]
                    if escaped in _DOUBLE_QUOTE_ESCAPES:
                        quoted.append(escaped)
                    else:
                        quoted.append("\\" + escaped)
                    index += 1
                elif char in "$`":
                    raise SecretsSyntaxError(line_number, "expansion is not supported")
                else:
                    quoted.append(char)
                    index += 1
            else:
                raise SecretsSyntaxError(line_number, "unterminated double quote")
            parts.append("".join(quoted))
        elif character == "\\":
            index += 1
            if index >= length:
                raise SecretsSyntaxError(line_number, "unterminated escape")
            parts.append(raw[index])
            index += 1
        elif character in _UNQUOTED_FORBIDDEN:
            raise SecretsSyntaxError(line_number, "shell syntax is not supported")
        else:
            if character == "~" and (not parts or (parts and parts[-1].endswith(":"))):
                raise SecretsSyntaxError(line_number, "expansion is not supported")
            parts.append(character)
            index += 1

    while index < length and raw[index] in " \t":
        index += 1
    if index < length:
        if raw[index] != "#":
            raise SecretsSyntaxError(line_number, "unexpected text after value")
    return "".join(parts)


def parse_secrets(text: str) -> dict[str, str]:
    """Parse literal ``NAME=value`` assignments from *text* into a map.

    Blank lines and full-line comments (optional leading whitespace and
    ``#``) are ignored, as is a trailing ``#`` comment after a complete
    value.  Duplicate names take the last assignment, matching ``sh``.
    Unsupported syntax raises :class:`SecretsSyntaxError` naming only the
    line number.
    """
    secrets: dict[str, str] = {}
    if text.startswith("\ufeff"):
        text = text[1:]
    # Shell syntax splits lines on LF only; Unicode separators stay data.
    for line_number, line in enumerate(text.split("\n"), start=1):
        stripped = line.lstrip(" \t")
        if not stripped or stripped.startswith("#"):
            continue
        match = _ASSIGNMENT_RE.fullmatch(line)
        if match is None:
            raise SecretsSyntaxError(line_number, "unsupported line syntax")
        name = match.group("name")
        value = _parse_value(match.group("value"), line_number)
        if _VALUE_FORBIDDEN_RE.search(value) is not None:
            raise SecretsSyntaxError(line_number, "value cannot be rendered")
        secrets[name] = value
    return secrets


def read_secrets_file(path: str) -> dict[str, str]:
    """Read and parse one legacy secrets file.

    A missing file is an empty map.  The file is opened with ``O_NOFOLLOW``
    and ``O_NONBLOCK`` and checked with ``fstat``: only a regular file is
    read; a directory, FIFO or symbolic link raises
    :class:`UnusableSecretsFileError`.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        # ENOENT also covers a dangling ancestor. Recording an empty map
        # would prevent a repaired link from being imported on restart.
        for parent in Path(path).parents:
            try:
                mode = parent.lstat().st_mode
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(mode):
                mode = parent.stat().st_mode
            if not stat.S_ISDIR(mode):
                raise UnusableSecretsFileError(path) from None
            break
        return {}
    except OSError as exc:
        if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
            raise
        raise UnusableSecretsFileError(path) from exc
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise UnusableSecretsFileError(path)
    except BaseException:
        os.close(descriptor)
        raise
    with os.fdopen(descriptor, "rb") as handle:
        raw = handle.read()
    text = raw.decode("utf-8", errors="surrogateescape")
    return parse_secrets(text)
