"""Tests for the MCP endpoint at ``POST /api/v1/mcp``.

The server runs for real on an ephemeral port, like the other web UI tests.
The point here is the contract an MCP client depends on: the transport's
answers, the tool table resolving through the real route table (not a copy of
it), and the bearer token coming from the ordinary dispatch choke point.  The
views themselves are tested elsewhere and are not retested through MCP.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from symphony_linear.config import AppConfig
from symphony_linear.local_tracker import STATE_DRAFT, STATE_NEEDS_INPUT
from symphony_linear.webui import mcp
from symphony_linear.webui.http_types import resolve_route
from symphony_linear.webui.routes import routes_for
from tests.test_webui_server import (
    _AGENT_TOKEN,
    _bearer,
    _request,
    _running_server,
    _write_ticket,
)

_PATH_PARAMETER = re.compile(r"{(\w+)}")

#: A plausible value for every path placeholder a tool uses today.  A new
#: placeholder without an entry fails the drift test with a KeyError, which is
#: the point: it needs a value here before a client can call it.
_PATH_ARGUMENTS = {"ticket_id": "SYM-1", "comment_id": "c-1", "name": "spec.pdf"}

_JSON_HEADERS = {"Content-Type": "application/json"}


def _post(port: int, payload: object) -> tuple[int, dict[str, str], bytes]:
    """POST one JSON value to the MCP endpoint with the bearer token."""
    return _request(
        port,
        "POST",
        "/api/v1/mcp",
        auth=False,
        headers={"Authorization": _bearer(), **_JSON_HEADERS},
        body=json.dumps(payload).encode("utf-8"),
    )


def _call(port: int, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Run one tools/call and return its JSON-RPC result."""
    status, _headers, body = _post(
        port,
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert status == 200
    payload = json.loads(body)
    assert "result" in payload, payload
    return payload["result"]


# ---------------------------------------------------------------------------
# The tool table and the route table
# ---------------------------------------------------------------------------


def test_every_tool_names_a_real_agent_api_route() -> None:
    config = AppConfig.model_validate({"webui": {"port": 8080, "password": "x"}})
    routes = routes_for(config)
    names = [tool.name for tool in mcp._TOOLS]

    assert len(names) == len(set(names))
    for tool in mcp._TOOLS:
        placeholders = _PATH_PARAMETER.findall(tool.path)
        # Every placeholder has to be a required argument, or a call could be
        # answered with a malformed path the route table rejects.
        assert set(placeholders) <= set(tool.input_schema.get("required", []))
        assert tool.description.startswith(f"Same as {tool.method} ")
        path = tool.path.format_map(
            {name: _PATH_ARGUMENTS[name] for name in placeholders}
        )
        assert path == "/api/v1" or path.startswith("/api/v1/"), path
        route, match, _allowed = resolve_route(routes, tool.method, path)
        assert route is not None, f"{tool.name}: {tool.method} {path} is not a route"
        assert match is not None


# ---------------------------------------------------------------------------
# The handshake
# ---------------------------------------------------------------------------


def test_initialize_echoes_a_known_version_and_answers_the_newest_otherwise(
    tmp_path: Path,
) -> None:
    def initialize(version: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": version,
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        }

    # 2024-11-05 is HTTP+SSE and 2025-03-26 allows batches; this endpoint
    # implements neither, so neither may be echoed back.
    unsupported = ("2024-11-05", "2025-03-26", "1999-01-01")
    with _running_server(tmp_path, api_token=_AGENT_TOKEN) as (port, _t, _s):
        known = _post(port, initialize("2025-06-18"))
        unknown = [
            (version, _post(port, initialize(version))) for version in unsupported
        ]

    assert known[0] == 200
    result = json.loads(known[2])["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["capabilities"] == {"tools": {}}
    assert result["serverInfo"]["name"] == "symphony"
    assert "get_guide" in result["instructions"]
    for version, (_status, _headers, body) in unknown:
        assert json.loads(body)["result"]["protocolVersion"] == (
            mcp.LATEST_PROTOCOL_VERSION
        ), version


def test_tools_list_describes_every_tool(tmp_path: Path) -> None:
    with _running_server(tmp_path, api_token=_AGENT_TOKEN) as (port, _t, _s):
        status, _headers, body = _post(
            port, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        )

    assert status == 200
    tools = json.loads(body)["result"]["tools"]
    assert [tool["name"] for tool in tools] == [tool.name for tool in mcp._TOOLS]
    for tool in tools:
        assert tool["description"].startswith("Same as ")
        assert tool["inputSchema"]["type"] == "object"


def test_ticket_tools_offer_no_project(tmp_path: Path) -> None:
    with _running_server(tmp_path, api_token=_AGENT_TOKEN) as (port, tracker, _s):
        status, _headers, body = _post(
            port, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}
        )
        tools = {tool["name"]: tool for tool in json.loads(body)["result"]["tools"]}
        created = _call(
            port,
            "create_ticket",
            {"description": "Body", "title": "T", "no_project": True},
        )
        started = _call(
            port,
            "start_ticket",
            {"ticket_id": created["structuredContent"]["id"]},
        )
        stored = tracker.store.get(created["structuredContent"]["id"])

    assert status == 200
    assert (
        tools["create_ticket"]["inputSchema"]["properties"]["no_project"]["type"]
        == "boolean"
    )
    assert (
        tools["edit_ticket"]["inputSchema"]["properties"]["no_project"]["type"]
        == "boolean"
    )
    assert "isError" not in created
    assert created["structuredContent"]["no_project"] is True
    assert created["structuredContent"]["repo_url"] == ""
    assert "isError" not in started
    assert started["structuredContent"]["state"] == "In Progress"
    assert stored is not None and stored.no_project is True


# ---------------------------------------------------------------------------
# Calls
# ---------------------------------------------------------------------------


def test_a_tool_call_returns_the_api_payload(tmp_path: Path) -> None:
    _write_ticket(tmp_path, "SYM-3", state=STATE_NEEDS_INPUT, title="Fix the importer")
    with _running_server(tmp_path, api_token=_AGENT_TOKEN) as (port, _t, _s):
        result = _call(port, "get_ticket", {"ticket_id": "SYM-3"})

    assert "isError" not in result
    assert result["structuredContent"]["id"] == "SYM-3"
    # The text block is the API's own JSON, so a client without structured
    # content support still reads the same payload.
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]


