"""The document viewer: ``/view/<ticket>/<stored-name>`` and ``/raw/...``.

Text documents and 3D models attached to a web UI ticket open as a page
instead of downloading.  ``files.view_kind`` decides which stored names are
viewable; this module reads one and renders it.  The two routes are ordinary
entries in ``routes.py``, so Basic auth and the security headers apply as to
every page.

Both views are read-only GETs and write nothing.  Like ``/files/``, they accept
only the exact canonical path, checked against the raw request string, and then
let the store's ``read_file`` enforce registration and containment.  A file the
viewer cannot show is a 404 on both routes: the ``/files/`` download is the
only way to read it.

A model page reads no bytes of the file at all: ``<model-viewer>`` fetches the
``/files/`` URL itself (and the browser converts an STL to a GLB before handing
it a ``blob:`` URL), so the daemon only stats the file to print its size.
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
    "model": "3D model",
}

#: The model viewer loads Google's ``<model-viewer>`` web component and the
#: three.js it bundles from jsDelivr.  The script is pinned to one version and
#: one Subresource Integrity hash: the component is the page's whole renderer,
#: and a CDN substitution must fail loudly instead of running unknown script
#: with the page's Basic credentials.  ``referrerpolicy`` keeps the ticket's
#: private URL out of jsDelivr's logs.
MODEL_VIEWER_SCRIPT_URL = (
    "https://cdn.jsdelivr.net/npm/@google/model-viewer@4.4.0/dist/model-viewer.min.js"
)
MODEL_VIEWER_SCRIPT_INTEGRITY = (
    "sha384-wjsPzEO+lXOf7d9csIDfAQpPt2OKuUU3m0K9qsdKIuzX4N8czSF6hdh23eAbZa3p"
)

#: The directives the model page widens.  ``script-src`` gains the CDN,
#: ``style-src`` the component's stylesheet hash (see below),
#: and three.js decodes a GLB's embedded textures and fetches its side data
#: through ``blob:`` URLs, which ``img-src`` and ``connect-src`` must allow.
#: The rest of the policy is the server's own, so every other response keeps it
#: byte for byte (the same pattern as ``push._service_worker_csp``).
_MODEL_SCRIPT_SRC = "script-src 'self';"
_MODEL_STYLE_SRC = "style-src 'self';"
_MODEL_IMG_SRC = "img-src 'self';"
_MODEL_CONNECT_SRC = "connect-src 'self'"

#: The component keeps its layout rules (its own size, and the canvas held
#: inside it) in one inline ``<style>`` block in its shadow template, which
#: ``style-src 'self'`` blocks: the model then draws outside its empty box.
#: This is the sha256 of that block's text in the pinned 4.4.0 build, so it
#: must be recomputed together with ``MODEL_VIEWER_SCRIPT_INTEGRITY``.  A hash
#: rather than ``'unsafe-inline'`` keeps every other inline style blocked.
MODEL_VIEWER_STYLE_HASH = "'sha256-PXtZZkJMMyc18o/DN1ZEFOJ2qEGq95IQbVaJFMOXOb0='"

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

    Exactly one of ``html``, ``lines``, ``text`` and ``model`` is set: the
    rendered Markdown, the diff's lines, the plain text or a 3D model the
    ``<model-viewer>`` component renders itself.  ``source`` is the Markdown
    text itself, present for the Markdown kind only.  ``too_large`` means the
    body is not shown at all, and the body fields are then all ``None``; a
    model is never too large, because the page holds no bytes of it.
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
    #: The model kind: the page is a ``<model-viewer>`` pointed at
    #: ``download_url``, with no Raw link, no Copy and no Wrap.
    model: bool = False
    #: An STL model: the page carries the ``/files/`` URL on a data attribute
    #: for ``static/model.js`` to fetch and convert to a GLB in the browser,
    #: rather than on the component's ``src`` as a ready GLB is.
    stl: bool = False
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


def _locate(request: Request, route: str) -> tuple[str, str] | None:
    """Return ``(ticket_id, stored_name)`` for one viewer path, or ``None``.

    ``route`` is ``"view"`` or ``"raw"`` and must be the one the request was
    routed to.  ``None`` is the 404: the path is not one of the viewer's
    canonical shapes, or the stored name is not a type the viewer shows.
    Nothing is read and no ticket is looked up here.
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
    return ticket_id, stored_name


