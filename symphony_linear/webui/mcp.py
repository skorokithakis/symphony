"""Model Context Protocol server at ``POST /api/v1/mcp``.

The transport is MCP's Streamable HTTP in its stateless, JSON-only form: each
JSON-RPC message is its own POST, a request is answered with one
``application/json`` body, and a notification is answered ``202`` with no body.
There is no SSE stream and no ``Mcp-Session-Id``: this server keeps no
per-client state for a session to carry, and SSE would need a second streaming
shape in a server that speaks HTTP/1.0 without chunked encoding.

This module holds no ticket or project rules.  It is a declarative table of
tools plus one generic dispatcher, and a tool row is only an HTTP method and a
path into the existing agent API (``webui/agent_api.py``).  A call becomes an
internal :class:`~symphony_linear.webui.http_types.Request` resolved through
the same route table the HTTP server uses, so the MCP surface cannot drift from
the API it wraps; the drift guard in ``tests/test_webui_mcp.py`` fails if a
row names a route that does not exist.  Argument validation is the views' job,
and their ``{"error": ..., "hint": ...}`` refusals become ``isError`` content
rather than JSON-RPC errors, because the call was well formed.

Authentication is not implemented here: ``/api/v1/mcp`` is inside the agent
namespace, so the server's dispatch choke point applies the bearer token, CORS,
the body cap and the security headers to it like every other ``/api/v1`` path,
and answers the namespace with ``404`` when no token is configured.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from symphony_linear import __version__
from symphony_linear.webui.agent_api import json_response
from symphony_linear.webui.http_types import (
    Request,
    Response,
    WebUIApp,
    resolve_route,
)

logger = logging.getLogger(__name__)

#: Revisions this server answers.  ``initialize`` echoes the client's version
#: when it is one of these and answers the newest otherwise, which is what the
#: spec asks of a server that does not know the client's revision.  The two
#: earlier revisions are deliberately absent: 2024-11-05 speaks HTTP+SSE
#: rather than Streamable HTTP, and 2025-03-26 allows JSON-RPC batches, and
#: this endpoint implements neither.  2026-07-28 is absent too, because it
#: replaced ``initialize`` with ``server/discover``.
PROTOCOL_VERSIONS = ("2025-06-18", "2025-11-25")
LATEST_PROTOCOL_VERSION = PROTOCOL_VERSIONS[-1]

_JSON = "application/json; charset=utf-8"

#: The tool table cannot carry the polling and state rules without becoming the
#: ticket rules this module must not hold, so a client is sent to the guide.
_INSTRUCTIONS = (
    "These tools are a typed wrapper over Symphony's HTTP agent API at "
    "/api/v1, and their results are that API's own JSON. Call get_guide first: "
    "it documents the endpoints, the ticket states, how to wait for an agent "
    "reply and the error shape. A result with isError set is the API refusing "
    "the call; read its error and hint rather than retrying blindly."
)

_PATH_PARAMETER = re.compile(r"{(\w+)}")

#: Methods whose arguments travel in a JSON body.  GET and DELETE put their
#: remaining arguments in the query string, which is how the API reads filters
#: and the project URL.
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})


@dataclass(frozen=True)
class Tool:
    """One MCP tool: its metadata plus the HTTP call it stands for."""

    name: str
    description: str
    method: str
    path: str
    input_schema: dict[str, Any]


class _Refused(Exception):
    """A call the MCP layer itself refuses with a JSON-RPC error code."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _props(**fields: str | dict[str, Any]) -> dict[str, Any]:
    """Build schema properties: a string is a description, a dict is a type."""
    return {
        name: {"type": "string", "description": field}
        if isinstance(field, str)
        else field
        for name, field in fields.items()
    }


def _tool(
    name: str,
    summary: str,
    method: str,
    path: str,
    properties: dict[str, Any] | None = None,
    required: tuple[str, ...] = (),
) -> Tool:
    """Build one row.  The description is derived so it always names the route."""
    schema: dict[str, Any] = {"type": "object", "properties": properties or {}}
    if required:
        schema["required"] = list(required)
    return Tool(name, f"Same as {method} {path}: {summary}.", method, path, schema)


_TICKET_ID = "The ticket id, such as SYM-7."
_COMMENT_ID = "The id of an agent reply comment."
_REPO_URL = "A clone URL or an owner/name shorthand."
_STORED_REPO_URL = (
    "The stored repo_url of a managed project, as list_projects reports it; "
    "an archived project's stored URL also works."
)
_MODEL_OR_NULL = {
    "type": ["string", "null"],
    "description": "A model alias from list_models; null means the agent default.",
}

