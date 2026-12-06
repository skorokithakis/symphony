"""The document viewer: ``/view/<ticket>/<stored-name>`` and ``/raw/...``.

Text documents attached to a web UI ticket open as a readable page instead of
downloading.  ``files.view_kind`` decides which stored names are viewable; this
module reads one and renders it.  The two routes are ordinary entries in
``routes.py``, so Basic auth and the security headers apply as to every page.

Both views are read-only GETs and write nothing.  Like ``/files/``, they accept
only the exact canonical path, checked against the raw request string, and then
let the store's ``read_file`` enforce registration and containment.  A file the
viewer cannot show is a 404 on both routes: the ``/files/`` download is the
only way to read it.
"""

from __future__ import annotations

from dataclasses import dataclass

from symphony_linear.local_tracker import LocalTicket, upload_path
from symphony_linear.tracker import TrackerError
from symphony_linear.webui.files import file_url, format_size, view_kind
from symphony_linear.webui.http_types import Request, Response
from symphony_linear.webui.markdown import render_markdown
from symphony_linear.webui.templates import render
from symphony_linear.webui.views import display_title, needs_input_count

#: Above this many bytes the viewer shows no body at all.  A Markdown document
#: of that size is a rendered page several times larger, and the browser would
#: lay out every table of it before the first paint.  ``/raw/`` has no such
#: limit: it sends the bytes as they are, with nothing to lay out.
MAX_VIEW_BYTES = 2 * 1024 * 1024

#: What the page calls each kind, in the file line under the title.
_KIND_LABELS: dict[str, str] = {
    "markdown": "Markdown",
    "diff": "Diff",
    "text": "Text",
}

#: The most diff lines the page renders.  Every line is one element with
#: its own background, and a patch of a vendored dependency or a lock file can
#: hold hundreds of thousands; past this the page is the same size notice a
#: byte-limit breach gets, and /raw/ still serves the whole patch.
MAX_DIFF_LINES = 20_000

#: Diff lines that describe the file rather than its content.  A unified diff
#: needs only ``---`` and ``+++``; the rest are the lines ``git diff`` puts
#: around them (the command, the blob ids, a rename or a mode change).
_FILE_HEADER_PREFIXES: tuple[str, ...] = (
    "diff --git ",
    "index ",
    "new file mode ",
    "deleted file mode ",
    "similarity index ",
    "rename from ",
    "rename to ",
    "Binary files ",
)

_NO_STORE = ("Cache-Control", "private, no-store")


@dataclass(frozen=True)
class DiffLine:
    """One line of a diff, with the class that colours it."""

    css_class: str
    text: str


@dataclass(frozen=True)
class ViewerPage:
    """One document, with every display decision already made.

    Exactly one of ``html``, ``lines`` and ``text`` is set: the rendered
    Markdown, the diff's lines or the plain text.  ``source`` is the Markdown
    text itself, present for the Markdown kind only.  ``too_large`` means the
    body is not shown at all, and the three body fields are then all ``None``.
    """

    ticket_id: str
    ticket_title: str
    name: str
    kind_label: str
    size: str
    raw_url: str
    download_url: str
    #: What the page's Copy button copies: ``"markdown"`` or ``"text"``.
    copy_kind: str
    #: The diff and text kinds: their lines may be shown unwrapped, one to a
    #: row, so the page offers the Wrap toggle and takes the full width next
    #: to the rail.  A Markdown page always wraps in the reading column.
    wrappable: bool
    html: str | None = None
    lines: tuple[DiffLine, ...] | None = None
    #: Whether the diff's text ends with a newline.  The template writes one
    #: after every line but the last unless this is set, so the ``<pre>``'s
    #: text is the diff as it was.
    lines_end_with_newline: bool = False
    text: str | None = None
    source: str | None = None
    too_large: bool = False


def _diff_classes(raw: list[str]) -> list[str]:
    """Return the class of each line in a diff's lines, in order.

    The file header of a unified diff is a ``---`` line, a ``+++`` line and a
    hunk header, in that order, and only that whole run counts.  The first two
    are also what a removed line starting with ``--`` and an added one
    starting with ``++`` look like inside a hunk, so classed one line at a
    time they would turn content grey.  Any other line is classed by its own
    prefix.
    """
    classes = [""] * len(raw)
    for index in range(len(raw) - 2):
        if (
            raw[index].startswith("--- ")
            and raw[index + 1].startswith("+++ ")
            and raw[index + 2].startswith("@@")
        ):
            classes[index] = "file-header"
            classes[index + 1] = "file-header"
    for index, line in enumerate(raw):
        if classes[index] == "file-header":
            continue
        if line.startswith("@@"):
            classes[index] = "hunk"
        elif line.startswith(_FILE_HEADER_PREFIXES):
            classes[index] = "file-header"
        elif line.startswith("+"):
            classes[index] = "add"
        elif line.startswith("-"):
            classes[index] = "del"
    return classes


def diff_lines(text: str) -> tuple[DiffLine, ...]:
    """Split a diff into one ``DiffLine`` per line of its text."""
    raw = text.splitlines()
    return tuple(
        DiffLine(css_class=css_class, text=line)
        for line, css_class in zip(raw, _diff_classes(raw), strict=True)
    )


