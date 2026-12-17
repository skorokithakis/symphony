"""Tests for the web UI Markdown renderer."""

from __future__ import annotations

import html
import re

import pytest

from symphony_linear.tracker import is_bot_comment
from symphony_linear.webui.markdown import (
    Question,
    QuestionOption,
    markdown_to_text,
    parse_questions,
    render_markdown,
    render_markdown_sections,
)


def _code_span(text: str) -> str:
    """Wrap *text* in a code span that preserves it literally."""
    longest_run = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest_run + 1)
    padding = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{padding}{text}{padding}{fence}"


def test_plain_render_allows_commonmark_and_tables() -> None:
    rendered = render_markdown(
        "**bold** and `code`\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"
    )

    assert "<strong>bold</strong>" in rendered
    assert "<code>code</code>" in rendered
    assert '<div class="scroll-x"><table>' in rendered
    assert "</table></div>" in rendered


def test_plain_render_escapes_raw_html() -> None:
    rendered = render_markdown(
        "<script>alert(1)</script>\n\n<img src=x onerror=alert(1)>"
    )

    assert "<script" not in rendered
    assert "<img" not in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered


def test_plain_render_rejects_javascript_links() -> None:
    rendered = render_markdown("[click](javascript:alert(1))")

    assert "<a" not in rendered
    assert "javascript:" in rendered  # survives as plain text, not as a link
    assert "href" not in rendered


def test_an_audio_upload_link_renders_a_player() -> None:
    rendered = render_markdown("Hear [the take](/files/SYM-1/abc123-take.mp3).")

    assert (
        '<audio controls preload="metadata" src="/files/SYM-1/abc123-take.mp3">'
        "</audio>" in rendered
    )
    assert '<span class="audio-name">the take</span>' in rendered
    assert (
        '<a class="audio-dl" href="/files/SYM-1/abc123-take.mp3" download>'
        "Download</a>" in rendered
    )
    # The player replaces the link; it is not nested inside one.
    assert rendered.count("<a ") == 1


def test_an_audio_upload_image_uses_its_alt_as_the_label() -> None:
    rendered = render_markdown("![the take](/files/SYM-1/abc123-take.ogg)")

    assert "<audio " in rendered
    assert '<span class="audio-name">the take</span>' in rendered
    assert "<img" not in rendered


def test_an_audio_player_falls_back_to_the_stored_name() -> None:
    rendered = render_markdown("[](/files/SYM-1/abc123-take.wav)")

    assert '<span class="audio-name">abc123-take.wav</span>' in rendered


def test_an_audio_player_label_is_escaped_plain_text() -> None:
    rendered = render_markdown("[<b>the take</b>](/files/SYM-1/abc123-take.mp3)")

    assert "<b>" not in rendered
    assert "&lt;b&gt;the take&lt;/b&gt;" in rendered


def test_only_our_audio_upload_urls_become_players() -> None:
    # An absolute URL, a query string, a non-canonical ticket id and a file
    # that the server would download rather than serve inline all stay links.
    for url in (
        "https://example.com/files/SYM-1/abc123-take.mp3",
        "/files/SYM-1/abc123-take.mp3?download=1",
        "/files/OTHER-1/abc123-take.mp3",
        "/files/SYM-1/abc123-notes.zip",
    ):
        rendered = render_markdown(f"[take]({url})")
        assert "<audio" not in rendered
        assert "<a href=" in rendered


def test_raw_html_cannot_spell_an_audio_player() -> None:
    rendered = render_markdown('<audio src="/files/SYM-1/abc123-take.mp3"></audio>')

    assert "<audio" not in rendered
    assert "&lt;audio" in rendered


def test_a_video_upload_link_renders_a_player() -> None:
    rendered = render_markdown("Watch [the clip](/files/SYM-1/abc123-clip.mp4).")

    assert (
        '<video controls preload="metadata" playsinline '
        'src="/files/SYM-1/abc123-clip.mp4"></video>' in rendered
    )
    assert '<span class="video-name">the clip</span>' in rendered
    assert (
        '<a class="video-dl" href="/files/SYM-1/abc123-clip.mp4" download>'
        "Download</a>" in rendered
    )
    # The player replaces the link; it is not nested inside one.
    assert rendered.count("<a ") == 1