#: The whole MCP surface, in the order tools/list returns it.  Each row names
#: the agent API route it calls, so a client can fall back to HTTP for what the
#: table does not expose (speech and dictation) and the drift guard has an
#: exact path to resolve.
_TOOLS: tuple[Tool, ...] = (
    _tool("get_guide", "the guide to the whole API; call it first", "GET", "/api/v1"),
    _tool(
        "list_tickets",
        "list summaries, newest update first",
        "GET",
        "/api/v1/tickets",
        _props(
            state="Only tickets in this workflow state.",
            unread="'true' or 'false': filter on the New badge.",
            updated_since="ISO-8601 timestamp; newer updates only.",
            q="Search words, matched case-insensitively.",
        ),
    ),
    _tool(
        "get_ticket",
        "one ticket with its description, agent status and comments",
        "GET",
        "/api/v1/tickets/{ticket_id}",
        _props(ticket_id=_TICKET_ID),
        ("ticket_id",),
    ),
    _tool(
        "create_ticket",
        "create a Draft (repo_url stays pending until Start), or start it "
        "when start is true, resolving repo_url to its managed project",
        "POST",
        "/api/v1/tickets",
        _props(
            description="What the agent should do; this becomes its prompt.",
            repo_url=_REPO_URL,
            no_project={
                "type": "boolean",
                "description": "True to create a projectless ticket with no repository or QA; cannot be combined with repo_url.",
            },
            title="A short title; always send one.",
            model=_MODEL_OR_NULL,
            start={"type": "boolean", "description": "Start it immediately."},
        ),
        ("description",),
    ),
    _tool(
        "edit_ticket",
        "change any of a Draft's fields; repo_url resolves to its managed "
        "project at Start",
        "PATCH",
        "/api/v1/tickets/{ticket_id}",
        _props(
            ticket_id=_TICKET_ID,
            title="The new title.",
            description="The new description; it cannot be empty.",
            repo_url={
                "type": ["string", "null"],
                "description": "The new project; null or '' clears it.",
            },
            no_project={
                "type": "boolean",
                "description": "True for No project, false for a repository; cannot be combined with repo_url.",
            },
            model=_MODEL_OR_NULL,
        ),
        ("ticket_id",),
    ),
    _tool(
        "start_ticket",
        "start a Draft after the same validation the page uses",
        "POST",
        "/api/v1/tickets/{ticket_id}/start",
        _props(ticket_id=_TICKET_ID),
        ("ticket_id",),
    ),
    _tool(
        "delete_ticket",
        "delete a Draft, its text and its files",
        "DELETE",
        "/api/v1/tickets/{ticket_id}",
        _props(ticket_id=_TICKET_ID),
        ("ticket_id",),
    ),
    _tool(
        "upload_file",
        "mint a one-time upload URL, then run the returned command in your "
        "shell, replacing <path> with the local path shell-quoted as one "
        "argument (--data-binary @'my spec.pdf'), so the bytes never pass "
        "through your context; the upload worked only if curl prints the file "
        "JSON (201), and anything else, such as a proxy login page, means no "
        "file was attached; only a Draft takes files, so create it without "
        "start, upload, then call start_ticket",
        "POST",
        "/api/v1/tickets/{ticket_id}/upload-urls",
        _props(
            ticket_id=_TICKET_ID,
            name="The original file name, such as spec.pdf.",
        ),
        ("ticket_id", "name"),
    ),
    _tool(
        "delete_file",
        "remove one description file from a Draft and delete its bytes",
        "DELETE",
        "/api/v1/tickets/{ticket_id}/files/{name}",
        _props(
            ticket_id=_TICKET_ID,
            name="The stored name, as the upload response or the ticket's files report it.",
        ),
        ("ticket_id", "name"),
    ),
    _tool(
        "act_on_ticket",
        "apply one state action, such as done or stop; qa is unavailable for projectless tickets",
        "POST",
        "/api/v1/tickets/{ticket_id}/actions",
        _props(
            ticket_id=_TICKET_ID,
            action="One entry of the ticket's allowed_actions.",
        ),
        ("ticket_id", "action"),
    ),
    _tool(
        "reply_to_ticket",
        "post a human reply, which resumes the agent",
        "POST",
        "/api/v1/tickets/{ticket_id}/comments",
        _props(
            ticket_id=_TICKET_ID,
            body="The reply text.",
            idempotency_key="A key you choose, so a retried reply is stored once.",
        ),
        ("ticket_id", "body"),
    ),
    _tool(
        "mark_ticket_seen",
        "advance the New badge past the comments you have read",
        "POST",
        "/api/v1/tickets/{ticket_id}/seen",
        _props(
            ticket_id=_TICKET_ID,
            comment_id="The newest comment id you have read.",
        ),
        ("ticket_id", "comment_id"),
    ),
    _tool(
        "get_spoken_summary",
        "return an agent reply's spoken summary, generating and storing it if missing",
        "POST",
        "/api/v1/tickets/{ticket_id}/comments/{comment_id}/spoken-summary",
        _props(ticket_id=_TICKET_ID, comment_id=_COMMENT_ID),
        ("ticket_id", "comment_id"),
    ),
    _tool(
        "list_projects", "list the active managed projects", "GET", "/api/v1/projects"
    ),
    _tool(
        "add_project",
        "add an active project, or restore an archived project with the same repo_url",
        "POST",
        "/api/v1/projects",
        _props(
            repo_url=_REPO_URL,
            name="A label; empty derives one from the repo URL.",
        ),
        ("repo_url",),
    ),
    _tool(
        "rename_project",
        "rename a managed project's label and/or change its repo_url, moving "
        "its secrets file; works for archived projects too",
        "PATCH",
        "/api/v1/projects",
        _props(
            repo_url=_STORED_REPO_URL,
            name="The new label; optional when new_repo_url is given.",
            new_repo_url={
                "type": ["string", "null"],
                "description": "The new repo URL; refused if it matches another project.",
            },
        ),
        ("repo_url",),
    ),
    _tool(
        "delete_project",
        "archive a project so its tickets keep working; adding its repo_url "
        "again restores it",
        "DELETE",
        "/api/v1/projects",
        _props(repo_url=_REPO_URL),
        ("repo_url",),
    ),
    _tool(
        "list_secrets",
        "list the secret names in a managed project's secrets file; values are never returned",
        "GET",
        "/api/v1/projects/secrets",
        _props(repo_url=_STORED_REPO_URL),
        ("repo_url",),
    ),
    _tool(
        "set_secret",
        "add or replace one secret in a managed project's secrets file; the value is never returned",
        "PUT",
        "/api/v1/projects/secrets",
        _props(
            repo_url=_STORED_REPO_URL,
            name="The secret name: letters, digits and underscores.",
            value="The one-line secret value.",
        ),
        ("repo_url", "name", "value"),
    ),
    _tool(
        "delete_secret",
        "remove one secret name from a managed project's secrets file",
        "DELETE",
        "/api/v1/projects/secrets",
        _props(
            repo_url=_STORED_REPO_URL,
            name="The secret name to remove.",
        ),
        ("repo_url", "name"),
    ),
    _tool("list_models", "list the configured model aliases", "GET", "/api/v1/models"),
)

