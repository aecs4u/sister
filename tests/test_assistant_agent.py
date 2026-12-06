"""Optional SISTER integration coverage for the shared assistant agent adapter.

Install ``aecs4u-assistant-tools[agent]`` to run these tests. They use PydanticAI's
deterministic TestModel and never call a model provider or the live SISTER API.
"""

from __future__ import annotations

import pytest

from sister import assistant, mcp_server


def _assistant_agent_api():
    pytest.importorskip("aecs4u_assistant_tools", reason="install the SISTER assistant extra")
    pytest.importorskip("aecs4u_assistant_tools.agent", reason="install aecs4u-assistant-tools[agent]")
    pytest.importorskip("pydantic_ai", reason="install aecs4u-assistant-tools[agent]")

    from aecs4u_assistant_tools import ToolContext
    from aecs4u_assistant_tools.agent import create_service_toolset, usage_limits
    from pydantic_ai.exceptions import ToolFailed
    from pydantic_ai.models.test import TestModel

    return ToolContext, create_service_toolset, usage_limits, ToolFailed, TestModel


@pytest.mark.asyncio
async def test_sister_agent_calls_registered_tool_with_trusted_context(monkeypatch):
    ToolContext, _create_service_toolset, usage_limits, _ToolFailed, TestModel = _assistant_agent_api()
    policy_contexts: list[str | None] = []
    catalog_calls: list[bool] = []

    class ReadPolicy:
        def authorize(self, context, _tool, _arguments):
            policy_contexts.append(context.principal_id)

    monkeypatch.setattr(mcp_server, "list_queries", lambda: catalog_calls.append(True) or [])
    context = ToolContext(principal_id="sister-user", scopes={"sister:read"})
    agent = assistant.create_agent(
        TestModel(),
        context,
        policy=ReadPolicy(),
        instructions="Use the SISTER catalog tool to answer the user.",
    )
    definition = assistant.build_tool_service().registry.get("list_queries")
    assert "principal_id" not in definition.input_schema["properties"]

    result = await agent.run(
        "List the SISTER query types.",
        usage_limits=usage_limits(request_limit=2, tool_calls_limit=1),
    )

    assert result.output
    assert policy_contexts == ["sister-user"]
    assert catalog_calls == [True]


@pytest.mark.asyncio
async def test_sister_agent_uses_its_registry_and_blocks_unapproved_write(monkeypatch):
    ToolContext, create_service_toolset, _usage_limits, ToolFailed, _TestModel = _assistant_agent_api()

    monkeypatch.setattr(mcp_server, "_client", lambda: pytest.fail("write reached the API client"))
    submit_context = ToolContext(
        principal_id="sister-user",
        scopes={"sister:write"},
    )
    service = assistant.build_tool_service()
    toolset = create_service_toolset(service, submit_context)
    submit_tool = next(tool for tool in toolset.tools if tool.name == "submit_query")

    assert submit_tool.requires_approval is True
    assert submit_tool.sequential is True
    with pytest.raises(ToolFailed, match="approval_required"):
        await submit_tool.function(
            object(),
            preview_id="model-selected-preview",
            confirm_submission=True,
            force=False,
        )