def test_a_video_upload_image_uses_its_alt_as_the_label() -> None:
    rendered = render_markdown("![the clip](/files/SYM-1/abc123-clip.mov)")

    assert "<video " in rendered
    assert '<span class="video-name">the clip</span>' in rendered
    assert "<img" not in rendered


def test_a_percent_encoded_video_alias_stays_a_plain_link() -> None:
    rendered = render_markdown("[the clip](/files/SYM-1/abc123-clip%2Emp4)")

    assert "<video" not in rendered
    assert '<a href="/files/SYM-1/abc123-clip%2Emp4">the clip</a>' in rendered


def test_raw_html_cannot_spell_a_video_player() -> None:
    rendered = render_markdown('<video src="/files/SYM-1/abc123-clip.mp4"></video>')

    assert "<video" not in rendered
    assert "&lt;video" in rendered


def test_sections_render_audio_players_too() -> None:
    rendered = render_markdown_sections(
        "# Listen\n\n[the take](/files/SYM-1/abc123-take.mp3)\n"
    )

    assert '<audio controls preload="metadata" src="/files/SYM-1/abc123-take.mp3">' in (
        rendered
    )


def test_bare_urls_with_a_scheme_become_links() -> None:
    rendered = render_markdown(
        "See https://example.com/a?b=1 or write to mailto:dev@example.com."
    )

    assert (
        '<a href="https://example.com/a?b=1">https://example.com/a?b=1</a>' in rendered
    )
    assert '<a href="mailto:dev@example.com">mailto:dev@example.com</a>' in rendered


def test_linkify_does_not_guess_links_without_a_scheme() -> None:
    # Fuzzy matching would turn a file name, a module path and a bare domain
    # into links, which mangles ordinary prose and points at the wrong place.
    # The protocol-neutral ``//`` and ``ftp:`` schemas are removed outright, so
    # only http:, https: and mailto: link.
    rendered = render_markdown(
        "README.md, setup.py, www.example.com and dev@example.com stay text, "
        "and so do //example.com/path and ftp://example.com/path."
    )

    assert "<a" not in rendered
    assert "README.md" in rendered
    assert "www.example.com" in rendered
    assert "//example.com/path" in rendered
    assert "ftp://example.com/path" in rendered


def test_bare_url_in_a_code_span_stays_text() -> None:
    rendered = render_markdown("Run `curl https://example.com` first.")

    assert "<a" not in rendered
    assert "<code>curl https://example.com</code>" in rendered


def test_code_blocks_get_a_copy_control() -> None:
    rendered = render_markdown("```python\nx = 1 < 2\n```\n\n    indented <b>\n")

    assert rendered.count('<div class="code">') == 2
    assert rendered.count("data-copy-code") == 2
    assert (
        '<div class="code"><button class="icon-btn code-copy" type="button"' in rendered
    )
    assert 'aria-label="Copy the code"' in rendered
    # markdown-it's own escaping and language class are kept by delegation.
    assert '<code class="language-python">x = 1 &lt; 2\n</code>' in rendered
    assert "<code>indented &lt;b&gt;\n</code>" in rendered
    # The button copies the block's own content, so the source must not be
    # duplicated into an attribute.
    assert "data-copy=" not in rendered


def test_code_copy_control_can_be_turned_off() -> None:
    rendered = render_markdown("```\nx\n```\n", copy_buttons=False)

    assert rendered == "<pre><code>x\n</code></pre>\n"


def test_sections_split_on_h1_and_are_closed_by_default() -> None:
    rendered = render_markdown_sections("# One\n\nfirst body\n\n# Two\n\nsecond body\n")

    assert rendered.startswith('<div class="secs">')
    assert rendered.count('<details class="sec">') == 2
    assert 'class="sec-t">One</span>' in rendered
    assert 'class="sec-t">Two</span>' in rendered
    assert '<div class="sec-b"><p>first body</p>\n</div>' in rendered
    assert " open" not in rendered


def test_sections_use_shallowest_heading_level() -> None:
    rendered = render_markdown_sections(
        "## Two\n\nbody\n\n### Three\n\ndeep body\n\n## Next\n\nmore\n"
    )

    assert rendered.count('<details class="sec">') == 2
    assert '<span class="sec-t">Two</span>' in rendered
    # The deeper heading stays an ordinary heading inside the section body.
    assert "<h3>Three</h3>" in rendered
    assert '<span class="sec-t">Three</span>' not in rendered