def test_the_file_tools_mint_a_token_url_and_delete_the_file(tmp_path: Path) -> None:
    # The two file rows are the ones where the path and the body split matters:
    # upload_file sends its name as JSON while delete_file takes it as a path
    # segment, and the URL the first returns has to work without the token.
    _write_ticket(tmp_path, "SYM-4", state=STATE_DRAFT, title="Needs a file")
    with _running_server(tmp_path, api_token=_AGENT_TOKEN) as (port, _t, _s):
        minted = _call(port, "upload_file", {"ticket_id": "SYM-4", "name": "spec.pdf"})
        path = urlsplit(minted["structuredContent"]["upload_url"]).path
        status, _headers, body = _request(
            port, "POST", path, auth=False, body=b"%PDF-1.7"
        )
        entry = json.loads(body)
        deleted = _call(
            port, "delete_file", {"ticket_id": "SYM-4", "name": entry["name"]}
        )

    assert "isError" not in minted
    assert minted["structuredContent"]["command"].startswith("curl -sf")
    assert status == 201
    assert entry["original_name"] == "spec.pdf"
    assert deleted["structuredContent"] == {"deleted": entry["name"]}


def test_post_arguments_are_sent_as_the_json_body(tmp_path: Path) -> None:
    with _running_server(tmp_path, api_token=_AGENT_TOKEN) as (port, _t, _s):
        created = _call(
            port, "add_project", {"repo_url": "acme/widgets", "name": "Widgets"}
        )
        listed = _call(port, "list_projects", {})

    assert created["structuredContent"] == {
        "repo_url": "acme/widgets",
        "url": "acme/widgets",
        "name": "Widgets",
    }
    assert listed["structuredContent"]["projects"][0]["repo_url"] == "acme/widgets"


