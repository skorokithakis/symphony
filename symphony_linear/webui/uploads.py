"""Streaming file uploads, shared by the browser API and the agent API.

Both upload paths take a raw body on a ``stream_body`` route and copy it to a
temporary file beside the destination before renaming it into place.  Only the
response mapping differs: the browser answers its own JSON shape, and
``/api/v1`` answers ``{error, hint}``.  The core therefore raises typed errors
and never builds a ``Response``, so neither caller's error vocabulary leaks
into it.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import tempfile
from pathlib import Path

from symphony_linear.db import DatabaseError
from symphony_linear.local_tracker import (
    FileContainmentError,
    FileStoreError,
    LocalFile,
)
from symphony_linear.tracker import TrackerError
from symphony_linear.webui.http_types import Request

logger = logging.getLogger(__name__)

#: How much of a streaming upload is held in memory at a time.
UPLOAD_CHUNK = 64 * 1024


class UploadFailed(Exception):
    """A streamed upload did not complete.

    The subclasses exist so each caller can map a failure to its own status
    without inspecting a message or an ``errno``.
    """


class UploadShort(UploadFailed):
    """The client sent fewer bytes than its Content-Length announced."""


class UploadRefused(UploadFailed):
    """The ticket is gone, or a rule the store enforces refuses the target."""


class UploadStorageFailed(UploadFailed):
    """Reserving, writing or registering the file failed on disk."""


def receive_upload(
    request: Request, ticket_id: str, name: str, target: str
) -> LocalFile:
    """Stream one request body to a reserved file and attach it.

    The body is copied in fixed-size chunks to a temporary file in the
    destination directory and renamed into place only once every announced
    byte has arrived.  A short read, a broken connection or a failed
    registration removes the temporary file, so no partial bytes are left
    behind.

    The caller must only use this from a route registered with
    ``stream_body=True``; the assertion documents that contract rather than
    guessing what to do with a buffered body.  Disk failures are logged here,
    once, because both callers answer with a generic message.
    """
    stream = request.body_stream
    length = request.content_length
    assert stream is not None and length is not None

    try:
        upload = request.app.store.new_upload(ticket_id, name, target=target)
    except FileContainmentError as exc:
        # A symlinked ticket directory or an invalid id is a broken store, not
        # a rule the caller broke; the ticket's state is untouched either way.
        logger.warning("webui: could not resolve an upload path", exc_info=True)
        raise UploadStorageFailed from exc
    except (ValueError, TrackerError) as exc:
        raise UploadRefused(str(exc)) from exc
    except (OSError, FileStoreError) as exc:
        logger.warning("webui: could not reserve an upload", exc_info=True)
        raise UploadStorageFailed from exc

    temp_path: Path | None = None
    try:
        descriptor, raw_path = tempfile.mkstemp(
            prefix=".upload-", dir=str(upload.path.parent)
        )
        temp_path = Path(raw_path)
        remaining = length
        with os.fdopen(descriptor, "wb") as handle:
            while remaining > 0:
                chunk = stream.read(min(remaining, UPLOAD_CHUNK))
                if not chunk:
                    raise UploadShort
                handle.write(chunk)
                remaining -= len(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, upload.path)
        temp_path = None
    except OSError as exc:
        logger.warning("webui: failed to receive an upload", exc_info=True)
        raise UploadStorageFailed from exc
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                logger.warning(
                    "webui: could not remove a partial upload", exc_info=True
                )

    try:
        return request.app.store.register_file(upload, length)
    except (ValueError, TrackerError) as exc:
        raise UploadRefused(str(exc)) from exc
    except (OSError, sqlite3.Error, DatabaseError) as exc:
        logger.warning("webui: failed to register an upload", exc_info=True)
        raise UploadStorageFailed from exc