def test_text_before_first_heading_stays_visible() -> None:
    rendered = render_markdown_sections("intro paragraph\n\n# One\n\nbody\n")

    assert rendered.startswith('<p>intro paragraph</p>\n<div class="secs">')


def test_no_heading_renders_like_plain_markdown() -> None:
    text = "just **text**\n\n| a |\n|---|\n| 1 |\n"

    assert render_markdown_sections(text) == render_markdown(text)
    assert "<details" not in render_markdown_sections(text)


def test_heading_inside_code_block_is_not_a_section() -> None:
    fenced = "```\n# not a heading\n```\n"
    indented = "    # not a heading\n"

    assert "<details" not in render_markdown_sections(fenced)
    assert "<details" not in render_markdown_sections(indented)
    assert "# not a heading" in render_markdown_sections(fenced)


def test_heading_nested_in_blockquote_does_not_split() -> None:
    rendered = render_markdown_sections("> # Quoted\n\nbody\n")

    assert "<details" not in rendered
    assert "<blockquote>" in rendered


def test_section_title_is_escaped_text() -> None:
    rendered = render_markdown_sections("## A <b> & *B*\n\nbody\n")

    assert '<span class="sec-t">A &lt;b&gt; &amp; B</span>' in rendered
    assert "<b>" not in rendered


def test_word_count_ignores_markup_and_counts_code() -> None:
    rendered = render_markdown_sections(
        "## A\n\n**one** two `three`\n\n```\nfour five\n```\n\n## Empty\n\n"
    )

    assert '<span class="sec-n">5 words</span>' in rendered
    assert '<span class="sec-n">0 words</span>' in rendered


def test_section_preview_is_escaped_plain_text() -> None:
    rendered = render_markdown_sections(
        "# A\n\n<script>alert(1)</script> and [click](javascript:alert(1)) "
        "with **bold** `code`.\n"
    )

    # The preview is the paragraph's visible text with its markup dropped, and
    # it is escaped: raw HTML stays off in the summary too, and a rejected link
    # keeps its literal source rather than becoming a link.
    assert (
        '<span class="sec-p">&lt;script&gt;alert(1)&lt;/script&gt; and '
        "[click](javascript:alert(1)) with bold code.</span>" in rendered
    )
    assert "<script" not in rendered
    assert "href" not in rendered


def test_section_preview_uses_an_image_alt_as_the_reader_sees_it() -> None:
    rendered = render_markdown_sections(
        "# A\n\n![**the spinner**](spinner.png) then text.\n"
    )

    assert '<span class="sec-p">the spinner then text.</span>' in rendered


@pytest.mark.parametrize(
    "body",
    [
        "| a |\n|---|\n| 1 |\n",
        "```\ncode\n```\n",
        "- one\n- two\n",
        "> quoted\n",
        "> [!QUESTION] Which?\n> - yes\n",
        "### Deeper\n\ntext\n",
    ],
)
def test_section_preview_is_absent_when_body_starts_with_another_block(
    body: str,
) -> None:
    rendered = render_markdown_sections("# A\n\n" + body)

    assert 'class="sec-p"' not in rendered


def test_table_inside_a_section_is_wrapped() -> None:
    rendered = render_markdown_sections("# A\n\n| a |\n|---|\n| 1 |\n")

    assert '<div class="scroll-x"><table>' in rendered
    assert "</table></div>" in rendered


def test_markdown_to_text_drops_markup_and_keeps_visible_text() -> None:
    text = markdown_to_text(
        "**Symphony**: Restarted with `code` and a [link](https://example.com)."
    )

    assert text == "Symphony: Restarted with code and a link."


def test_question_callout_renders_a_choose_one_card() -> None:
    rendered = render_markdown_sections(
        "# Storage\n\n"
        "> [!QUESTION] Which storage should the cache use?\n"
        "> - **Redis**: survives a restart.\n"
        "> - **In-memory**: no dependency.\n"
    )

    # A section holding a question opens so the question is not hidden, and the
    # card's own words count towards the section total.
    assert '<details class="sec" open>' in rendered
    assert '<span class="sec-n">13 words</span>' in rendered
    assert (
        '<div class="qcard" data-kind="choose-one" data-question-index="0">' in rendered
    )
    assert 'data-text="Which storage should the cache use?"' in rendered
    # The plain form is the whole option, so a pick and an edit carry the
    # detail too, not only the bold label.
    assert 'data-text="Redis: survives a restart."' in rendered
    assert '<span class="qcard-l">Redis</span>' in rendered
    assert '<span class="qcard-d">: survives a restart.</span>' in rendered
    assert 'data-text="In-memory: no dependency."' in rendered


