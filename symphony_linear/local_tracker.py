"""Built-in, on-disk tracker backend for the web UI.

Tickets live as one row per ticket in the workspace's shared SQLite database
and are loaded into memory at startup; uploaded bytes stay on disk under
``<workspace>/tickets/files/``.  ``LocalTracker`` implements the generic
``Tracker`` protocol, so the orchestrator works against it unchanged; the
``LocalTicketStore`` it wraps is the API the web layer uses for drafts,
comments and workflow states.

The legacy one-JSON-file-per-ticket store is imported once by
:func:`legacy_import`, which the cutover hands to the shared database's atomic
import together with the state and Web Push imports.

The ticket directory deliberately lives in the workspace root: the
orchestrator masks every workspace-root entry except the current ticket's
directory inside the sandbox, so agents cannot read other tickets.  The
database sits in the same root and is masked with it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from concurrent.futures import Future
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from markdown_it import MarkdownIt
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from symphony_linear.db import (
    LegacyImport,
    LegacyImportFailure,
    WorkspaceDatabase,
    database_path,
    legacy_path_mode,
    legacy_regular_file,
)
from symphony_linear.linear import Comment, Issue
from symphony_linear.presence import TicketPresence
from symphony_linear.secrets_file import (
    SecretsSyntaxError,
    read_secrets_file,
    validate_secret,
)
from symphony_linear.state import StateManager
from symphony_linear.tracker import (
    AttachmentDownloadError,
    ReplyFiles,
    ReplyMetadata,
    TrackerError,
    TrackerNotFoundError,
    TransitionTarget,
    TurnEnd,
    is_agent_kind,
    model_label_name,
)
from symphony_linear.webpush import WebPushStore, publish_needs_input_push
from symphony_linear.workspace import repo_secrets_path, resolve_secrets_dir

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Fixed workflow states
# ---------------------------------------------------------------------------

STATE_DRAFT = "Draft"
STATE_IN_PROGRESS = "In Progress"
STATE_NEEDS_INPUT = "Needs Input"
STATE_QA = "QA"
STATE_DONE = "Done"
STATE_PARKED = "Parked"

#: Every state a ticket may be in, in workflow order.  Parked sits beside Done
#: because it is the other way out of the workflow: a ticket the user is not
#: working on now, but has not finished.
TICKET_STATES: tuple[str, ...] = (
    STATE_DRAFT,
    STATE_IN_PROGRESS,
    STATE_NEEDS_INPUT,
    STATE_QA,
    STATE_PARKED,
    STATE_DONE,
)

#: States the daemon polls for.  Draft, Parked and Done tickets are never
#: triggered, so parking a ticket stops its turn and the next tick cleans the
#: workspace up exactly as it does for Done.
TRIGGERED_STATES: frozenset[str] = frozenset(
    {STATE_IN_PROGRESS, STATE_NEEDS_INPUT, STATE_QA}
)

#: States a human reply may be appended in.  Send is refused everywhere else,
#: including while a turn runs.  ``add_human_comment_once`` enforces this in
#: the same locked transaction as the append, so a racing state change cannot
#: leave a reply on a ticket that moved to In Progress, Done or Parked.
REPLY_STATES: frozenset[str] = frozenset({STATE_NEEDS_INPUT, STATE_QA})


#: Same footer the Linear and GitHub adapters append, so ``is_bot_comment``
#: keeps working.  The middle dot is U+00B7.
_BOT_FOOTER = "\n\n*Symphony · {kind}*"

#: Appended by the orchestrator to every message it sends the agent, because
#: on this backend the human reads the final reply on a ticket page and a
#: question buried in prose is easy to miss.  It rides in the user message
#: rather than a system prompt: ``opencode run`` has no system-prompt flag,
#: and the three agents must receive identical instructions.
QUESTION_FORMAT_NOTE = (
    'Put each question for the human in a callout: "> [!QUESTION] text", with '
    'options as "> - a" (choose one) or "> - [ ] a" (choose many), '
    'recommended first and marked "(recommended)".'
)

#: Like the question-format note, this rides in the user message and is re-sent
#: on every turn: compaction can drop a one-time instruction, and the agent
#: has no other way to learn that the directory exists.  It names the path the
#: agent can actually write to (``LocalTracker.reply_files_note`` fills it in),
#: which is why this is not a plain protocol constant.
REPLY_FILES_NOTE = (
    "Save files to attach to this reply in {outbox}, creating the directory if "
    "it is missing, using simple file names, and refer to each with a Markdown "
    "link or image whose target is the full path, e.g. "
    "![chart]({outbox}/chart.png). Other local paths do not work, repository "
    "paths included, so copy a repository file into {outbox} to attach it. "
    "Outbox files are moved when the reply posts. Images show inline, audio and "
    "video files play inline and .glb and .stl 3D models open in a viewer, so "
    "use them where they help."
)

#: The first path segment of every absolute URL the web UI serves.  A reply
#: link whose target starts with ``/`` but not with one of these is not a page
#: or a file of this daemon, so the reply says so (see ``_broken_local_links``).
#: This is a copy of the first segments of ``webui/routes.py`` because this
#: module must not import the web layer (the web layer imports this one, for
#: ``MAX_UPLOAD_BYTES``); ``tests/test_webui_server.py`` checks the two agree.
#: A route added without updating this set only makes the daemon add a wrong
#: "not attached" line under a working link, never hide a broken one.
WEB_UI_ROUTE_SEGMENTS: frozenset[str] = frozenset(
    {
        "",  # the bare ``/``
        "api",
        "archive",
        "files",
        "metrics",
        "new",
        "next",
        "parked",
        "projects",
        "raw",
        "repos",
        "search",
        "settings",
        "static",
        "sw.js",
        "tickets",
        "view",
        "voice",
    }
)

#: ``user_id`` reported for human comments, so the resume prompt names an
#: author instead of "unknown".
_HUMAN_USER_ID = "user"

_TICKET_ID_RE = re.compile(r"^SYM-(\d+)$")
#: A project id posted by a form or JSON field: ASCII decimal digits only,
#: with a length bound so an absurd string cannot become a giant integer.
PROJECT_ID_RE = re.compile(r"^[0-9]{1,18}$")
#: ``owner/name`` is accepted as GitHub-over-SSH shorthand.  Anything else
#: (https://, git@, ssh://, local paths) is passed through as a clone URL.
_REPO_SHORTHAND_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

#: The legacy JSON files :func:`legacy_import` reads once.  They are kept on
#: disk untouched for an operator; nothing writes them after the migration.
_COUNTER_FILE = "counter.json"

#: The managed repository list's legacy file: ``{"repos": [{"url": ..., "name":
#: ...}]}``.  It lives beside the ticket files so the sandbox's workspace-root
#: masking covered it, and it was seeded once from the tickets that existed at
#: first startup.
_REPOS_FILE = "repos.json"

#: How many accepted Send idempotency tokens a ticket keeps.  A token is only
#: useful while its request may still be retried, so an old one can go.
_MAX_SEND_TOKENS = 20

#: The stored file name is what the browser, the tracker URL and the Markdown
#: link regexes in ``attachments.py`` all see.  Restricting it to this
#: character set keeps it a single path component that cannot end the
#: ``[text](url)`` match early (no spaces, no ``)``, no separators).
_STORED_NAME_RE = re.compile(r"[A-Za-z0-9._-]+")

#: Everything else in an original file name, collapsed to one underscore.
_UNSAFE_STORED_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")

#: Long enough to stay recognisable, short enough to keep the whole stored
#: name well under the usual 255-byte filename limit.
_MAX_STORED_STEM = 80
_MAX_EXTENSION = 16

#: The original name is display metadata and the link text only; cap it so a
#: hostile query string cannot bloat the ticket JSON.
_MAX_ORIGINAL_NAME = 255

#: The upload route's own cap.  It lives here rather than in ``webui/api.py``
#: because ``local_tracker`` must never import the web layer (the web layer
#: imports this module), and the agent's reply outbox has to enforce exactly
#: the same limit as a browser upload: one file, one limit, either path.
MAX_UPLOAD_BYTES = 50 * 1024 * 1024

#: At most this many outbox files are attached to one reply, taken in name
#: order.  The rest stay in the outbox for the next final reply, so a runaway
#: turn cannot attach an unbounded number of files to one comment.
MAX_OUTBOX_FILES = 20

#: How much of an outbox file is read and written at a time.
_OUTBOX_CHUNK = 64 * 1024

#: Only these image types are served inline.  The decision is made from the
#: stored name's extension, never from the file's bytes.
_IMAGE_CONTENT_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

#: Audio types served inline so the browser's audio element can play them.
#: Like the image table this is an extension allowlist, so nothing in the
#: file's bytes can make an unrelated upload look like audio; the browser is
#: given a media type, never a document type.
_AUDIO_CONTENT_TYPES: dict[str, str] = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".weba": "audio/webm",
}

#: Video types served inline so the browser's video element can play them.
#: Like the other tables this is an extension allowlist; ``.webm`` and
#: ``.weba`` stay separate (the latter is audio).
_VIDEO_CONTENT_TYPES: dict[str, str] = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".ogv": "video/ogg",
}

#: The tracker's own upload URLs, as seen in a prompt/comment body.  Relative
#: only: an absolute URL is never one of ours, whatever its path.  The shape
#: is exactly what this tracker generates, so an unrelated ``/files/`` path is
#: not mistaken for one of ours.
_UPLOAD_PATH_RE = re.compile(
    r"^/files/(?P<ticket_id>SYM-[0-9]+)/(?P<name>[A-Za-z0-9._-]+)$"
)

#: Upload targets: the Draft's description, or the composer's pending reply.
TARGET_DESCRIPTION = "description"
TARGET_REPLY = "reply"
UPLOAD_TARGETS: frozenset[str] = frozenset({TARGET_DESCRIPTION, TARGET_REPLY})

#: States in which each target may be written.  A Draft's description is
#: fixed once it starts; a reply may be prepared in every composer state.
DESCRIPTION_FILE_STATES: frozenset[str] = frozenset({STATE_DRAFT})
REPLY_FILE_STATES: frozenset[str] = frozenset(
    {STATE_IN_PROGRESS, STATE_NEEDS_INPUT, STATE_QA}
)


# ---------------------------------------------------------------------------
# Upload helpers
# ---------------------------------------------------------------------------


def image_content_type(stored_name: str) -> str | None:
    """Return the inline image type for *stored_name*, or ``None``.

    Only the allowlisted image extensions are recognised, case-insensitively.
    Nothing about the file's contents is consulted.
    """
    return _IMAGE_CONTENT_TYPES.get(os.path.splitext(stored_name)[1].lower())


def audio_content_type(stored_name: str) -> str | None:
    """Return the inline audio type for *stored_name*, or ``None``.

    Only the allowlisted audio extensions are recognised, case-insensitively.
    Nothing about the file's contents is consulted.
    """
    return _AUDIO_CONTENT_TYPES.get(os.path.splitext(stored_name)[1].lower())


def video_content_type(stored_name: str) -> str | None:
    """Return the inline video type for *stored_name*, or ``None``.

    Only the allowlisted video extensions are recognised, case-insensitively.
    Nothing about the file's contents is consulted.
    """
    return _VIDEO_CONTENT_TYPES.get(os.path.splitext(stored_name)[1].lower())


def clean_original_name(value: str) -> str:
    """Return a safe display name derived from an untrusted file name.

    Only the last path component is kept, whatever separators the client used,
    and NUL bytes are dropped.  The result is capped; control characters are
    left alone here because Jinja escapes them on output and the link text
    builder normalises them.
    """
    name = value.replace("\\", "/").rsplit("/", 1)[-1].replace("\x00", "")
    name = name.strip()
    return name[:_MAX_ORIGINAL_NAME] or "file"


def stored_file_name(original_name: str) -> str:
    """Return a fresh, safe on-disk name for *original_name*.

    The name keeps the original extension when it has one, so the four inline
    image types remain recognisable, and prefixes it with random hex so two
    uploads of ``screenshot.png`` never collide.  A name that is only an
    extension (``.png``) is treated as a dotfile and does not become an image,
    since it has no extension as far as the browser is concerned.
    """
    base = clean_original_name(original_name)
    dot = base.rfind(".")
    if dot > 0:
        stem, extension = base[:dot], base[dot:]
    else:
        stem, extension = base, ""

    stem = _UNSAFE_STORED_CHARS_RE.sub("_", stem).strip("._") or "file"
    extension = _UNSAFE_STORED_CHARS_RE.sub("", extension)[: _MAX_EXTENSION + 1]
    if extension in ("", "."):
        extension = ""

    prefix = uuid.uuid4().hex[:16]
    return f"{prefix}-{stem[:_MAX_STORED_STEM]}{extension}"


def markdown_link_text(original_name: str) -> str:
    """Escape *original_name* so it cannot break a Markdown link.

    ``attachments.py`` matches ``[text](url)`` with a non-greedy group that
    stops at the first unescaped-looking ``]`` followed by ``(``.  Escaping
    those characters (and backslashes) keeps a name such as ``a](b`` inside
    the link text.  The asterisk is replaced with U+2217 too: ``*Symphony · ``
    is the bot footer marker ``is_bot_comment`` looks for, and a file name must
    not make a human reply look like a bot comment.  Newlines, the Unicode line
    separators and control characters become spaces because the regexes do
    not match them.
    """
    text = "".join(
        " "
        if ch in "\r\n\u2028\u2029\u0085" or ord(ch) < 0x20 or ord(ch) == 0x7F
        else ch
        for ch in original_name
    )
    for char in ("\\", "[", "]", "(", ")"):
        text = text.replace(char, "\\" + char)
    # A literal "*" here would reproduce the bot footer marker
    # "*Symphony · " and make the human reply look like a bot comment.
    # U+2217 ASTERISK OPERATOR reads the same but is not the marker.
    return text.replace("*", "\u2217")


def upload_path(url: str) -> tuple[str, str] | None:
    """Return ``(ticket_id, stored_name)`` for one of our canonical URLs.

    The match is against the raw string, never a parsed or decoded form: that
    makes malformed URLs (``urlsplit`` raises on some of them) simply "not
    ours", and it rejects query strings, fragments and percent-encoded aliases
    of the same path, which would otherwise bypass the de-duplication in
    ``attachments.py``.  This helper is the one definition used by
    ``is_upload_url``, ``download_attachment`` and the HTTP serving view.
    """
    match = _UPLOAD_PATH_RE.fullmatch(url)
    if match is None:
        return None
    return match.group("ticket_id"), match.group("name")


def body_with_file_refs(ticket_id: str, body: str, files: list["LocalFile"]) -> str:
    """Append one Markdown reference per stored file to *body*.

    This is the only place the references exist.  They are built on every
    read rather than stored, so the UI keeps showing text and files separately
    and calling this twice cannot duplicate them.
    """
    if not files:
        return body
    refs = "\n".join(
        f"{'!' if image_content_type(item.name) else ''}"
        f"[{markdown_link_text(item.original_name)}]"
        f"(/files/{ticket_id}/{item.name})"
        for item in files
    )
    if not body.strip():
        return refs
    return f"{body.rstrip()}\n\n{refs}"


# ---------------------------------------------------------------------------
# Agent reply outbox
# ---------------------------------------------------------------------------


class _OutboxTooLarge(Exception):
    """An outbox file grew past ``MAX_UPLOAD_BYTES`` while it was copied."""


@dataclass(frozen=True)
class _OutboxCopy:
    """One outbox entry that was copied into the ticket's file store.

    ``source_name`` is the entry's name in the outbox and ``record`` is the
    stored file.  The device and inode are the identity of the descriptor that
    was copied; they are compared again before the outbox entry is deleted, so
    a file a live QA serve swapped in meanwhile is left alone.
    """

    source_name: str
    record: "LocalFile"
    device: int
    inode: int


def _size_limit_text() -> str:
    return f"larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB"


def _open_outbox(outbox_dir: str) -> int | None:
    """Open and pin the agent's outbox directory, or return ``None``.

    The directory is agent-writable, so every later operation goes through
    this one descriptor: ``O_NOFOLLOW`` refuses a symlinked outbox, and
    ``O_DIRECTORY`` refuses anything that is not a directory.  Pinning it
    closes the window in which a live process (the QA serve shares the same
    ``/tmp``) could replace the directory between a check and a use.

    An outbox that is missing, a symlink, or a regular file (``ENOENT``,
    ``ELOOP`` or ``ENOTDIR``) is an empty outbox: the agent is told to create
    the directory itself, and a reply must still be posted when it did not or
    could not.  The reply's references to files then read as missing.
    """
    try:
        return os.open(outbox_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError:
        logger.warning(
            "Treating outbox %s as empty: it is not a directory",
            outbox_dir,
            exc_info=True,
        )
        return None


def _open_refusal_reason(directory_fd: int, name: str) -> str:
    """Say why opening one outbox entry failed, without following a symlink."""
    try:
        info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except OSError:
        return "unreadable"
    return "a symbolic link" if stat.S_ISLNK(info.st_mode) else "unreadable"


def _copy_from_descriptor(fd: int, destination: str) -> int:
    """Copy an already-open outbox descriptor to *destination*, returning bytes.

    The copy reads from the descriptor whose ``fstat`` was just checked, not
    from the path, so a file swapped in after that check cannot change what is
    copied.  The limit is enforced again on the bytes actually read: ``fstat``
    sees a size that the copy would otherwise be allowed to exceed.
    """
    written = 0
    out = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        while True:
            chunk = os.read(fd, _OUTBOX_CHUNK)
            if not chunk:
                return written
            written += len(chunk)
            if written > MAX_UPLOAD_BYTES:
                raise _OutboxTooLarge
            view = memoryview(chunk)
            while view:
                view = view[os.write(out, view) :]
    finally:
        os.close(out)


def _unlink_copied_outbox(outbox_fd: int, collected: list[_OutboxCopy]) -> None:
    """Delete the outbox entries that were copied, if they are still ours.

    A live process can replace an entry between the copy and this unlink (the
    QA serve shares the outbox's ``/tmp``), so the name is stat'ed again
    through the pinned directory and the entry is removed only while its
    device and inode still match the descriptor that was copied.  Otherwise
    the new file belongs to someone else and stays.
    """
    for item in collected:
        try:
            info = os.stat(item.source_name, dir_fd=outbox_fd, follow_symlinks=False)
        except OSError:
            continue
        if (info.st_dev, info.st_ino) != (item.device, item.inode):
            continue
        try:
            os.unlink(item.source_name, dir_fd=outbox_fd)
        except OSError:
            logger.warning(
                "Could not delete outbox entry %s", item.source_name, exc_info=True
            )


def _outbox_link_prefixes(outbox_dir: str) -> list[str]:
    """Return every path the agent may have used for the outbox directory.

    ``outbox_dir`` is the host path (``ReplyFiles.host_dir``).  Inside the
    sandbox the ticket directory is bound back at its real host path, so a
    link to ``<host outbox>/<name>`` names the same file as
    ``<link_prefix>/<name>``; an agent that printed ``os.getcwd()`` or resolved
    a symlinked workspace root writes that form instead.  The realpath is
    included as well because the sandbox binds the canonical path: a workspace
    root reached through a symbolic link gives a ``host_dir`` that exists on
    the host but not in the sandbox, where only the resolved one does.  The
    caller's ``link_prefix`` is not part of this list.  Only the parent is
    resolved: the outbox's own name is agent-controlled and may be a symbolic
    link, and ``_open_outbox`` refuses such an outbox as empty, so its target
    must not become an alias that a link to another directory could use.
    """
    prefixes = [outbox_dir]
    resolved = os.path.join(
        os.path.realpath(os.path.dirname(outbox_dir)), os.path.basename(outbox_dir)
    )
    if resolved != outbox_dir:
        prefixes.append(resolved)
    return prefixes


def _rewrite_outbox_links(
    body: str,
    ticket_id: str,
    collected: list[_OutboxCopy],
    link_prefixes: list[str],
) -> str:
    """Point each collected file's link at its ``/files/`` URL.

    The match is an exact string on ``](<prefix>/<name>)``, not Markdown
    parsing: markdown-it gives no inline character offsets, and a path merely
    mentioned in prose or a code span carries no ``](`` before it.  Link text
    is deliberately untouched.  Repeated occurrences are rewritten too, since
    ``str.replace`` replaces every one.  Every prefix is tried, because the
    same file can be linked under more than one of them.
    """
    for item in collected:
        for prefix in link_prefixes:
            body = body.replace(
                f"]({prefix}/{item.source_name})",
                f"](/files/{ticket_id}/{item.record.name})",
            )
    return body


def _link_destination(body: str, start: int) -> tuple[str, int]:
    """Return the destination inside the ``](`` that ends just before *start*.

    Parentheses are balanced, so a path that contains them is one destination.
    An optional title follows the destination after whitespace and starts with
    a quote or a parenthesis; it is dropped.  Any other text after whitespace
    is kept, because it is then part of the path.  The second item is the index
    of the closing parenthesis, or ``-1`` when there is none.
    """
    depth = 1
    index = start
    while index < len(body):
        char = body[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                break
        index += 1
    if index == len(body):
        return "", -1
    content = body[start:index].strip()
    if not content:
        return "", index
    parts = content.split(None, 1)
    if len(parts) == 2 and parts[1][0] not in "\"'(":
        return content, index
    return parts[0], index


#: A destination with a URL scheme (``https:``, ``mailto:``, ``data:``) is not
#: a path on this host, however much it looks like one.
_LINK_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


class _VerbatimLinkMarkdownIt(MarkdownIt):
    """Keep a parsed destination exactly as the reply wrote it.

    markdown-it percent-encodes every destination through ``mdurl``, so a
    target naming a file with a space or a non-ASCII character would be
    reported in a form the human cannot match against the reply.  Only the
    stored value changes: the parsing rules, ``validateLink`` included, are the
    preset's.
    """

    def normalizeLink(self, url: str) -> str:
        return url


#: One parser for the whole process, used only to find relative targets.
#: Parsing keeps no mutable state on the instance, so sharing it between the
#: posting worker and the web server's handler threads is safe.
_LINK_MD = _VerbatimLinkMarkdownIt("commonmark", {"html": False, "linkify": False})


def _relative_link_targets(body: str) -> list[str]:
    """Return the distinct relative link and image targets, in order.

    The absolute scan in ``_broken_local_links`` reads the raw text, so it also
    sees a ``](`` inside a code span or a fenced block, which is how an agent
    quotes Markdown.  A relative target is therefore found from the parsed
    inline tokens instead: a code span or fence is one token and produces no
    link, a reference-style link or image resolves to its definition elsewhere
    in the reply, and the angle brackets of ``[x](<docs/a.png>)`` are gone by
    then.  A target that is a ``#`` or ``?`` fragment, or carries a scheme, is
    not a local path and is left out.
    """
    targets: list[str] = []
    seen: set[str] = set()
    for token in _LINK_MD.parse(body):
        for child in token.children or []:
            if child.type == "link_open":
                target = child.attrGet("href") or ""
            elif child.type == "image":
                target = child.attrGet("src") or ""
            else:
                continue
            if (
                not target
                or target.startswith(("/", "#", "?"))
                or _LINK_SCHEME_RE.match(target)
            ):
                continue
            if target not in seen:
                seen.add(target)
                targets.append(target)
    return targets


def _broken_local_links(body: str, link_prefixes: list[str]) -> list[str]:
    """Return the distinct local link targets that are not web UI routes.

    This runs after the rewrite and reads only the text: the daemon must never
    open a path the agent names, so the answer is the same whether or not the
    file exists.  An absolute target (``/`` and not ``//``) is reported unless
    it is an outbox reference, which the "missing attachment" line names
    instead, or a web UI route.  A relative target (``docs/x.png``,
    ``./x.png``, ``../x.png``) is reported too: the ticket page resolves it
    against its own address, where no repository file is served, so the human
    would otherwise see a broken image with no explanation.  The absolute ones
    come from the raw scan below, unchanged, while the relative ones come from
    the parsed Markdown (``_relative_link_targets``), so an example of Markdown
    inside a code span or fence is not reported as a missing file.  The first
    occurrence's order is kept, absolute targets first.  Unlike the rewrite,
    the absolute destination is read with balanced parentheses and without an
    optional link title, so ``/home/x/chart(1).png`` and
    ``/home/x/a.png "title"`` are reported as the paths they name; nothing is
    rewritten here, so the stricter read costs nothing.
    """
    broken: list[str] = []
    seen: set[str] = set()
    start = 0
    while True:
        index = body.find("](", start)
        if index == -1:
            break
        content, end = _link_destination(body, index + 2)
        if end == -1:
            break
        target = content
        start = end + 1
        if not target.startswith("/") or target.startswith("//"):
            continue
        if any(target.startswith(f"{prefix}/") for prefix in link_prefixes):
            continue
        segment = target[1:].split("?", 1)[0].split("#", 1)[0].split("/", 1)[0]
        if segment in WEB_UI_ROUTE_SEGMENTS:
            continue
        if target not in seen:
            seen.add(target)
            broken.append(target)
    for target in _relative_link_targets(body):
        if target not in seen:
            seen.add(target)
            broken.append(target)
    return broken


def _with_outbox_notes(
    body: str,
    link_prefixes: list[str],
    skipped: list[tuple[str, str]],
    left_in_outbox: list[str],
) -> str:
    """Append one plain line per refused, absent, or deferred file.

    This runs after the rewrite, so every remaining ``](<prefix>/...)`` names
    a file that was not collected.  A file that was refused is reported once,
    with its reason, and its references are not reported again as missing.
    Files past the per-reply cap are counted in one line and their references
    are not reported as missing either: they were deferred, not lost.  A link
    to any other local path, absolute or relative, is reported as not
    attached: the daemon reads nothing outside the outbox, so without the line
    the human only sees a broken image.
    """
    lines = [f"- {markdown_link_text(name)}: {reason}" for name, reason in skipped]
    refused = {name for name, _reason in skipped}
    deferred = set(left_in_outbox)
    missing: set[str] = set()
    for prefix in link_prefixes:
        marker = f"]({prefix}/"
        start = 0
        while True:
            index = body.find(marker, start)
            if index == -1:
                break
            end = body.find(")", index + len(marker))
            if end == -1:
                break
            name = body[index + len(marker) : end]
            if (
                name
                and name not in refused
                and name not in deferred
                and name not in missing
            ):
                missing.add(name)
                lines.append(f"- {markdown_link_text(name)}: missing attachment")
            start = end + 1
    for target in _broken_local_links(body, link_prefixes):
        lines.append(
            f"- {markdown_link_text(target)}: not attached, only outbox files are"
        )
    if left_in_outbox:
        count = len(left_in_outbox)
        noun = "file" if count == 1 else "files"
        lines.append(f"- {count} more {noun} left in the outbox for the next reply.")
    if not lines:
        return body
    return f"{body.rstrip()}\n\n**Symphony: attachments not included**\n" + "\n".join(
        lines
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _iso_now() -> str:
    """Return the current time as a timezone-aware ISO 8601 string."""
    return datetime.now(timezone.utc).isoformat()


def _ticket_number(ticket_id: str) -> int:
    """Return the numeric part of ``SYM-<n>`` for ordering."""
    match = _TICKET_ID_RE.match(ticket_id)
    # LocalTicket validates this, so a mismatch means the file was hand-edited.
    return int(match.group(1)) if match else 0


def _parse_timestamp(value: str) -> datetime:
    """Parse a stored ISO timestamp, treating anything unparseable as oldest."""
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _searchable_comments(ticket: LocalTicket) -> list[str]:
    """Return the comment bodies a search may look at, newest first.

    Human comments (``kind is None``) and agent replies are searchable;
    workspace, cleanup, error and QA notices are not, because they are the
    daemon talking to itself and matching them would bury real results.  An
    agent reply's bot footer is removed first: every reply ends with the same
    ``*Symphony · <kind>*`` line, so searching the stored body verbatim would
    make "symphony" match every ticket that has ever been worked on.
    """
    bodies: list[str] = []
    for comment in reversed(ticket.comments):
        if comment.kind is None:
            bodies.append(comment.body)
        elif is_agent_kind(comment.kind):
            bodies.append(_BOT_FOOTER_RE.sub("", comment.body))
    return bodies


def _search_hit(
    ticket: LocalTicket,
    patterns: list[re.Pattern[str]],
    comments: list[str],
    longest_word: int,
) -> SearchHit | None:
    """Report where one already-matching ticket matched.

    The excerpt comes from the first field the search looks at that holds a
    query word, so a ticket whose title matches is reported as a title hit
    even when its description matches too: the title is the more useful thing
    to show.  ``None`` means the ticket matched in none of the inspected
    fields, which cannot happen while the caller tests the same ``haystacks``
    order.  ``longest_word`` bounds the excerpt's highlight scan; see
    :func:`_match_spans`.
    """
    if _first_match(patterns, ticket.title) is not None:
        return SearchHit(ticket=ticket.model_copy(deep=True), field="title")
    if (match := _first_match(patterns, ticket.description)) is not None:
        return SearchHit(
            ticket=ticket.model_copy(deep=True),
            field="description",
            excerpt=_excerpt(ticket.description, patterns, match, longest_word),
        )
    for body in comments:
        if (match := _first_match(patterns, body)) is not None:
            return SearchHit(
                ticket=ticket.model_copy(deep=True),
                field="comment",
                excerpt=_excerpt(body, patterns, match, longest_word),
            )
    return None


def _first_match(patterns: list[re.Pattern[str]], text: str) -> re.Match[str] | None:
    """Return the earliest match of any pattern in *text*, or ``None``.

    Compiled per query so the escape and compile cost is paid once rather
    than once per ticket, and ``re.IGNORECASE`` is what makes the search
    case-insensitive without lowercasing: a lowered copy would make the
    match offsets disagree with the original text for characters whose case
    folding changes their length, which is exactly what the excerpt needs
    them for.
    """
    first: re.Match[str] | None = None
    for pattern in patterns:
        match = pattern.search(text)
        if match is not None and (first is None or match.start() < first.start()):
            first = match
    return first


def _append_segment(
    segments: list[SearchSegment], text: str, *, is_match: bool
) -> None:
    """Append *text* to *segments*, merging it into a run of the same kind."""
    if not text:
        return
    if segments and segments[-1].is_match == is_match:
        segments[-1] = SearchSegment(text=segments[-1].text + text, is_match=is_match)
    else:
        segments.append(SearchSegment(text=text, is_match=is_match))


def _match_spans(
    patterns: list[re.Pattern[str]], text: str, start: int, end: int, longest_word: int
) -> list[tuple[int, int]]:
    """Return the merged match spans of every pattern inside ``text[start:end]``.

    Every occurrence of every query word is highlighted, not just the one the
    window is centred on, so "login rate" marks both words.  The spans are
    merged where they overlap, because two query words can cover the same
    characters ("ab" and "ba" in "aba") and highlighting each separately would
    break one highlighted run in two.

    The scan is bounded to the window plus ``longest_word - 1`` characters on
    each side, because a word of length L can start at most L-1 characters
    before the window and still overlap it.  Scanning the whole field instead
    would enumerate every occurrence of a one-letter query in a long reply,
    under the store lock; this keeps one query proportional to its excerpt.
    """
    margin = longest_word - 1
    scan_start = max(0, start - margin)
    scan_end = min(len(text), end + margin)
    spans: list[tuple[int, int]] = []
    for pattern in patterns:
        for match in pattern.finditer(text, scan_start, scan_end):
            if match.end() <= start or match.start() >= end:
                continue
            spans.append((max(match.start(), start), min(match.end(), end)))
    spans.sort()
    merged: list[tuple[int, int]] = []
    for span_start, span_end in spans:
        if merged and span_start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], span_end))
        else:
            merged.append((span_start, span_end))
    return merged


def _excerpt(
    text: str, patterns: list[re.Pattern[str]], first: re.Match[str], longest_word: int
) -> list[SearchSegment]:
    """Build the highlighted excerpt around *first* in *text*.

    The window is cut on character offsets, so a match in a long word is not
    pushed out of view; whitespace runs inside it are collapsed to one space
    so a reply's Markdown paragraph breaks do not become blank lines in a
    result row, and the collapsed runs carry the match flag only when a match
    overlapped them.  Every query word is marked inside the window, not only
    the ``first`` that centred it.  ``longest_word`` bounds the highlight scan;
    see :func:`_match_spans`.
    """
    start = max(0, first.start() - _EXCERPT_CONTEXT_CHARS)
    end = min(len(text), first.end() + _EXCERPT_CONTEXT_CHARS)
    window = text[start:end]
    spans = _match_spans(patterns, text, start, end, longest_word)

    def is_match(offset: int) -> bool:
        position = start + offset
        return any(span_start <= position < span_end for span_start, span_end in spans)

    segments: list[SearchSegment] = []
    index = 0
    while index < len(window):
        if window[index].isspace():
            run_match = False
            while index < len(window) and window[index].isspace():
                run_match = run_match or is_match(index)
                index += 1
            _append_segment(segments, " ", is_match=run_match)
            continue
        run_match = is_match(index)
        run_start = index
        while (
            index < len(window)
            and not window[index].isspace()
            and is_match(index) == run_match
        ):
            index += 1
        _append_segment(segments, window[run_start:index], is_match=run_match)

    if segments and segments[0].text == " ":
        segments.pop(0)
    if segments and segments[-1].text == " ":
        segments.pop()
    if start > 0:
        segments.insert(0, SearchSegment(text="…"))
    if end < len(text):
        segments.append(SearchSegment(text="…"))
    return segments


def repo_short_name(url: str) -> str:
    """Derive the ``owner/name`` display name from a repository value.

    Accepts the store's ``owner/name`` shorthand, HTTPS/SSH URLs and
    ``git@host:owner/name`` scp-style syntax.  Credentials embedded in a URL
    are never shown.  Returns an empty string for an empty value or one with
    no path part; the web layer turns that into its "No project" label.
    """
    value = url.strip()
    if not value:
        return ""
    if value.endswith(".git"):
        value = value[: -len(".git")]

    if "://" in value:
        try:
            path = urlsplit(value).path
        except ValueError:
            # Malformed URL (for example an unclosed IPv6 bracket).  Render
            # the raw value: Jinja autoescapes it, and a page must never fail
            # because a ticket has a bad repository string.
            return value
    elif value.startswith("git@") and ":" in value:
        path = value.split(":", 1)[1]
    else:
        path = value

    parts = [part for part in path.strip("/").split("/") if part]
    if not parts:
        return ""
    if parts[-1].endswith(".git"):
        parts[-1] = parts[-1][: -len(".git")]
    if len(parts) == 1:
        return parts[0]
    return f"{parts[-2]}/{parts[-1]}"


_SCP_REMOTE_RE = re.compile(r"^[^@/]+@(?P<host>[^:/]+):(?P<path>.+)$")
_REMOTE_SCHEMES = frozenset({"ssh", "https", "http", "git"})


def project_canonical_key(url: str) -> str:
    """Return the key under which two forms of one repository match.

    ``owner/name`` shorthand is a GitHub repository, so it shares a key with
    every GitHub remote form of the same path: scp-style SSH, and an
    ``http``/``https``/``ssh``/``git`` URL, with or without a trailing
    ``.git`` or slash.  Credentials and the URL scheme are dropped, the host
    is always lowercased, and an explicit port stays part of the key so
    ``ssh://host:22/x`` and ``ssh://host:2222/x`` are different remotes.
    Only GitHub's path is lowercased: other hosts may be case-sensitive.  A
    value that is not a remote (a local path) only matches itself with
    trailing slashes normalised.
    """
    value = url.strip()
    if not value:
        return ""
    port: int | None = None
    if _REPO_SHORTHAND_RE.match(value):
        host = "github.com"
        path = value
    else:
        scp_match = _SCP_REMOTE_RE.match(value)
        if scp_match is not None:
            host = scp_match.group("host").lower()
            path = scp_match.group("path")
        else:
            try:
                parsed = urlsplit(value)
                port_value = parsed.port
            except ValueError:
                return f"local:{value.rstrip('/')}"
            if parsed.scheme not in _REMOTE_SCHEMES or not parsed.hostname:
                return f"local:{value.rstrip('/')}"
            host = parsed.hostname.lower()
            path = parsed.path
            port = port_value
    path = path.strip("/")
    if path.lower().endswith(".git"):
        path = path[: -len(".git")]
    if not path:
        return f"local:{value.rstrip('/')}"
    if host == "github.com":
        path = path.casefold()
    host_key = f"{host}:{port}" if port is not None else host
    return f"{host_key}/{path}"


def selection_token(project_id: int | None, new_project_url: str = "") -> str:
    """Return a non-empty token when a project selection is present."""
    if project_id is not None:
        return str(project_id)
    return new_project_url.strip()


def _repo_selection(repo: str, repo_name: str = "") -> tuple[str, str]:
    """Return the stripped ``(url, name)`` a repository-input selection carries."""
    return repo.strip(), repo_name.strip()


# ---------------------------------------------------------------------------
# Stored models
# ---------------------------------------------------------------------------


class LocalFile(BaseModel):
    """An uploaded file attached to a ticket or one of its comments.

    ``name`` is the server-generated on-disk name and the last segment of the
    ``/files/`` URL.  ``original_name`` is display metadata and the Markdown
    link text, and ``size`` is the number of bytes written.
    """

    name: str
    original_name: str
    size: int = 0

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        if _STORED_NAME_RE.fullmatch(v) is None or v in (".", ".."):
            raise ValueError(f"Invalid stored file name {v!r}")
        return v


class RepoEntry(BaseModel):
    """One managed project.

    Tickets reference ``id``; ``url`` is the clone URL the ticket's checkout
    and secrets file use, ``name`` is the label the editor shows, and
    ``archived`` hides it from the active lists while its tickets keep
    working.  URLs are unique and compared after stripping whitespace.
    """

    id: int
    url: str
    name: str = ""
    archived: bool = False


class LocalComment(BaseModel):
    """A comment as stored on disk.

    ``kind`` is the footer label the bot supplied (e.g. ``"final"``), and is
    ``None`` for a human comment.  The web UI uses it to style bot comments;
    the orchestrator only looks at ``body``, which includes the appended file
    references when ``files`` is not empty.

    ``summary`` is the web UI's one-line account of an agent reply, shown on
    the home page's Needs Input rows.  It is ``None`` for human comments, for
    replies summarised without ``webui.anthropic_api_key``, and until the
    background request lands.

    ``spoken_summary`` is the listening script of an agent reply, generated
    beside ``summary`` or on demand.  It is stored because writing it costs an
    API call that a restart must not repeat.

    ``idempotency_key`` is the caller-supplied key an agent API reply was
    posted with.  It is stored on the comment so a retried request can find and
    return the reply the first attempt stored; an empty value means the comment
    carries no such key.  It is deliberately kept out of every API and page
    response: it is the caller's own string, not something to read back.

    ``consumed_composer`` says whether this comment consumed the composer's
    draft, card answers and notes.  A browser Send does; Retry and the agent
    API post a reply from outside the composer and leave all three alone.  The
    ticket page uses it in the poll to clear notes another tab's Send carried,
    without clearing them for a comment that never touched them.

    ``context_tokens``, ``requested_model`` and ``used_model`` are the reply's
    structured values, kept beside the footer ``kind`` so no reader parses
    that presentation text.  They are all ``None`` for a human comment, for a
    notice, and until a stored agent reply has been converted once.
    """

    id: str
    body: str
    kind: str | None = None
    summary: str | None = None
    spoken_summary: str | None = None
    idempotency_key: str = ""
    consumed_composer: bool = False
    #: True for a queued reply posted by ``finish_turn``.  Restart recovery
    #: needs it to tell that the reply before it completed its turn.
    delivered_from_queue: bool = False
    created_at: str = Field(default_factory=_iso_now)
    files: list[LocalFile] = Field(default_factory=list)
    #: The turn's context-window size, as the footer's ``context:`` segment
    #: used to say.  ``None`` for a plain ``final`` reply.
    context_tokens: int | None = None
    #: The model override the ticket asked for, ``None`` on Default.  This is
    #: what the reply header's model dot names.
    requested_model: str | None = None
    #: The model the harness reported for the turn, which can differ from
    #: ``requested_model`` when an agent fallback took over.
    used_model: str | None = None


class QuestionAnswer(BaseModel):
    """The saved answer to one question card.

    ``selected`` holds the indexes of the chosen options in the order the card
    renders them, ``edits`` maps an option index to the text the human typed in
    its pencil field, ``other`` is the free-text or "Other" text, and
    ``other_chosen`` says whether that text is a chosen answer.  The chosen bit
    is separate from the text because a text kept after choosing a listed
    option stays visible but must not answer the question.  The server
    validates this shape and stores it verbatim; the page decides which
    indexes still exist in the current reply and how the pieces are assembled
    into the reply comment.

    Unknown keys are ignored, not refused: these models are read from the
    stored ticket payload, and a key written by a later version must not
    stop an older daemon from loading the ticket.
    """

    question_index: int = Field(ge=0)
    selected: list[int] = Field(default_factory=list)
    edits: dict[int, str] = Field(default_factory=dict)
    other: str = ""
    other_chosen: bool = False


class ReplyAnswers(BaseModel):
    """Answers to the question cards of one agent reply.

    ``comment_id`` names the agent comment the answers belong to.  The page
    applies them only while that comment is still the newest agent reply, so a
    stale snapshot cannot answer a later question.  The whole object is cleared
    with the reply draft when Send consumes the composer.
    """

    comment_id: str = ""
    questions: list[QuestionAnswer] = Field(default_factory=list)


class ReplyNote(BaseModel):
    """One note the human wrote about a passage of an agent reply.

    ``id`` is generated by the page and names the note across saves, so a
    reload can restore the same card.  ``comment_id`` names the agent reply the
    quoted passage belongs to; because notes may sit on any reply, they do not
    go stale when a newer reply arrives.  ``quote`` is the selected text as
    plain text and ``text`` is what the human wrote about it.  The server
    validates the shape and stores all of them verbatim: the page finds the
    quote in the rendered reply and assembles the comment body.  ``occurrence``
    names which match of a repeated quote the note was written on.

    Unknown keys are ignored, not refused: these models are read from the
    stored ticket payload, and a key written by a later version must not
    stop an older daemon from loading the ticket.
    """

    id: str
    comment_id: str
    quote: str = ""
    text: str = ""
    #: Which match of ``quote`` in the reply's body this note refers to, in
    #: document order among the normalized matches, so a repeated passage
    #: restores to the occurrence the human selected.  A note that names an
    #: occurrence that no longer exists falls back to the first match on the
    #: the page.  The default keeps payloads written before this field loading.
    occurrence: int = Field(default=0, ge=0)


class ReplyNotes(BaseModel):
    """The page's whole note snapshot, and the notes stored for a ticket.

    ``base_comment_id`` is the newest comment the page had when it saved, and
    it is used only by the save guard in ``LocalTicketStore.set_reply_draft``:
    a snapshot whose base is followed by a human comment is stale and is
    refused, which is what stops a tab that never saw a Send from restoring
    the notes that Send consumed.  The stored copy keeps the base of the save
    that was accepted; the page sends its own current newest comment id.

    ``notes`` is in the page's own order, which is the order the page assembles
    notes into the reply body.  The whole object is cleared with the reply
    draft when Send consumes the composer.
    """

    base_comment_id: str = ""
    notes: list[ReplyNote] = Field(default_factory=list)


class QueuedReply(BaseModel):
    """A reply the human chose to send after the running turn succeeds.

    ``body`` is the composer's assembled comment, frozen when it was queued, and
    ``token`` names this queued reply so that a stale page cannot cancel a newer
    one.  ``model`` and ``set_model`` are the composer's Model choice, with the
    meaning they have in ``LocalTicketStore.add_human_comment_once``.  The
    attachments are the ticket's ``pending_files`` and the editable form is its
    saved draft, answers and notes; the store refuses changes to all of them
    while a reply is queued.
    """

    body: str
    token: str
    model: str | None = None
    set_model: bool = False


class LocalTicket(BaseModel):
    """A ticket stored on disk.

    ``extra="allow"`` keeps unknown fields written by a later version, so
    adding e.g. reply drafts, files or a seen marker does not need a
    migration.  Nothing but the fields listed here is read today.
    """

    model_config = ConfigDict(extra="allow")

    id: str
    title: str = ""
    description: str = ""
    #: The managed project this ticket belongs to, or ``None`` for a ticket
    #: with no project yet (a Draft) or the explicit No project choice.
    project_id: int | None = None
    #: A Draft's inline new repository, not in the managed list until Start
    #: resolves it.  Start is the only path that creates a project, so typing
    #: a half-finished URL during autosave leaves the list alone.
    new_project_url: str = ""
    new_project_name: str = ""
    #: True only when the user explicitly chose No project.  It defaults to
    #: false so older payloads and incomplete project selections are never
    #: read as that choice.
    no_project: bool = False
    model: str | None = None
    state: str = STATE_DRAFT
    comments: list[LocalComment] = Field(default_factory=list)
    #: Files attached to the ticket's own text (the Draft's description).
    #: They stay on the ticket after Start and move with it to Done.
    files: list[LocalFile] = Field(default_factory=list)
    #: Files attached to the reply composer but not sent yet.  On Send they
    #: move onto the new comment; Discarding the Draft deletes them with it.
    pending_files: list[LocalFile] = Field(default_factory=list)
    #: Client-generated tokens of replies the web UI has already accepted.
    #: A retry that reuses one of these must not post the same reply twice.
    #: Only the most recent ``_MAX_SEND_TOKENS`` are kept.
    accepted_send_tokens: list[str] = Field(default_factory=list)
    #: The reply composer's text, saved by the page while the user types.  It
    #: is cleared when the reply is sent and never touches ``updated_at``: a
    #: note being typed is not activity for the home list's ordering.
    reply_draft: str = ""
    #: When ``reply_draft`` was last written, for the "Saved 14:38" indicator.
    reply_draft_saved_at: str | None = None
    #: Answers to the question cards of the agent reply named by
    #: ``ReplyAnswers.comment_id``.  They are saved beside the reply draft by
    #: the page, which ignores them once that reply is no longer the newest,
    #: and are cleared with the draft when Send consumes the composer.
    reply_answers: ReplyAnswers | None = None
    #: The human's notes about passages of agent replies, saved beside the
    #: reply draft.  They may belong to any reply, so the page restores them
    #: as they are and only a human comment newer than ``base_comment_id``
    #: refuses a save; a consuming Send clears them with the draft.
    reply_notes: ReplyNotes | None = None
    #: At most one reply waiting for the running turn.  It exists only while the
    #: ticket stays in the same In Progress stint: every state change drops it.
    queued_reply: QueuedReply | None = None
    #: Tokens already used to queue a reply.  They are kept apart from
    #: ``accepted_send_tokens`` so that an ordinary Send reusing the token of a
    #: cancelled queue is not dropped as a duplicate.
    queued_reply_tokens: list[str] = Field(default_factory=list)
    #: The newest comment the user has seen on the ticket page.  ``None`` means
    #: nothing has been seen yet.  Advanced by a POST from the page, never by a
    #: GET, and never moved backwards.
    seen_comment_id: str | None = None
    created_at: str = Field(default_factory=_iso_now)
    updated_at: str = Field(default_factory=_iso_now)
    state_changed_at: str = Field(default_factory=_iso_now)

    @field_validator("id")
    @classmethod
    def _validate_id(cls, v: str) -> str:
        if not _TICKET_ID_RE.match(v):
            raise ValueError(f"Ticket id must look like 'SYM-<n>', got {v!r}")
        return v

    @field_validator("state")
    @classmethod
    def _validate_state(cls, v: str) -> str:
        if v not in TICKET_STATES:
            raise ValueError(
                f"Unknown ticket state {v!r}; expected one of "
                f"{', '.join(TICKET_STATES)}"
            )
        return v

    @model_validator(mode="after")
    def _validate_project_selection(self) -> LocalTicket:
        if self.no_project and (
            self.project_id is not None or self.new_project_url.strip()
        ):
            raise ValueError("A ticket cannot have both a repository and No project")
        return self

    @property
    def identifier(self) -> str:
        """Return the human-readable identifier, which equals the id."""
        return self.id


#: The three places a search match can be reported from, in the order the
#: search looks at them.  A hit names the first one that holds a query word,
#: so a title match is reported as a title even when the description also
#: matches.
SEARCH_FIELDS: tuple[str, ...] = ("title", "description", "comment")

#: Characters of context shown on each side of the match in an excerpt.
#: Chosen to fit a search result row on one phone line without the page
#: having to truncate the excerpt again.
_EXCERPT_CONTEXT_CHARS = 60

#: The footer ``post_comment`` appends to a bot comment.  Matched only at the
#: end of the body, because a reply can legitimately quote an older bot
#: comment, and stripping that quoted one would hide real reply text.
_BOT_FOOTER_RE = re.compile(r"\n\n\*Symphony · [^\n]*\*\s*$")


class SearchSegment(BaseModel):
    """One run of excerpt text, either a match or the text around it.

    Kept as segments rather than as plain text plus spans so a template can
    highlight a match without ever marking agent-written text safe: it
    escapes each segment's ``text`` and wraps only the ``is_match`` ones.
    """

    text: str
    is_match: bool = False


class SearchHit(BaseModel):
    """One ticket returned by :meth:`LocalTicketStore.search`.

    ``field`` is one of ``SEARCH_FIELDS``.  ``excerpt`` is the raw Markdown of
    the matching description or comment, never rendered, with the window
    around the first match already collapsed to a single line and cut with an
    ellipsis where text was dropped; it is empty for a title hit, because the
    title is on the ticket itself and an excerpt of it would just repeat it.
    ``ticket`` is a deep copy, like every other store read.
    """

    ticket: LocalTicket
    field: str
    excerpt: list[SearchSegment] = Field(default_factory=list)


def display_title(ticket: LocalTicket) -> str:
    """Return the title to show, falling back to the first non-empty line.

    With ``webui.anthropic_api_key`` set, Start stores an empty title and the
    automatic title is written asynchronously; the empty title is the marker
    that nothing has been written yet.  Until it lands (and if it never does),
    this fallback is the ticket's name, so the web UI and the orchestrator's
    prompt show the same heading.  Both call this one helper for that reason.
    """
    title = ticket.title.strip()
    if title:
        return title
    first_line = next(
        (line.strip() for line in ticket.description.splitlines() if line.strip()),
        "",
    )
    return first_line or "Untitled draft"


def project_selection_error(repo: str, no_project: bool) -> str | None:
    """Return the validation message for a project selection, or ``None``.

    An empty repository with ``no_project`` false is an incomplete selection,
    not the explicit No project choice.  Choosing both is refused rather than
    resolved in favour of either side.
    """
    if no_project and repo.strip():
        return "Choose a project or No project, not both."
    if not no_project and not repo.strip():
        return "Choose a project or enter a repo URL."
    return None


class ProjectConflictError(ValueError):
    """A mutation would combine a repository with No project."""


class ProjectURLConflictError(ValueError):
    """A project URL change would collide with another project.

    The comparison is by canonical repository key, so an alias of another
    project's URL is refused too.
    """


# ---------------------------------------------------------------------------
# Ticket store
# ---------------------------------------------------------------------------


class FileStoreError(Exception):
    """The uploaded-file store could not perform an operation."""


class FileContainmentError(ValueError):
    """A ticket or file path failed the store's containment checks.

    Subclasses ``ValueError`` so existing callers that treat any refusal as a
    value/state error keep their status, while a caller that can tell the
    difference (the agent API) answers "not found" instead of blaming the
    ticket's state.  A rejected symlink or a name with a path separator is a
    fact about the path, not about the ticket.
    """


class QueuedReplyError(ValueError):
    """A write was refused because a queued reply has frozen the composer."""


class DraftValidationError(ValueError):
    """A Draft failed the caller's Start validation under the store lock.

    ``errors`` is the field-to-message mapping the validation callable
    returned.  It subclasses ``ValueError`` so existing callers that treat a
    refused start as a value error keep working; callers that need the
    messages catch this class first.
    """

    def __init__(self, errors: Mapping[str, str]) -> None:
        super().__init__(" ".join(errors.values()))
        self.errors = dict(errors)


@dataclass(frozen=True)
class _ProjectDelta:
    """One project created or updated inside a transaction that has committed."""

    entry: RepoEntry
    insert: bool = False
    update_id: int | None = None


@dataclass(frozen=True)
class PendingUpload:
    """A reserved on-disk name for an upload whose body is still streaming.

    ``path`` is already containment-checked by the store; the caller writes a
    temporary file next to it and renames it into place, then calls
    :meth:`LocalTicketStore.register_file`.
    """

    ticket_id: str
    name: str
    original_name: str
    target: str
    path: Path


def _notes_are_stale(ticket: LocalTicket, notes: ReplyNotes) -> bool:
    """Return whether a human comment follows the notes' save base.

    A snapshot's base is the newest comment its page had when it saved; a
    human comment after it is one the page had not seen, and it is what a
    consuming Send posts.  The draft save refuses such a snapshot, and a
    duplicate Send uses the same rule to clear a stored one that would
    otherwise reappear on reload.  A base that is not among the comments
    counts as before all of them, so any human comment makes it stale.
    """
    base = next(
        (
            index
            for index, comment in enumerate(ticket.comments)
            if comment.id == notes.base_comment_id
        ),
        -1,
    )
    return any(comment.kind is None for comment in ticket.comments[base + 1 :])


#: The permanent marker for the one-time import of the built-in store's legacy
#: JSON files.  The name is stored in ``legacy_imports`` and is never reused:
#: changing what the import means needs a new name, because the marker is what
#: stops the old files from being read again.
LEGACY_TICKETS_IMPORT_NAME = "tickets"


def legacy_import(directory: Path) -> LegacyImport:
    """Return the one-time import of the store's legacy JSON files.

    *directory* is the ticket directory (``<workspace>/tickets``).  It may not
    exist yet, in which case there is nothing to import.  The import copies
    every ``SYM-<n>.json`` ticket verbatim, its counter and its managed
    repository list into the shared workspace database.  It leaves the JSON
    files untouched, and a malformed record raises instead of being skipped, so
    the database's atomic import rolls everything back and the next startup
    retries.

    This is a factory rather than a bare :class:`LegacyImport` so the cutover
    can hand all three store imports to one
    :meth:`WorkspaceDatabase.import_legacy` call and get all-or-nothing
    migration.
    """
    return LegacyImport(
        LEGACY_TICKETS_IMPORT_NAME,
        lambda connection: _import_legacy(connection, directory),
    )


def _import_legacy(connection: sqlite3.Connection, directory: Path) -> None:
    """Copy the legacy JSON store into *connection*'s transaction.

    The stored ticket payload is the file's own text, not a re-serialisation:
    a field written by a newer daemon (and held by ``LocalTicket``'s
    ``extra="allow"``) or nested inside a comment survives the import even
    though this daemon never reads it.  The first later write still serialises
    the model, exactly as the JSON store did.
    """
    tickets = _read_legacy_tickets(directory)
    counter_next = _read_legacy_counter(directory)
    repos = _read_legacy_repos(directory)

    highest_existing = max(
        (_ticket_number(ticket_id) for ticket_id in tickets), default=0
    )
    for ticket_id, (text, _ticket) in tickets.items():
        connection.execute(
            "INSERT INTO local_tickets (ticket_id, payload) VALUES (?, ?)",
            (ticket_id, text),
        )
    connection.execute(
        "INSERT INTO local_counter (singleton, next_id) VALUES (1, ?) "
        "ON CONFLICT (singleton) DO UPDATE SET "
        "next_id = MAX(next_id, excluded.next_id)",
        (max(counter_next, highest_existing + 1),),
    )
    if repos is None:
        repos = _seeded_repos(ticket for _text, ticket in tickets.values())
    connection.executemany(
        "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
        repos,
    )


#: The permanent marker for the one-time conversion of stored agent replies
#: from their footer kind string to the comment's structured fields.  Like the
#: legacy import marker, changing what the conversion means needs a new name.
REPLY_FIELDS_CONVERSION_NAME = "reply_comment_fields"


def reply_fields_conversion() -> LegacyImport:
    """Return the one-time conversion of stored reply kinds into fields.

    Before the token count and models became comment fields, readers parsed
    them out of the footer's presentation text.  That parsing must not survive
    in the readers, so every stored agent reply is converted once, in the same
    transaction as the legacy import and after it.  The marker is permanent; a
    failure rolls the whole transaction back and stops startup.
    """
    return LegacyImport(REPLY_FIELDS_CONVERSION_NAME, _convert_reply_fields)


def _convert_reply_fields(connection: sqlite3.Connection) -> None:
    """Fill ``context_tokens`` and ``requested_model`` from each reply's kind.

    The payload is edited as JSON instead of being re-serialised from the
    model, so a field written by a newer daemon and nested inside a comment
    survives the one-time rewrite.  ``kind`` and ``body`` are never touched,
    and ``used_model`` stays absent because no kind ever named it.
    """
    rows = list(connection.execute("SELECT ticket_id, payload FROM local_tickets"))
    for row in rows:
        payload = json.loads(row["payload"])
        comments = payload.get("comments", [])
        changed = False
        for comment in comments:
            kind = comment.get("kind")
            if not isinstance(kind, str) or not is_agent_kind(kind):
                continue
            context_tokens, requested_model = _kind_reply_fields(kind)
            if context_tokens is not None and "context_tokens" not in comment:
                comment["context_tokens"] = context_tokens
                changed = True
            if requested_model is not None and "requested_model" not in comment:
                comment["requested_model"] = requested_model
                changed = True
        if changed:
            connection.execute(
                "UPDATE local_tickets SET payload = ? WHERE ticket_id = ?",
                (json.dumps(payload, ensure_ascii=False), row["ticket_id"]),
            )


#: The permanent marker for the one-time conversion of tickets from a stored
#: ``repo`` URL to a reference to a managed project row.  Changing what the
#: conversion means needs a new name.
PROJECT_IDS_CONVERSION_NAME = "ticket_project_ids"


def project_ids_conversion() -> LegacyImport:
    """Return the one-time conversion of ticket repo URLs to project ids.

    It runs after the legacy ticket import in the same transaction, exactly
    like :func:`reply_fields_conversion`.  Every old list entry is already an
    active project (the legacy import inserted it, or the schema migration
    copied it), each ticket URL that is not in the list becomes an archived
    project with that exact URL, and every ticket's ``repo`` field becomes
    ``project_id``.  The marker is permanent; a failure rolls everything back
    and stops startup.
    """
    return LegacyImport(PROJECT_IDS_CONVERSION_NAME, _convert_ticket_project_ids)


def _convert_ticket_project_ids(connection: sqlite3.Connection) -> None:
    """Rewrite each stored ticket's ``repo`` field as a ``project_id``.

    Matching is by exact URL string, so every converted ticket points at a
    project with the URL it was created with; the canonical-key rule belongs
    to :meth:`LocalTicketStore.resolve_project`, not to this one-time copy.
    The payload is edited as JSON instead of re-serialised from the model, so
    fields and nested extras written by a newer daemon survive.  An orphan URL
    becomes one archived project shared by every ticket that carried it.
    Every converted payload is validated with :class:`LocalTicket` inside the
    transaction, so a malformed legacy ticket rolls the whole conversion back.
    """
    projects = {
        row["url"]: (int(row["id"]), int(row["archived"]))
        for row in connection.execute(
            "SELECT id, url, archived FROM local_projects ORDER BY id"
        )
    }
    project_ids = {project_id for project_id, _archived in projects.values()}
    project_urls = {
        project_id: url for url, (project_id, _archived) in projects.items()
    }
    rows = list(connection.execute("SELECT ticket_id, payload FROM local_tickets"))
    for row in rows:
        payload = json.loads(row["payload"])
        changed = False
        repo_value = ""
        if "repo" in payload:
            repo = payload.pop("repo")
            if not isinstance(repo, str):
                raise ValueError(
                    f"Ticket {row['ticket_id']} has a non-string repository"
                )
            repo_value = repo
            changed = True
        had_project_id = payload.get("project_id") is not None
        if not had_project_id:
            if repo_value.strip():
                found = projects.get(repo_value)
                if found is None:
                    name = repo_short_name(repo_value) or repo_value.strip()
                    cursor = connection.execute(
                        "INSERT INTO local_projects (url, name, archived) "
                        "VALUES (?, ?, 1)",
                        (repo_value, name),
                    )
                    assert cursor.lastrowid is not None
                    project_id = int(cursor.lastrowid)
                    projects[repo_value] = (project_id, 1)
                    project_ids.add(project_id)
                    project_urls[project_id] = repo_value
                else:
                    project_id = found[0]
                payload["project_id"] = project_id
            else:
                payload["project_id"] = None
            changed = True
        project_id = payload.get("project_id")
        if project_id is not None and (
            isinstance(project_id, bool)
            or not isinstance(project_id, int)
            or project_id not in project_ids
        ):
            raise ValueError(
                f"Ticket {row['ticket_id']} references unknown project {project_id!r}"
            )
        if had_project_id and repo_value.strip():
            if project_urls.get(project_id) != repo_value:
                raise ValueError(
                    f"Ticket {row['ticket_id']} has repo {repo_value!r} and a "
                    "project_id with a different URL"
                )
        LocalTicket.model_validate(payload)
        if changed:
            connection.execute(
                "UPDATE local_tickets SET payload = ? WHERE ticket_id = ?",
                (json.dumps(payload, ensure_ascii=False), row["ticket_id"]),
            )


#: The permanent marker for the one-time import of each project's legacy
#: secrets file into its name-to-value map.  Like the other import markers it
#: is never reused: changing what the import means needs a new name.
PROJECT_SECRETS_IMPORT_NAME = "project_secrets"


def project_secrets_import(secrets_dir: str) -> LegacyImport:
    """Return the one-time import of legacy project secrets files.

    Runs after the ticket project conversion in the same transaction so every
    project, including archived orphans created by the conversion, gets its
    map.  Legacy files are only read: originals stay where they are and are
    never rewritten or executed.  A missing file or unmapped repository
    means an empty map; bad syntax, an unsafe or non-regular path raises and
    rolls the whole import back.
    """
    return LegacyImport(
        PROJECT_SECRETS_IMPORT_NAME,
        lambda connection: _import_project_secrets(connection, secrets_dir),
    )


def _import_project_secrets(connection: sqlite3.Connection, secrets_dir: str) -> None:
    rows = list(connection.execute("SELECT id, url FROM local_projects ORDER BY id"))
    for row in rows:
        project_id = int(row["id"])
        path = repo_secrets_path(_clone_url(row["url"]), secrets_dir)
        secrets: dict[str, str] = {}
        if path is not None:
            try:
                secrets = read_secrets_file(path)
            except SecretsSyntaxError as exc:
                raise LegacyImportFailure(
                    f"project {project_id}, line {exc.line_number}: invalid assignment"
                ) from None
        connection.execute(
            "UPDATE local_projects SET secrets = ? WHERE id = ?",
            (json.dumps(secrets, ensure_ascii=False), project_id),
        )


def _decode_project_secrets(raw: object, project_id: int) -> dict[str, str]:
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        raise ValueError(f"Invalid stored secrets for project {project_id}") from None
    if not isinstance(data, dict) or not all(
        isinstance(name, str) and isinstance(value, str) for name, value in data.items()
    ):
        raise ValueError(f"Invalid stored secrets for project {project_id}")
    return dict(data)


def _kind_reply_fields(kind: str) -> tuple[int | None, str | None]:
    """Return the token count and requested model a footer kind string carries.

    This is the only code that reads a kind string for these values; every
    reader uses the stored fields.  Kinds are ``final`` or ``context: N
    tokens``, optionally followed by `` · model: <id>``, and the middle dot
    (U+00B7) separates the segments.  A count that is not a number raises,
    which rolls the import back and stops startup rather than storing a wrong
    figure.
    """
    segments = kind.split(" · ")
    context_tokens: int | None = None
    first = segments[0].strip()
    if first.startswith("context: "):
        count = first[len("context: ") :].removesuffix(" tokens")
        context_tokens = int(count.replace(",", ""))
    requested_model: str | None = None
    for segment in segments[1:]:
        segment = segment.strip()
        if segment.startswith("model: "):
            requested_model = segment[len("model: ") :] or None
            break
    return context_tokens, requested_model


def _read_legacy_tickets(directory: Path) -> dict[str, tuple[str, LocalTicket]]:
    """Return each legacy ticket file's text and parsed model, by id.

    A file whose id disagrees with its name is refused: the old loader refused
    it too, because an id that does not match the file would let one ticket
    overwrite another's entry on load.

    ``os.scandir`` rather than ``Path.glob`` is deliberate: a glob silently
    skips a directory it cannot read, and that would turn a broken workspace
    into a successful import of nothing.
    """
    tickets: dict[str, tuple[str, LocalTicket]] = {}
    mode = legacy_path_mode(directory)
    if mode is None:
        return tickets
    if not stat.S_ISDIR(mode):
        raise ValueError(f"Legacy ticket path {directory} is not a directory")
    with os.scandir(directory) as entries:
        names = sorted(
            entry.name
            for entry in entries
            if entry.name.startswith("SYM-") and entry.name.endswith(".json")
        )
    for name in names:
        path = directory / name
        if not legacy_regular_file(path):
            raise ValueError(f"Legacy ticket file {path} disappeared during import")
        text = path.read_text()
        ticket = LocalTicket.model_validate_json(text)
        if ticket.id != path.stem:
            raise ValueError(
                f"Ticket file {path} contains id {ticket.id!r}; delete or fix the file"
            )
        tickets[ticket.id] = (text, ticket)
    return tickets


def _read_legacy_counter(directory: Path) -> int:
    """Return the legacy ``counter.json`` value, or 1 when it is missing."""
    path = directory / _COUNTER_FILE
    if not legacy_regular_file(path):
        return 1
    raw = json.loads(path.read_text())
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid ticket counter in {path}")
    try:
        next_id = int(raw.get("next_id", 1))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid ticket counter in {path}") from exc
    if next_id < 1:
        raise ValueError(f"Invalid ticket counter in {path}")
    return next_id


def _read_legacy_repos(directory: Path) -> list[tuple[str, str]] | None:
    """Return the legacy ``repos.json`` ``(url, name)`` pairs, or ``None``.

    ``None`` means the list was never seeded, which on disk is what triggered
    seeding from the tickets.  A present but empty list is a deliberate empty
    list and must stay empty.
    """
    path = directory / _REPOS_FILE
    if not legacy_regular_file(path):
        return None
    raw = json.loads(path.read_text())
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid repository list in {path}")
    entries = raw.get("repos", [])
    if not isinstance(entries, list):
        raise ValueError(f"Invalid repository list in {path}")
    pairs: list[tuple[str, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid repository list in {path}")
        url = entry.get("url")
        name = entry.get("name", "")
        if not isinstance(url, str) or not isinstance(name, str):
            raise ValueError(f"Invalid repository list in {path}")
        pairs.append((url, name))
    return pairs


def _seeded_repos(tickets: Iterable[LocalTicket]) -> list[tuple[str, str]]:
    """Build the initial managed list from the tickets, newest activity first.

    This is the seeding the store used to do on its first JSON startup, kept
    here so it happens once inside the import transaction instead of on every
    construction: a list the user emptied stays empty after a restart.
    """
    ordered = sorted(
        tickets,
        key=lambda ticket: _parse_timestamp(ticket.updated_at),
        reverse=True,
    )
    seen: set[str] = set()
    entries: list[tuple[str, str]] = []
    for ticket in ordered:
        value = _legacy_ticket_repo(ticket).strip()
        if not value or value in seen:
            continue
        seen.add(value)
        entries.append((value, repo_short_name(value) or value))
    return entries


def _legacy_ticket_repo(ticket: LocalTicket) -> str:
    """Return a legacy ticket's ``repo`` field from its parsed extras."""
    extra = ticket.model_extra or {}
    value = extra.get("repo", "")
    return value if isinstance(value, str) else ""


def _dict_items(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _by_key(items: object, key: str) -> dict[Any, dict[str, Any]]:
    return {item[key]: item for item in _dict_items(items) if key in item}


def _restore_unknown_fields(old: object, new: object, field_names: set[str]) -> None:
    if not isinstance(old, dict) or not isinstance(new, dict):
        return
    for key, value in old.items():
        if key not in field_names:
            new.setdefault(key, value)


def _stored_files(payload: dict[str, Any]) -> dict[Any, dict[str, Any]]:
    """Index every stored file record by its stable stored name.

    Pending reply files move onto the new comment on Send, so their extras
    must be found from the old pending list when the new comment is written,
    not only from the old comment's own file list.
    """
    files: dict[Any, dict[str, Any]] = {}
    files.update(_by_key(payload.get("files"), "name"))
    files.update(_by_key(payload.get("pending_files"), "name"))
    for comment in _dict_items(payload.get("comments")):
        files.update(_by_key(comment.get("files"), "name"))
    return files


def _restore_file_extras(
    old_files: dict[Any, dict[str, Any]], new_files: object
) -> None:
    for file in _dict_items(new_files):
        old = old_files.get(file.get("name"))
        if old is not None:
            _restore_unknown_fields(old, file, set(LocalFile.model_fields))


def _restore_unknown_nested_fields(
    old_payload: dict[str, Any], new_payload: dict[str, Any]
) -> None:
    """Copy unknown fields of unchanged nested items back before a save.

    The models deliberately ignore unknown nested fields when parsing, so a
    later daemon's extra field on a comment, file, note or answer must be
    carried over from the stored document explicitly.  Matching by the item's
    stable identity means deleted items lose their extras and new ones get
    none, while a browser or API payload cannot introduce extras of its own.
    """
    _restore_unknown_fields(old_payload, new_payload, set(LocalTicket.model_fields))
    old_files = _stored_files(old_payload)
    _restore_file_extras(old_files, new_payload.get("files"))
    _restore_file_extras(old_files, new_payload.get("pending_files"))

    old_comments = _by_key(old_payload.get("comments"), "id")
    for comment in _dict_items(new_payload.get("comments")):
        old = old_comments.get(comment.get("id"))
        if old is not None:
            _restore_unknown_fields(old, comment, set(LocalComment.model_fields))
        _restore_file_extras(old_files, comment.get("files"))

    old_queued = old_payload.get("queued_reply")
    new_queued = new_payload.get("queued_reply")
    if (
        isinstance(old_queued, dict)
        and isinstance(new_queued, dict)
        and old_queued.get("token") == new_queued.get("token")
    ):
        _restore_unknown_fields(old_queued, new_queued, set(QueuedReply.model_fields))

    old_answers = old_payload.get("reply_answers")
    new_answers = new_payload.get("reply_answers")
    if (
        isinstance(old_answers, dict)
        and isinstance(new_answers, dict)
        and old_answers.get("comment_id") == new_answers.get("comment_id")
    ):
        _restore_unknown_fields(
            old_answers, new_answers, set(ReplyAnswers.model_fields)
        )
        old_questions = _by_key(old_answers.get("questions"), "question_index")
        for question in _dict_items(new_answers.get("questions")):
            old = old_questions.get(question.get("question_index"))
            if old is not None:
                _restore_unknown_fields(old, question, set(QuestionAnswer.model_fields))

    old_notes = old_payload.get("reply_notes")
    new_notes = new_payload.get("reply_notes")
    if isinstance(old_notes, dict) and isinstance(new_notes, dict):
        _restore_unknown_fields(old_notes, new_notes, set(ReplyNotes.model_fields))
        old_by_id = _by_key(old_notes.get("notes"), "id")
        for note in _dict_items(new_notes.get("notes")):
            old = old_by_id.get(note.get("id"))
            if old is not None:
                _restore_unknown_fields(old, note, set(ReplyNote.model_fields))


class LocalTicketStore:
    """Thread-safe in-memory ticket store backed by the workspace database.

    One lock guards the in-memory cache and every write; handlers in the web
    threads and pipelines in the orchestrator threads share a single instance.
    Durable rows live in the shared :class:`WorkspaceDatabase`
    (``<workspace>/symphony.db``) and uploaded bytes stay on disk under this
    store's ``files/`` directory.

    A *database* may be supplied by the cutover so every store shares one
    connection pool and one migration transaction.  Either way the store asks
    :meth:`WorkspaceDatabase.import_legacy` for its legacy files and the
    one-time reply-field conversion, through the same permanent markers: after
    the joint import the calls are no-ops, and a test or standalone
    construction still migrates and converts on its own.

    Public mutators raise ``TrackerNotFoundError`` for an unknown ticket and
    ``ValueError`` when an operation is invalid for the ticket's state.
    Public readers return deep copies, so callers cannot mutate stored state
    behind the lock.
    """

    def __init__(
        self,
        directory: Path,
        *,
        database: WorkspaceDatabase | None = None,
        secrets_dir: str | None = None,
    ) -> None:
        self._dir = directory
        self._lock = threading.Lock()
        # Guarded by ``_lock``.  Keyed by ticket id and comment id.
        self._spoken_in_flight: dict[tuple[str, str], Future[str | None]] = {}
        self._tickets: dict[str, LocalTicket] = {}
        self._repos: list[RepoEntry] = []
        # Guarded by ``_lock``.  Project id -> name-to-value map.
        self._project_secrets: dict[int, dict[str, str]] = {}
        self._next_id = 1
        self._dir.mkdir(parents=True, exist_ok=True)
        self._database = (
            database
            if database is not None
            else WorkspaceDatabase(database_path(directory.parent))
        )
        resolved_secrets_dir = resolve_secrets_dir(secrets_dir, str(directory.parent))
        self._database.import_legacy(
            [
                legacy_import(directory),
                reply_fields_conversion(),
                project_ids_conversion(),
                project_secrets_import(resolved_secrets_dir),
            ]
        )
        self._load()

    # ------------------------------------------------------------------
    # Protocol-facing reads (used by LocalTracker)
    # ------------------------------------------------------------------

    def get(self, ticket_id: str) -> LocalTicket | None:
        """Return a copy of ticket *ticket_id*, or ``None``."""
        with self._lock:
            ticket = self._tickets.get(ticket_id)
            return ticket.model_copy(deep=True) if ticket is not None else None

    def list_tickets(self) -> list[LocalTicket]:
        """Return copies of every ticket, lowest id first."""
        with self._lock:
            return [t.model_copy(deep=True) for t in self._sorted_tickets()]

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    def search(self, query: str) -> list[SearchHit]:
        """Return the tickets matching *query*, newest activity first.

        Every whitespace-separated word must appear somewhere in the ticket's
        title, description, human comments or agent replies, case-insensitively;
        the words may be spread across different fields.  There is no ranking,
        stemming or query syntax: the first hit is simply the most recently
        updated one, including Done and Parked tickets, and an empty query has
        no hits.

        The scan runs under the store lock and deep-copies only the tickets it
        returns, because search runs while web threads and turns are writing.

        A word repeated in either case is folded to one pattern: it can neither
        match nor highlight anything twice, and every extra pattern is another
        scan of the same text.
        """
        unique: dict[str, str] = {}
        for word in query.split():
            unique.setdefault(word.casefold(), word)
        if not unique:
            return []
        words = list(unique.values())
        patterns = [re.compile(re.escape(word), re.IGNORECASE) for word in words]
        longest_word = max(len(word) for word in words)
        hits: list[SearchHit] = []
        with self._lock:
            for ticket in self._tickets.values():
                comments = _searchable_comments(ticket)
                haystacks = [ticket.title, ticket.description, *comments]
                if not all(
                    any(pattern.search(text) for text in haystacks)
                    for pattern in patterns
                ):
                    continue
                hit = _search_hit(ticket, patterns, comments, longest_word)
                if hit is not None:
                    hits.append(hit)
        hits.sort(key=lambda hit: _parse_timestamp(hit.ticket.updated_at), reverse=True)
        return hits

    # ------------------------------------------------------------------
    # Managed projects
    # ------------------------------------------------------------------

    def list_projects(self, *, include_archived: bool = False) -> list[RepoEntry]:
        """Return copies of the managed projects, A to Z by name.

        Archived projects are left out unless *include_archived* is true; a
        ticket that references one still resolves it.  Sorting on read, not
        on write, gives every caller (the projects page, ``/api/v1/projects``)
        the same order as the editor's dropdown without each one re-sorting.
        """
        with self._lock:
            return [
                entry.model_copy(deep=True)
                for entry in sorted(
                    (
                        entry
                        for entry in self._repos
                        if include_archived or not entry.archived
                    ),
                    key=lambda entry: entry.name.casefold(),
                )
            ]

    def list_repos(self) -> list[RepoEntry]:
        """Return the active managed projects; the older name for the list."""
        return self.list_projects()

    def get_project(self, project_id: int) -> RepoEntry | None:
        """Return a copy of project *project_id*, archived or not, or ``None``."""
        with self._lock:
            entry = self._project_by_id_locked(project_id)
            return entry.model_copy(deep=True) if entry is not None else None

    def _project_by_id_locked(self, project_id: int) -> RepoEntry | None:
        for entry in self._repos:
            if entry.id == project_id:
                return entry
        return None

    def _project_by_url_locked(self, url: str) -> RepoEntry | None:
        """Return the project matching *url* by canonical key, or ``None``.

        An exact stored URL wins; otherwise an active canonical match, then an
        archived one, then the oldest row.  The order keeps a canonical
        duplicate in the list from hiding the project it duplicates.
        """
        stripped = url.strip()
        if not stripped:
            return None
        for entry in self._repos:
            if entry.url.strip() == stripped:
                return entry
        key = project_canonical_key(stripped)
        if not key:
            return None
        matches = [
            entry for entry in self._repos if project_canonical_key(entry.url) == key
        ]
        if not matches:
            return None
        matches.sort(key=lambda entry: (entry.archived, entry.id))
        return matches[0]

    def find_project(self, url: str) -> RepoEntry | None:
        """Return the project matching *url* by canonical key, or ``None``."""
        with self._lock:
            entry = self._project_by_url_locked(url)
            return entry.model_copy(deep=True) if entry is not None else None

    def _project_by_exact_url_locked(self, url: str) -> RepoEntry | None:
        """Find one project by its stored URL, archived included.

        The exact stored string wins; the stripped comparison keeps the old
        API behaviour of accepting surrounding whitespace around a URL.
        """
        for entry in self._repos:
            if entry.url == url:
                return entry
        stripped = url.strip()
        if not stripped:
            return None
        for entry in self._repos:
            if entry.url.strip() == stripped:
                return entry
        return None

    def get_project_by_url(self, url: str) -> RepoEntry | None:
        """Return the project stored under *url*, archived included."""
        with self._lock:
            entry = self._project_by_exact_url_locked(url)
            return entry.model_copy(deep=True) if entry is not None else None

    def _check_project_url_locked(
        self, url: str, *, exclude_project_id: int | None = None
    ) -> str:
        clean = url.strip()
        if not clean:
            raise ValueError("A repository URL is required")
        key = project_canonical_key(clean)
        for entry in self._repos:
            if exclude_project_id is not None and entry.id == exclude_project_id:
                continue
            if project_canonical_key(entry.url) == key:
                raise ProjectURLConflictError(
                    f"Another project already uses the repo URL {entry.url}."
                )
        return clean

    def check_project_url(
        self, url: str, *, exclude_project_id: int | None = None
    ) -> str:
        """Return the cleaned *url* if no other project matches its canonical key."""
        with self._lock:
            return self._check_project_url_locked(
                url, exclude_project_id=exclude_project_id
            )

    def resolve_project(self, url: str, name: str = "") -> RepoEntry:
        """Resolve a repository URL to one project, creating or restoring it.

        Every input path that takes a repository URL calls this: a canonical
        match against all projects (archived included) is returned, restoring
        it to the active list if it was archived; no match creates an active
        project whose name comes from *name*, else ``owner/name``.  An archived
        match keeps its stored name, and a project that already exists is never
        renamed or duplicated.
        """
        url = url.strip()
        if not url:
            raise ValueError("A repository URL is required")
        with self._lock:
            with self._database.transaction() as connection:
                delta = self._resolve_project_in(connection, url, name)
            self._apply_project_delta(delta)
            entry = self._project_by_id_locked(delta.entry.id)
            assert entry is not None
            return entry.model_copy(deep=True)

    def _resolve_project_in(
        self, connection: sqlite3.Connection, url: str, name: str
    ) -> "_ProjectDelta":
        """Resolve or create a project inside *connection*'s transaction.

        The in-memory list is read but not changed here; the caller applies
        the returned delta only after the transaction commits.
        """
        entry = self._project_by_url_locked(url)
        if entry is not None:
            if not entry.archived:
                return _ProjectDelta(entry)
            connection.execute(
                "UPDATE local_projects SET archived = 0 WHERE id = ?", (entry.id,)
            )
            return _ProjectDelta(
                entry.model_copy(update={"archived": False}), update_id=entry.id
            )
        clean = name.strip() or repo_short_name(url) or url
        cursor = connection.execute(
            "INSERT INTO local_projects (url, name, archived) VALUES (?, ?, 0)",
            (url, clean),
        )
        assert cursor.lastrowid is not None
        return _ProjectDelta(
            RepoEntry(id=int(cursor.lastrowid), url=url, name=clean, archived=False),
            insert=True,
        )

    def _apply_project_delta(self, delta: "_ProjectDelta") -> None:
        """Fold a committed project change into the in-memory list."""
        if delta.insert:
            self._repos.append(delta.entry)
            self._project_secrets.setdefault(delta.entry.id, {})
            return
        if delta.update_id is None:
            return
        self._repos = [
            delta.entry if entry.id == delta.update_id else entry
            for entry in self._repos
        ]

    def add_repo(self, url: str, name: str = "") -> RepoEntry:
        """Add a project unless the URL already resolves to one.

        A duplicate resolves to the existing project without renaming it; an
        archived match is restored.  An empty *name* is derived from the URL
        as ``owner/name``.
        """
        return self.resolve_project(url, name)

    def _set_archived(self, project_id: int, archived: bool) -> RepoEntry:
        with self._lock:
            entry = self._project_by_id_locked(project_id)
            if entry is None:
                raise TrackerNotFoundError(f"Project not found: {project_id}")
            if entry.archived == archived:
                return entry.model_copy(deep=True)
            with self._database.transaction() as connection:
                connection.execute(
                    "UPDATE local_projects SET archived = ? WHERE id = ?",
                    (int(archived), entry.id),
                )
            updated = entry.model_copy(update={"archived": archived})
            self._apply_project_delta(_ProjectDelta(updated, update_id=entry.id))
            return updated.model_copy(deep=True)

    def archive_project(self, project_id: int) -> RepoEntry:
        """Archive one project by id; its tickets keep working."""
        return self._set_archived(project_id, True)

    def restore_project(self, project_id: int) -> RepoEntry:
        """Return an archived project to the active list by id."""
        return self._set_archived(project_id, False)

    def rename_project(
        self, project_id: int, *, name: str | None = None, new_url: str | None = None
    ) -> RepoEntry:
        """Change one project's display name and optionally its repo URL.

        The project id addresses the entry, archived projects included.
        *name* of ``None`` keeps the stored label.  A non-empty *new_url* is
        refused with :class:`ProjectURLConflictError` when its canonical key
        matches another project.  Tickets reference the id, so they follow the
        URL change automatically.
        """
        with self._lock:
            entry = self._project_by_id_locked(project_id)
            if entry is None:
                raise TrackerNotFoundError(f"Project not found: {project_id}")
            clean_url = entry.url
            if new_url is not None:
                clean_url = self._check_project_url_locked(
                    new_url, exclude_project_id=entry.id
                )
            clean_name = entry.name if name is None else name.strip()
            if clean_url == entry.url and clean_name == entry.name:
                return entry.model_copy(deep=True)
            try:
                with self._database.transaction() as connection:
                    connection.execute(
                        "UPDATE local_projects SET url = ?, name = ? WHERE id = ?",
                        (clean_url, clean_name, entry.id),
                    )
            except sqlite3.IntegrityError as exc:
                raise ProjectURLConflictError(
                    f"Another project already uses the repo URL {clean_url}."
                ) from exc
            renamed = entry.model_copy(update={"url": clean_url, "name": clean_name})
            self._apply_project_delta(_ProjectDelta(renamed, update_id=entry.id))
            return renamed.model_copy(deep=True)

    def _require_project_locked(self, project_id: int) -> RepoEntry:
        entry = self._project_by_id_locked(project_id)
        if entry is None:
            raise TrackerNotFoundError(f"Project not found: {project_id}")
        return entry

    def project_secret_names(self, project_id: int) -> tuple[str, ...]:
        """Return one project's secret names in map order.  Values are omitted."""
        with self._lock:
            self._require_project_locked(project_id)
            return tuple(self._project_secrets.get(project_id, {}))

    def project_secrets(self, project_id: int) -> dict[str, str]:
        """Return a copy of one project's name-to-value map for launch rendering."""
        with self._lock:
            self._require_project_locked(project_id)
            return dict(self._project_secrets.get(project_id, {}))

    def set_project_secret(self, project_id: int, name: str, value: str) -> None:
        """Set one secret on one project, transactionally.

        The name and value are validated before any write; a refused value is
        never echoed in an error.  The database row is written before the
        in-memory map changes, so a failed write leaves both unchanged.
        """
        validate_secret(name, value)
        with self._lock:
            self._require_project_locked(project_id)
            updated = dict(self._project_secrets.get(project_id, {}))
            updated[name] = value
            encoded = json.dumps(updated, ensure_ascii=False)
            with self._database.transaction() as connection:
                connection.execute(
                    "UPDATE local_projects SET secrets = ? WHERE id = ?",
                    (encoded, project_id),
                )
            self._project_secrets[project_id] = updated

    def remove_project_secret(self, project_id: int, name: str) -> None:
        """Remove one secret name from one project; an absent name is a no-op."""
        with self._lock:
            self._require_project_locked(project_id)
            current = self._project_secrets.get(project_id, {})
            if name not in current:
                return
            updated = {key: value for key, value in current.items() if key != name}
            encoded = json.dumps(updated, ensure_ascii=False)
            with self._database.transaction() as connection:
                connection.execute(
                    "UPDATE local_projects SET secrets = ? WHERE id = ?",
                    (encoded, project_id),
                )
            self._project_secrets[project_id] = updated

    # ------------------------------------------------------------------
    # Uploaded files
    # ------------------------------------------------------------------

    @property
    def files_root(self) -> Path:
        """The directory holding one subdirectory per ticket's files."""
        return self._dir / "files"

    def file_path(self, ticket_id: str, stored_name: str) -> Path:
        """Return the contained path of one stored file.

        Both parameters are untrusted when they come from a URL.  The ticket
        id must name a live ticket and both it and the file name must resolve
        to a direct child of the right directory: a resolved path anywhere
        else, including through a symlink, is rejected with ``ValueError``.
        """
        with self._lock:
            self._require(ticket_id)
        return self._contained_file(ticket_id, stored_name)

    def read_file(self, ticket_id: str, stored_name: str) -> bytes:
        """Return the bytes of one registered stored file.

        Only a name that appears in the ticket's description files, its
        pending reply files, or a comment's files is readable.  That keeps
        ``.upload-*`` staging files and orphaned bytes (a failed registration,
        a hand-edited store) out of reach even though they sit in the same
        directory.  A directory or other non-regular file at a registered
        name is treated as missing.
        """
        with self._lock:
            ticket = self._require(ticket_id)
            if stored_name not in self._registered_names(ticket):
                raise FileNotFoundError(f"No such file: {stored_name}")
        path = self._contained_file(ticket_id, stored_name)
        if not path.is_file():
            raise FileNotFoundError(f"No such file: {stored_name}")
        try:
            return path.read_bytes()
        except OSError as exc:
            raise FileNotFoundError(f"No such file: {stored_name}") from exc

    @staticmethod
    def _registered_names(ticket: LocalTicket) -> set[str]:
        """Return every stored name the ticket's metadata refers to."""
        names = {record.name for record in ticket.files}
        names.update(record.name for record in ticket.pending_files)
        for comment in ticket.comments:
            names.update(record.name for record in comment.files)
        return names

    def new_upload(
        self, ticket_id: str, original_name: str, *, target: str
    ) -> "PendingUpload":
        """Reserve a unique stored name for an upload that is about to start.

        Nothing is written to the ticket yet: the caller streams the body to
        the returned path and then calls :meth:`register_file`.  Reserving
        first means two concurrent uploads cannot pick the same name.
        """
        original = clean_original_name(original_name)
        with self._lock:
            ticket = self._require(ticket_id)
            self._check_target_state(ticket, target)
            directory = self._contained_ticket_dir(ticket_id, create=True)
            stored_name = self._unique_stored_name(directory, original)
        return PendingUpload(
            ticket_id=ticket_id,
            name=stored_name,
            original_name=original,
            target=target,
            path=directory / stored_name,
        )

    def register_file(self, upload: "PendingUpload", size: int) -> LocalFile:
        """Record a completed upload on the ticket.

        If the ticket disappeared or left the state that allows the target
        while the body was streaming, the bytes are deleted again and
        ``ValueError`` is raised.  The metadata write and the in-memory update
        happen under the same lock as every other ticket mutation.
        """
        with self._lock:
            ticket = self._require(upload.ticket_id)
            try:
                self._check_target_state(ticket, upload.target)
            except ValueError:
                self._unlink_quietly(upload.path)
                raise
            record = LocalFile(
                name=upload.name,
                original_name=upload.original_name,
                size=max(0, size),
            )
            update: dict[str, Any] = {}
            if upload.target == TARGET_DESCRIPTION:
                update["files"] = [*ticket.files, record]
                update["updated_at"] = _iso_now()
            else:
                # Attaching to a reply is typing, not activity: the Home list
                # must not reorder because someone picked a screenshot.
                update["pending_files"] = [*ticket.pending_files, record]
            updated = ticket.model_copy(update=update)
            try:
                self._persist(updated)
            except Exception:
                self._unlink_quietly(upload.path)
                raise
            self._tickets[ticket.id] = updated
            return record.model_copy(deep=True)

    def delete_file(self, ticket_id: str, stored_name: str, *, target: str) -> None:
        """Detach and delete one pending or description file."""
        with self._lock:
            ticket = self._require(ticket_id)
            self._check_target_state(ticket, target)
            records = (
                ticket.files if target == TARGET_DESCRIPTION else ticket.pending_files
            )
            if not any(record.name == stored_name for record in records):
                raise FileNotFoundError(f"No such file: {stored_name}")
            remaining = [record for record in records if record.name != stored_name]
            # Resolve the path before the metadata write, so a name the
            # containment checks reject cannot leave the ticket with a file
            # record whose bytes were never touched.
            path = self._contained_file(ticket_id, stored_name)
            key = "files" if target == TARGET_DESCRIPTION else "pending_files"
            update: dict[str, Any] = {key: remaining}

            if target == TARGET_DESCRIPTION:
                update["updated_at"] = _iso_now()
            updated = ticket.model_copy(update=update)
            self._persist(updated)
            self._tickets[ticket.id] = updated
        self._unlink_quietly(path)

    def _check_target_state(self, ticket: LocalTicket, target: str) -> None:
        if target not in UPLOAD_TARGETS:
            raise ValueError(f"Unknown upload target {target!r}")
        allowed = (
            DESCRIPTION_FILE_STATES
            if target == TARGET_DESCRIPTION
            else REPLY_FILE_STATES
        )
        if ticket.state not in allowed:
            raise ValueError(
                f"Ticket {ticket.id} is in state {ticket.state!r} and "
                f"cannot take files for {target}"
            )
        if target == TARGET_REPLY:
            self._require_no_queued_reply(ticket)

    @staticmethod
    def _require_no_queued_reply(ticket: LocalTicket) -> None:
        if ticket.queued_reply is not None:
            raise QueuedReplyError(f"Ticket {ticket.id} has a queued reply")

    def _contained_ticket_dir(self, ticket_id: str, *, create: bool) -> Path:
        """Resolve ``files/<ticket_id>`` and check it is a direct child.

        ``realpath`` on both sides is what makes symlinks and ``..`` harmless;
        the parent check additionally rejects a ticket id that resolves to the
        files root itself or to a nested directory.

        Trust assumption: a symlinked ``tickets/files`` root is not defended
        against.  Creating or swapping one needs write access to the workspace
        root, which already means access to ``config.yaml`` and the tokens in
        it, so that attacker does not need this path at all.
        """
        if _TICKET_ID_RE.fullmatch(ticket_id) is None:
            raise FileContainmentError(f"Invalid ticket id {ticket_id!r}")
        root = Path(os.path.realpath(self.files_root))
        raw = os.path.join(root, ticket_id)
        if os.path.islink(raw):
            # A symlink could point at another ticket's directory; resolving
            # it would make delete_draft remove the wrong ticket's files.
            raise FileContainmentError(f"Ticket path is a symlink: {ticket_id!r}")
        candidate = Path(os.path.realpath(raw))
        if os.path.dirname(candidate) != str(root):
            raise FileContainmentError(
                f"Ticket path escapes the file store: {ticket_id!r}"
            )
        if create:
            candidate.mkdir(parents=True, exist_ok=True)
        return candidate

    def _contained_file(self, ticket_id: str, stored_name: str) -> Path:
        """Resolve one file under a ticket's directory, containment-checked."""
        if _STORED_NAME_RE.fullmatch(stored_name) is None or stored_name in (".", ".."):
            raise FileContainmentError(f"Invalid stored file name {stored_name!r}")
        directory = self._contained_ticket_dir(ticket_id, create=False)
        raw = os.path.join(directory, stored_name)
        if os.path.islink(raw):
            raise FileContainmentError(f"File path is a symlink: {stored_name!r}")
        candidate = Path(os.path.realpath(raw))
        if os.path.dirname(candidate) != str(directory):
            raise FileContainmentError(
                f"File path escapes the ticket directory: {stored_name!r}"
            )
        return candidate

    def _unique_stored_name(self, directory: Path, original_name: str) -> str:
        for _ in range(8):
            name = stored_file_name(original_name)
            if not (directory / name).exists():
                return name
        raise FileStoreError(f"Could not allocate a file name under {directory}")

    @staticmethod
    def _unlink_quietly(path: Path) -> None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("Could not delete uploaded file %s", path, exc_info=True)

    # ------------------------------------------------------------------
    # Web-facing writes
    # ------------------------------------------------------------------

    def _selection_in(
        self,
        connection: sqlite3.Connection | None,
        *,
        project_id: int | None,
        repo: str,
        repo_name: str,
        no_project: bool,
        resolve: bool,
    ) -> tuple[dict[str, Any], _ProjectDelta | None]:
        """Build stored project fields for a Draft save or a Start.

        ``resolve=False`` is a Draft save: an active match links by id and an
        unknown or archived URL stays pending, so saving never creates a
        project.  ``resolve=True`` is Start: *connection* is its transaction
        and the URL is resolved there, creating or restoring the project
        atomically with the ticket write.
        """
        url, name = _repo_selection(repo, repo_name)
        if url:
            if no_project:
                raise ProjectConflictError("Choose a project or No project, not both.")
            if resolve:
                assert connection is not None
                delta = self._resolve_project_in(connection, url, name)
                return (
                    {
                        "project_id": delta.entry.id,
                        "new_project_url": "",
                        "new_project_name": "",
                        "no_project": False,
                    },
                    delta,
                )
            entry = self._project_by_url_locked(url)
            if entry is not None and not entry.archived:
                return (
                    {
                        "project_id": entry.id,
                        "new_project_url": "",
                        "new_project_name": "",
                        "no_project": False,
                    },
                    None,
                )
            return (
                {
                    "project_id": None,
                    "new_project_url": url,
                    "new_project_name": name,
                    "no_project": False,
                },
                None,
            )
        if project_id is not None:
            if no_project:
                raise ProjectConflictError("Choose a project or No project, not both.")
            entry = self._project_by_id_locked(project_id)
            if entry is None:
                raise TrackerNotFoundError(f"Project not found: {project_id}")
            return (
                {
                    "project_id": entry.id,
                    "new_project_url": "",
                    "new_project_name": "",
                    "no_project": False,
                },
                None,
            )
        return (
            {
                "project_id": None,
                "new_project_url": "",
                "new_project_name": "",
                "no_project": no_project,
            },
            None,
        )

    def _insert_new_ticket_in(
        self,
        connection: sqlite3.Connection,
        *,
        title: str,
        description: str,
        selection: Mapping[str, Any],
        model: str | None,
        state: str,
        now: str,
    ) -> tuple[LocalTicket, int]:
        """Insert a ticket and advance the counter inside *connection*."""
        number = max(self._next_id, self._next_number_in(connection))
        ticket = LocalTicket(
            id=f"SYM-{number}",
            title=title,
            description=description,
            model=model,
            state=state,
            created_at=now,
            updated_at=now,
            state_changed_at=now,
            **selection,
        )
        # A plain INSERT, not the update path: if the counter was stale after
        # all, the unique key fails and the transaction rolls back instead of
        # silently overwriting another ticket.
        self._insert_ticket(connection, ticket)
        self._advance_counter_in(connection, number + 1)
        return ticket, number

    def _remember_new_ticket(
        self, ticket: LocalTicket, number: int, delta: _ProjectDelta | None
    ) -> LocalTicket:
        if delta is not None:
            self._apply_project_delta(delta)
        self._next_id = max(self._next_id, number + 1)
        self._tickets[ticket.id] = ticket
        return ticket.model_copy(deep=True)

    def create_draft(
        self,
        *,
        title: str = "",
        description: str = "",
        project_id: int | None = None,
        repo: str = "",
        repo_name: str = "",
        model: str | None = None,
        no_project: bool = False,
    ) -> LocalTicket:
        """Create and persist a new Draft ticket, returning a copy."""
        with self._lock:
            selection, _delta = self._selection_in(
                None,
                project_id=project_id,
                repo=repo,
                repo_name=repo_name,
                no_project=no_project,
                resolve=False,
            )
            now = _iso_now()
            with self._database.transaction() as connection:
                ticket, number = self._insert_new_ticket_in(
                    connection,
                    title=title,
                    description=description,
                    selection=selection,
                    model=model,
                    state=STATE_DRAFT,
                    now=now,
                )
            return self._remember_new_ticket(ticket, number, None)

    def create_started_draft(
        self,
        *,
        title: str = "",
        description: str = "",
        project_id: int | None = None,
        repo: str = "",
        repo_name: str = "",
        model: str | None = None,
        no_project: bool = False,
    ) -> LocalTicket:
        """Create a ticket already in In Progress, in one locked write.

        A repository URL is resolved to a project inside the ticket's own
        transaction, so a failed ticket write leaves the project list
        untouched.
        """
        with self._lock:
            now = _iso_now()
            with self._database.transaction() as connection:
                selection, delta = self._selection_in(
                    connection,
                    project_id=project_id,
                    repo=repo,
                    repo_name=repo_name,
                    no_project=no_project,
                    resolve=True,
                )
                ticket, number = self._insert_new_ticket_in(
                    connection,
                    title=title,
                    description=description,
                    selection=selection,
                    model=model,
                    state=STATE_IN_PROGRESS,
                    now=now,
                )
            return self._remember_new_ticket(ticket, number, delta)

    @staticmethod
    def _next_number_in(connection: sqlite3.Connection) -> int:
        counter = connection.execute(
            "SELECT next_id FROM local_counter WHERE singleton = 1"
        ).fetchone()
        counter_next = int(counter["next_id"]) if counter is not None else 1
        return counter_next

    @staticmethod
    def _advance_counter_in(connection: sqlite3.Connection, next_id: int) -> None:
        connection.execute(
            "INSERT INTO local_counter (singleton, next_id) VALUES (1, ?) "
            "ON CONFLICT (singleton) DO UPDATE SET "
            "next_id = MAX(next_id, excluded.next_id)",
            (next_id,),
        )

    def update_draft(
        self,
        ticket_id: str,
        *,
        title: str,
        description: str,
        project_id: int | None = None,
        repo: str = "",
        repo_name: str = "",
        model: str | None,
        no_project: bool = False,
    ) -> LocalTicket:
        """Replace the editable fields of draft *ticket_id*.

        A started ticket cannot be edited, so this rejects anything not in
        ``Draft`` with ``ValueError``.
        """
        with self._lock:
            ticket = self._require(ticket_id)
            if ticket.state != STATE_DRAFT:
                raise ValueError(
                    f"Ticket {ticket_id} is in state {ticket.state!r} and "
                    f"cannot be edited"
                )
            selection, _delta = self._selection_in(
                None,
                project_id=project_id,
                repo=repo,
                repo_name=repo_name,
                no_project=no_project,
                resolve=False,
            )
            updated = ticket.model_copy(
                update={
                    "title": title,
                    "description": description,
                    **selection,
                    "model": model,
                    "updated_at": _iso_now(),
                }
            )
            self._persist(updated)
            self._tickets[ticket_id] = updated
            return updated.model_copy(deep=True)

    def update_draft_fields(
        self, ticket_id: str, fields: Mapping[str, Any]
    ) -> LocalTicket:
        """Apply only the supplied editable fields to draft *ticket_id*.

        The browser editor posts every field at once, but an API caller may
        change one.  Reading the ticket, merging and writing under one lock is
        what makes two concurrent single-field edits keep each other's work;
        a merge against a copy read before the lock loses whichever write
        lands second.  ``fields`` may hold only ``title``, ``description``,
        ``project_id``, ``repo``, ``no_project`` and ``model``, already
        validated by the caller.  ``repo`` is the repository URL spelling the
        API uses: it binds a known project or becomes the Draft's inline new
        repository, while ``project_id`` names a project directly.
        """
        allowed = {
            "title",
            "description",
            "project_id",
            "repo",
            "no_project",
            "model",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"Unknown draft fields: {', '.join(sorted(unknown))}")
        with self._lock:
            ticket = self._require(ticket_id)
            if ticket.state != STATE_DRAFT:
                raise ValueError(
                    f"Ticket {ticket_id} is in state {ticket.state!r} and "
                    f"cannot be edited"
                )
            project_id = ticket.project_id
            pending_url = ticket.new_project_url
            pending_name = ticket.new_project_name
            no_project = ticket.no_project
            if "no_project" in fields:
                no_project = bool(fields["no_project"])
            if "project_id" in fields or "repo" in fields:
                if "project_id" in fields:
                    value = fields["project_id"]
                    project_id = value if isinstance(value, int) else None
                    pending_url = ""
                    pending_name = ""
                repo = ""
                repo_name = ""
                if "repo" in fields:
                    repo_value = fields["repo"]
                    repo = repo_value if isinstance(repo_value, str) else ""
                    if repo.strip() == pending_url.strip() and repo.strip():
                        repo_name = pending_name
                    project_id = None
                    pending_url = ""
                    pending_name = ""
                selection, _delta = self._selection_in(
                    None,
                    project_id=project_id,
                    repo=repo,
                    repo_name=repo_name,
                    no_project=no_project,
                    resolve=False,
                )
            else:
                if no_project and (project_id is not None or pending_url.strip()):
                    raise ProjectConflictError(
                        "Choose a project or No project, not both."
                    )
                selection = {
                    "project_id": project_id,
                    "new_project_url": pending_url,
                    "new_project_name": pending_name,
                    "no_project": no_project,
                }
            update: dict[str, Any] = {
                key: value
                for key, value in fields.items()
                if key in {"title", "description", "model"}
            }
            update.update(selection)
            update["updated_at"] = _iso_now()
            updated = ticket.model_copy(update=update)
            self._persist(updated)
            self._tickets[ticket_id] = updated
            return updated.model_copy(deep=True)

    def start_draft_stored(
        self,
        ticket_id: str,
        *,
        validate: Callable[[LocalTicket], Mapping[str, str]] | None = None,
        model_aliases: frozenset[str] | None = None,
    ) -> LocalTicket:
        """Validate and move a Draft to In Progress without rewriting its fields.

        The agent API's Start has no fields of its own: it starts whatever the
        Draft holds when the lock is taken.  Passing a snapshot read earlier
        would overwrite an edit that landed in between, so the read,
        validation, transition and project resolution all happen here, under
        the lock.

        *validate* runs on the stored ticket and returns a field-to-message
        mapping; a non-empty result raises :class:`DraftValidationError` and
        nothing is written.  It must not call back into this store, because
        the lock is held.

        *model_aliases*, when given, clears a stored alias that no longer
        appears in it, matching the editor's Start, which drops an alias the
        configuration no longer defines.
        """
        with self._lock:
            ticket = self._require(ticket_id)
            if ticket.state != STATE_DRAFT:
                raise ValueError(
                    f"Ticket {ticket_id} is in state {ticket.state!r} and "
                    f"cannot be started"
                )
            if validate is not None:
                errors = validate(ticket)
                if errors:
                    raise DraftValidationError(errors)
            now = _iso_now()
            with self._database.transaction() as connection:
                selection, delta = self._selection_in(
                    connection,
                    project_id=ticket.project_id,
                    repo=ticket.new_project_url if ticket.project_id is None else "",
                    repo_name=(
                        ticket.new_project_name if ticket.project_id is None else ""
                    ),
                    no_project=ticket.no_project,
                    resolve=True,
                )
                update: dict[str, Any] = {
                    **selection,
                    "state": STATE_IN_PROGRESS,
                    "state_changed_at": now,
                    "updated_at": now,
                }
                if (
                    model_aliases is not None
                    and ticket.model is not None
                    and ticket.model not in model_aliases
                ):
                    update["model"] = None
                started = ticket.model_copy(update=update)
                self._persist(started, connection=connection)
            if delta is not None:
                self._apply_project_delta(delta)
            self._tickets[ticket_id] = started
            return started.model_copy(deep=True)

    def start_draft(
        self,
        ticket_id: str,
        *,
        title: str,
        description: str,
        project_id: int | None = None,
        repo: str = "",
        repo_name: str = "",
        model: str | None,
        no_project: bool = False,
    ) -> LocalTicket:
        """Commit a Draft's fields and move it to In Progress, atomically.

        The field write, the transition and any new project's row happen in
        one transaction, so a concurrent autosave can either run before (and
        be overwritten by these validated fields) or after (and be refused,
        because the ticket is no longer a Draft).  A failed ticket write
        leaves the project list untouched too, because both roll back.
        """
        with self._lock:
            ticket = self._require(ticket_id)
            if ticket.state != STATE_DRAFT:
                raise ValueError(
                    f"Ticket {ticket_id} is in state {ticket.state!r} and "
                    f"cannot be started"
                )
            if (
                project_id is None
                and not repo.strip()
                and not no_project
                and ticket.new_project_url.strip()
            ):
                repo = ticket.new_project_url
                repo_name = ticket.new_project_name
            now = _iso_now()
            with self._database.transaction() as connection:
                selection, delta = self._selection_in(
                    connection,
                    project_id=project_id,
                    repo=repo,
                    repo_name=repo_name,
                    no_project=no_project,
                    resolve=True,
                )
                started = ticket.model_copy(
                    update={
                        "title": title,
                        "description": description,
                        **selection,
                        "model": model,
                        "state": STATE_IN_PROGRESS,
                        "state_changed_at": now,
                        "updated_at": now,
                    }
                )
                self._persist(started, connection=connection)
            if delta is not None:
                self._apply_project_delta(delta)
            self._tickets[ticket_id] = started
            return started.model_copy(deep=True)

    def delete_draft(self, ticket_id: str) -> None:
        """Delete draft *ticket_id*, its file and every uploaded file.

        Its number is never reused: the id counter is persisted separately
        and only ever moves forward.  Started tickets are refused.
        """
        with self._lock:
            ticket = self._require(ticket_id)
            if ticket.state != STATE_DRAFT:
                raise ValueError(
                    f"Ticket {ticket_id} is in state {ticket.state!r} and "
                    f"cannot be deleted"
                )
            directory = self._remove_ticket_locked(ticket_id)
        self._remove_directory(ticket_id, directory)

    def delete_draft_if_untouched(self, ticket_id: str) -> bool:
        """Delete a Draft only when it is still the empty placeholder.

        The first upload on ``/new`` has to create a Draft before it knows
        whether the upload will succeed.  If the upload fails, this removes
        that placeholder, but only while it is still untouched: a title,
        text, repository, model or file added by another request in the
        meantime means the Draft is real work and is kept.  The check and the
        removal happen under the store lock.
        """
        with self._lock:
            ticket = self._tickets.get(ticket_id)
            if ticket is None or ticket.state != STATE_DRAFT:
                return False
            if (
                ticket.title.strip()
                or ticket.description.strip()
                or ticket.project_id is not None
                or ticket.new_project_url.strip()
                or ticket.no_project
                or ticket.model
                or ticket.files
                or ticket.pending_files
            ):
                return False
            directory = self._remove_ticket_locked(ticket_id)
        self._remove_directory(ticket_id, directory)
        return True

    def _remove_ticket_locked(self, ticket_id: str) -> Path | None:
        """Delete the ticket row and drop the in-memory entry (lock held)."""
        with self._database.transaction() as connection:
            connection.execute(
                "DELETE FROM local_tickets WHERE ticket_id = ?", (ticket_id,)
            )
        self._tickets.pop(ticket_id, None)
        try:
            return self._contained_ticket_dir(ticket_id, create=False)
        except ValueError:
            # A hand-edited store; the ticket row is gone either way and
            # nothing outside the files root may be touched.
            logger.warning("Refusing to delete files of %s", ticket_id)
            return None

    @staticmethod
    def _remove_directory(ticket_id: str, directory: Path | None) -> None:
        if directory is None or not directory.exists():
            return
        try:
            shutil.rmtree(directory)
        except OSError:
            logger.warning("Could not delete the files of %s", ticket_id, exc_info=True)

    def add_human_comment(self, ticket_id: str, body: str) -> LocalComment:
        """Append a human comment (no bot footer) and return a copy."""
        return self.add_comment(ticket_id, body, kind=None)

    def add_human_comment_once(
        self,
        ticket_id: str,
        body: str,
        *,
        token: str,
        consume_composer: bool = True,
        model: str | None = None,
        set_model: bool = False,
        retry_only: bool = False,
    ) -> LocalComment | None:
        """Append a human comment unless *token* was already accepted.

        The check and the write happen under one lock, so two retries of the
        same form post cannot both append.  Returns ``None`` when the token was
        already used; the caller should treat that as success (the first
        attempt's comment is the one the user sees).

        ``consume_composer`` is true for the browser's Send, which sends what
        is in the composer: the pending files move onto the new comment and
        the saved draft text, card answers and notes are cleared.  The agent
        API and the composer's Retry reply from outside the composer text, so
        they pass ``False`` and leave the browser's draft text, answers, notes
        and pending attachments exactly as they were.  The flag is stored on
        the comment too, so the ticket page can clear its in-memory notes when
        another tab's Send consumed them.

        ``retry_only`` is true for Retry, which has a narrower window than a
        reply: it is only meaningful while the ticket waits for input with a
        failed turn.  The Needs Input half is checked here so it cannot race a
        state change between the caller's read and this append; the failed-turn
        half lives in the orchestrator's StateManager and is the caller's
        read-only check.  A duplicate token is still reported as success
        before this check, because the first attempt already did the work.

        ``set_model`` says the caller did supply the composer's Model choice:
        ``model`` is then stored on the ticket in this same locked write, with
        ``None`` meaning Default.  It is separate from ``model`` because an
        absent model field means the ticket has no model control at all (no
        aliases configured, or a caller that does not choose models), and that
        must leave a previously stored model alone rather than clearing it.
        The caller validates the alias, as with :meth:`update_draft`.
        """
        with self._lock:
            ticket = self._require(ticket_id)
            if token in ticket.accepted_send_tokens:
                # A retry of an accepted Send reports success even if the
                # ticket has moved on since: the first attempt's comment is
                # the one the user sees.  A duplicate Send still clears notes
                # stored before its own comment: they are stale by the draft
                # guard and would otherwise reappear on reload.  A snapshot
                # whose base is that comment, saved after the Send was seen,
                # is current and stays.
                if (
                    consume_composer
                    and ticket.reply_notes is not None
                    and _notes_are_stale(ticket, ticket.reply_notes)
                ):
                    updated = ticket.model_copy(update={"reply_notes": None})
                    self._persist(updated)
                    self._tickets[ticket_id] = updated
                return None
            if retry_only:
                if ticket.state != STATE_NEEDS_INPUT:
                    raise ValueError(
                        f"Ticket {ticket_id} is in state {ticket.state!r} and "
                        f"cannot retry"
                    )
            elif ticket.state not in REPLY_STATES:
                raise ValueError(
                    f"Ticket {ticket_id} is in state {ticket.state!r} and "
                    f"cannot take a reply"
                )
            return self._append_human_reply(
                ticket,
                body,
                token=token,
                consume_composer=consume_composer,
                model=model,
                set_model=set_model,
            )

    def _append_human_reply(
        self,
        ticket: LocalTicket,
        body: str,
        *,
        token: str,
        consume_composer: bool,
        model: str | None,
        set_model: bool,
        delivered_from_queue: bool = False,
    ) -> LocalComment:
        """Write one human reply and record its token (lock held)."""
        comment = LocalComment(
            id=f"c-{uuid.uuid4().hex}",
            body=body,
            kind=None,
            consumed_composer=consume_composer,
            delivered_from_queue=delivered_from_queue,
            created_at=_iso_now(),
            files=(
                [record.model_copy() for record in ticket.pending_files]
                if consume_composer
                else []
            ),
        )
        update: dict[str, Any] = {
            "comments": [*ticket.comments, comment],
            "accepted_send_tokens": [*ticket.accepted_send_tokens, token][
                -_MAX_SEND_TOKENS:
            ],
            "updated_at": comment.created_at,
        }
        if consume_composer:
            update.update(
                {
                    "queued_reply": None,
                    "pending_files": [],
                    # Sending consumes the composer text, which is then
                    # empty for the next visit from any device.
                    "reply_draft": "",
                    "reply_draft_saved_at": None,
                    # The answers answered this reply and must not reappear
                    # on the next one.
                    "reply_answers": None,
                    # The notes went into this reply too.
                    "reply_notes": None,
                }
            )
        if set_model:
            update["model"] = model
        updated = ticket.model_copy(update=update)
        self._persist(updated)
        self._tickets[ticket.id] = updated
        return comment.model_copy(deep=True)

    def add_human_comment_idempotent(
        self, ticket_id: str, body: str, *, idempotency_key: str
    ) -> tuple[LocalComment, bool]:
        """Append a human comment unless *idempotency_key* already stored one.

        Returns the comment and whether this call stored it.  A repeat returns
        the comment the first call stored rather than appending a second one,
        and it does so before the reply-state check: the first attempt's reply
        is already on the ticket, so a retry after a lost response must succeed
        even if the ticket has moved to a state that refuses new comments.
        Lookup and append share one lock, so two concurrent first attempts
        cannot both store a comment for one key.

        The key is recorded on the comment itself rather than in
        ``accepted_send_tokens``, because that list is bounded and shared with
        the browser's own tokens; a caller's key must keep answering for as
        long as its comment exists.
        """
        with self._lock:
            ticket = self._require(ticket_id)
            for comment in ticket.comments:
                if comment.idempotency_key == idempotency_key:
                    return comment.model_copy(deep=True), False
            if ticket.state not in REPLY_STATES:
                raise ValueError(
                    f"Ticket {ticket_id} is in state {ticket.state!r} and "
                    f"cannot take a reply"
                )
            comment = LocalComment(
                id=f"c-{uuid.uuid4().hex}",
                body=body,
                kind=None,
                idempotency_key=idempotency_key,
                created_at=_iso_now(),
            )
            updated = ticket.model_copy(
                update={
                    "comments": [*ticket.comments, comment],
                    "updated_at": comment.created_at,
                }
            )
            self._persist(updated)
            self._tickets[ticket_id] = updated
            return comment.model_copy(deep=True), True

    def token_accepted(self, ticket_id: str, token: str) -> bool:
        """Return whether *token* already committed a comment on the ticket.

        Retry's narrow eligibility window makes the duplicate check special:
        a retry whose first response was lost must still report success even
        if the ticket has moved on since.  The caller can therefore skip its
        failed-turn check for a token this reports as accepted; the append
        itself checks the token again under the same lock it writes with, so a
        token that is not accepted yet is still deduplicated there.
        """
        with self._lock:
            return token in self._require(ticket_id).accepted_send_tokens

    def add_comment(
        self,
        ticket_id: str,
        body: str,
        *,
        kind: str | None = None,
        reply_metadata: ReplyMetadata | None = None,
    ) -> LocalComment:
        """Append a comment with the given pre-composed *body*.

        *kind* is stored alongside the body for the UI; the caller is
        responsible for appending the bot footer when *kind* is not ``None``.
        *reply_metadata* fills the reply's structured fields when the caller
        has them; it is ``None`` for everything else.
        """
        with self._lock:
            ticket = self._require(ticket_id)
            comment = LocalComment(
                id=f"c-{uuid.uuid4().hex}",
                body=body,
                kind=kind,
                created_at=_iso_now(),
                context_tokens=(
                    reply_metadata.context_tokens if reply_metadata else None
                ),
                requested_model=(
                    reply_metadata.requested_model if reply_metadata else None
                ),
                used_model=reply_metadata.used_model if reply_metadata else None,
            )
            updated = ticket.model_copy(
                update={
                    "comments": [*ticket.comments, comment],
                    "updated_at": comment.created_at,
                }
            )
            self._persist(updated)
            self._tickets[ticket_id] = updated
            return comment.model_copy(deep=True)

    def add_outbox_comment(
        self,
        ticket_id: str,
        body: str,
        *,
        kind: str | None,
        outbox_dir: str,
        link_prefix: str,
        reply_metadata: ReplyMetadata | None = None,
    ) -> LocalComment:
        """Append an agent reply, attaching the files left in *outbox_dir*.

        Only the final reply uses this: an error or notice comment has nothing
        the agent prepared, and a failed turn's files stay in the outbox for
        the next final reply.  Files are copied out of the outbox before the
        store lock is taken, so a large reply does not block web threads; only
        the comment's persist and registration hold it.  If the persist fails
        the copies are deleted and the outbox is left untouched.  After a
        successful persist, each copied entry is deleted only while it is
        still the file that was copied.

        *link_prefix* is the path the agent was told to use; the host path of
        *outbox_dir* and that path with its parent resolved are accepted as
        aliases of it, because
        the sandbox shows the ticket directory at its real host path too.
        """
        directory = self._contained_ticket_dir(ticket_id, create=True)
        link_prefixes = [link_prefix] + [
            prefix
            for prefix in _outbox_link_prefixes(outbox_dir)
            if prefix != link_prefix
        ]
        outbox_fd = _open_outbox(outbox_dir)
        collected: list[_OutboxCopy] = []
        try:
            skipped: list[tuple[str, str]] = []
            left_in_outbox: list[str] = []
            if outbox_fd is not None:
                collected, skipped, left_in_outbox = self._copy_outbox(
                    outbox_fd, directory
                )
            text = _rewrite_outbox_links(body, ticket_id, collected, link_prefixes)
            text = _with_outbox_notes(text, link_prefixes, skipped, left_in_outbox)
            if kind is not None:
                text = f"{text}{_BOT_FOOTER.format(kind=kind)}"
            comment = LocalComment(
                id=f"c-{uuid.uuid4().hex}",
                body=text,
                kind=kind,
                created_at=_iso_now(),
                files=[item.record for item in collected],
                context_tokens=(
                    reply_metadata.context_tokens if reply_metadata else None
                ),
                requested_model=(
                    reply_metadata.requested_model if reply_metadata else None
                ),
                used_model=reply_metadata.used_model if reply_metadata else None,
            )
            try:
                with self._lock:
                    ticket = self._require(ticket_id)
                    updated = ticket.model_copy(
                        update={
                            "comments": [*ticket.comments, comment],
                            "updated_at": comment.created_at,
                        }
                    )
                    self._persist(updated)
                    self._tickets[ticket_id] = updated
            except Exception:
                # The files were copied but will never be referenced: delete
                # them rather than leave orphaned bytes in the ticket dir.  The
                # outbox is untouched, so a retry or the next final reply can
                # copy them again.
                for item in collected:
                    self._unlink_quietly(directory / item.record.name)
                raise
            if outbox_fd is not None:
                _unlink_copied_outbox(outbox_fd, collected)
            return comment.model_copy(deep=True)
        finally:
            if outbox_fd is not None:
                os.close(outbox_fd)

    def _copy_outbox(
        self, outbox_fd: int, directory: Path
    ) -> tuple[list[_OutboxCopy], list[tuple[str, str]], list[str]]:
        """Copy the acceptable entries from a pinned outbox into *directory*.

        The outbox is agent-written input that the daemon reads on the host.
        Every entry is opened relative to the pinned directory descriptor with
        ``O_NOFOLLOW`` and judged from its own descriptor (``fstat``), never
        from a second path lookup: a symbolic link or hard link to a file
        outside the sandbox would otherwise let a turn post the contents of
        ``config.yaml`` as a comment, and the non-blocking flag stops a FIFO
        from hanging the posting worker.  Refused entries come back with a
        human-readable reason, and entries past ``MAX_OUTBOX_FILES`` come back
        as names for the "left in the outbox" line.
        """
        collected: list[_OutboxCopy] = []
        skipped: list[tuple[str, str]] = []
        try:
            names = sorted(os.listdir(outbox_fd))
        except OSError:
            logger.warning("Cannot list the outbox", exc_info=True)
            return collected, skipped, []

        for index, name in enumerate(names):
            if len(collected) >= MAX_OUTBOX_FILES:
                return collected, skipped, names[index:]
            try:
                name.encode("utf-8")
            except UnicodeEncodeError:
                # A lone surrogate from an undecodable file name would make the
                # ticket JSON unwritable; it cannot be shown or linked anyway.
                logger.warning("Skipping an outbox entry with an invalid file name")
                continue
            try:
                fd = os.open(
                    name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=outbox_fd,
                )
            except OSError:
                skipped.append((name, _open_refusal_reason(outbox_fd, name)))
                continue
            try:
                info = os.fstat(fd)
                if stat.S_ISDIR(info.st_mode):
                    skipped.append((name, "a directory"))
                    continue
                if not stat.S_ISREG(info.st_mode):
                    skipped.append((name, "not a regular file"))
                    continue
                if info.st_nlink != 1:
                    skipped.append((name, "a hard link"))
                    continue
                if info.st_size > MAX_UPLOAD_BYTES:
                    skipped.append((name, _size_limit_text()))
                    continue
                stored_name = self._unique_stored_name(directory, name)
                destination = os.path.join(directory, stored_name)
                try:
                    written = _copy_from_descriptor(fd, destination)
                except _OutboxTooLarge:
                    self._unlink_quietly(Path(destination))
                    skipped.append((name, _size_limit_text()))
                    continue
                except OSError:
                    self._unlink_quietly(Path(destination))
                    skipped.append((name, "could not be copied"))
                    continue
                collected.append(
                    _OutboxCopy(
                        source_name=name,
                        record=LocalFile(
                            name=stored_name,
                            original_name=clean_original_name(name),
                            size=written,
                        ),
                        device=info.st_dev,
                        inode=info.st_ino,
                    )
                )
            finally:
                os.close(fd)
        return collected, skipped, []

    def edit_comment(
        self, comment_id: str, body: str, *, kind: str | None
    ) -> LocalComment:
        """Replace the body and kind of comment *comment_id*.

        Comment ids are unique across the store, so the owning ticket is
        found by search.  Raises ``TrackerNotFoundError`` for an unknown id.
        """
        with self._lock:
            for ticket in self._tickets.values():
                for index, comment in enumerate(ticket.comments):
                    if comment.id != comment_id:
                        continue
                    edited = comment.model_copy(update={"body": body, "kind": kind})
                    comments = list(ticket.comments)
                    comments[index] = edited
                    updated = ticket.model_copy(
                        update={"comments": comments, "updated_at": _iso_now()}
                    )
                    self._persist(updated)
                    self._tickets[ticket.id] = updated
                    return edited.model_copy(deep=True)
        raise TrackerNotFoundError(f"Comment not found: {comment_id}")

    def set_reply_draft(
        self,
        ticket_id: str,
        text: str,
        answers: ReplyAnswers | None = None,
        notes: ReplyNotes | None = None,
    ) -> LocalTicket:
        """Store the reply composer's text and return the updated copy.

        ``answers`` is the page's whole snapshot of the card answers, saved
        beside the text.  ``None`` means the caller did not send the field, so
        the stored answers are left alone: the text-only autosave and any older
        client must keep working.  A snapshot is stored only while it answers
        the newest agent reply and no human comment follows that reply; a late
        save from a tab still showing a consumed reply therefore cannot restore
        consumed answers or overwrite the answers another device saved for a
        newer reply.  The text is saved either way.

        ``notes`` is the same shape of snapshot for the notes the human wrote
        about passages of agent replies.  Notes can sit on any reply, so a
        newer agent reply does not make their snapshot stale; a human comment
        newer than its ``base_comment_id`` does, because a Send consumes the
        notes and posts exactly such a comment.  An id that is not among the
        comments, or an empty one, counts as before all of them: the page
        cannot prove the snapshot is current.

        This deliberately does not touch ``updated_at``: the Home list orders
        by activity, and typing a note or tapping a card is not activity.
        Callers must have refused a Done, Parked or Draft ticket before
        calling.
        """
        with self._lock:
            ticket = self._require(ticket_id)
            self._require_no_queued_reply(ticket)
            updated = ticket.model_copy(
                update=self._draft_update(ticket, text, answers, notes)
            )
            self._persist(updated)
            self._tickets[ticket_id] = updated
            return updated.model_copy(deep=True)

    @staticmethod
    def _draft_update(
        ticket: LocalTicket,
        text: str,
        answers: ReplyAnswers | None,
        notes: ReplyNotes | None,
    ) -> dict[str, Any]:
        """Return the composer fields to write for one page snapshot."""
        update: dict[str, Any] = {
            "reply_draft": text,
            "reply_draft_saved_at": _iso_now(),
        }
        if answers is not None:
            newest_reply = None
            for index in range(len(ticket.comments) - 1, -1, -1):
                if is_agent_kind(ticket.comments[index].kind):
                    newest_reply = index
                    break
            if (
                newest_reply is not None
                and ticket.comments[newest_reply].id == answers.comment_id
                and all(
                    comment.kind is not None
                    for comment in ticket.comments[newest_reply + 1 :]
                )
            ):
                update["reply_answers"] = answers
        if notes is not None and not _notes_are_stale(ticket, notes):
            update["reply_notes"] = notes
        return update

    def queue_reply(
        self,
        ticket_id: str,
        body: str,
        *,
        token: str,
        turn: str,
        draft_text: str,
        answers: ReplyAnswers | None = None,
        notes: ReplyNotes | None = None,
        model: str | None = None,
        set_model: bool = False,
    ) -> bool:
        """Freeze the composer as the reply to send after the running turn.

        *turn* is the ``state_changed_at`` of the In Progress ticket the human
        was looking at.  The draft snapshot is saved in the same write, so that
        cancelling restores exactly what was queued even when the autosave had
        not run yet.

        Returns ``False`` without writing when *token* already queued a reply,
        even one since cancelled, released or delivered.  Raises ``ValueError``
        when *turn* is no longer running and ``QueuedReplyError`` when another
        reply is already queued.
        """
        with self._lock:
            ticket = self._require(ticket_id)
            if (
                token in ticket.queued_reply_tokens
                or token in ticket.accepted_send_tokens
            ):
                return False
            self._require_no_queued_reply(ticket)
            if ticket.state != STATE_IN_PROGRESS or ticket.state_changed_at != turn:
                raise ValueError(f"Ticket {ticket_id} is no longer running that turn")
            update = self._draft_update(ticket, draft_text, answers, notes)
            update["queued_reply"] = QueuedReply(
                body=body, token=token, model=model, set_model=set_model
            )
            update["queued_reply_tokens"] = [*ticket.queued_reply_tokens, token][
                -_MAX_SEND_TOKENS:
            ]
            updated = ticket.model_copy(update=update)
            self._persist(updated)
            self._tickets[ticket_id] = updated
            return True

    def cancel_queued_reply(self, ticket_id: str, token: str) -> bool:
        """Drop the queued reply named *token*, leaving the draft to edit.

        Returns ``False`` when it is no longer queued, which includes a reply
        that has already been delivered.
        """
        with self._lock:
            ticket = self._require(ticket_id)
            if ticket.queued_reply is None or ticket.queued_reply.token != token:
                return False
            updated = ticket.model_copy(update={"queued_reply": None})
            self._persist(updated)
            self._tickets[ticket_id] = updated
            return True

    def finish_turn(self, ticket_id: str, *, turn: str) -> TurnEnd:
        """Move the ticket of a successful *turn* to Needs Input.

        Call this only after the turn's final reply is posted.  A queued reply
        becomes a human comment in the same write as the move, so a reply is
        either delivered or refused by ``queue_reply``, never dropped between
        the two, and it is delivered at most once.  Does nothing when the
        ticket is no longer in *turn*.
        """
        with self._lock:
            ticket = self._require(ticket_id)
            if ticket.state != STATE_IN_PROGRESS or ticket.state_changed_at != turn:
                return TurnEnd.unhandled
            queued = ticket.queued_reply
            moved = ticket.model_copy(
                update=self._state_change(STATE_NEEDS_INPUT, _iso_now())
            )
            if queued is None:
                self._persist(moved)
                self._tickets[ticket_id] = moved
                return TurnEnd.finished
            self._append_human_reply(
                moved,
                queued.body,
                token=queued.token,
                consume_composer=True,
                model=queued.model,
                set_model=queued.set_model,
                delivered_from_queue=True,
            )
            return TurnEnd.delivered

    def set_title_if_empty(self, ticket_id: str, title: str) -> bool:
        """Store *title* only while the ticket still has no title of its own.

        Automatic titles are best-effort and arrive after Start, so a title the
        user wrote, or one an earlier call already stored, is never replaced.
        The check and the write happen under the store lock, which is what
        makes that guarantee hold against a concurrent writer.  Returns
        ``False`` when nothing was written.
        """
        with self._lock:
            ticket = self._require(ticket_id)
            if ticket.title.strip():
                return False
            updated = ticket.model_copy(
                update={"title": title, "updated_at": _iso_now()}
            )
            self._persist(updated)
            self._tickets[ticket_id] = updated
            return True

    def set_comment_summary(
        self, ticket_id: str, comment_id: str, summary: str
    ) -> bool:
        """Store *summary* on one comment; ``False`` when either is gone.

        Summaries are generated in the background, so the ticket may have been
        deleted by the time the reply arrives.  That is a no-op rather than an
        error: nothing is retried and nothing else changes.  ``updated_at`` is
        deliberately untouched, exactly like a reply draft: the summary
        describes a reply that already counts as activity, so it must not
        reorder the home list when it lands.
        """
        with self._lock:
            return self._update_comment_locked(
                ticket_id, comment_id, {"summary": summary}
            )

    def get_or_generate_spoken_summary(
        self,
        ticket_id: str,
        comment_id: str,
        generate: Callable[[LocalComment], str | None],
    ) -> str | None:
        """Return a comment's spoken summary, calling *generate* if it has none.

        Concurrent callers for one comment share a single *generate* call, made
        outside the store lock, and all get its result or its exception.  A
        ``None`` result stores nothing, so a later call tries again.  Returns
        ``None`` for an unknown ticket or comment.  As with ``summary``,
        ``updated_at`` is untouched.
        """
        key = (ticket_id, comment_id)
        with self._lock:
            ticket = self._tickets.get(ticket_id)
            comments = ticket.comments if ticket is not None else []
            comment = next((c for c in comments if c.id == comment_id), None)
            if comment is None:
                return None
            if comment.spoken_summary is not None:
                return comment.spoken_summary
            pending = self._spoken_in_flight.get(key)
            if pending is None:
                future: Future[str | None] = Future()
                self._spoken_in_flight[key] = future
        if pending is not None:
            return pending.result()

        try:
            script = generate(comment.model_copy(deep=True))
            with self._lock:
                if script is not None:
                    self._update_comment_locked(
                        ticket_id, comment_id, {"spoken_summary": script}
                    )
                future.set_result(script)
                del self._spoken_in_flight[key]
        except BaseException as exc:
            # Waiters block on the future, so it must be resolved on every exit.
            with self._lock:
                future.set_exception(exc)
                del self._spoken_in_flight[key]
            raise
        return script

    def _update_comment_locked(
        self, ticket_id: str, comment_id: str, update: dict[str, str]
    ) -> bool:
        ticket = self._tickets.get(ticket_id)
        if ticket is None:
            return False
        for index, comment in enumerate(ticket.comments):
            if comment.id != comment_id:
                continue
            comments = list(ticket.comments)
            comments[index] = comment.model_copy(update=update)
            updated = ticket.model_copy(update={"comments": comments})
            self._persist(updated)
            self._tickets[ticket_id] = updated
            return True
        return False

    def set_seen_comment(self, ticket_id: str, comment_id: str) -> None:
        """Advance the ticket's seen marker to *comment_id*.

        The marker only moves forward: a stale tab that posts an older comment
        must not clear a newer unread reply.  ``ValueError`` is raised for a
        comment that does not belong to this ticket, which also catches a page
        whose comment was deleted.  Nothing else is written, in particular not
        ``updated_at``.
        """
        with self._lock:
            ticket = self._require(ticket_id)
            ids = [comment.id for comment in ticket.comments]
            try:
                new_index = ids.index(comment_id)
            except ValueError:
                raise ValueError(
                    f"Comment {comment_id} does not belong to ticket {ticket_id}"
                ) from None
            try:
                current_index = ids.index(ticket.seen_comment_id or "")
            except ValueError:
                current_index = -1
            if new_index <= current_index:
                return
            updated = ticket.model_copy(update={"seen_comment_id": comment_id})
            self._persist(updated)
            self._tickets[ticket_id] = updated

    @staticmethod
    def _state_change(state: str, now: str) -> dict[str, Any]:
        """Return the fields of a real state change.

        Leaving the stint a reply was queued in releases it, so that stopped,
        failed and abandoned turns keep the draft without sending it, whichever
        caller moved the ticket.
        """
        return {
            "state": state,
            "state_changed_at": now,
            "updated_at": now,
            "queued_reply": None,
        }

    def set_state(self, ticket_id: str, state: str) -> None:
        """Move *ticket_id* to *state*.

        ``state_changed_at`` advances only on an actual change; a no-op
        transition neither writes to disk nor bumps ``updated_at``, so a
        repeated transition does not reorder QA entrants.
        """
        if state not in TICKET_STATES:
            raise ValueError(
                f"Unknown ticket state {state!r}; expected one of "
                f"{', '.join(TICKET_STATES)}"
            )
        with self._lock:
            ticket = self._require(ticket_id)
            if state == STATE_QA and ticket.no_project:
                raise ValueError(
                    f"Ticket {ticket_id} has No project and cannot enter QA"
                )
            if ticket.state == state:
                return
            now = _iso_now()
            updated = ticket.model_copy(update=self._state_change(state, now))
            self._persist(updated)
            self._tickets[ticket_id] = updated

    def set_state_if(
        self, ticket_id: str, expected: frozenset[str], state: str
    ) -> bool:
        """Move *ticket_id* to *state* only if it is currently in *expected*.

        Returns ``False`` without writing when another request has already
        changed the state, so a web action cannot win a race against a
        concurrent one.  ``True`` also covers a ticket that is already in
        *state*: the question this answers is "did my action win?", not "did a
        change happen?".  A caller with a side effect on the transition wants
        :meth:`set_state_if_changed` instead.  The state name is validated even
        when no transition happens, since a typo in a route table is a
        programming error.
        """
        return self._move_state_if(ticket_id, expected, state) is not None

    def set_state_if_changed(
        self, ticket_id: str, expected: frozenset[str], state: str
    ) -> bool:
        """Like :meth:`set_state_if`, but report only a real state change.

        ``set_state_if`` is also true when the ticket is already in *state*.
        A notification must not fire for that no-op, so this variant returns
        ``True`` only when it wrote.  The check and the write share one lock
        acquisition, which is what makes the answer race-free: a separate read
        before the write could see a different state than the write acted on.
        """
        return self._move_state_if(ticket_id, expected, state) is True

    def _move_state_if(
        self, ticket_id: str, expected: frozenset[str], state: str
    ) -> bool | None:
        """Move *ticket_id*; ``None`` when refused, else whether it wrote.

        ``False`` means the ticket was already in *state* and nothing was
        written.  Both public variants share this one locked transaction so
        "refused" and "already there" cannot be confused by a second read.
        """
        if state not in TICKET_STATES:
            raise ValueError(
                f"Unknown ticket state {state!r}; expected one of "
                f"{', '.join(TICKET_STATES)}"
            )
        with self._lock:
            ticket = self._require(ticket_id)
            if state == STATE_QA and ticket.no_project:
                return None
            if ticket.state not in expected:
                return None
            if ticket.state == state:
                return False
            now = _iso_now()
            updated = ticket.model_copy(update=self._state_change(state, now))
            self._persist(updated)
            self._tickets[ticket_id] = updated
            return True

    # ------------------------------------------------------------------
    # Persistence helpers (callers hold the lock)
    # ------------------------------------------------------------------

    def _load(self) -> None:
        """Load every ticket, the counter and the repository list into memory.

        The read shares one transaction with no writes: SQLite gives a
        consistent snapshot, and a store is only constructed once, before its
        handlers and pipelines run.
        """
        with self._database.transaction() as connection:
            tickets: dict[str, LocalTicket] = {}
            for row in connection.execute(
                "SELECT ticket_id, payload FROM local_tickets"
            ):
                ticket = LocalTicket.model_validate_json(row["payload"])
                if ticket.id != row["ticket_id"]:
                    raise ValueError(
                        f"Stored ticket {row['ticket_id']!r} contains id "
                        f"{ticket.id!r}; the database is inconsistent"
                    )
                tickets[ticket.id] = ticket

            counter = connection.execute(
                "SELECT next_id FROM local_counter WHERE singleton = 1"
            ).fetchone()
            counter_next = int(counter["next_id"]) if counter is not None else 1
            repos: list[RepoEntry] = []
            project_secrets: dict[int, dict[str, str]] = {}
            for row in connection.execute(
                "SELECT id, url, name, archived, secrets FROM local_projects "
                "ORDER BY id"
            ):
                project_id = int(row["id"])
                repos.append(
                    RepoEntry(
                        id=project_id,
                        url=row["url"],
                        name=row["name"],
                        archived=bool(row["archived"]),
                    )
                )
                project_secrets[project_id] = _decode_project_secrets(
                    row["secrets"], project_id
                )

        # Keep ids monotonic even if the counter row was lost: starting below
        # an existing ticket's number would overwrite it.
        highest_existing = max((_ticket_number(tid) for tid in tickets), default=0)
        self._tickets = tickets
        self._next_id = max(counter_next, highest_existing + 1)
        self._repos = repos
        self._project_secrets = project_secrets

    def _require(self, ticket_id: str) -> LocalTicket:
        ticket = self._tickets.get(ticket_id)
        if ticket is None:
            raise TrackerNotFoundError(f"Ticket not found: {ticket_id}")
        return ticket

    def _sorted_tickets(self) -> list[LocalTicket]:
        return sorted(self._tickets.values(), key=lambda t: _ticket_number(t.id))

    @staticmethod
    def _insert_ticket(connection: sqlite3.Connection, ticket: LocalTicket) -> None:
        connection.execute(
            "INSERT INTO local_tickets (ticket_id, payload) VALUES (?, ?)",
            (ticket.id, ticket.model_dump_json()),
        )

    @staticmethod
    def _write_ticket(connection: sqlite3.Connection, ticket: LocalTicket) -> None:
        payload = json.loads(ticket.model_dump_json())
        existing = connection.execute(
            "SELECT payload FROM local_tickets WHERE ticket_id = ?",
            (ticket.id,),
        ).fetchone()
        if existing is not None:
            _restore_unknown_nested_fields(json.loads(existing["payload"]), payload)
        connection.execute(
            "INSERT INTO local_tickets (ticket_id, payload) VALUES (?, ?) "
            "ON CONFLICT (ticket_id) DO UPDATE SET payload = excluded.payload",
            (ticket.id, json.dumps(payload, ensure_ascii=False)),
        )

    def _persist(
        self, ticket: LocalTicket, connection: sqlite3.Connection | None = None
    ) -> None:
        if connection is not None:
            self._write_ticket(connection, ticket)
            return
        with self._database.transaction() as connection:
            self._write_ticket(connection, ticket)


# ---------------------------------------------------------------------------
# LocalTracker
# ---------------------------------------------------------------------------

#: The icon served to the favicon and the title-bar logo, which are fetched by
#: an authenticated browser.  The notification service fetches an icon without
#: those credentials, so it uses the public GitHub copy instead (see
#: ``webui/push.py``).  Moving or renaming the file changes both.  The PNG is
#: rendered from the editable source ``misc/icon.svg`` with:
#:
#:     uvx --from cairosvg cairosvg misc/icon.svg \
#:         --output-width 256 --output-height 256 \
#:         -o symphony_linear/webui/static/icon.png
#:
#: The installable-app icons beside it (``icon-192.png``, ``icon-512.png``)
#: are rendered the same way at their sizes.  ``icon-maskable-512.png`` comes
#: from a copy of the SVG with ``rx="116"`` removed, because Android and iOS
#: crop that one to their own shape and need a full-bleed tile.
ICON_PATH = "/static/icon.png"


_STATE_FOR_TARGET: dict[TransitionTarget, str] = {
    TransitionTarget.in_progress: STATE_IN_PROGRESS,
    TransitionTarget.needs_input: STATE_NEEDS_INPUT,
    TransitionTarget.qa: STATE_QA,
}

#: States each orchestrator transition may start from.
#:
#: Done, Parked and Draft are only ever left by a user action (Start, Reopen),
#: which uses the store directly, so a worker that already read its input must
#: not pull a parked or finished ticket back to In Progress or QA.
#: ``needs_input`` is the exception and must accept Done and Parked: when the
#: user moves a ticket with a dirty workspace to either, the cleanup refusal
#: calls ``transition_to(needs_input)`` to move it back and records that state
#: in ``cleanup_refused_state``.  If that transition is a no-op the recorded
#: state differs from the real one and the next tick deletes uncommitted work.
#: Do not widen this back to all targets.
_TRANSITION_EXPECTED: dict[TransitionTarget, frozenset[str]] = {
    TransitionTarget.in_progress: TRIGGERED_STATES,
    TransitionTarget.qa: TRIGGERED_STATES,
    TransitionTarget.needs_input: TRIGGERED_STATES | {STATE_DONE, STATE_PARKED},
}


#: The web UI's optional reply-summary hook.  It receives this tracker's
#: store (both summaries are written onto the comment that was just posted), the
#: ticket id, the new comment id, and the agent's reply text without the bot
#: footer.  The CLI supplies one only when ``webui.anthropic_api_key`` is set,
#: and it starts its own thread so posting stays fast.
AgentReplyCallback = Callable[[LocalTicketStore, str, str, str], None]


class LocalTracker:
    """Tracker protocol implementation backed by ``LocalTicketStore``.

    Tickets live in the workspace database and their uploaded files under
    ``<workspace>/tickets/files/``.  There is no external service, no trigger
    label and no project: every ticket in a triggered state is polled, and
    moving a ticket to ``Done`` or ``Parked`` un-triggers it.
    """

    #: A stored comment has fields for the reply's token count and models, so
    #: the orchestrator hands them over instead of leaving them only in the
    #: footer's presentation text.
    stores_reply_metadata = True

    def __init__(
        self,
        workspace: Path,
        *,
        database: WorkspaceDatabase | None = None,
        public_url: str | None = None,
        presence: TicketPresence | None = None,
        on_agent_reply: AgentReplyCallback | None = None,
        webpush: WebPushStore | None = None,
        secrets_dir: str | None = None,
    ) -> None:
        self.store = LocalTicketStore(
            workspace / "tickets", database=database, secrets_dir=secrets_dir
        )
        # The UI's base URL is a webui setting, and the only thing that
        # consumes it is the notification's VAPID contact here.
        self._public_url = public_url
        # Web Push has no config block and is always on for the web UI
        # backend, so the CLI always supplies a store.  It is public because
        # the web server shares this exact instance: it is the only writer of
        # subscriptions, while this tracker removes them when a push service
        # reports one gone.  ``None`` is a tracker with no web UI attached
        # (tests, or a path that constructs the tracker on its own).
        self.webpush = webpush
        # Shared with the web UI, which records a human looking at the ticket.
        # ``None`` is a tracker with no web UI attached (tests, or a path that
        # constructs the tracker on its own), and then nothing suppresses.
        self._presence = presence
        # The web UI's optional reply-summary hook.  It lives here, rather than
        # the tracker calling the Anthropic API itself, so this module stays
        # free of that dependency; the CLI installs it only when
        # ``webui.anthropic_api_key`` is set.  It is called with this tracker's
        # store because the store is created here and the hook needs it to
        # write the result.
        self._on_agent_reply = on_agent_reply

    # ------------------------------------------------------------------
    # Tracker protocol methods
    # ------------------------------------------------------------------

    def list_triggered_issues(self) -> list[Issue]:
        return [
            self._to_issue(ticket)
            for ticket in self.store.list_tickets()
            if ticket.state in TRIGGERED_STATES
        ]

    def get_issue(self, id: str) -> Issue:
        ticket = self.store.get(id)
        if ticket is None:
            raise TrackerNotFoundError(f"Ticket not found: {id}")
        return self._to_issue(ticket)

    def list_comments_since(self, id: str, last_seen: str | None) -> list[Comment]:
        ticket = self.store.get(id)
        if ticket is None:
            raise TrackerNotFoundError(f"Ticket not found: {id}")

        comments = [self._to_comment(ticket.id, c) for c in ticket.comments]
        if last_seen is None:
            return comments

        for index, comment in enumerate(comments):
            if comment.id == last_seen:
                return comments[index + 1 :]

        # The anchor was deleted or belongs to another ticket: replaying old
        # comments as new input would be worse than dropping them.
        logger.warning(
            "Reference comment %s not found on ticket %s — returning empty list",
            last_seen,
            id,
        )
        return []

    def post_comment(
        self,
        id: str,
        body: str,
        kind: str,
        *,
        reply_files: ReplyFiles | None = None,
        reply_metadata: ReplyMetadata | None = None,
    ) -> Comment:
        if reply_files is None:
            comment = self.store.add_comment(
                id,
                body + _BOT_FOOTER.format(kind=kind),
                kind=kind,
                reply_metadata=reply_metadata,
            )
        else:
            comment = self.store.add_outbox_comment(
                id,
                body,
                kind=kind,
                outbox_dir=reply_files.host_dir,
                link_prefix=reply_files.link_prefix,
                reply_metadata=reply_metadata,
            )
        # Only agent replies get a summary: an error, a workspace notice or a
        # QA notice has nothing to summarise for the human, and the home page
        # only looks at agent-kind comments anyway.  The hook is passed the
        # reply without the footer, which is presentation the model should not
        # have to see.
        if self._on_agent_reply is not None and is_agent_kind(kind):
            self._on_agent_reply(self.store, id, comment.id, body)
        return self._to_comment(id, comment)

    def edit_comment(self, id: str, body: str, kind: str) -> None:
        self.store.edit_comment(id, body + _BOT_FOOTER.format(kind=kind), kind=kind)

    def transition_to(self, id: str, target: TransitionTarget) -> None:
        """Move *id* to the state for *target*, unless the target may not.

        A turn can take minutes, during which the user may move the ticket to
        Done or Parked; pulling it back to In Progress would silently undo
        that.  The allowed source states are per target (see
        ``_TRANSITION_EXPECTED``): ``in_progress`` and ``qa`` refuse Done,
        Parked and Draft, while ``needs_input`` deliberately accepts Done and
        Parked because the dirty-workspace refusal depends on it.  A refused
        transition is a logged no-op, never an exception: the next tick sees
        an untriggered ticket and runs its normal cleanup, which cancels the
        turn.

        A successful ``needs_input`` transition sends one Web Push per stored
        subscription, unless the web UI recorded a recent active signal from
        that ticket's page (visible, focused, and recently interacted with; see
        :class:`~symphony_linear.presence.TicketPresence`): a human already
        watching the ticket does not need a phone notification.

        A projectless ticket has no repository or ``.symphony/serve`` script,
        so a QA transition is refused like any other disallowed target.
        """
        state = _STATE_FOR_TARGET.get(target)
        if state is None:
            raise ValueError(
                f"No state mapping configured for transition target '{target.value}'"
            )
        if target is TransitionTarget.qa:
            ticket = self.store.get(id)
            if ticket is not None and ticket.no_project:
                logger.info("Not transitioning projectless ticket %s to QA", id)
                return
        expected = _TRANSITION_EXPECTED[target]
        if not self.store.set_state_if_changed(id, expected, state):
            ticket = self.store.get(id)
            logger.info(
                "Not transitioning %s to '%s': it is in %r (refused, or already there)",
                id,
                state,
                ticket.state if ticket is not None else "a deleted ticket",
            )
            return
        logger.info("Transitioned %s to '%s'", id, state)
        if target is TransitionTarget.needs_input:
            self._notify_needs_input(id)

    def current_turn(self, id: str) -> str | None:
        ticket = self.store.get(id)
        if ticket is None or ticket.state != STATE_IN_PROGRESS:
            return None
        return ticket.state_changed_at

    def finish_turn(self, id: str, turn: str | None) -> TurnEnd:
        if turn is None:
            return TurnEnd.unhandled
        outcome = self.store.finish_turn(id, turn=turn)
        # A delivered reply starts the next turn at once, so there is nothing
        # for the human to be called back for.
        if outcome is TurnEnd.finished:
            self._notify_needs_input(id)
        return outcome

    def delivered_reply_anchor(self, id: str, last_seen: str | None) -> str | None:
        ticket = self.store.get(id)
        if ticket is None:
            raise TrackerNotFoundError(f"Ticket not found: {id}")
        ids = [comment.id for comment in ticket.comments]
        if last_seen is not None and last_seen not in ids:
            return None
        start = 0 if last_seen is None else ids.index(last_seen) + 1
        anchor: str | None = None
        latest_reply: str | None = None
        for comment in ticket.comments[start:]:
            if is_agent_kind(comment.kind):
                latest_reply = comment.id
            elif comment.delivered_from_queue:
                anchor = latest_reply
        return anchor

    def _notify_needs_input(self, id: str) -> None:
        if self.webpush is None:
            return
        # A human actively watching this ticket's page does not need a phone
        # notification.  A stale or absent signal sends normally.
        if self._presence is not None and self._presence.is_active(id):
            logger.info(
                "Skipping the Needs Input notification for %s: its page is "
                "being viewed",
                id,
            )
            return
        ticket = self.store.get(id)
        if ticket is not None:
            publish_needs_input_push(
                self.webpush,
                ticket_id=ticket.id,
                body=f"{ticket.identifier}: {display_title(ticket)}",
                public_url=self._public_url,
            )

    def is_still_triggered(self, issue: Issue) -> bool:
        return issue.state in TRIGGERED_STATES

    def _repo_url_for_ticket(self, ticket: LocalTicket) -> str:
        project = (
            self.store.get_project(ticket.project_id)
            if ticket.project_id is not None
            else None
        )
        if project is not None:
            return _clone_url(project.url)
        if ticket.new_project_url.strip():
            return _clone_url(ticket.new_project_url)
        raise TrackerError(
            "No project is set on this ticket. Add one in the web UI and try again."
        )

    def repo_url_for(self, issue: Issue) -> str:
        ticket = self.store.get(issue.id)
        if ticket is None:
            raise TrackerNotFoundError(f"Ticket not found: {issue.id}")
        return self._repo_url_for_ticket(ticket)

    def secrets_for_ticket(self, identifier: str) -> dict[str, str]:
        """Return the ticket project's stored secrets map for launch rendering.

        Always a map, empty included: the built-in backend never falls back
        to a legacy secrets file.
        """
        ticket = self.store.get(identifier)
        if ticket is None or ticket.no_project or ticket.project_id is None:
            return {}
        try:
            return self.store.project_secrets(ticket.project_id)
        except TrackerNotFoundError:
            return {}

    def download_attachment(self, url: str) -> tuple[bytes, str | None]:
        """Read one of this tracker's registered uploaded files from disk.

        Only the exact canonical relative ``/files/<ticket>/<stored-name>``
        string is accepted; a query, fragment, percent-encoded alias or
        absolute URL is not ours.  The store's realpath containment and
        registration check are the security boundary for both untrusted
        components.  The content type is the allowlisted image type for an image
        extension and ``application/octet-stream`` otherwise (audio and video
        included): this is the agent-attachment path, not the browser's inline
        media serving, so only ``/files/...`` and the ``/api/v1`` download serve
        audio and video media types.
        """
        match = upload_path(url)
        if match is None:
            raise AttachmentDownloadError(f"Not an upload URL: {url}")
        ticket_id, stored_name = match
        try:
            data = self.store.read_file(ticket_id, stored_name)
        except (ValueError, FileNotFoundError, OSError, TrackerError) as exc:
            raise AttachmentDownloadError(f"Cannot read attachment {url}") from exc
        return data, image_content_type(stored_name) or "application/octet-stream"

    def is_upload_url(self, url: str) -> bool:
        """Return True only for this tracker's exact canonical upload path."""
        return upload_path(url) is not None

    def is_in_qa(self, issue: Issue) -> bool:
        return issue.state == STATE_QA and not issue.no_project

    @property
    def qa_enabled(self) -> bool:
        return True

    @property
    def question_format_note(self) -> str | None:
        return QUESTION_FORMAT_NOTE

    def reply_files_note(self, outbox_path: str) -> str | None:
        return REPLY_FILES_NOTE.format(outbox=outbox_path)

    def transition_name_for(self, target: TransitionTarget) -> str:
        state = _STATE_FOR_TARGET.get(target)
        if state is None:
            raise ValueError(f"Unknown transition target: {target}")
        return state

    def ensure_trigger_setup(
        self, state: StateManager, model_labels: list[str]
    ) -> None:
        # Nothing to provision: every stored ticket is local.
        return None

    def human_trigger_description(self) -> str:
        return f"move the ticket to `{STATE_DONE}` or `{STATE_PARKED}`"

    # ------------------------------------------------------------------
    # Conversions to the tracker-neutral models
    # ------------------------------------------------------------------

    def _to_issue(self, ticket: LocalTicket) -> Issue:
        return Issue(
            id=ticket.id,
            identifier=ticket.identifier,
            title=display_title(ticket),
            description=body_with_file_refs(
                ticket.id, ticket.description, ticket.files
            ),
            state=ticket.state,
            labels=[model_label_name(ticket.model)] if ticket.model else [],
            branchName=None,
            project=None,
            no_project=ticket.no_project,
            comments=[self._to_comment(ticket.id, c) for c in ticket.comments],
            # The orchestrator's only use of ``updatedAt`` is picking the
            # newest QA entrant.  Activity (a comment, an automatic title)
            # must not make an older QA ticket steal the serve, so report the
            # state change instead; the UI keeps using ``updated_at`` for
            # ordering and "last activity".
            updatedAt=ticket.state_changed_at,
        )

    @staticmethod
    def _to_comment(ticket_id: str, comment: LocalComment) -> Comment:
        return Comment(
            id=comment.id,
            body=body_with_file_refs(ticket_id, comment.body, comment.files),
            createdAt=comment.created_at,
            user_id=_HUMAN_USER_ID if comment.kind is None else None,
        )


def _clone_url(repo: str) -> str:
    """Turn the stored repo value into a clone URL.

    A full clone URL is returned unchanged; ``owner/name`` is GitHub-over-SSH
    shorthand.  An empty value is a user-facing configuration error.
    """
    value = repo.strip()
    if not value:
        raise TrackerError(
            "No project is set on this ticket. Add one in the web UI and try again."
        )
    if _REPO_SHORTHAND_RE.match(value):
        if value.endswith(".git"):
            value = value[: -len(".git")]
        return f"git@github.com:{value}.git"
    return value