def test_the_delete_project_tool_archives_and_add_restores(tmp_path: Path) -> None:
    with _running_server(tmp_path, api_token=_AGENT_TOKEN) as (port, _t, _s):
        _call(port, "add_project", {"repo_url": "acme/widgets", "name": "Widgets"})
        deleted = _call(port, "delete_project", {"repo_url": "acme/widgets"})
        listed = _call(port, "list_projects", {})
        restored = _call(port, "add_project", {"repo_url": "acme/widgets"})
        listed_after = _call(port, "list_projects", {})

    assert deleted["structuredContent"] == {
        "deleted": "acme/widgets",
        "archived": "acme/widgets",
    }
    assert listed["structuredContent"] == {"projects": []}
    assert restored["structuredContent"] == {
        "repo_url": "acme/widgets",
        "url": "acme/widgets",
        "name": "Widgets",
    }
    assert listed_after["structuredContent"] == {
        "projects": [
            {
                "repo_url": "acme/widgets",
                "url": "acme/widgets",
                "name": "Widgets",
            }
        ]
    }


def test_the_rename_project_tool_accepts_a_new_repo_url(tmp_path: Path) -> None:
    with _running_server(tmp_path, api_token=_AGENT_TOKEN) as (port, _t, _s):
        _call(port, "add_project", {"repo_url": "acme/widgets", "name": "Widgets"})
        renamed = _call(
            port,
            "rename_project",
            {
                "repo_url": "acme/widgets",
                "new_repo_url": "acme/gadgets",
            },
        )

    assert renamed["structuredContent"] == {
        "repo_url": "acme/gadgets",
        "url": "acme/gadgets",
        "name": "Widgets",
    }


def test_the_secret_tools_use_the_put_body_and_delete_query(tmp_path: Path) -> None:
    with _running_server(tmp_path, api_token=_AGENT_TOKEN) as (port, tracker, _s):
        tracker.store.add_repo("acme/api", "API")
        created = _call(
            port,
            "set_secret",
            {"repo_url": "acme/api", "name": "TOKEN", "value": "s3cret"},
        )
        listed = _call(port, "list_secrets", {"repo_url": "acme/api"})
        deleted = _call(
            port, "delete_secret", {"repo_url": "acme/api", "name": "TOKEN"}
        )
        empty = _call(port, "list_secrets", {"repo_url": "acme/api"})

    assert "isError" not in created
    assert created["structuredContent"] == {"repo_url": "acme/api", "name": "TOKEN"}
    assert "s3cret" not in created["content"][0]["text"]
    assert listed["structuredContent"]["names"] == ["TOKEN"]
    assert "s3cret" not in listed["content"][0]["text"]
    assert deleted["structuredContent"] == {"deleted": "TOKEN"}
    assert empty["structuredContent"]["names"] == []


def test_a_refused_call_is_an_error_result_with_the_apis_hint(tmp_path: Path) -> None:
    with _running_server(tmp_path, api_token=_AGENT_TOKEN) as (port, _t, _s):
        result = _call(port, "get_ticket", {"ticket_id": "SYM-404"})

    assert result["isError"] is True
    assert "structuredContent" not in result
    refusal = json.loads(result["content"][0]["text"])
    assert set(refusal) == {"error", "hint"}
    assert refusal["error"]


def test_a_missing_path_argument_is_invalid_params(tmp_path: Path) -> None:
    with _running_server(tmp_path, api_token=_AGENT_TOKEN) as (port, _t, _s):
        status, _headers, body = _post(
            port,
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": "get_ticket", "arguments": {}},
            },
        )

    assert status == 200
    assert json.loads(body)["error"]["code"] == -32602