def test_question_card_option_with_an_audio_link_stays_a_card() -> None:
    source = (
        "> [!QUESTION] Which take?\n"
        "> - [the first take](/files/SYM-1/abc123-first.mp3)\n"
        "> - **Second**: the retake.\n"
    )

    rendered = render_markdown_sections(source)

    # Replacing the link with a player would remove the label from the plain
    # text extraction, so the option would stop looking like an option and the
    # whole callout would fall back to a quote.  Rendering at the end keeps the
    # card, its data-text and the API's parsed question exactly as before.
    assert 'data-kind="choose-one"' in rendered
    assert 'data-text="the first take"' in rendered
    assert "<audio" not in rendered
    question = parse_questions(source)[0]
    assert question.options[0].label == "the first take"


def test_question_callout_renders_a_choose_many_card() -> None:
    rendered = render_markdown_sections(
        "> [!QUESTION] Which should I keep?\n"
        "> - [ ] **The retry loop**: it hides real failures.\n"
        "> - [ ] **The cron shim**: it duplicates the scheduler.\n"
    )

    assert 'data-kind="choose-many"' in rendered
    assert 'data-text="The retry loop: it hides real failures."' in rendered
    assert 'data-text="The cron shim: it duplicates the scheduler."' in rendered
    assert "[ ]" not in rendered


def test_question_card_option_with_a_url_keeps_its_visible_text() -> None:
    source = (
        "> [!QUESTION] Which host?\n"
        "> - https://one.example/path\n"
        "> - **Two**: https://two.example\n"
    )

    rendered = render_markdown_sections(source)

    assert '<a href="https://one.example/path">https://one.example/path</a>' in rendered
    # The answer a pick sends is the URL itself, not the link markup.
    assert 'data-text="https://one.example/path"' in rendered
    assert 'data-text="Two: https://two.example"' in rendered

    question = parse_questions(source)[0]
    assert question.options[0].label == "https://one.example/path"
    assert question.options[1].label == "Two"
    assert question.options[1].detail == "https://two.example"


def test_question_card_marks_recommended_options() -> None:
    rendered = render_markdown_sections(
        "> [!QUESTION] Which one?\n"
        "> - **Redis (recommended)**: survives.\n"
        "> - **In-memory** (Recommended): no dependency.\n"
        "> - On disk (RECOMMENDED)\n"
    )

    assert rendered.count("data-recommended") == 3
    assert rendered.count('<span class="qcard-rec">recommended</span>') == 3
    assert 'data-text="Redis: survives."' in rendered
    assert 'data-text="In-memory: no dependency."' in rendered
    assert 'data-text="On disk"' in rendered
    assert "(recommended)" not in rendered.lower()

    many = render_markdown_sections(
        "> [!QUESTION] Which ones?\n"
        "> - [ ] **Lint (recommended)**: slow.\n"
        "> - [ ] **Tests (recommended)**: everything.\n"
        "> - [ ] Types\n"
    )
    assert 'data-kind="choose-many"' in many
    assert many.count("data-recommended") == 2
    assert many.count('<span class="qcard-rec">recommended</span>') == 2

    # A code span holding the same words is literal text, not a marker.
    literal = render_markdown_sections(
        "> [!QUESTION] Which one?\n> - `(recommended)` Redis\n"
    )
    assert "data-recommended" not in literal
    assert "<code>(recommended)</code>" in literal
    assert 'data-text="(recommended) Redis"' in literal

    # An empty bold span left by the marker is skipped and the normal
    # leading-bold split runs again on what remains.
    leading = render_markdown_sections(
        "> [!QUESTION] Which one?\n> - **(recommended)** **Redis**: fast\n"
    )
    assert 'data-text="Redis: fast"' in leading
    assert '<span class="qcard-l">Redis</span>' in leading
    assert '<span class="qcard-d">: fast</span>' in leading

    # The gap at the cut is normalised across inline token boundaries.
    cross = render_markdown_sections(
        "> [!QUESTION] Which one?\n"
        "> - Use (recommended) *Redis*\n"
        "> - Use *Redis* (recommended) for sessions\n"
    )
    assert 'data-text="Use Redis"' in cross
    assert 'data-text="Use Redis for sessions"' in cross
    assert '<span class="qcard-l">Use <em>Redis</em></span>' in cross
    assert '<span class="qcard-l">Use <em>Redis</em> for sessions</span>' in cross

    # A code span is visible text, so the trim must not cross it and eat the
    # space before it.
    code = render_markdown_sections(
        "> [!QUESTION] Commit?\n"
        "> - Yes, as `docs: Fix it` (recommended)\n"
        "> - (recommended) `rm` now\n"
    )
    assert 'data-text="Yes, as docs: Fix it"' in code
    assert '<span class="qcard-l">Yes, as <code>docs: Fix it</code></span>' in code
    assert 'data-text="rm now"' in code

    # Removing the marker must not leave a space before punctuation.
    spaced = render_markdown_sections(
        "> [!QUESTION] Which one?\n> - **Redis** (recommended) : slow\n"
    )
    assert 'data-text="Redis: slow"' in spaced
    assert '<span class="qcard-d">: slow</span>' in spaced
    assert " : slow" not in spaced

    # Removing the marker must not leave an empty option behind.
    empty = render_markdown_sections("> [!QUESTION] Which one?\n> - (recommended)\n")
    assert "qcard" not in empty
    assert "<blockquote>" in empty


