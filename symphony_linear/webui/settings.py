"""Read, edit and save ``config.yaml`` for the web UI settings page.

The daemon keeps reading the file with pyyaml through
:func:`symphony_linear.config.load_config`; this module is the one writer, and
it uses ruamel.yaml's round-trip loader so comments, quoting and untouched
keys survive an edit.  A save changes only the fields whose submitted value
differs from the value the form displayed, which is also why
``parse_config_text`` rather than a second set of rules decides whether the
result is a config the daemon would start with.

Rules this module owns:

* ``config.yaml`` holds live secrets, so no value is ever logged and an error
  names the field rather than quoting its content.
* A value containing ``${`` is an environment reference.  It is shown
  read-only with its variable names, and a save ignores any submitted value
  for it: only editing the file itself can change it.
* The form carries the sha256 of the text it was built from.  A save whose
  fingerprint no longer matches the file is refused, because re-rendering
  would silently overwrite an edit made in the meantime.
* Values are shown and compared with the semantics the daemon uses at startup
  (pyyaml, YAML 1.1), not the round-trip loader's YAML 1.2 ones.  A field the
  file spells ``yes`` for a boolean therefore shows as on, and editing some
  other field does not flip it to false.  A new string is emitted quoted when
  pyyaml would otherwise read it as a boolean, null or number.
* ``config.yaml`` must be a regular file, not a symbolic link, and both it and
  its ``.previous`` copy are replaced through a temp file rather than opened
  for writing.
* Nothing is written until the new text passes the daemon's checks plus the
  agent-binary lookup in :func:`symphony_linear.sandbox_path.agent_binary_error`,
  so a failed save leaves ``config.yaml`` and ``config.yaml.previous`` alone.
  The same checks run even when the submit changed nothing, because the
  restart that follows must not be requested for a config the daemon would
  refuse to start with.
"""

from __future__ import annotations

import errno
import hashlib
import io
import os
import re
import stat
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, get_args

import yaml
from pydantic import BaseModel
from ruamel.yaml import YAML, YAMLError
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from symphony_linear.config import (
    AppConfig,
    ConfigError,
    _WebUIConfig,
    parse_config_text,
)
from symphony_linear.sandbox_path import agent_binary_error


#: How the page should render a field.  ``password`` is a secret input with a
#: show toggle; the other kinds follow from the value's own type.
FieldKind = Literal["text", "password", "int", "float", "bool", "select"]

#: What pydantic's bool coercion (and so the daemon's startup) reads as true.
#: ``_display_bool`` and ``_convert`` share it so the value the form shows is
#: compared with the same rule that produced it.
_TRUE_WORDS = frozenset({"1", "true", "yes", "on", "y", "t"})
_ENV_REFERENCE_RE = re.compile(r"\$\{(\w+)\}")

_MISSING = object()


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class SettingsError(ValueError):
    """The settings file could not be read, checked or written."""


class SettingsFileError(SettingsError):
    """config.yaml is missing, is not YAML, or is not a mapping."""


class StaleSettingsError(SettingsError):
    """config.yaml changed on disk after the form was rendered."""


class InvalidSettingsError(SettingsError):
    """The edited text failed the daemon's own checks; nothing was written."""

    def __init__(self, errors: Sequence[str]) -> None:
        self.errors = list(errors)
        super().__init__("\n".join(self.errors))


# ---------------------------------------------------------------------------
# Form model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SettingField:
    """One editable scalar setting as the page should render it."""

    key: str
    kind: FieldKind
    value: str
    optional: bool = False
    choices: tuple[str, ...] = ()

    @property
    def is_reference(self) -> bool:
        """True when the file holds a ``${...}`` reference instead of a value."""
        return "${" in self.value

    @property
    def env_variables(self) -> tuple[str, ...]:
        """The environment variable names the value references, if any."""
        return _env_variables(self.value) if self.is_reference else ()


