"""SISTER MCP operation and shared-tool-service coverage."""

from __future__ import annotations

import pytest

from sister import assistant, mcp_server


class _FakeClient:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.submit_result: dict = {"status": "queued", "request_id": "request-1"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def mortgage_search_start(self, **kwargs):
        self.calls.append(("start", kwargs))
        return {"flow_id": 17}

    async def submit(self, command, params, **kwargs):
        self.calls.append(("submit", {"command": command, "params": params, **kwargs}))
        return self.submit_result

    async def get_result(self, request_id):
        self.calls.append(("get_result", {"request_id": request_id}))
        return {"request_id": request_id, "status": "completed", "data": {"rows": []}}

    async def history(self, **kwargs):
        self.calls.append(("history", kwargs))
        return {"items": [{"request_id": "request-1"}]}

    async def health(self):
        self.calls.append(("health", {}))
        return {"status": "healthy", "authenticated": True}

    async def mortgage_search_status(self, flow_id):
        self.calls.append(("status", {"flow_id": flow_id}))
        return {"flow_id": flow_id, "state": "preview"}

    async def mortgage_search_quote(self, flow_id, **kwargs):
        self.calls.append(("quote", {"flow_id": flow_id, **kwargs}))
        return {"flow_id": flow_id, "quote": {"portal_request_id": kwargs["portal_request_id"]}}


@pytest.mark.asyncio
async def test_mortgage_tools_validate_confirmation_and_dispatch(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr(mcp_server, "_client", lambda: client)

    denied = await mcp_server.start_mortgage_search(
        provincia="Trieste", codice_fiscale="RSSMRA80A01H501U", confirm_start=False
    )
    assert denied["started"] is False
    assert client.calls == []

    invalid_cf = await mcp_server.start_mortgage_search(
        provincia="Trieste", codice_fiscale="not-a-codice-fiscale", confirm_start=True
    )
    assert invalid_cf["started"] is False
    assert "Invalid codice fiscale" in invalid_cf["error"]
    assert client.calls == []

    started = await mcp_server.start_mortgage_search(
        provincia="Trieste", codice_fiscale="RSSMRA80A01H501U", confirm_start=True
    )
    assert started["started"] is True
    assert started["paid_confirmation_available_here"] is False
    assert client.calls == [("start", {"provincia": "Trieste", "codice_fiscale": "RSSMRA80A01H501U"})]

    assert await mcp_server.mortgage_search_status(17) == {"flow_id": 17, "state": "preview"}
    quoted = await mcp_server.mortgage_search_quote(
        17,
        step="select",
        ordinals=[2, 4],
        portal_request_id="portal-1",
        document_format="PDF",
    )
    assert quoted["quote"]["portal_request_id"] == "portal-1"
    assert client.calls[-1] == (
        "quote",
        {
            "flow_id": 17,
            "step": "select",
            "ordinals": [2, 4],
            "ordinal": None,
            "portal_request_id": "portal-1",
            "document_format": "PDF",
        },
    )


@pytest.mark.asyncio
async def test_mcp_operations_block_paid_queries(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr(mcp_server, "_client", lambda: client)

    queries = mcp_server.list_queries()
    paid_query = next(item for item in queries if item["command"] == "ipotecaria-immobile")
    assert paid_query["paid"] is True
    preview = mcp_server.preview_query("ipotecaria-immobile", {"provincia": "Trieste"})
    assert preview["valid"] and preview["paid"] is True

    submitted = await mcp_server.submit_query(
        preview_id=preview["preview_id"], confirm_submission=True
    )

    assert submitted["submitted"] is False and submitted["paid"] is True
    assert "admin review flow" in submitted["error"]
    assert client.calls == []


def test_shared_tool_service_registers_typed_tools_and_effects():
    pytest.importorskip("aecs4u_assistant_tools")
    from aecs4u_assistant_tools import ToolEffect

    service = assistant.build_tool_service()
    definitions = {definition.name: definition for definition in service.registry.definitions()}

    assert set(definitions) == {
        "list_queries",
        "preview_query",
        "submit_query",
        "start_mortgage_search",
        "mortgage_search_status",
        "mortgage_search_quote",
        "get_request",
        "search_history",
        "sister_health",
    }
    assert definitions["list_queries"].input_schema["properties"] == {}
    assert definitions["preview_query"].input_schema["properties"]["params"]["type"] == "object"
    assert definitions["submit_query"].effect is ToolEffect.WRITE
    assert definitions["submit_query"].requires_approval is True
    assert definitions["start_mortgage_search"].effect is ToolEffect.WRITE
    assert "principal_id" not in definitions["submit_query"].input_schema["properties"]
    assert definitions["submit_query"].required_scopes == {"sister:write"}


@pytest.mark.asyncio
async def test_shared_tool_service_binds_preview_to_trusted_principal(monkeypatch):
    pytest.importorskip("aecs4u_assistant_tools")
    from aecs4u_assistant_tools import ToolContext

    monkeypatch.setattr(mcp_server, "_prepared_queries", {})
    client = _FakeClient()
    monkeypatch.setattr(mcp_server, "_client", lambda: client)
    service = assistant.build_tool_service()
    arguments = {
        "command": "search",
        "params": {
            "provincia": "Trieste",
            "comune": "TRIESTE",
            "foglio": 9,
            "particella": 166,
        },
    }
    read_context = ToolContext(
        principal_id="user-a",
        scopes={"sister:read", "sister:write"},
        attributes={"allow_sister_writes": True},
    )
    preview = (await service.invoke("preview_query", arguments, read_context)).model_dump()

    other_user = ToolContext(
        principal_id="user-b",
        scopes={"sister:write"},
        attributes={"allow_sister_writes": True},
    )
    refused = await service.invoke(
        "submit_query",
        {"preview_id": preview["preview_id"], "confirm_submission": True},
        other_user,
    )
    assert refused.model_dump()["submitted"] is False
    assert "not found or expired" in refused.model_dump()["error"]
    assert client.calls == []

    submitted = await service.invoke(
        "submit_query",
        {"preview_id": preview["preview_id"], "confirm_submission": True},
        read_context,
    )
    assert submitted.model_dump()["submitted"] is True
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_shared_mcp_adapter_lists_and_invokes_sister_tools():
    pytest.importorskip("aecs4u_assistant_tools")
    pytest.importorskip("mcp")
    from aecs4u_assistant_tools import ToolContext
    from mcp import Client

    server = mcp_server.create_server(
        context_resolver=lambda _request: ToolContext(
            principal_id="mcp-user",
            scopes={"sister:read"},
        )
    )

    async with Client(server) as client:
        tools = await client.list_tools()
        catalog = await client.call_tool("list_queries", {})

    tool_names = {tool.name for tool in tools.tools}
    assert {"list_queries", "preview_query", "get_request"} <= tool_names
    assert "submit_query" not in tool_names
    assert catalog.is_error is False
    assert isinstance(catalog.structured_content, list)
    assert any(item["command"] == "search" for item in catalog.structured_content)


def test_list_queries_exposes_parameter_requirements_and_paid_status():
    by_name = {item["command"]: item for item in mcp_server.list_queries()}
    search = by_name["search"]
    search_fields = {field["name"]: field for field in search["parameters"]}

    assert search["description"]
    assert search["api_path"] == "/api/v1/visura"
    assert search["paid"] is False
    assert search_fields["provincia"]["required"] is True
    assert search_fields["foglio"]["required"] is True
    assert search_fields["tipo_catasto"]["description"]
    assert by_name["ipotecaria-immobile"]["paid"] is True
    assert by_name["ipotecaria-persona-fisica"]["paid"] is False


def test_preview_query_normalizes_and_validates_locally(monkeypatch):
    monkeypatch.setattr(mcp_server, "_prepared_queries", {})
    monkeypatch.setattr(mcp_server, "_client", lambda: pytest.fail("preview must not call the API"))

    preview = mcp_server.preview_query(
        "search",
        {
            "provincia": "Trieste",
            "comune": "TRIESTE",
            "foglio": 9,
            "particella": 166,
            "tipo_catasto": "F",
            "richiedi_documenti": False,
            "sezione": None,
        },
    )

    assert preview["valid"] is True
    assert preview["expires_in_seconds"] == mcp_server.PREVIEW_TTL_SECONDS
    assert preview["submit_requires_explicit_confirmation"] is True
    assert preview["parameters"] == {
        "provincia": "Trieste",
        "comune": "TRIESTE",
        "foglio": "9",
        "particella": "166",
        "tipo_catasto": "F",
        "richiedi_documenti": "false",
    }

    invalid_type = mcp_server.preview_query("not-a-query", {})
    assert invalid_type["valid"] is False
    assert "search" in invalid_type["available_commands"]

    invalid_shape = mcp_server.preview_query("search", ["not", "an", "object"])
    assert invalid_shape["valid"] is False
    assert "must be an object" in invalid_shape["error"]

    invalid_parameter = mcp_server.preview_query("search", {"not_a_field": "x"})
    assert invalid_parameter["valid"] is False
    assert "not_a_field" in invalid_parameter["error"]

    missing_required = mcp_server.preview_query("search", {"provincia": "Trieste"})
    assert missing_required["valid"] is False
    assert "required" in missing_required["requirements"]


@pytest.mark.asyncio
async def test_expired_preview_cannot_submit(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(mcp_server.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(mcp_server, "_prepared_queries", {})
    client = _FakeClient()
    monkeypatch.setattr(mcp_server, "_client", lambda: client)
    preview = mcp_server.preview_query(
        "search",
        {"provincia": "Trieste", "comune": "TRIESTE", "foglio": 9, "particella": 166},
    )
    now[0] += mcp_server.PREVIEW_TTL_SECONDS + 1

    result = await mcp_server.submit_query(
        preview_id=preview["preview_id"], confirm_submission=True
    )

    assert result["submitted"] is False
    assert "not found or expired" in result["error"]
    assert client.calls == []


@pytest.mark.asyncio
async def test_preview_token_is_bound_to_trusted_principal(monkeypatch):
    monkeypatch.setattr(mcp_server, "_prepared_queries", {})
    client = _FakeClient()
    monkeypatch.setattr(mcp_server, "_client", lambda: client)
    preview = mcp_server.preview_query(
        "search",
        {"provincia": "Trieste", "comune": "TRIESTE", "foglio": 9, "particella": 166},
        principal_id="user-a",
    )

    refused = await mcp_server.submit_query(
        preview_id=preview["preview_id"],
        confirm_submission=True,
        principal_id="user-b",
    )
    assert refused["submitted"] is False
    assert "not found or expired" in refused["error"]
    assert client.calls == []

    submitted = await mcp_server.submit_query(
        preview_id=preview["preview_id"],
        confirm_submission=True,
        principal_id="user-a",
    )
    assert submitted["submitted"] is True
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_submit_query_requires_confirmation_and_consumes_preview_once(monkeypatch):
    monkeypatch.setattr(mcp_server, "_prepared_queries", {})
    client = _FakeClient()
    monkeypatch.setattr(mcp_server, "_client", lambda: client)
    preview = mcp_server.preview_query(
        "search",
        {"provincia": "Trieste", "comune": "TRIESTE", "foglio": 9, "particella": 166},
    )

    refused = await mcp_server.submit_query(
        preview_id=preview["preview_id"], confirm_submission=False
    )
    assert refused["submitted"] is False
    assert client.calls == []

    submitted = await mcp_server.submit_query(
        preview_id=preview["preview_id"], confirm_submission=True
    )
    assert submitted["submitted"] is True
    assert submitted["request_ids"] == ["request-1"]
    assert client.calls == [
        (
            "submit",
            {
                "command": "search",
                "params": {
                    "provincia": "Trieste",
                    "comune": "TRIESTE",
                    "foglio": "9",
                    "particella": "166",
                },
                "force": False,
                "reuse_previous": True,
            },
        )
    ]

    duplicate = await mcp_server.submit_query(
        preview_id=preview["preview_id"], confirm_submission=True
    )
    assert duplicate["submitted"] is False
    assert "not found or expired" in duplicate["error"]
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_submit_query_force_bypasses_previous_result_reuse_only_when_requested(monkeypatch):
    monkeypatch.setattr(mcp_server, "_prepared_queries", {})
    client = _FakeClient()
    monkeypatch.setattr(mcp_server, "_client", lambda: client)
    preview = mcp_server.preview_query(
        "search",
        {"provincia": "Trieste", "comune": "TRIESTE", "foglio": 9, "particella": 166},
    )

    await mcp_server.submit_query(
        preview_id=preview["preview_id"], confirm_submission=True, force=True
    )

    assert client.calls[0][1]["force"] is True
    assert client.calls[0][1]["reuse_previous"] is False


@pytest.mark.asyncio
async def test_submit_query_reports_reused_stale_response_without_claiming_new_submission(monkeypatch):
    monkeypatch.setattr(mcp_server, "_prepared_queries", {})
    client = _FakeClient()
    client.submit_result = {
        "status": "completed",
        "request_id": "request-old",
        "stale": True,
        "timestamp": "2026-01-01T00:00:00Z",
        "data": {"rows": []},
    }
    monkeypatch.setattr(mcp_server, "_client", lambda: client)
    preview = mcp_server.preview_query(
        "search",
        {"provincia": "Trieste", "comune": "TRIESTE", "foglio": 9, "particella": 166},
    )

    result = await mcp_server.submit_query(
        preview_id=preview["preview_id"], confirm_submission=True
    )

    assert result["submitted"] is False
    assert result["used_previous_result"] is True
    assert result["stale"] is True
    assert result["request_ids"] == ["request-old"]


@pytest.mark.asyncio
async def test_read_tools_delegate_and_validate_history_limit(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr(mcp_server, "_client", lambda: client)

    assert await mcp_server.get_request("request-1") == {
        "request_id": "request-1",
        "status": "completed",
        "data": {"rows": []},
    }
    assert await mcp_server.search_history(provincia="Trieste", limit=1) == {
        "items": [{"request_id": "request-1"}]
    }
    assert await mcp_server.sister_health() == {"status": "healthy", "authenticated": True}

    invalid_limit = await mcp_server.search_history(limit=51)
    assert "limit must be between 1 and 50" in invalid_limit["error"]
    assert client.calls == [
        ("get_result", {"request_id": "request-1"}),
        (
            "history",
            {
                "provincia": "Trieste",
                "comune": None,
                "foglio": None,
                "particella": None,
                "tipo_catasto": None,
                "limit": 1,
            },
        ),
        ("health", {}),
    ]


def test_local_mcp_context_defaults_to_read_only_and_requires_explicit_write_enable(monkeypatch):
    pytest.importorskip("aecs4u_assistant_tools")
    from aecs4u_assistant_tools import ToolContext

    monkeypatch.delenv("SISTER_MCP_PRINCIPAL_ID", raising=False)
    monkeypatch.delenv("SISTER_MCP_SCOPES", raising=False)
    monkeypatch.delenv("SISTER_MCP_ALLOW_WRITES", raising=False)

    context = assistant.local_mcp_context(object())

    assert isinstance(context, ToolContext)
    assert context.principal_id.startswith("local:")
    assert context.scopes == {"sister:read"}
    assert context.attributes["allow_sister_writes"] is False

    monkeypatch.setenv("SISTER_MCP_SCOPES", "sister:read,sister:write")
    monkeypatch.setenv("SISTER_MCP_ALLOW_WRITES", "true")
    write_context = assistant.local_mcp_context(object())
    assert write_context.scopes == {"sister:read", "sister:write"}
    assert write_context.attributes["allow_sister_writes"] is True