def test_question_card_recommended_marker_inside_a_url_stays_literal() -> None:
    source = (
        "> [!QUESTION] Which route?\n"
        "> - https://example.com/(recommended)/route\n"
        "> - https://example.com/(recommended)/other (recommended)\n"
    )

    rendered = render_markdown_sections(source)

    # The marker in a URL is part of the address: it neither tags the
    # option as recommended nor disappears from its text.
    assert rendered.count("data-recommended") == 1
    assert 'data-text="https://example.com/(recommended)/route"' in rendered
    assert (
        '<a href="https://example.com/(recommended)/route">'
        "https://example.com/(recommended)/route</a>" in rendered
    )
    assert 'data-text="https://example.com/(recommended)/other"' in rendered

    first, second = parse_questions(source)[0].options
    assert first.recommended is False
    assert first.label == "https://example.com/(recommended)/route"
    assert second.recommended is True
    assert second.label == "https://example.com/(recommended)/other"


def test_question_callout_renders_a_free_text_card() -> None:
    rendered = render_markdown_sections(
        "> [!QUESTION]\n> What should the new service be called?\n"
    )

    assert 'data-kind="free-text"' in rendered
    assert 'data-text="What should the new service be called?"' in rendered
    assert "qcard-opts" not in rendered


def test_question_list_is_absent_for_one_group() -> None:
    rendered = render_markdown_sections(
        "> [!QUESTION] First?\n> - a\n\n> [!QUESTION] Second?\n> - b\n",
        "reply-7",
    )

    # The two cards are adjacent tokens, so they are one group and the tabs
    # address them together. A list would only repeat the questions.
    assert 'class="qlist"' not in rendered
    assert 'id="reply-7-q0"' in rendered
    assert 'id="reply-7-q1"' in rendered


def test_question_list_appears_when_prose_splits_groups() -> None:
    rendered = render_markdown_sections(
        "> [!QUESTION] First?\n> - a\n\nBetween.\n\n> [!QUESTION] Second?\n> - b\n",
        "reply-7",
    )

    assert '<nav class="qlist" aria-label="Questions">' in rendered
    assert '<li data-question-index="0"><a href="#reply-7-q0">' in rendered
    assert '<li data-question-index="1"><a href="#reply-7-q1">' in rendered
    assert rendered.index('class="qlist"') > rendered.index('class="qcard"')
    assert rendered.endswith("</nav>")