_TOOLS_BY_NAME = {tool.name: tool for tool in _TOOLS}


def _result(request_id: Any, result: dict[str, Any]) -> Response:
    return json_response({"jsonrpc": "2.0", "id": request_id, "result": result})


def _error(request_id: Any, code: int, message: str, *, status: int = 200) -> Response:
    """Render a JSON-RPC error.

    A bad envelope (unparsable JSON, a batch, a missing method) also fails at
    the HTTP level and answers ``400``, which the transport asks for.  An error
    a well-formed request produced keeps ``200`` and carries the code instead.
    """
    payload = {"code": code, "message": message}
    return json_response(
        {"jsonrpc": "2.0", "id": request_id, "error": payload}, status=status
    )


def _initialize_result(params: Any) -> dict[str, Any]:
    requested = params.get("protocolVersion") if isinstance(params, Mapping) else None
    return {
        "protocolVersion": requested
        if requested in PROTOCOL_VERSIONS
        else LATEST_PROTOCOL_VERSION,
        "capabilities": {"tools": {}},
        "serverInfo": {"name": "symphony", "version": __version__},
        "instructions": _INSTRUCTIONS,
    }


def _tools_list_result() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": tool.input_schema,
            }
            for tool in _TOOLS
        ]
    }


def _query_value(value: Any) -> str | None:
    """Render one query argument, refusing the shapes a query string cannot hold.

    Every tool that sends arguments in the query string (the GET and DELETE
    rows) declares scalar arguments only, so a list or an object here is a
    caller mistake rather than something to encode.  Refusing it keeps a
    garbage argument from reaching a view that would misread it.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    raise _Refused(
        -32602, "A query argument must be a string, number, boolean or null."
    )


def _request_parts(
    method: str, arguments: Mapping[str, Any]
) -> tuple[dict[str, list[str]], bytes]:
    """Split a call's non-path arguments into the query string and the body."""
    if method in _BODY_METHODS:
        return {}, json.dumps(arguments, ensure_ascii=False).encode("utf-8")
    query: dict[str, list[str]] = {}
    for name, value in arguments.items():
        text = _query_value(value)
        if text is not None:
            query[name] = [text]
    return query, b""