def test_an_unknown_tool_and_an_unknown_method_are_jsonrpc_errors(
    tmp_path: Path,
) -> None:
    with _running_server(tmp_path, api_token=_AGENT_TOKEN) as (port, _t, _s):
        unknown_tool = _post(
            port,
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": "no_such_tool", "arguments": {}},
            },
        )
        unknown_method = _post(
            port, {"jsonrpc": "2.0", "id": 10, "method": "resources/list"}
        )

    assert json.loads(unknown_tool[2])["error"]["code"] == -32602
    assert json.loads(unknown_method[2])["error"]["code"] == -32601
    assert unknown_tool[0] == 200
    assert unknown_method[0] == 200


@pytest.mark.parametrize(
    "request_id",
    [
        pytest.param(None, id="null"),
        pytest.param(1.5, id="float"),
        pytest.param(True, id="bool"),
        pytest.param({}, id="object"),
        pytest.param([], id="array"),
    ],
)
def test_an_id_that_is_not_a_string_or_integer_is_refused(
    tmp_path: Path, request_id: Any
) -> None:
    with _running_server(tmp_path, api_token=_AGENT_TOKEN) as (port, _t, _s):
        status, _headers, body = _post(
            port, {"jsonrpc": "2.0", "id": request_id, "method": "ping"}
        )

    assert status == 400
    assert json.loads(body)["error"]["code"] == -32600


def test_a_list_query_argument_is_refused_without_touching_the_store(
    tmp_path: Path,
) -> None:
    # No tool declares an array argument, and a DELETE sends the rest of its
    # arguments in the query string, where a list has no meaning.  The refusal
    # has to happen before dispatch, or the view would read the first value.
    with _running_server(tmp_path, api_token=_AGENT_TOKEN) as (port, tracker, _s):
        _call(port, "add_project", {"repo_url": "acme/widgets", "name": "Widgets"})
        status, _headers, body = _post(
            port,
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "delete_project",
                    "arguments": {"repo_url": ["acme/widgets"]},
                },
            },
        )
        projects = [entry.url for entry in tracker.store.list_repos()]

    assert status == 200
    assert json.loads(body)["error"]["code"] == -32602
    assert projects == ["acme/widgets"]


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


def test_a_notification_answers_202_with_no_body(tmp_path: Path) -> None:
    with _running_server(tmp_path, api_token=_AGENT_TOKEN) as (port, _t, _s):
        status, _headers, body = _post(
            port, {"jsonrpc": "2.0", "method": "notifications/initialized"}
        )

    assert status == 202
    assert body == b""


@pytest.mark.parametrize(
    ("body", "code"),
    [
        pytest.param(b"{not json", -32700, id="unparsable"),
        pytest.param(b"[]", -32600, id="batch"),
        pytest.param(b'"hello"', -32600, id="not-an-object"),
        pytest.param(
            b'{"jsonrpc": "1.0", "id": 1, "method": "ping"}', -32600, id="no-version"
        ),
    ],
)
def test_bad_envelopes_are_refused(tmp_path: Path, body: bytes, code: int) -> None:
    with _running_server(tmp_path, api_token=_AGENT_TOKEN) as (port, _t, _s):
        status, _headers, response = _request(
            port,
            "POST",
            "/api/v1/mcp",
            auth=False,
            headers={"Authorization": _bearer(), **_JSON_HEADERS},
            body=body,
        )

    assert status == 400
    assert json.loads(response)["error"]["code"] == code


def test_the_endpoint_needs_the_bearer_token(tmp_path: Path) -> None:
    with _running_server(tmp_path, api_token=_AGENT_TOKEN) as (port, _t, _s):
        status, _headers, body = _request(
            port,
            "POST",
            "/api/v1/mcp",
            auth=False,
            headers=_JSON_HEADERS,
            body=b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}',
        )

    assert status == 401
    assert set(json.loads(body)) == {"error", "hint"}


def test_get_is_method_not_allowed(tmp_path: Path) -> None:
    with _running_server(tmp_path, api_token=_AGENT_TOKEN) as (port, _t, _s):
        status, headers, body = _request(
            port,
            "GET",
            "/api/v1/mcp",
            auth=False,
            headers={"Authorization": _bearer()},
        )

    assert status == 405
    assert headers["Allow"] == "POST"
    assert "hint" in json.loads(body)