@dataclass(frozen=True)
class ModelRow:
    """One row of the ``models:`` alias -> provider/model id map."""

    alias: str
    id: str

    @property
    def is_reference(self) -> bool:
        """True when the id is a ``${...}`` reference and cannot be edited."""
        return "${" in self.id

    @property
    def env_variables(self) -> tuple[str, ...]:
        """The environment variable names the id references, if any."""
        return _env_variables(self.id) if self.is_reference else ()


@dataclass(frozen=True)
class SettingsForm:
    """The editable view of config.yaml, plus the text it was built from."""

    fingerprint: str
    fields: dict[str, SettingField]
    models: tuple[ModelRow, ...]

    def edited(
        self,
        values: Mapping[str, str],
        models: Sequence[ModelRow] | None = None,
    ) -> SettingsForm:
        """Return a copy carrying *values*, for re-rendering a failed save.

        Reference fields keep the file's text whatever was submitted: they are
        read-only, so the page should not have sent them at all.  ``models``
        replaces the rows when given.
        """
        fields = {
            key: (
                replace(setting, value=values[key])
                if key in values and not setting.is_reference
                else setting
            )
            for key, setting in self.fields.items()
        }
        rows = self.models if models is None else tuple(models)
        return replace(self, fields=fields, models=rows)


# ---------------------------------------------------------------------------
# The editable keys
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _FieldSpec:
    key: str
    kind: FieldKind
    optional: bool = False


# Order matters: the page renders the fields in this order.  The daemon-wide
# settings come first and the web UI block follows, so the page does not have
# to sort anything itself.
_FIELD_SPECS: tuple[_FieldSpec, ...] = (
    _FieldSpec("agent", "select"),
    _FieldSpec("poll_interval_seconds", "int"),
    _FieldSpec("turn_timeout_seconds", "int"),
    _FieldSpec("turn_idle_timeout_seconds", "int"),
    _FieldSpec("auto_branch", "bool"),
    _FieldSpec("webui.password", "password"),
    _FieldSpec("webui.anthropic_api_key", "password", optional=True),
    _FieldSpec("webui.anthropic_base_url", "text", optional=True),
    _FieldSpec("webui.soniox_api_key", "password", optional=True),
    _FieldSpec("webui.soniox_region", "select"),
    _FieldSpec("webui.api_token", "password", optional=True),
    _FieldSpec("webui.public_url", "text", optional=True),
    _FieldSpec("webui.tts_voice", "text"),
    _FieldSpec("webui.tts_speed", "float"),
)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def load_settings(workspace_dir: Path) -> SettingsForm:
    """Read config.yaml into a form.  Writes nothing.

    Raises:
        SettingsFileError: The file is missing, is not a regular file, is a
            symbolic link, is not YAML, or is not a mapping.
    """
    path = workspace_dir / "config.yaml"
    return _form_from_text(_read_config_text(path), path)


def _form_from_text(text: str, path: Path) -> SettingsForm:
    # The values shown and compared come from pyyaml, the parser the daemon
    # itself uses at startup, not from the round-trip loader: ruamel follows
    # YAML 1.2, where ``yes`` is a string, while pyyaml (YAML 1.1) reads it as
    # true.  Showing the round-trip value would render such a boolean as off
    # and then write ``false`` when some other field was edited.
    document = _startup_document(text, path)
    fields = {
        spec.key: SettingField(
            key=spec.key,
            kind=spec.kind,
            value=(
                _display_bool(_value_or_default(document, spec.key))
                if spec.kind == "bool"
                else _display(_value_or_default(document, spec.key))
            ),
            optional=spec.optional,
            choices=_choices(spec.key) if spec.kind == "select" else (),
        )
        for spec in _FIELD_SPECS
    }
    return SettingsForm(
        fingerprint=_fingerprint(text),
        fields=fields,
        models=_models_from_document(document),
    )


