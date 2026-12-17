"""Serving uploaded files and describing them to the templates.

Serving lives here rather than in ``static.py`` because these files are not
package assets: they live under the ticket store and are named by untrusted
URL parameters.  The store does the realpath containment check; this module
only decides the response's content type and disposition.

Only the allowlisted image, audio and video types are served inline.  Every
other type, notably HTML and SVG, is served as ``application/octet-stream``
with ``Content-Disposition: attachment``: an HTML file served inline from this
origin would run script with the user's Basic-auth credentials.  Inline audio
and video also answer a single byte range so a browser can seek without
downloading all of it first.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from symphony_linear.local_tracker import (
    LocalFile,
    audio_content_type,
    image_content_type,
    upload_path,
    video_content_type,
)
from symphony_linear.tracker import TrackerError
from symphony_linear.webui.http_types import Request, Response

#: Types that may be rendered by the browser.  Everything else downloads.
_CONTENT_DISPOSITION = 'attachment; filename="{}"'

#: One byte range, as a browser's media element asks for it: ``bytes=a-b``,
#: ``bytes=a-`` or ``bytes=-n``.  Multiple ranges (a comma), another unit and
#: anything malformed are deliberately not matched: RFC 9110 lets a server
#: ignore a Range it does not want to honour, and serving the whole file is
#: simpler and safer than assembling a multipart response.  Each number is
#: capped at 18 digits so an absurd value is treated as malformed instead of
#: reaching ``int()`` (Python refuses a very long decimal string), which also
#: keeps the regex engine's work bounded.
_RANGE_RE = re.compile(r"bytes=(\d{0,18})-(\d{0,18})\Z")

#: The cache policy for an inline response; a range response is cached the
#: same way as the whole file, because it is the same private file.
_INLINE_CACHE = ("Cache-Control", "private, max-age=3600")

#: Stored-name extensions the document viewer can show, and how it shows them.
#: Like the two content-type tables this is an extension allowlist decided from
#: the stored name, never from the file's bytes.  An HTML or SVG file is
#: deliberately absent: the viewer renders Markdown as this origin's own page,
#: and a document type has no business being one of the viewable kinds.  A GLB
#: or STL is not a document either; the viewer hands it to ``<model-viewer>``,
#: which fetches it, so both deliberately stay ``application/octet-stream`` in
#: ``media_type_and_disposition``.
_VIEW_KINDS: dict[str, str] = {
    ".md": "markdown",
    ".markdown": "markdown",
    ".diff": "diff",
    ".patch": "diff",
    ".txt": "text",
    ".log": "text",
    ".py": "text",
    ".js": "text",
    ".json": "text",
    ".yaml": "text",
    ".yml": "text",
    ".toml": "text",
    ".csv": "text",
    ".glb": "model",
    ".stl": "model",
}


def media_type_and_disposition(stored_name: str) -> tuple[str, str | None]:
    """Return the response content type and disposition for a stored name.

    This is the one rule every file-serving path uses, browser and agent API
    alike: only the allowlisted image, audio and video types are inline, and
    everything else -- notably HTML and SVG -- is ``application/octet-stream``
    with ``Content-Disposition: attachment``, because inline HTML served from
    this origin would run script with the user's Basic-auth credentials.  The
    disposition is ``None`` exactly when the type is served inline.
    """
    inline_type = (
        image_content_type(stored_name)
        or audio_content_type(stored_name)
        or video_content_type(stored_name)
    )
    if inline_type is not None:
        return inline_type, None
    return "application/octet-stream", _CONTENT_DISPOSITION.format(stored_name)


def view_kind(stored_name: str) -> str | None:
    """Return how the document viewer shows *stored_name*, or ``None``.

    The result is ``"markdown"``, ``"diff"``, ``"text"`` or ``"model"``;
    ``None`` means the viewer refuses the file and it stays a plain download.
    This is the one rule for that decision: the viewer's two routes, the file
    chips and the Markdown link rewrite all ask here, so a chip can never
    promise a page the viewer would answer 404 for.  The match is
    case-insensitive, like the two content-type lookups.
    """
    return _VIEW_KINDS.get(os.path.splitext(stored_name)[1].lower())


def _parse_range(value: str | None) -> tuple[int | None, int | None] | None:
    """Split one ``bytes=`` spec into its two numbers, or ``None``.

    ``None`` means the header is absent or unusable, so the caller serves the
    whole file.  A missing first number is the suffix form (``-n``); a missing
    second number runs to the end (``a-``).
    """
    if value is None:
        return None
    match = _RANGE_RE.fullmatch(value.strip())
    if match is None:
        return None
    start_text, end_text = match.groups()
    if not start_text and not end_text:
        return None
    return (
        int(start_text) if start_text else None,
        int(end_text) if end_text else None,
    )


def _whole_inline_media(data: bytes, content_type: str) -> Response:
    return Response(
        body=data,
        content_type=content_type,
        headers=(("Accept-Ranges", "bytes"), _INLINE_CACHE),
    )


def _range_not_satisfiable(size: int, content_type: str) -> Response:
    """A 416 for a start past the end, with the size the browser asked about."""
    return Response(
        status=416,
        body=b"",
        content_type=content_type,
        headers=(
            ("Accept-Ranges", "bytes"),
            ("Content-Range", f"bytes */{size}"),
            ("Cache-Control", "private, no-store"),
        ),
    )


def _serve_inline_media(
    data: bytes, content_type: str, range_value: str | None
) -> Response:
    """Serve an inline audio or video file, honouring one byte range.

    Only one range is honoured, which is what a media element sends; a
    multi-range request is answered with the whole file rather than a
    multipart/byteranges body.
    """
    size = len(data)
    requested = _parse_range(range_value)
    if requested is None:
        return _whole_inline_media(data, content_type)
    if size == 0:
        # No byte of an empty representation can satisfy a range, and the
        # suffix branch below would otherwise compute a negative end.
        return _range_not_satisfiable(size, content_type)

    start_text, end_text = requested
    if start_text is None:
        assert end_text is not None  # _parse_range rejected the both-empty form
        if end_text == 0:
            # A zero-length suffix selects nothing, so it is unsatisfiable.
            return _range_not_satisfiable(size, content_type)
        if end_text >= size:
            # A suffix longer than the file is the whole file, per RFC 9110,
            # expressed as the byte range it selects.
            start, end = 0, size - 1
        else:
            start, end = size - end_text, size - 1
    else:
        if start_text >= size:
            return _range_not_satisfiable(size, content_type)
        start = start_text
        end = size - 1 if end_text is None else min(end_text, size - 1)
        if end < start:
            # A backwards range is malformed, so it is ignored.
            return _whole_inline_media(data, content_type)

    return Response(
        status=206,
        body=data[start : end + 1],
        content_type=content_type,
        headers=(
            ("Accept-Ranges", "bytes"),
            ("Content-Range", f"bytes {start}-{end}/{size}"),
            _INLINE_CACHE,
        ),
    )


@dataclass(frozen=True)
class FileChip:
    """One uploaded file, formatted for a template.

    ``url`` is where the chip's link goes: ``/view/`` for a file the document
    viewer shows, and the ``/files/`` URL otherwise (an image thumbnail's
    source, an audio or video player's stream or a download).
    """

    ticket_id: str
    stored_name: str
    name: str
    url: str
    size: str
    image: bool
    audio: bool
    video: bool


def format_size(size: int) -> str:
    """Return a short human-readable size, as the design's file chip shows."""
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def file_url(route: str, ticket_id: str, stored_name: str) -> str:
    """Return ``/<route>/<ticket>/<stored-name>`` for a stored file."""
    return f"/{route}/{ticket_id}/{stored_name}"


def chip_for(ticket_id: str, record: LocalFile) -> FileChip:
    """Build the display chip for one stored file.

    A viewable document links to the viewer.  That is also what keeps the
    chip de-duplication in ``ticket._file_chips`` working: a Markdown link to
    the same file is rewritten to the same ``/view/`` URL by
    ``markdown._rewrite_view_links``, so the page does not show the link and a
    chip for one file.
    """
    route = "view" if view_kind(record.name) is not None else "files"
    return FileChip(
        ticket_id=ticket_id,
        stored_name=record.name,
        name=record.original_name,
        url=file_url(route, ticket_id, record.name),
        size=format_size(record.size),
        image=image_content_type(record.name) is not None,
        audio=audio_content_type(record.name) is not None,
        video=video_content_type(record.name) is not None,
    )


def chips_for(ticket_id: str, files: list[LocalFile]) -> tuple[FileChip, ...]:
    """Build the display chips for a ticket's or comment's files."""
    return tuple(chip_for(ticket_id, record) for record in files)


def _not_found() -> Response:
    return Response.text("Not Found\n", status=404)


def serve_file(request: Request) -> Response:
    """Serve ``GET /files/<ticket>/<stored-name>``, or 404.

    The ticket id and stored name are untrusted.  ``upload_path`` matches the
    raw request path against the one canonical form, so a percent-encoded
    alias is not served; the store then checks containment and that the name
    is actually registered on the ticket.

    An inline audio or video file additionally honours one ``Range`` request,
    which is how a browser seeks in a recording; images and downloads ignore
    it and always send the whole file.
    """
    match = upload_path(request.path)
    if match is None:
        return _not_found()
    ticket_id, stored_name = match

    try:
        data = request.app.store.read_file(ticket_id, stored_name)
    except (FileNotFoundError, ValueError, OSError, TrackerError):
        return _not_found()

    content_type, disposition = media_type_and_disposition(stored_name)
    if disposition is None:
        if (
            audio_content_type(stored_name) is not None
            or video_content_type(stored_name) is not None
        ):
            return _serve_inline_media(data, content_type, request.headers.get("range"))
        return Response(
            body=data,
            content_type=content_type,
            headers=(_INLINE_CACHE,),
        )
    return Response(
        body=data,
        content_type=content_type,
        headers=(
            ("Content-Disposition", disposition),
            ("Cache-Control", "private, no-store"),
        ),
    )