def _stored_bytes(request: Request, ticket_id: str, stored_name: str) -> bytes | None:
    """Return one registered file's bytes, or ``None`` when they are unreadable.

    ``None`` is a missing ticket, an unregistered name, a symlink, a
    containment failure or an unreadable file: every one of them is the same
    404 to the caller.
    """
    try:
        return request.app.store.read_file(ticket_id, stored_name)
    except (FileNotFoundError, ValueError, OSError, TrackerError):
        return None


def _stored_size(request: Request, ticket_id: str, stored_name: str) -> int | None:
    """Return one registered file's size without reading it, or ``None``.

    The caller has already proved the name is registered (``_original_name``),
    so this only needs the containment-checked path.  A model page must not
    read a file that can be many megabytes just to print its size.
    """
    try:
        path = request.app.store.file_path(ticket_id, stored_name)
        if not path.is_file():
            return None
        return path.stat().st_size
    except (FileNotFoundError, ValueError, OSError, TrackerError):
        return None


def _model_csp(base: str) -> str:
    """Return the server's policy with the model viewer's sources allowed.

    The page loads the component from jsDelivr, the component's shadow
    stylesheet is allowed by its hash, and three.js decodes the GLB's
    embedded textures through ``blob:`` URLs.  Only the four directives that
    need widening are touched; the rest of the policy, and every other
    response, stays byte for byte identical.
    """
    return (
        base.replace(
            _MODEL_SCRIPT_SRC, "script-src 'self' https://cdn.jsdelivr.net;", 1
        )
        .replace(_MODEL_STYLE_SRC, f"style-src 'self' {MODEL_VIEWER_STYLE_HASH};", 1)
        .replace(_MODEL_IMG_SRC, "img-src 'self' blob:;", 1)
        .replace(_MODEL_CONNECT_SRC, "connect-src 'self' blob:", 1)
    )


def serve_raw(request: Request) -> Response:
    """Serve ``GET /raw/<ticket>/<stored-name>`` as plain text, or 404.

    The bytes are sent unchanged with a ``text/plain`` type, so the browser
    shows them and never treats the file as a document of this origin.  Only a
    viewable file has a raw view, and it is never cached: a registered name is
    normally never rewritten, but a stored copy would outlive the file if it
    ever were.

    A model has no raw view: the text this route sends would be the model's
    binary, and the page points at ``/files/`` instead.
    """
    located = _locate(request, "raw")
    if located is None:
        return _not_found()
    ticket_id, stored_name = located
    if view_kind(stored_name) == "model":
        return _not_found()
    data = _stored_bytes(request, ticket_id, stored_name)
    if data is None:
        return _not_found()
    return Response(
        body=data,
        content_type="text/plain; charset=utf-8",
        headers=(_NO_STORE,),
    )


def viewer_page(request: Request) -> ViewerPage | None:
    """Build the viewer page for ``GET /view/<ticket>/<stored-name>``.

    ``None`` is the 404.  The text is decoded as UTF-8 with undecodable bytes
    replaced, because an upload's declared type is not trusted and a stray
    byte must not turn an otherwise readable file into a missing one.  A model
    is never read: the component fetches it from ``/files/``.
    """
    located = _locate(request, "view")
    if located is None:
        return None
    ticket_id, stored_name = located
    ticket = request.app.store.get(ticket_id)
    if ticket is None:
        return None
    original_name = _original_name(ticket, stored_name)
    if original_name is None:
        return None

    kind = view_kind(stored_name)
    assert kind is not None  # _locate has already refused every other name
    if kind == "model":
        size = _stored_size(request, ticket_id, stored_name)
        if size is None:
            return None
        return ViewerPage(
            ticket_id=ticket_id,
            ticket_title=display_title(ticket),
            name=original_name,
            kind_label=_KIND_LABELS[kind],
            size=format_size(size),
            raw_url=file_url("raw", ticket_id, stored_name),
            download_url=file_url("files", ticket_id, stored_name),
            copy_kind="text",
            wrappable=False,
            model=True,
            stl=stored_name.lower().endswith(".stl"),
        )

    data = _stored_bytes(request, ticket_id, stored_name)
    if data is None:
        return None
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
    ticket's file and the ticket's title, either of which can change.  A model
    page is the one response with a widened Content-Security-Policy, because it
    is the only page that loads a script from a CDN.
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
            model_viewer_script_url=MODEL_VIEWER_SCRIPT_URL,
            model_viewer_script_integrity=MODEL_VIEWER_SCRIPT_INTEGRITY,
        ),
        headers=(_NO_STORE,),
        csp=_model_csp(request.app.csp) if page.model else None,
    )