def _read_config_text(path: Path) -> str:
    """Read *path* without following a symbolic link or blocking on a FIFO.

    ``config.yaml`` is replaced by this module, so a symlink at that path would
    mean writing through it to a file the operator did not point the page at.
    The open uses ``O_NOFOLLOW`` and the descriptor is then checked for being a
    regular file; ``O_NONBLOCK`` keeps a FIFO from hanging the web thread
    before the check can run.  Both flags have no effect on a regular file.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SettingsFileError(
                f"Config file is a symbolic link, refusing to edit it: {path}"
            ) from None
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            raise SettingsFileError(f"Config file not found: {path}") from None
        raise SettingsFileError(
            f"Config file could not be read: {path} ({exc.strerror})"
        ) from None
    with os.fdopen(descriptor, encoding="utf-8") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise SettingsFileError(
                f"Config file is not a regular file, refusing to edit it: {path}"
            )
        return handle.read()


def _startup_document(text: str, path: Path) -> dict[str, Any]:
    """Parse *text* the way ``load_config`` does, for display and comparison."""
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise SettingsFileError(f"Invalid YAML in {path}: {exc}") from exc
    if document is None:
        raise SettingsFileError(f"Config file is empty: {path}")
    if not isinstance(document, dict):
        raise SettingsFileError(f"Config file must be a YAML mapping: {path}")
    return document


def _load_document(text: str, path: Path) -> CommentedMap:
    yaml = _round_trip_yaml(text)
    try:
        document = yaml.load(text)
    except YAMLError as exc:
        raise SettingsFileError(f"Invalid YAML in {path}: {exc}") from exc
    if document is None:
        raise SettingsFileError(f"Config file is empty: {path}")
    if not isinstance(document, CommentedMap):
        raise SettingsFileError(f"Config file must be a YAML mapping: {path}")
    return document


def _round_trip_yaml(text: str) -> YAML:
    yaml = YAML()
    # Quotes stay as written and a long new value is not folded across lines:
    # the page may only change the fields the human edited, so everything else
    # has to come back out of the emitter byte for byte.
    yaml.preserve_quotes = True
    yaml.width = 4096
    # The round-trip loader keeps comments, but indentation is one global
    # emitter setting rather than a property of the loaded document, so
    # without this every list in the file would be re-indented on save.
    yaml.indent(*_indentation(text))
    return yaml


#: A block-sequence item at the start of a line.  The trailing space matters:
#: ``-`` alone is an empty item and does not show where the content starts.
_BLOCK_ITEM_RE = re.compile(r"^( *)- ")


def _indentation(text: str) -> tuple[int, int, int]:
    """Read *text*'s own indentation as ``(mapping, sequence, offset)``.

    The values are the ones :meth:`ruamel.yaml.YAML.indent` takes, worked out
    from the first nested line and the first block-sequence item so an
    untouched part of the file keeps its layout.  A file with neither gets
    ruamel's defaults back, which is what it was already using.
    """
    lines = text.splitlines()
    mapping = _mapping_step(lines) or 2
    sequence = _sequence_steps(lines)
    if sequence is None:
        return mapping, mapping, 0
    return mapping, *sequence


def _mapping_step(lines: list[str]) -> int | None:
    for index, line in enumerate(lines):
        if _is_content(line) and not line.lstrip().startswith("-"):
            indent = _indent_of(line)
            parent = _parent_indent(lines, index)
            if parent is not None and indent > parent:
                return indent - parent
    return None


def _sequence_steps(lines: list[str]) -> tuple[int, int] | None:
    for index, line in enumerate(lines):
        match = _BLOCK_ITEM_RE.match(line)
        if match is None:
            continue
        dash = len(match.group(1))
        parent = _sequence_parent_indent(lines, index, dash)
        if parent is None:
            continue
        return dash + 2 - parent, dash - parent
    return None


def _sequence_parent_indent(lines: list[str], index: int, dash: int) -> int | None:
    """The indentation of the key a block-sequence item belongs to.

    Unlike a mapping's parent this may be the item's own indentation: the
    common ``hide_paths:`` followed by ``- ~/.ssh`` at the key's column puts
    the dash flush with its key.  A line at the same indent that is another
    item, or a continuation of a multi-line scalar, is not the owner.
    """
    for line in reversed(lines[:index]):
        if not _is_content(line):
            continue
        indent = _indent_of(line)
        if indent > dash:
            continue
        if indent == dash and not line.rstrip().endswith(":"):
            continue
        return indent
    return None


def _is_content(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _parent_indent(lines: list[str], index: int) -> int | None:
    """The indentation of the nearest earlier line that *index* sits under."""
    indent = _indent_of(lines[index])
    for line in reversed(lines[:index]):
        if not _is_content(line):
            continue
        if _indent_of(line) < indent:
            return _indent_of(line)
    return None


def _models_from_document(document: Mapping[str, Any]) -> tuple[ModelRow, ...]:
    raw = document.get("models")
    if not isinstance(raw, dict):
        return ()
    return tuple(
        ModelRow(alias=str(alias), id=_display(value)) for alias, value in raw.items()
    )


def _value_or_default(document: Mapping[str, Any], key: str) -> Any:
    value = _lookup(document, key)
    if value is not _MISSING:
        return value
    return _default_value(key)


def _lookup(document: Mapping[str, Any], key: str) -> Any:
    node: Any = document
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return _MISSING
        node = node[part]
    return node


def _default_value(key: str) -> Any:
    """The AppConfig default of *key*, or None when the field is required.

    Reading the models' own defaults keeps the form showing exactly what the
    daemon would use, with no second copy of the numbers to drift.
    """
    model, name = _model_and_name(key)
    info = model.model_fields[name]
    return None if info.is_required() else info.default


def _choices(key: str) -> tuple[str, ...]:
    model, name = _model_and_name(key)
    return tuple(
        str(choice) for choice in get_args(model.model_fields[name].annotation)
    )


def _model_and_name(key: str) -> tuple[type[BaseModel], str]:
    if key.startswith("webui."):
        return _WebUIConfig, key.split(".", 1)[1]
    return AppConfig, key


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------

#: A save is a read-check-write over one file and the web server is threaded,
#: so two tabs submitting at the same moment would both match the fingerprint
#: and the later write would silently drop the earlier edit.  The lock
#: serialises saves inside this process; an edit made by another program is
#: still caught only by the fingerprint, which is all any check can do there.
_SAVE_LOCK = threading.Lock()


def save_settings(
    workspace_dir: Path,
    form: SettingsForm,
    values: Mapping[str, str],
    models: Sequence[ModelRow] | None = None,
) -> None:
    """Apply submitted *values* to config.yaml after checking the result.

    *values* maps dotted field keys to submitted strings.  An absent key keeps
    its current value, surrounding whitespace is stripped, and an empty string
    removes an optional key.  A field the file holds as a ``${...}`` reference
    ignores its submitted value.  *models* updates the ``models:`` map when
    given; None leaves it alone.  Rows whose id is a ``${...}`` reference are
    never replaced or removed, whatever the request says.

    Raises:
        StaleSettingsError: The file no longer matches the form's fingerprint.
        InvalidSettingsError: The result failed a check.  Nothing was written.
        SettingsFileError: The current file cannot be read or parsed.
    """
    with _SAVE_LOCK:
        _save(workspace_dir / "config.yaml", form, values, models)


def _save(
    path: Path,
    form: SettingsForm,
    values: Mapping[str, str],
    models: Sequence[ModelRow] | None,
) -> None:
    current = _read_config_text(path)
    if _fingerprint(current) != form.fingerprint:
        raise StaleSettingsError(
            "config.yaml changed on disk since this page was loaded. "
            "Reload the page and try again."
        )

    document = _load_document(current, path)
    changed = _apply_fields(document, form, values)
    if models is not None:
        changed = _apply_models(document, form, models) or changed

    if not changed:
        # The checks still run: a successful save asks for a restart, and an
        # unchanged form can still hold a value the daemon would refuse to
        # start with (an environment variable unset since the page loaded, an
        # agent uninstalled since).
        errors = _check_text(current, path)
        if errors:
            raise InvalidSettingsError(errors)
        return

    buffer = io.StringIO()
    _round_trip_yaml(current).dump(document, buffer)
    new_text = buffer.getvalue()
    errors = _check_text(new_text, path)
    if errors:
        raise InvalidSettingsError(errors)
    _write(path, current, new_text)


def _apply_fields(
    document: CommentedMap, form: SettingsForm, values: Mapping[str, str]
) -> bool:
    changed = False
    for spec in _FIELD_SPECS:
        setting = form.fields[spec.key]
        if setting.is_reference or spec.key not in values:
            continue
        # Compare typed values, not text: a checkbox may submit "on" for a
        # field the file spells "true", and that is not an edit.
        submitted = _convert(setting, values[spec.key])
        if submitted == _convert(setting, setting.value):
            continue
        changed = True
        if spec.optional and submitted == "":
            _remove(document, spec.key)
        else:
            _assign(document, spec.key, submitted)
    return changed


def _convert(setting: SettingField, submitted: str) -> str | int | float | bool:
    text = submitted.strip()
    if setting.kind == "int":
        try:
            return int(text)
        except ValueError:
            pass
        # pyyaml reads ``30.0`` as a float, and pydantic accepts it for an int
        # field because the value is integral.  The form shows what startup
        # read, so a submit of that same text must not be an error.
        try:
            number = float(text)
        except ValueError:
            raise InvalidSettingsError(
                [f"{setting.key}: must be a whole number."]
            ) from None
        if not number.is_integer():
            raise InvalidSettingsError([f"{setting.key}: must be a whole number."])
        return int(number)
    if setting.kind == "float":
        try:
            return float(text)
        except ValueError:
            raise InvalidSettingsError([f"{setting.key}: must be a number."]) from None
    if setting.kind == "bool":
        return _convert_bool(text)
    return text


def _convert_bool(value: Any) -> bool:
    """Read *value* as the daemon's own model would when it loads the file.

    Only the true words matter: pydantic rejects everything else outright, and
    the form still has to show the field, so an unrecognised spelling reads as
    off rather than failing the page.
    """
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in _TRUE_WORDS


def _clean_models(rows: Sequence[ModelRow]) -> tuple[ModelRow, ...]:
    cleaned: list[ModelRow] = []
    seen: set[str] = set()
    for row in rows:
        alias = row.alias.strip()
        model_id = row.id.strip()
        if not alias and not model_id:
            continue
        if not alias:
            raise InvalidSettingsError(["models: every row needs an alias."])
        if not model_id:
            raise InvalidSettingsError([f"models: {alias!r} needs a model id."])
        if alias in seen:
            raise InvalidSettingsError([f"models: the alias {alias!r} appears twice."])
        seen.add(alias)
        cleaned.append(ModelRow(alias=alias, id=model_id))
    return tuple(cleaned)


def _assign(document: CommentedMap, key: str, value: Any) -> None:
    *parents, leaf = key.split(".")
    node: Any = document
    for part in parents:
        child = node.get(part)
        if not isinstance(child, dict):
            child = CommentedMap()
            node[part] = child
        node = child
    node[leaf] = _emitted(value)


def _remove(document: CommentedMap, key: str) -> None:
    *parents, leaf = key.split(".")
    node: Any = document
    for part in parents:
        node = node.get(part) if isinstance(node, dict) else None
        if not isinstance(node, dict):
            return
    node.pop(leaf, None)


def _apply_models(
    document: CommentedMap, form: SettingsForm, rows: Sequence[ModelRow]
) -> bool:
    """Apply submitted model rows to the existing map, entry by entry.

    Rebuilding the mapping would discard the comments and quoting on every
    entry, and an id the file holds as ``${VAR}`` must not be replaced or
    removed at all: the page cannot edit it, so the server keeps its row
    whatever the request says.  Rows that are present and unchanged are
    therefore left as the round-trip loader read them.
    """
    references = {row.alias: row.id for row in form.models if row.is_reference}
    submitted = [row for row in rows if row.alias.strip() not in references]
    cleaned = _clean_models(submitted)

    values: dict[str, str] = dict(references)
    order: list[str] = []
    existing = document.get("models")
    submitted_aliases = {row.alias for row in cleaned}
    if isinstance(existing, dict):
        for alias in existing:
            name = str(alias)
            if name in references or name in submitted_aliases:
                order.append(name)
    for row in cleaned:
        values[row.alias] = row.id
        if row.alias not in order:
            order.append(row.alias)
    for alias in references:
        if alias not in order:
            order.append(alias)

    if not order:
        if "models" in document:
            del document["models"]
            return True
        return False

    changed = False
    if not isinstance(existing, dict):
        existing = CommentedMap()
        document["models"] = existing
        changed = True
    else:
        for alias in list(existing):
            if str(alias) not in values:
                del existing[alias]
                changed = True
    for alias in order:
        value = values[alias]
        if alias not in existing:
            existing[_emitted(alias)] = _emitted(value)
            changed = True
        elif existing[alias] != value:
            existing[alias] = _emitted(value)
            changed = True
    return changed


def _emitted(value: Any) -> Any:
    """Wrap *value* for the round-trip emitter, quoting an ambiguous string.

    The daemon reads the file with pyyaml (YAML 1.1), where a plain ``yes``,
    ``on``, ``null`` or ``0123`` is not a string.  ruamel follows YAML 1.2 and
    would emit a plain string that pyyaml then reads as another type, so the
    setting would not survive the restart the save asks for.  Quoting only the
    strings that need it leaves the rest of the file's style alone.
    """
    if isinstance(value, str) and _pyyaml_would_misread(value):
        return DoubleQuotedScalarString(value)
    return value


def _pyyaml_would_misread(value: str) -> bool:
    try:
        parsed = yaml.safe_load(value)
    except yaml.YAMLError:
        return True
    return not (isinstance(parsed, str) and parsed == value)


# ---------------------------------------------------------------------------
# Checking and writing
# ---------------------------------------------------------------------------


def _check_text(text: str, path: Path) -> list[str]:
    try:
        config = parse_config_text(text, source=path)
    except ConfigError as exc:
        return exc.errors
    error = agent_binary_error(config.agent)
    return [] if error is None else [error]


def _write(path: Path, current: str, text: str) -> None:
    """Keep the old text as config.yaml.previous, then replace the file.

    Both files are created 0600: they hold live secrets, and the copy must not
    be briefly world-readable while it is being made.  Each one is written to
    a temp file in the same directory and moved into place, so a crash cannot
    leave a half-written copy for the next start to trip over.  The old code
    opened an existing ``.previous`` for writing and truncated it in place,
    which would have followed a symbolic link planted at that path.
    """
    _replace_text_file(path.with_name(path.name + ".previous"), current)
    _replace_text_file(path, text)


def _replace_text_file(path: Path, text: str) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "w") as handle:
            # mkstemp already creates 0600; setting it again keeps the rule
            # visible next to the secret bytes being written.
            os.fchmod(handle.fileno(), 0o600)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _display(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _display_bool(value: Any) -> str:
    """Show a boolean with the coercion the daemon applies at startup.

    pyyaml reads a *quoted* ``auto_branch: "yes"`` as the string ``"yes"``, and
    pydantic then accepts it for the field.  Showing the raw text left the
    checkbox unchecked, and the next save of any other field then wrote
    ``auto_branch: false`` behind the human's back.  The page only ever needs
    the two values the template compares against, so this returns ``"true"`` or
    ``"false"`` rather than the file's spelling.
    """
    return "true" if _convert_bool(value) else "false"


def _env_variables(value: str) -> tuple[str, ...]:
    return tuple(_ENV_REFERENCE_RE.findall(value))