def _original_name(ticket: LocalTicket, stored_name: str) -> str | None:
    """Return the name the uploader gave *stored_name*, if the ticket has it.

    The three lists are the same ones the store's registration check reads, so
    a file that passed ``read_file`` is in one of them.
    """
    for record in ticket.files:
        if record.name == stored_name:
            return record.original_name
    for record in ticket.pending_files:
        if record.name == stored_name:
            return record.original_name
    for comment in ticket.comments:
        for record in comment.files:
            if record.name == stored_name:
                return record.original_name
    return None


def _not_found() -> Response:
    return Response.text("Not Found\n", status=404)


def _read(request: Request, route: str) -> tuple[str, str, bytes] | None:
    """Return ``(ticket_id, stored_name, bytes)`` for one viewer path.

    ``route`` is ``"view"`` or ``"raw"`` and must be the one the request was
    routed to.  ``None`` is the 404: the path is not one of the viewer's
    canonical shapes, the stored name is not a type the viewer shows, or the
    store refused to read it (an unknown ticket, an unregistered name, a
    symlink, a containment failure, an unreadable file).
    """
    prefix = f"/{route}/"
    if not request.path.startswith(prefix):
        return None
    # Swapping the prefix gives ``upload_path`` the same raw-string match
    # /files/ gets, so a percent-encoded alias reads as "not ours" exactly as
    # it does there.
    matched = upload_path(f"/files/{request.path[len(prefix) :]}")
    if matched is None:
        return None
    ticket_id, stored_name = matched
    if view_kind(stored_name) is None:
        return None
    try:
        data = request.app.store.read_file(ticket_id, stored_name)
    except (FileNotFoundError, ValueError, OSError, TrackerError):
        return None
    return ticket_id, stored_name, data


def serve_raw(request: Request) -> Response:
    """Serve ``GET /raw/<ticket>/<stored-name>`` as plain text, or 404.

    The bytes are sent unchanged with a ``text/plain`` type, so the browser
    shows them and never treats the file as a document of this origin.  Only a
    viewable file has a raw view, and it is never cached: a registered name is
    normally never rewritten, but a stored copy would outlive the file if it
    ever were.
    """
    read = _read(request, "raw")
    if read is None:
        return _not_found()
    _ticket_id, _stored_name, data = read
    return Response(
        body=data,
        content_type="text/plain; charset=utf-8",
        headers=(_NO_STORE,),
    )


def viewer_page(request: Request) -> ViewerPage | None:
    """Build the viewer page for ``GET /view/<ticket>/<stored-name>``.

    ``None`` is the 404.  The text is decoded as UTF-8 with undecodable bytes
    replaced, because an upload's declared type is not trusted and a stray
    byte must not turn an otherwise readable file into a missing one.
    """
    read = _read(request, "view")
    if read is None:
        return None
    ticket_id, stored_name, data = read
    ticket = request.app.store.get(ticket_id)
    if ticket is None:
        return None
    original_name = _original_name(ticket, stored_name)
    if original_name is None:
        return None

    kind = view_kind(stored_name)
    assert kind is not None  # _read has already refused every other name
    # The empty text of an oversized file is never rendered: the page shows
    # the size notice for it instead.  utf-8-sig drops a leading byte order
    # mark, which would otherwise sit in front of a document's first heading
    # and keep it from being one; /raw/ keeps the bytes as they are.
    text = (
        data.decode("utf-8-sig", errors="replace")
        if len(data) <= MAX_VIEW_BYTES
        else ""
    )
    shown = len(data) <= MAX_VIEW_BYTES and (
        kind != "diff" or text.count("\n") <= MAX_DIFF_LINES
    )
    return ViewerPage(
        ticket_id=ticket_id,
        ticket_title=display_title(ticket),
        name=original_name,
        kind_label=_KIND_LABELS[kind],
        size=format_size(len(data)),
        raw_url=file_url("raw", ticket_id, stored_name),
        download_url=file_url("files", ticket_id, stored_name),
        copy_kind="markdown" if kind == "markdown" else "text",
        wrappable=kind != "markdown",
        html=render_markdown(text) if shown and kind == "markdown" else None,
        lines=diff_lines(text) if shown and kind == "diff" else None,
        lines_end_with_newline=shown and kind == "diff" and text.endswith("\n"),
        text=text if shown and kind == "text" else None,
        source=text if shown and kind == "markdown" else None,
        too_large=not shown,
    )


def serve_viewer(request: Request) -> Response:
    """Render the document viewer page, or 404.

    The page is never cached, for the same reason as ``/raw/``: it shows a
    ticket's file and the ticket's title, either of which can change.
    """
    page = viewer_page(request)
    if page is None:
        return _not_found()
    return Response.html(
        render(
            "viewer.html",
            app_class="app app--home",
            page=page,
            needs_input_count=needs_input_count(request),
            speech_enabled=request.app.speech_enabled,
            push_public_key=request.app.push_public_key,
        ),
        headers=(_NO_STORE,),
    )
