"""The two stored summaries of an agent reply: the one-line summary shown on
screen and the spoken summary, which is the listening script of ``speech.py``.

The feature is optional: ``cli.py`` builds the tracker's hook with
:func:`agent_reply_hook` only when ``webui.anthropic_api_key`` is set, and
passes it to ``LocalTracker``.  The trigger is ``LocalTracker.post_comment``,
which calls the hook for agent-reply kinds only (``tracker.is_agent_kind``).
The hook starts one daemon thread per summary and returns immediately, so
posting a reply never waits for the API and one summary failing does not cost
the other.  A failed background request is not retried and stores nothing.

The results go to ``LocalComment.summary`` and ``LocalComment.spoken_summary``.
``updated_at`` is never touched, so a summary landing cannot reorder the home
list.  ``webui/views.py`` shows the one-line summary under the title of a Needs
Input row that is not failed, and only for the ticket's latest agent reply; the
ticket page uses it as the reply's outline label.  Every reader of the spoken
summary goes through :func:`get_or_generate_spoken_summary`, so that the
background request and an on-demand one never both pay for a comment.

The HTTP request itself lives in ``symphony_linear/anthropic.py``, shared with
automatic titles: the request shape, timeout and model id are the same, and the
key comes from ``config.yaml``, which the sandbox masks.  The key is never
logged and is only placed in the request headers.
"""

from __future__ import annotations

import logging
import threading

import httpx

from symphony_linear.anthropic import clean_line, complete
from symphony_linear.config import _WebUIConfig
from symphony_linear.local_tracker import (
    AgentReplyCallback,
    LocalComment,
    LocalTicketStore,
)
from symphony_linear.tracker import is_agent_kind
from symphony_linear.webui.speech import script_for_reply
from symphony_linear.webui.ticket import strip_footer

logger = logging.getLogger(__name__)

#: The home page shows the summary under a Needs Input row's title.  The prompt
#: is fixed rather than configurable (unlike model labels): the row has room for
#: a short paragraph, and a per-workspace prompt would make the pages of two
#: workspaces describe the same reply differently.
#:
#: The prompt casts the model as the reply's author, as the read-aloud prompt
#: in ``speech.py`` does.  A third-person prompt made the model write "The
#: agent did X; the agent needs Y", which spends the row's short space on
#: "the agent".  Only a first-person rule at the end was not enough for the
#: read-aloud script, so the whole prompt is written as "you".
_PROMPT = (
    "Below is a reply you wrote to the person who asked you for the work. "
    'Summarise it for them in the first person, as the reply does ("I '
    'changed", "I need"). Never say "the agent" and never refer to '
    "yourself in the third person. Be terse. Reply with the summary only: "
    "one line, about 120 characters, saying what you did and what you need "
    "from them next, no surrounding quotes, no trailing period and no "
    "preamble.\n\n"
    "Reply:\n{reply}"
)

#: The prompt asks for about 120 characters, but the model treats that as
#: approximate, and an earlier cap near the target cut ordinary summaries
#: mid-sentence.  So everything the model returns is shown, up to a hard cap
#: of 500 characters that only stops a runaway reply.  500 characters is
#: about 125 tokens; the token limit sits above that so the API never cuts a
#: reply before the character cap does.
_MAX_TOKENS = 256
_MAX_SUMMARY_CHARS = 500

#: The reply is sent whole unless it is enormous.  Agent replies can include
#: attachment references and long tool output; a summary prompt that large
#: would only cost tokens.
_MAX_REPLY_CHARS = 20_000


def _prompt(reply: str) -> str:
    """Wrap the agent's reply in the fixed summary prompt, capped to a sane size."""
    text = reply.strip()
    if len(text) > _MAX_REPLY_CHARS:
        text = text[:_MAX_REPLY_CHARS]
    return _PROMPT.format(reply=text)


def summarise_reply(
    reply: str,
    *,
    api_key: str,
    base_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> str | None:
    """Ask the Messages API for a one-line summary of *reply*.

    Returns ``None`` on any failure or an unusable reply, exactly like an
    automatic title.  *transport* exists for tests, which pass
    ``httpx.MockTransport`` so no request leaves the process.
    """
    text = complete(
        _prompt(reply),
        api_key=api_key,
        max_tokens=_MAX_TOKENS,
        base_url=base_url,
        transport=transport,
    )
    if text is None:
        return None

    # clean_line keeps only the first line, which suits titles.  A summary the
    # model splits over several lines is shown whole instead, joined into one.
    summary = clean_line(" ".join(text.splitlines()), max_chars=_MAX_SUMMARY_CHARS)
    if not summary:
        logger.warning("Reply summary response was empty")
        return None
    return summary


def get_or_generate_spoken_summary(
    store: LocalTicketStore,
    ticket_id: str,
    comment_id: str,
    *,
    api_key: str,
    base_url: str | None = None,
) -> str | None:
    """Return the stored spoken summary of an agent reply, writing it if missing.

    Blocks for the API request, or for the one already in flight for this
    comment.  Returns ``None`` when the comment is gone, is not an agent reply
    with text, or the request failed.
    """

    def generate(comment: LocalComment) -> str | None:
        if not is_agent_kind(comment.kind):
            return None
        text = strip_footer(comment.body).strip()
        if not text:
            return None
        return script_for_reply(text, api_key=api_key, base_url=base_url)

    return store.get_or_generate_spoken_summary(ticket_id, comment_id, generate)


def agent_reply_hook(webui: _WebUIConfig) -> AgentReplyCallback | None:
    """Return the tracker's reply-summary hook, or ``None`` without a key."""
    api_key = (webui.anthropic_api_key or "").strip()
    if not api_key:
        return None
    base_url = webui.anthropic_base_url

    def on_agent_reply(
        store: LocalTicketStore, ticket_id: str, comment_id: str, reply: str
    ) -> None:
        thread = threading.Thread(
            target=_summarise_and_store,
            args=(store, ticket_id, comment_id, reply, api_key, base_url),
            name=f"webui-summary-{ticket_id}",
            daemon=True,
        )
        thread.start()
        threading.Thread(
            target=_store_spoken_summary,
            args=(store, ticket_id, comment_id, api_key, base_url),
            name=f"webui-spoken-summary-{ticket_id}",
            daemon=True,
        ).start()

    return on_agent_reply


def _summarise_and_store(
    store: LocalTicketStore,
    ticket_id: str,
    comment_id: str,
    reply: str,
    api_key: str,
    base_url: str | None,
) -> None:
    """The daemon thread body.  A failure changes nothing and is not retried."""
    try:
        summary = summarise_reply(reply, api_key=api_key, base_url=base_url)
        if summary is not None:
            store.set_comment_summary(ticket_id, comment_id, summary)
    except Exception:
        # A failed store write (a full disk, an unwritable workspace) or a bug
        # here must not surface only as an unhandled thread traceback: one
        # WARNING with the ticket id is the whole diagnostic.  Nothing is
        # retried and nothing is changed.
        logger.warning("Reply summary for %s failed unexpectedly", ticket_id)


def _store_spoken_summary(
    store: LocalTicketStore,
    ticket_id: str,
    comment_id: str,
    api_key: str,
    base_url: str | None,
) -> None:
    """The second daemon thread body, with the same failure rule as the first."""
    try:
        get_or_generate_spoken_summary(
            store, ticket_id, comment_id, api_key=api_key, base_url=base_url
        )
    except Exception:
        logger.warning("Spoken summary for %s failed unexpectedly", ticket_id)
