"""Tests for the document viewer and the links that lead to it.

The server runs for real on an ephemeral port, in the style of
``tests.test_webui_files``.  The boundaries that matter: ``/view`` and
``/raw`` read only registered files of a viewable type, through the same
canonical-path and containment checks as ``/files/``; a Markdown document is
rendered by the one safe renderer and every other kind is escaped; and a link
or chip that promises a viewer page always has one to land on.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

from symphony_linear.local_tracker import LocalFile, LocalTicket
from symphony_linear.webui.files import chip_for, view_kind
from symphony_linear.webui.http_types import Request
from symphony_linear.webui.markdown import render_markdown
from symphony_linear.webui.server import _CSP
from symphony_linear.webui.ticket import _file_chips
from symphony_linear.webui.viewer import (
    MAX_DIFF_LINES,
    MAX_VIEW_BYTES,
    MODEL_VIEWER_SCRIPT_INTEGRITY,
    MODEL_VIEWER_STYLE_HASH,
    MODEL_VIEWER_SCRIPT_URL,
    diff_lines,
    serve_viewer,
)
from tests.test_webui_files import (
    _file_of,
    _needs_input_ticket,
    _post_json,
    _server,
    _upload,
)
from tests.test_webui_server import _request


# ---------------------------------------------------------------------------
# Unit
# ---------------------------------------------------------------------------


def test_only_the_listed_extensions_are_viewable() -> None:
    kinds = {
        "a.md": "markdown",
        "a.markdown": "markdown",
        "a.diff": "diff",
        "a.patch": "diff",
        "a.txt": "text",
        "a.log": "text",
        "a.py": "text",
        "a.js": "text",
        "a.json": "text",
        "a.yaml": "text",
        "a.yml": "text",
        "a.toml": "text",
        "a.csv": "text",
        "a.MD": "markdown",
        "a.glb": "model",
        "a.GLB": "model",
        "a.stl": "model",
        "a.STL": "model",
        # Never a document the viewer renders as this origin's own page.
        "a.html": None,
        "a.svg": None,
        "a.png": None,
        "a.mp3": None,
        "a.zip": None,
        # A name that is only an extension is a dotfile, like the image rule.
        ".md": None,
        ".glb": None,
        ".stl": None,
        "a": None,
    }
    for name, expected in kinds.items():
        assert view_kind(name) == expected, name


def test_diff_lines_are_classed_by_their_prefix() -> None:
    patch = (
        "diff --git a/x.py b/x.py\n"
        "index abc..def 100644\n"
        "--- a/x.py\n"
        "+++ b/x.py\n"
        "@@ -1,2 +1,2 @@\n"
        " <b>&amp;</b>\n"
        "-old\n"
        "+<script>alert(1)</script>\n"
        "+added, not a header\n"
        # A removed line that starts with two hyphens: no "+++" line follows
        # it, so it is content and not the "---" of a file header.
        "--- deleted, not a header\n"
    )
    lines = diff_lines(patch)

    assert [line.css_class for line in lines] == [
        "file-header",
        "file-header",
        "file-header",
        "file-header",
        "hunk",
        "",
        "del",
        "add",
        "add",
        "del",
    ]
    assert lines[5].text == " <b>&amp;</b>"
    assert lines[7].text == "+<script>alert(1)</script>"


def test_file_header_lines_inside_a_hunk_stay_content() -> None:
    # A removed line "-- x" and an added one "++ y" read as the file header
    # pair; only the "---", "+++", "@@" run in that order is one.
    patch = (
        "--- a/x\n"
        "+++ b/x\n"
        "@@ -1,2 +1,3 @@\n"
        "--- x\n"
        "+++ y\n"
        "+added\n"
        "@@ -9 +10 @@\n"
        "--- x\n"
        "+++ y\n"
    )
    lines = diff_lines(patch)

    assert [line.css_class for line in lines] == [
        "file-header",
        "file-header",
        "hunk",
        "del",
        "add",
        "add",
        "hunk",
        "del",
        "add",
    ]


def test_a_link_to_a_viewable_upload_points_at_the_viewer() -> None:
    rendered = render_markdown("[plan](/files/SYM-1/abc123-plan.md)")

    assert '<a href="/view/SYM-1/abc123-plan.md">plan</a>' in rendered
    assert "/files/" not in rendered


def test_only_our_exact_links_to_viewable_uploads_are_rewritten() -> None:
    unchanged = {
        # A percent-encoded alias is not one of our URLs.
        "/files/SYM-1/abc%2Dplan.md",
        "/files/SYM-1/abc123-plan%2Emd",
        # Nor are a query, a fragment or an absolute URL.
        "/files/SYM-1/abc123-plan.md?x=1",
        "/files/SYM-1/abc123-plan.md#top",
        "http://127.0.0.1:8000/files/SYM-1/abc123-plan.md",
        # A file the viewer refuses keeps its download link.
        "/files/SYM-1/abc123-page.html",
        "/files/SYM-1/abc123-shot.png",
        "/files/SYM-1/abc123-song.mp3",
    }
    for url in unchanged:
        assert f'href="{url}"' in render_markdown(f"[x]({url})"), url

    # An image cannot show a document, so its source is left alone.
    assert 'src="/files/SYM-1/abc123-plan.md"' in render_markdown(
        "![plan](/files/SYM-1/abc123-plan.md)"
    )


def test_a_viewable_upload_has_no_chip_beside_its_link() -> None:
    record = LocalFile(name="abc123-plan.md", original_name="plan.md", size=10)
    html = render_markdown("See [plan.md](/files/SYM-1/abc123-plan.md).")

    assert chip_for("SYM-1", record).url == "/view/SYM-1/abc123-plan.md"
    assert _file_chips("SYM-1", html, [record]) == ()


def test_other_uploads_keep_their_files_url() -> None:
    download = LocalFile(name="abc123-page.html", original_name="page.html")
    image = LocalFile(name="abc123-shot.png", original_name="shot.png")

    assert chip_for("SYM-1", download).url == "/files/SYM-1/abc123-page.html"
    assert chip_for("SYM-1", image).url == "/files/SYM-1/abc123-shot.png"


# ---------------------------------------------------------------------------
# The page builder, without a server
# ---------------------------------------------------------------------------


def _viewer_request(path: str, data: bytes, ticket: LocalTicket | None) -> Request:
    store = Mock()
    store.read_file.return_value = data
    store.get.return_value = ticket
    store.list_tickets.return_value = []
    app = Mock(store=store, speech_enabled=False, push_public_key=None)
    return Request(app=app, method="GET", path=path, query={})


def _ticket(name: str, original_name: str) -> LocalTicket:
    return LocalTicket(
        id="SYM-1",
        title="A <ticket>",
        files=[LocalFile(name=name, original_name=original_name, size=3)],
    )


def test_an_oversized_file_shows_no_body() -> None:
    name = "abc123-log.txt"
    request = _viewer_request(
        f"/view/SYM-1/{name}", b"x" * (MAX_VIEW_BYTES + 1), _ticket(name, "log.txt")
    )

    response = serve_viewer(request)
    text = response.body.decode()

    assert response.status == 200
    assert "too large to show" in text
    assert f'href="/raw/SYM-1/{name}"' in text
    assert f'href="/files/SYM-1/{name}"' in text
    # Nothing to copy, so no copy button.
    assert "data-view-copy" not in text
    assert "xxxx" not in text


def test_a_diff_with_too_many_lines_shows_no_body() -> None:
    name = "abc123-change.diff"
    ticket = _ticket(name, "change.diff")
    diff = b"+line\n" * MAX_DIFF_LINES
    shown = serve_viewer(_viewer_request(f"/view/SYM-1/{name}", diff, ticket))
    one_more = serve_viewer(
        _viewer_request(f"/view/SYM-1/{name}", diff + b"one more\n", ticket)
    )

    assert 'id="view-text"' in shown.body.decode()
    text = one_more.body.decode()
    assert "too large to show" in text
    assert "view-text" not in text
    assert "data-view-copy" not in text
    assert "view-wrap" not in text
    assert "viewer.js" not in text


#: The policy ``_server`` builds without dictation or speech, hard-coded here
#: so the derivation is checked against a literal rather than the server's own
#: constant.
_BASE_POLICY = (
    "default-src 'none'; "
    "script-src 'self'; "
    "worker-src 'self'; "
    "style-src 'self'; "
    "img-src 'self'; "
    "media-src 'self'; "
    "manifest-src 'self'; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


def test_a_model_page_reads_no_bytes_and_widens_only_its_policy(
    tmp_path: Path,
) -> None:
    # The file may be many megabytes, so the page must stat it and never read
    # it: the component fetches it from /files/ itself.
    stored = tmp_path / "abc123-chair.glb"
    stored.write_bytes(b"glTF" + b"\x00" * 12)
    store = Mock()
    store.get.return_value = _ticket("abc123-chair.glb", "chair.glb")
    store.file_path.return_value = stored
    store.list_tickets.return_value = []
    request = Request(
        app=Mock(
            store=store,
            csp=_BASE_POLICY,
            speech_enabled=False,
            push_public_key=None,
        ),
        method="GET",
        path="/view/SYM-1/abc123-chair.glb",
        query={},
    )

    response = serve_viewer(request)

    store.read_file.assert_not_called()
    assert response.status == 200
    # Only the four directives that need it move; the rest of the policy is
    # the server's, byte for byte.  The page's markup is the server test's
    # business.
    assert response.csp is not None
    assert (
        response.csp.replace(
            "script-src 'self' https://cdn.jsdelivr.net;", "script-src 'self';"
        )
        .replace(f"style-src 'self' {MODEL_VIEWER_STYLE_HASH};", "style-src 'self';")
        .replace("img-src 'self' blob:;", "img-src 'self';")
        .replace("connect-src 'self' blob:;", "connect-src 'self';")
        == _BASE_POLICY
    )


def test_an_stl_page_reads_no_bytes(tmp_path: Path) -> None:
    # The browser fetches and converts the STL, so the daemon still only stats
    # it.
    stored = tmp_path / "abc123-box.stl"
    stored.write_bytes(b"solid box\nendsolid box\n")
    store = Mock()
    store.get.return_value = _ticket("abc123-box.stl", "box.stl")
    store.file_path.return_value = stored
    store.list_tickets.return_value = []
    request = Request(
        app=Mock(
            store=store,
            csp=_BASE_POLICY,
            speech_enabled=False,
            push_public_key=None,
        ),
        method="GET",
        path="/view/SYM-1/abc123-box.stl",
        query={},
    )

    response = serve_viewer(request)

    store.read_file.assert_not_called()
    assert response.status == 200


# ---------------------------------------------------------------------------
# Through the server
# ---------------------------------------------------------------------------


def _upload_bytes(port: int, ticket_id: str, name: str, data: bytes) -> str:
    _status, response = _upload(
        port,
        f"/api/tickets/{ticket_id}/files",
        data,
        name=name,
        target="reply",
    )
    return str(_file_of(response)["name"])


class TestViewerRoutes:
    def test_markdown_is_rendered_and_its_source_kept(self, tmp_path: Path) -> None:
        document = (
            "# Plan <b>&amp;</b>\n\n"
            "> [!QUESTION] Continue?\n> - yes\n\n"
            "<script>alert(1)</script>\n\n"
            "</textarea><b>bold</b>\n"
        ).encode()
        with _server(tmp_path) as (port, tracker):
            ticket_id = _needs_input_ticket(tracker)
            name = _upload_bytes(port, ticket_id, "plan.md", document)
            status, headers, body = _request(port, "GET", f"/view/SYM-1/{name}")

        text = body.decode()
        assert status == 200
        assert headers["Cache-Control"] == "private, no-store"
        assert "<h1>Plan &lt;b&gt;&amp;&lt;/b&gt;</h1>" in text
        # The viewer renders the document as prose: no section folding and no
        # question card with answer controls.
        assert "qcard" not in text
        assert "<details" not in text
        assert "<script>" not in text
        # The source is Jinja-escaped text inside the textarea, so it cannot
        # close it and grow markup of its own.
        assert "&lt;/textarea&gt;&lt;b&gt;bold&lt;/b&gt;" in text
        assert '<textarea id="view-source" hidden readonly>' in text
        assert f'href="/raw/SYM-1/{name}"' in text
        assert f'href="/files/SYM-1/{name}"' in text
        assert f"{ticket_id} · Ticket text" in text
        # A Markdown page has no Wrap toggle and keeps the reading column.
        assert "view-wrap" not in text
        assert "viewer--wide" not in text
        assert "viewer.js" not in text
        assert "model.js" not in text
        assert f"Markdown · {len(document)} B" in text

    def test_text_and_diff_are_escaped(self, tmp_path: Path) -> None:
        patch = b"--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+<b>&amp;</b>\n"
        with _server(tmp_path) as (port, tracker):
            ticket_id = _needs_input_ticket(tracker)
            text_name = _upload_bytes(port, ticket_id, "notes.txt", b"<i>&</i>\n")
            diff_name = _upload_bytes(port, ticket_id, "change.diff", patch)
            text_status, _h, text_body = _request(
                port, "GET", f"/view/SYM-1/{text_name}"
            )
            diff_status, _h, diff_body = _request(
                port, "GET", f"/view/SYM-1/{diff_name}"
            )

        text = text_body.decode()
        assert text_status == 200
        assert (
            '<pre class="vtext" id="view-text" tabindex="0" '
            'aria-label="notes.txt">' in text
        )
        assert "<i>" not in text

        diff = diff_body.decode()
        assert diff_status == 200
        assert (
            '<span class="file-header">--- a/x</span>\n'
            '<span class="file-header">+++ b/x</span>\n'
            '<span class="hunk">@@ -1 +1 @@</span>\n'
            '<span class="del">-old</span>\n'
            '<span class="add">+&lt;b&gt;&amp;amp;&lt;/b&gt;</span>\n</pre>' in diff
        )
        assert "<b>" not in diff
        # The toggle is rendered on both kinds, hidden until viewer.js runs.
        for page in (text, diff):
            assert (
                '<button class="btn" type="button" id="view-wrap" '
                'aria-pressed="true" hidden>Wrap</button>' in page
            )
            assert 'class="viewer viewer--wide"' in page
            # The toggle's script is on the page, and is not deferred.
            assert '<script src="/static/viewer.js?' in page
            assert 'viewer.js" defer' not in page

    def test_raw_serves_the_bytes_as_plain_text(self, tmp_path: Path) -> None:
        document = b"\xef\xbb\xbf# Plan\n<script>alert(1)</script>\n\xff"
        with _server(tmp_path) as (port, tracker):
            ticket_id = _needs_input_ticket(tracker)
            name = _upload_bytes(port, ticket_id, "page.md", document)
            raw_status, raw_headers, raw_body = _request(
                port, "GET", f"/raw/SYM-1/{name}"
            )
            view_status, _h, view_body = _request(port, "GET", f"/view/SYM-1/{name}")

        # The raw view is the file, byte order mark and undecodable byte
        # included.
        assert raw_status == 200
        assert raw_body == document
        assert raw_headers["Content-Type"] == "text/plain; charset=utf-8"
        assert raw_headers["Cache-Control"] == "private, no-store"
        assert "Content-Disposition" not in raw_headers

        # The page drops the mark, so the first line is still a heading.
        view = view_body.decode()
        assert view_status == 200
        assert "<h1>Plan</h1>" in view
        assert "\ufeff" not in view

    def test_only_registered_viewable_files_are_served(self, tmp_path: Path) -> None:
        refusals = {
            "/view/SYM-1/{alias}",
            "/raw/SYM-1/{alias}",
            "/view/SYM-404/{name}",
            "/raw/SYM-404/{name}",
            "/view/SYM-1/deadbeef-orphan.md",
            "/raw/SYM-1/deadbeef-orphan.md",
        }
        with _server(tmp_path) as (port, tracker):
            ticket_id = _needs_input_ticket(tracker)
            name = _upload_bytes(port, ticket_id, "plan.md", b"# Plan")
            orphan = tmp_path / "tickets" / "files" / ticket_id / "deadbeef-orphan.md"
            orphan.write_bytes(b"orphan")
            # The stored name starts with the 16-hex prefix, so the first
            # hyphen is the prefix separator.
            alias = name.replace("-", "%2D", 1)
            paths = [path.format(name=name, alias=alias) for path in sorted(refusals)]
            statuses = {path: _request(port, "GET", path)[0] for path in paths}
            canonical = [
                _request(port, "GET", f"/{route}/SYM-1/{name}")[0]
                for route in ("view", "raw")
            ]

        assert set(statuses.values()) == {404}, statuses
        assert canonical == [200, 200]

    def test_a_file_the_viewer_cannot_show_is_not_viewable_or_raw(
        self, tmp_path: Path
    ) -> None:
        with _server(tmp_path) as (port, tracker):
            ticket_id = _needs_input_ticket(tracker)
            html_name = _upload_bytes(port, ticket_id, "page.html", b"<html>")
            png_name = _upload_bytes(port, ticket_id, "shot.png", b"\x89PNG")
            statuses = [
                _request(port, "GET", f"/{route}/SYM-1/{name}")[0]
                for route in ("view", "raw")
                for name in (html_name, png_name)
            ]
            # The download still serves both.
            downloads = [
                _request(port, "GET", f"/files/SYM-1/{name}")[0]
                for name in (html_name, png_name)
            ]

        assert statuses == [404, 404, 404, 404]
        assert downloads == [200, 200]

    def test_the_viewer_requires_basic_auth(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker):
            ticket_id = _needs_input_ticket(tracker)
            name = _upload_bytes(port, ticket_id, "plan.md", b"# Plan")
            status, headers, _body = _request(
                port, "GET", f"/view/SYM-1/{name}", auth=False
            )
            raw_status, _h, _b = _request(port, "GET", f"/raw/SYM-1/{name}", auth=False)

        assert status == 401
        assert headers["WWW-Authenticate"].startswith("Basic")
        assert raw_status == 401

    def test_an_oversized_upload_is_not_shown_but_is_still_raw(
        self, tmp_path: Path
    ) -> None:
        data = b"x" * (MAX_VIEW_BYTES + 1)
        with _server(tmp_path) as (port, tracker):
            ticket_id = _needs_input_ticket(tracker)
            text_name = _upload_bytes(port, ticket_id, "big.txt", data)
            markdown_name = _upload_bytes(port, ticket_id, "big.md", data)
            views = {
                name: _request(port, "GET", f"/view/SYM-1/{name}")[2].decode()
                for name in (text_name, markdown_name)
            }
            raw_status, _h, raw_body = _request(port, "GET", f"/raw/SYM-1/{text_name}")

        assert raw_status == 200
        assert raw_body == data
        for label, text in views.items():
            assert "too large to show" in text, label
            # With no body there is nothing to copy and no source to keep.
            assert "data-view-copy" not in text, label
            assert "view-source" not in text, label
            assert "xxxx" not in text, label

    def test_a_query_on_the_viewer_path_is_harmless(self, tmp_path: Path) -> None:
        # The server splits the query off before routing, so the page is the
        # canonical one and the query changes nothing.
        with _server(tmp_path) as (port, tracker):
            ticket_id = _needs_input_ticket(tracker)
            name = _upload_bytes(port, ticket_id, "plan.md", b"# Plan")
            plain_status, _h, plain_body = _request(port, "GET", f"/view/SYM-1/{name}")
            query_status, _h, query_body = _request(
                port, "GET", f"/view/SYM-1/{name}?x=1"
            )
            raw_status, _h, raw_body = _request(port, "GET", f"/raw/SYM-1/{name}?x=1")

        assert plain_status == query_status == 200
        assert plain_body == query_body
        assert raw_status == 200
        assert raw_body == b"# Plan"

    def test_a_glb_opens_as_a_three_d_model(self, tmp_path: Path) -> None:
        model = b"glTF" + b"\x00" * 12
        with _server(tmp_path) as (port, tracker):
            ticket_id = _needs_input_ticket(tracker)
            name = _upload_bytes(port, ticket_id, "chair.glb", model)
            status, headers, body = _request(port, "GET", f"/view/SYM-1/{name}")
            raw_status = _request(port, "GET", f"/raw/SYM-1/{name}")[0]
            download_status, download_headers, download_body = _request(
                port, "GET", f"/files/SYM-1/{name}"
            )
            hdr_status, _hdr_headers, hdr_body = _request(
                port, "GET", "/static/studio.hdr"
            )

        text = body.decode()
        assert status == 200
        # The component fetches the download URL, and the page keeps no copy of
        # the file itself.
        assert (
            f'<model-viewer class="vmodel" src="/files/SYM-1/{name}" '
            'environment-image="/static/studio.hdr" '
            'camera-controls touch-action="none" camera-orbit="30deg 60deg 130%" '
            'max-camera-orbit="auto auto 200%" '
            'alt="chair.glb">' in text
        )
        # The URL must end in .hdr with no query at all: the component chooses
        # its loader with /\.hdr(\.js)?$/ against the whole attribute value, so
        # the ?v= static_url adds makes it read the HDR as a plain image, fail
        # and leave an empty scene.  Nothing else in the page would show it.
        assert hdr_status == 200
        # The file really holds the image its header promises.  A truncated
        # write, or a hook that appends a newline to the last scanline (which
        # end-of-file-fixer did, because the file has no NUL byte and reads as
        # text), still loads: the loader reads the bytes that are there and
        # ignores the rest, so only the length catches it.
        header, separator, rest = hdr_body.partition(b"\n\n")
        assert separator
        assert header == b"#?RADIANCE\nFORMAT=32-bit_rle_rgbe"
        resolution, _newline, pixels = rest.partition(b"\n")
        height, width = (int(part) for part in resolution.split(b" ")[1::2])
        assert len(pixels) == width * height * 4
        # The ground shadow drew a dark band across the grid; the grid is the
        # ground now.
        assert "shadow-intensity" not in text
        assert f"3D model · {len(model)} B" in text
        # The one page that loads a script from a CDN, pinned by version and
        # hash, plus the grid script only this page has.
        assert f'src="{MODEL_VIEWER_SCRIPT_URL}"' in text
        assert f'integrity="{MODEL_VIEWER_SCRIPT_INTEGRITY}"' in text
        assert 'crossorigin="anonymous"' in text
        assert 'referrerpolicy="no-referrer"' in text
        assert 'type="module"' in text
        assert "/static/model.js?v=" in text
        # The label starts hidden and empty: the script fills and reveals it
        # once the grid is in the scene.
        assert '<span class="vgrid" hidden></span>' in text
        # No text to copy, no raw view and no wrapping.
        assert "data-view-copy" not in text
        assert "view-text" not in text
        assert "view-wrap" not in text
        assert ">Raw<" not in text
        assert "viewer.js" not in text
        # A model takes the full width, like a diff, rather than the reading
        # column.
        assert 'class="viewer viewer--wide"' in text
        # Only this page's policy allows jsDelivr and blob URLs.
        policy = headers["Content-Security-Policy"]
        assert "script-src 'self' https://cdn.jsdelivr.net;" in policy
        assert "img-src 'self' blob:;" in policy
        assert "connect-src 'self' blob:;" in policy

        assert raw_status == 404
        # The binary stays a download: the component's fetch ignores the
        # attachment disposition, and no browser is asked to render it.
        assert download_status == 200
        assert download_body == model
        assert download_headers["Content-Type"] == "application/octet-stream"
        assert download_headers["Content-Disposition"].startswith("attachment")

    def test_an_stl_file_converts_in_the_browser(self, tmp_path: Path) -> None:
        stl = b"solid box\nendsolid box\n"
        with _server(tmp_path) as (port, tracker):
            ticket_id = _needs_input_ticket(tracker)
            name = _upload_bytes(port, ticket_id, "box.stl", stl)
            status, headers, body = _request(port, "GET", f"/view/SYM-1/{name}")
            raw_status = _request(port, "GET", f"/raw/SYM-1/{name}")[0]
            download_status, download_headers, download_body = _request(
                port, "GET", f"/files/SYM-1/{name}"
            )

        text = body.decode()
        assert status == 200
        # model.js converts the STL before the component loads it, so the page
        # names the file on a data attribute instead of handing it to src.
        assert (
            f'<model-viewer class="vmodel" data-stl-src="/files/SYM-1/{name}"' in text
        )
        assert f' src="/files/SYM-1/{name}"' not in text
        assert f'href="/files/SYM-1/{name}">Download</a>' in text
        assert 'alt="box.stl"' in text
        assert f"3D model · {len(stl)} B" in text
        assert "/static/model.js?v=" in text
        assert "data-view-copy" not in text
        assert ">Raw<" not in text
        assert 'class="viewer viewer--wide"' in text
        policy = headers["Content-Security-Policy"]
        assert "connect-src 'self' blob:;" in policy
        assert raw_status == 404
        assert download_status == 200
        assert download_body == stl
        assert download_headers["Content-Type"] == "application/octet-stream"
        assert download_headers["Content-Disposition"].startswith("attachment")

    def test_other_pages_keep_the_unwidened_policy(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker):
            ticket_id = _needs_input_ticket(tracker)
            name = _upload_bytes(port, ticket_id, "plan.md", b"# Plan")
            _status, view_headers, _b = _request(port, "GET", f"/view/SYM-1/{name}")
            _status, list_headers, _b = _request(port, "GET", "/")

        for headers in (view_headers, list_headers):
            policy = headers["Content-Security-Policy"]
            assert policy == _CSP
            assert "cdn.jsdelivr.net" not in policy
            assert "blob:" not in policy

    def test_an_unregistered_or_symlinked_glb_is_refused(self, tmp_path: Path) -> None:
        # The model page stats the file instead of reading it, so its path has
        # to keep both checks the read path gets: registration on the ticket,
        # and no symbolic link.  The refusal cases above cover Markdown only
        # and would not notice either one disappearing here.
        with _server(tmp_path) as (port, tracker):
            ticket_id = _needs_input_ticket(tracker)
            name = _upload_bytes(port, ticket_id, "chair.glb", b"glTF")
            files = tmp_path / "tickets" / "files" / ticket_id
            orphan = files / "deadbeef-orphan.glb"
            orphan.write_bytes(b"glTF")
            unregistered_status = _request(
                port, "GET", "/view/SYM-1/deadbeef-orphan.glb"
            )[0]
            target = tmp_path / "outside.glb"
            target.write_bytes(b"glTF")
            (files / name).unlink()
            (files / name).symlink_to(target)
            symlinked_status = _request(port, "GET", f"/view/SYM-1/{name}")[0]

        assert unregistered_status == 404
        assert symlinked_status == 404


class TestLinksToTheViewer:
    def test_the_thread_links_a_document_to_the_viewer(self, tmp_path: Path) -> None:
        with _server(tmp_path) as (port, tracker):
            ticket_id = _needs_input_ticket(tracker)
            name = _upload_bytes(port, ticket_id, "plan.md", b"# Plan")
            page_name = _upload_bytes(port, ticket_id, "page.html", b"<html>")
            _post_json(
                port,
                f"/api/tickets/{ticket_id}/reply",
                {"body": "See [the plan](/files/SYM-1/" + name + ")", "token": "tok"},
            )
            status, _headers, body = _request(port, "GET", f"/tickets/{ticket_id}")

        text = body.decode()
        assert status == 200
        # The rewritten link is the one way to the document: no second chip.
        assert text.count(f'href="/view/SYM-1/{name}"') == 1
        assert f'href="/files/SYM-1/{name}"' not in text
        # A file without a viewer page keeps its download chip.
        assert f'<a class="file" href="/files/SYM-1/{page_name}">' in text