def test_question_list_appears_when_a_heading_splits_groups() -> None:
    rendered = render_markdown_sections(
        "# One\n\n> [!QUESTION] First?\n> - a\n\n"
        "# Two\n\n> [!QUESTION] Second?\n> - b\n",
        "reply-7",
    )

    assert 'class="qlist"' in rendered
    assert '<a href="#reply-7-q0">' in rendered
    assert '<a href="#reply-7-q1">' in rendered
    # The list follows the closing section wrapper, not just the last card.
    assert rendered.index('class="qlist"') > rendered.rindex("</div>")


def test_question_list_items_escape_question_text() -> None:
    rendered = render_markdown_sections(
        "> [!QUESTION] A <b> & [link](https://example.com)?\n> - a\n\n"
        "Between.\n\n"
        "> [!QUESTION] Second?\n> - b\n",
        "reply-7",
    )

    assert '<span class="qlist-t">A &lt;b&gt; &amp; link?</span>' in rendered


def test_question_list_uses_an_image_alt_as_the_reader_sees_it() -> None:
    rendered = render_markdown_sections(
        "> [!QUESTION] Replace ![**the spinner**](spinner.png) now?\n> - a\n\n"
        "Between.\n\n"
        "> [!QUESTION] Second?\n> - b\n",
        "reply-7",
    )

    assert '<span class="qlist-t">Replace the spinner now?</span>' in rendered


def test_malformed_question_callout_renders_as_a_quote() -> None:
    rendered = render_markdown_sections("> [!QUESTION]\n> - yes\n")

    assert "qcard" not in rendered
    assert "<blockquote>" in rendered
    assert "[!QUESTION]" in rendered


def test_mixed_plain_and_checkbox_options_make_a_choose_many_card() -> None:
    text = "> [!QUESTION] Which?\n> - only this (recommended)\n> - [ ] add-on\n"

    assert parse_questions(text) == [
        Question(
            kind="choose-many",
            question="Which?",
            options=(
                QuestionOption(label="only this", detail="", recommended=True),
                QuestionOption(label="add-on", detail=""),
            ),
        )
    ]
    assert 'data-kind="choose-many"' in render_markdown_sections(text)


def test_question_card_checkbox_is_literal_text_only() -> None:
    rendered = render_markdown_sections(
        "> [!QUESTION] Which?\n> - `[ ]` Alpha\n> - `[ ]` Bravo\n"
    )

    assert 'data-kind="choose-one"' in rendered
    assert "<code>[ ]</code>" in rendered
    assert 'data-text="\\[ ] Alpha"' in rendered


def test_question_card_plain_text_is_inert_markdown() -> None:
    hostile = [
        "[x]: /other",
        "[click](https://example.com)",
        "<https://example.com>",
        "```python",
        "# Heading",
        "## Heading",
        "- item",
        "+ item",
        "> quote",
        "=== setext",
        "~~~ fence",
        "1. first",
        "2) second",
        "&amp; and <b>",
        "C:\\temp\\x",
        "_production_",
        "__init__",
        "___",
    ]
    for text in hostile:
        rendered = render_markdown_sections(
            f"> [!QUESTION] {_code_span(text)}\n> - {_code_span(text)}\n"
        )
        forms = [
            html.unescape(value)
            for value in re.findall(r'data-text="([^"]*)"', rendered)
        ]
        assert len(forms) == 2
        question_form, option_form = forms

        # The next stage quotes the question and puts the option in a list in
        # one comment, so all three placements must stay literal text.
        comment = f"> {question_form}\n\n{question_form}\n\n- {option_form}\n"
        as_html = render_markdown(comment)
        # A scheme-carrying URL in the copied form is linkified, which leaves
        # the visible text alone.  Any other anchor means the escaping failed
        # to neutralise a construct.
        without_urls = as_html.replace(
            '<a href="https://example.com">https://example.com</a>', ""
        )
        assert "<a " not in without_urls
        assert "<h" not in as_html
        assert "<pre" not in as_html
        assert "<ol" not in as_html
        assert "<em>" not in as_html
        assert "<strong>" not in as_html
        assert "<hr" not in as_html
        assert as_html.count("<blockquote>") == 1
        assert as_html.count("<ul>") == 1
        assert as_html.count("<li>") == 1

        expected = " ".join(text.split()).replace("*", "\u2217")
        assert markdown_to_text(f"> {question_form}") == expected
        assert markdown_to_text(question_form) == expected
        assert markdown_to_text(f"- {option_form}") == expected

    # A linkified URL is copied verbatim rather than escaped: a backslash
    # before its ``&`` would change the destination the copied comment links
    # to, while the visible text stayed the same.
    url = "https://example.com/?a=1&b=2"
    card = render_markdown_sections(f"> [!QUESTION] Which host?\n> - {url}\n")
    forms = [html.unescape(value) for value in re.findall(r'data-text="([^"]*)"', card)]
    assert forms[1] == url
    copied = html.unescape(render_markdown(f"- {forms[1]}\n"))
    assert f'<a href="{url}">{url}</a>' in copied
    assert markdown_to_text(f"- {forms[1]}") == url

    ordinary = render_markdown_sections("> [!QUESTION] In-memory and max_retries\n")
    assert 'data-text="In-memory and max_retries"' in ordinary


