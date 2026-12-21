"""Sentry issue alert webhooks create built-in tracker tickets.

The endpoint lives at ``POST /hooks/sentry`` and is registered only when
``webui.sentry`` is configured.  Its only credential is the
``Sentry-Hook-Signature`` HMAC-SHA256 header, because a Sentry internal
integration cannot send custom headers, so the server exempts this one path
and method from Basic auth and the same-origin check and the view verifies the
signature itself before parsing any body.

Sentry's sample verification code signs a re-serialised JSON body.  We
deliberately verify the raw request bytes instead, which is what an HMAC of a
payload should cover; this is to be confirmed against the first real delivery.

A ticket created with ``start: true`` runs the coding agent on attacker-chosen
error text, so the configuration defaults to a Draft (``start: false``).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from typing import Any
from urllib.parse import quote

from symphony_linear.config import normalise_sentry_project_id
from symphony_linear.webui import editor
from symphony_linear.webui.agent_api import json_response
from symphony_linear.webui.http_types import Request, Response

logger = logging.getLogger(__name__)

#: The one path the server lets through without Basic auth and without the
#: same-origin check: a POST whose parsed, still percent-encoded request path
#: equals this value.
SENTRY_HOOK_PATH = "/hooks/sentry"

#: How many innermost stack frames one exception value contributes to the
#: description.  Sentry orders frames oldest first, so these are the last ones.
MAX_TRACE_FRAMES = 30

#: How many exception values are rendered.  Sentry orders chained exceptions
#: oldest first, so these are the last few and the last one is the one raised.
MAX_EXCEPTION_VALUES = 5

#: Per-value and per-line caps that bound the stored description by
#: construction, whatever the payload contains.
MAX_TITLE_CHARS = 200
MAX_METADATA_CHARS = 300
MAX_FILENAME_CHARS = 180
MAX_FUNCTION_CHARS = 80
MAX_LINE_NUMBER_CHARS = 20
MAX_CONTEXT_CHARS = 300
MAX_URL_CHARS = 500

_BACKTICK_RUN = re.compile(r"`+")

#: Punctuation that could start an inline Markdown construct in untrusted
#: payload text, including the colon that lets linkify turn a URL in the text
#: into a link.  Block markers cannot fire because values are collapsed to one
#: line and prefixed, so punctuation that only matters at a line start (such as
#: ``.`` or ``-``) is left alone and the metadata stays readable.
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_{}\[\]()<>|~:])")


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _single_line(value: str) -> str:
    """Collapse *value* to one line of single-spaced text."""
    return " ".join(value.split())


def _cap(text: str, limit: int) -> str:
    """Cut *text* to at most *limit* characters, marking the cut with an ellipsis.

    A cut that lands in the middle of a backslash escape drops the trailing
    backslash, so an escaped Markdown value never ends with a dangling escape.
    """
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    if (len(cut) - len(cut.rstrip("\\"))) % 2 == 1:
        cut = cut[:-1]
    return f"{cut}…"


def _inline_text(value: str) -> str:
    """Collapse *value* to one line, escape its Markdown and cap it."""
    escaped = _MARKDOWN_SPECIAL.sub(r"\\\1", _single_line(value))
    return _cap(escaped, MAX_METADATA_CHARS)


def _safe_url(value: str) -> str | None:
    """Return an http(s) URL safe to put in a Markdown link destination."""
    stripped = value.strip()
    if not stripped.startswith(("http://", "https://")):
        return None
    # Parentheses, whitespace and the characters that could close the
    # destination or start another construct are percent-encoded, so payload
    # text after the link stays text.
    return quote(stripped, safe=":/?#@!$&'*+,;=%-._~[]")


def _fenced_code_block(content: str) -> str:
    """Wrap *content* in a backtick fence longer than any run it contains."""
    longest = max((len(run) for run in _BACKTICK_RUN.findall(content)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{content}\n{fence}"


def _verify_signature(request: Request, client_secret: str) -> bool:
    supplied = request.headers.get("sentry-hook-signature")
    if not supplied:
        return False
    expected = hmac.new(
        client_secret.encode("utf-8"), request.body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected.encode("ascii"), supplied.encode("utf-8"))


def _parse_payload(body: bytes) -> dict[str, Any] | None:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None


def _event_title(event: dict[str, Any]) -> str:
    title = _text(event.get("title")).strip()
    if title:
        return _cap(_single_line(title), MAX_TITLE_CHARS)
    metadata = event.get("metadata")
    if not isinstance(metadata, dict):
        return ""
    metadata_type = _text(metadata.get("type")).strip()
    metadata_value = _text(metadata.get("value")).strip()
    if metadata_type and metadata_value:
        raw = f"{metadata_type}: {metadata_value}"
    else:
        raw = metadata_type or metadata_value
    return _cap(_single_line(raw), MAX_TITLE_CHARS) if raw else ""


def _field_or_tag(event: dict[str, Any], name: str) -> str:
    field = _text(event.get(name)).strip()
    if field:
        return field
    tags = event.get("tags")
    if not isinstance(tags, list):
        return ""
    for tag in tags:
        if (
            isinstance(tag, list)
            and len(tag) == 2
            and tag[0] == name
            and isinstance(tag[1], str)
        ):
            return tag[1].strip()
    return ""


def _exception_values(event: dict[str, Any]) -> list[dict[str, Any]]:
    exception = event.get("exception")
    if not isinstance(exception, dict):
        return []
    values = exception.get("values")
    if not isinstance(values, list):
        return []
    return [value for value in values if isinstance(value, dict)]


def _frames(exception: dict[str, Any]) -> list[dict[str, Any]]:
    stacktrace = exception.get("stacktrace")
    if not isinstance(stacktrace, dict):
        return []
    frames = stacktrace.get("frames")
    if not isinstance(frames, list):
        return []
    return [frame for frame in frames if isinstance(frame, dict)]


def _format_frames(frames: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for frame in frames[-MAX_TRACE_FRAMES:]:
        filename = _cap(
            _single_line(
                _text(frame.get("filename")) or _text(frame.get("abs_path")) or "?"
            ),
            MAX_FILENAME_CHARS,
        )
        lineno = frame.get("lineno")
        line_number = _cap(
            str(lineno)
            if isinstance(lineno, int) and not isinstance(lineno, bool)
            else "?",
            MAX_LINE_NUMBER_CHARS,
        )
        function = _cap(
            _single_line(_text(frame.get("function")) or "?"),
            MAX_FUNCTION_CHARS,
        )
        marker = " [in_app]" if frame.get("in_app") is True else ""
        lines.append(f"{filename}:{line_number} in {function}{marker}")
        context = _text(frame.get("context_line"))
        if context:
            lines.append(f"    {_cap(context, MAX_CONTEXT_CHARS)}")
    return lines


def _describe_event(data: dict[str, Any], event: dict[str, Any]) -> str:
    lines: list[str] = []
    web_url = _safe_url(_text(event.get("web_url")))
    if web_url is not None and len(web_url) > MAX_URL_CHARS:
        web_url = None
    if web_url is not None:
        lines.append(f"[Open in Sentry]({web_url})")
        lines.append("")

    details = [
        ("Rule", _text(data.get("triggered_rule")).strip()),
        ("Level", _text(event.get("level")).strip()),
        ("Culprit", _text(event.get("culprit")).strip()),
        ("Environment", _field_or_tag(event, "environment")),
        ("Release", _field_or_tag(event, "release")),
    ]
    detail_lines = [
        f"- **{label}:** {_inline_text(value)}" for label, value in details if value
    ]
    if detail_lines:
        lines.extend(detail_lines)
        lines.append("")

    exceptions = _exception_values(event)[-MAX_EXCEPTION_VALUES:]
    if exceptions:
        lines.append("**Exceptions:**")
        for exception in exceptions:
            exception_type = _text(exception.get("type")).strip() or "Exception"
            exception_value = _text(exception.get("value")).strip()
            entry = f"- **{_inline_text(exception_type)}:**"
            if exception_value:
                entry = f"{entry} {_inline_text(exception_value)}"
            lines.append(entry)
        lines.append("")

    frame_lines: list[str] = []
    for exception in exceptions:
        frame_lines.extend(_format_frames(_frames(exception)))
    if frame_lines:
        lines.append("**Trace:**")
        lines.append(_fenced_code_block("\n".join(frame_lines)))

    return "\n".join(lines)


def sentry_hook(request: Request) -> Response:
    """Create a ticket for a verified Sentry issue alert webhook."""
    config = request.app.config
    assert config.webui is not None and config.webui.sentry is not None
    sentry = config.webui.sentry

    if not _verify_signature(request, sentry.client_secret):
        logger.warning("sentry: rejected a webhook with a missing or invalid signature")
        return json_response({"error": "Invalid signature."}, status=401)

    if request.headers.get("sentry-hook-resource") != "event_alert":
        return json_response({"status": "ignored"})

    payload = _parse_payload(request.body)
    if payload is None:
        return json_response({"error": "Malformed payload."}, status=400)
    data = payload.get("data")
    event = data.get("event") if isinstance(data, dict) else None
    if not isinstance(data, dict) or not isinstance(event, dict):
        return json_response({"error": "Malformed payload."}, status=400)

    project = normalise_sentry_project_id(event.get("project"))
    if project is None:
        return json_response({"error": "Malformed payload."}, status=400)
    repo = sentry.projects.get(project)
    if repo is None:
        logger.warning("sentry: ignoring event for unmapped project %r", project)
        return json_response({"status": "ignored"})

    try:
        title = _event_title(event)
        description = _describe_event(data, event)
        if not title or not description:
            return json_response({"error": "Malformed payload."}, status=400)
        # Rendering reaches quote() for the web URL, which raises on a lone
        # surrogate before this check would see the string; one catch covers
        # both a bad URL and a bad title or description.
        title.encode("utf-8")
        description.encode("utf-8")
    except UnicodeEncodeError:
        return json_response({"error": "Malformed payload."}, status=400)

    if sentry.start:
        ticket = editor.create_started_ticket(
            request,
            title=title,
            description=description,
            repo=repo,
            new_repo=(repo, ""),
        )
    else:
        ticket = request.app.store.create_draft(
            title=title,
            description=description,
            repo=repo,
        )
    logger.info(
        "sentry: created ticket %s in %s for project %s",
        ticket.id,
        ticket.state,
        project,
    )
    return json_response({"id": ticket.id, "state": ticket.state}, status=201)