def _dispatch_tool(
    app: WebUIApp,
    tool: Tool,
    arguments: Mapping[str, Any],
    headers: Mapping[str, str],
) -> Response:
    """Turn one tool call into the internal request its route view expects.

    *headers* are the caller's own, because a view may read them: the upload
    mint names the daemon by its ``Host`` (and ``X-Forwarded-Proto``), and the
    URL it hands back is useless if the call loses them on the way in.
    """
    path_values: dict[str, str] = {}
    for name in _PATH_PARAMETER.findall(tool.path):
        value = arguments.get(name)
        if not isinstance(value, str) or not value:
            raise _Refused(-32602, f"'{name}' is required and must be a string.")
        # The value fills one path segment, so quoting keeps a '/', '?' or '#'
        # in a client's ticket id from changing the path's shape.
        path_values[name] = quote(value, safe="")
    path = tool.path.format_map(path_values)
    remaining = {n: v for n, v in arguments.items() if n not in path_values}
    query, body = _request_parts(tool.method, remaining)

    route, match, _allowed = resolve_route(app.routes, tool.method, path)
    if route is None or match is None:
        logger.error(
            "mcp: tool %s names an unknown route %s %s", tool.name, tool.method, path
        )
        raise _Refused(-32603, f"Tool '{tool.name}' has no route for {path}.")

    return route.view(
        Request(
            app=app,
            method=tool.method,
            path=path,
            query=query,
            body=body,
            match=match,
            headers=headers,
        )
    )


def _tool_result(response: Response) -> dict[str, Any]:
    """Wrap a route's response as a tools/call result.

    A refusal keeps its HTTP status out of the protocol: the JSON-RPC call
    succeeded and ``isError`` says the tool call did not.  The API's own
    ``{"error": ..., "hint": ...}`` text is passed through, because the hint is
    the useful part.  ``structuredContent`` is sent only for a JSON object,
    which every success in this API is; the Markdown guide is text alone.
    """
    text = response.body.decode("utf-8", "replace")
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if not 200 <= response.status < 300:
        result["isError"] = True
        return result
    if response.content_type.startswith("application/json"):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            result["structuredContent"] = parsed
    return result


def _tools_call(
    request_id: Any, params: Any, app: WebUIApp, headers: Mapping[str, str]
) -> Response:
    if not isinstance(params, Mapping):
        return _error(request_id, -32602, "tools/call needs an object of params.")
    name = params.get("name")
    arguments = params.get("arguments", {})
    if not isinstance(name, str) or not isinstance(arguments, Mapping):
        return _error(
            request_id, -32602, "tools/call needs a tool name and an argument object."
        )
    tool = _TOOLS_BY_NAME.get(name)
    if tool is None:
        return _error(
            request_id, -32602, f"Unknown tool '{name}'. Call tools/list for the names."
        )
    try:
        response = _dispatch_tool(app, tool, arguments, headers)
    except _Refused as exc:
        return _error(request_id, exc.code, str(exc))
    except Exception:
        # A view's surprise would otherwise reach the HTTP server, whose JSON
        # error object is not a JSON-RPC response and would break the client.
        logger.exception("mcp: tool %s failed", name)
        return _error(request_id, -32603, f"Tool '{name}' failed inside the daemon.")
    return _result(request_id, _tool_result(response))


def mcp_endpoint(request: Request) -> Response:
    """Answer one Streamable HTTP POST: one JSON-RPC message in, one out."""
    try:
        message = json.loads(request.body)
    except ValueError:
        return _error(
            None, -32700, "Parse error: the body is not valid JSON.", status=400
        )
    if isinstance(message, list):
        return _error(
            None,
            -32600,
            "Batch requests are not supported; send one JSON-RPC message per POST.",
            status=400,
        )
    if not isinstance(message, dict):
        return _error(
            None, -32600, "Invalid request: expected a JSON object.", status=400
        )

    request_id = message.get("id")
    method = message.get("method")
    if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
        return _error(
            request_id,
            -32600,
            "Invalid request: jsonrpc must be '2.0' and method a string.",
            status=400,
        )
    if "id" in message and not (
        isinstance(request_id, str)
        or (isinstance(request_id, int) and not isinstance(request_id, bool))
    ):
        # JSON-RPC allows a string or an integer id and nothing else, and a
        # null id cannot be echoed back meaningfully, so the refusal carries
        # none.  A bool is an int to Python and is excluded on purpose.
        return _error(
            None,
            -32600,
            "Invalid request: id must be a string or an integer.",
            status=400,
        )
    if "id" not in message:
        # A notification gets no answer.  Nothing here emits server-to-client
        # messages, so there is nothing else to do with one.
        return Response(status=202, body=b"", content_type=_JSON)

    params = message.get("params")
    if method == "initialize":
        return _result(request_id, _initialize_result(params))
    if method == "ping":
        return _result(request_id, {})
    if method == "tools/list":
        return _result(request_id, _tools_list_result())
    if method == "tools/call":
        return _tools_call(request_id, params, request.app, request.headers)
    return _error(
        request_id,
        -32601,
        f"Method not found: {method}. This server offers initialize, ping, "
        "tools/list and tools/call.",
    )