def test_question_card_plain_text_neutralises_the_bot_marker() -> None:
    rendered = render_markdown_sections(
        "> [!QUESTION] Is `*Symphony · final*` real?\n"
        "> - **\\*Symphony · final\\***: no, that is the footer.\n"
    )
    plain_forms = re.findall(r'data-text="([^"]*)"', rendered)

    assert len(plain_forms) == 2
    assert "\u2217" in plain_forms[0]
    assert "\u2217" in plain_forms[1]
    assert not any(is_bot_comment(value) for value in plain_forms)


def test_parse_questions_returns_a_choose_one_card() -> None:
    questions = parse_questions(
        "> [!QUESTION] Which storage should the cache use?\n"
        "> - **Redis (recommended)**: survives a restart.\n"
        "> - In-memory\n"
    )

    assert questions == [
        Question(
            kind="choose-one",
            question="Which storage should the cache use?",
            options=(
                QuestionOption(
                    label="Redis",
                    detail="survives a restart.",
                    recommended=True,
                ),
                QuestionOption(label="In-memory", detail=""),
            ),
        )
    ]


def test_parse_questions_returns_a_choose_many_card() -> None:
    questions = parse_questions(
        "> [!QUESTION] Which should I keep?\n"
        "> - [ ] **The retry loop**: it hides real failures.\n"
        "> - [ ] The cron shim\n"
    )

    assert questions == [
        Question(
            kind="choose-many",
            question="Which should I keep?",
            options=(
                QuestionOption(
                    label="The retry loop", detail="it hides real failures."
                ),
                QuestionOption(label="The cron shim", detail=""),
            ),
        )
    ]


def test_parse_questions_returns_a_free_text_card() -> None:
    questions = parse_questions(
        "> [!QUESTION]\n> What should the\n> new service be called?\n"
    )

    assert questions == [
        Question(
            kind="free-text",
            question="What should the new service be called?",
            options=(),
        )
    ]


def test_parse_questions_ignores_malformed_callouts() -> None:
    assert parse_questions("> [!QUESTION]\n> - yes\n") == []
    assert parse_questions("> [!NOTE] not a question\n") == []
    assert parse_questions("- > [!QUESTION] nested\n  > - a\n") == []


def test_parse_questions_uses_an_image_alt_as_the_reader_sees_it() -> None:
    text = "> [!QUESTION] Replace ![**the spinner**](spinner.png) with what?\n"

    questions = parse_questions(text)

    assert [question.question for question in questions] == [
        "Replace the spinner with what?"
    ]
    # The page's data-text form is the literal Markdown a browser copies into a
    # human comment, so it deliberately keeps the image description's markup.
    assert 'data-text="Replace ∗∗the spinner∗∗ with what?"' in (
        render_markdown_sections(text)
    )


def test_parse_questions_and_the_page_agree_about_what_is_a_question() -> None:
    text = (
        "> [!QUESTION] first?\n"
        "> - a\n"
        "\n"
        "> [!NOTE] not one\n"
        "\n"
        "> [!QUESTION] mixed?\n"
        "> - [ ] a\n"
        "> - b\n"
        "\n"
        "> [!QUESTION]\n"
        "> - empty question\n"
        "\n"
        "- > [!QUESTION] nested?\n"
        "\n"
        "> [!QUESTION] second?\n"
    )
    questions = parse_questions(text)

    assert [question.question for question in questions] == [
        "first?",
        "mixed?",
        "second?",
    ]
    assert render_markdown_sections(text).count('<div class="qcard"') == len(questions)
