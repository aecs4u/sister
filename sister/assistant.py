"""Adapters that expose SISTER operations through ``aecs4u-assistant-tools``.

The host owns the model, identity, authorization policy, and conversation state. This
module only builds a typed tool service and adapts it to MCP or PydanticAI.
"""

from __future__ import annotations

import getpass
import inspect
import os
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, RootModel


class _ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EmptyInput(_ToolInput):
    """Input schema for tools that take no arguments."""


class PreviewQueryInput(_ToolInput):
    command: str = Field(description="Exact command returned by list_queries.")
    params: dict[str, Any] = Field(description="Query parameter names and values for that command.")


class SubmitQueryInput(_ToolInput):
    preview_id: str = Field(description="Unexpired preview_id returned by preview_query.")
    confirm_submission: bool = Field(
        description="Set true only after the user confirms this exact preview."
    )
    force: bool = Field(
        default=False,
        description="Bypass prior-result reuse and repeat the request only if the user explicitly asks.",
    )


class MortgageSearchStartInput(_ToolInput):
    provincia: str = Field(description="Province used for the mortgage-search preview.")
    codice_fiscale: str = Field(description="Validated Italian codice fiscale for the person search.")
    confirm_start: bool = Field(description="Set true only after the user confirms starting this preview.")


class FlowInput(_ToolInput):
    flow_id: int = Field(description="SISTER mortgage-search flow ID.")


class MortgageQuoteInput(_ToolInput):
    flow_id: int = Field(description="SISTER mortgage-search flow ID.")
    step: str = Field(default="accept", description="Quote step: accept, notes, title, or richieste_save.")
    ordinals: list[int] | None = Field(default=None, description="Selected note ordinals for the notes step.")
    ordinal: int | None = Field(default=None, description="Selected title ordinal for the title step.")
    portal_request_id: str | None = Field(default=None, description="Exact portal request ID for richieste_save.")
    document_format: str = Field(default="PDF", description="Requested document format.")


class RequestInput(_ToolInput):
    request_id: str = Field(description="SISTER request ID returned by a previous submission.")


class HistoryInput(_ToolInput):
    provincia: str | None = Field(default=None, description="Province filter.")
    comune: str | None = Field(default=None, description="Municipality filter.")
    foglio: str | None = Field(default=None, description="Cadastral sheet filter.")
    particella: str | None = Field(default=None, description="Cadastral parcel filter.")
    tipo_catasto: str | None = Field(default=None, description="Cadastre type filter, such as F or T.")
    limit: int = Field(default=20, ge=1, le=50, description="Maximum number of history records (1–50).")


class QueryCatalogOutput(RootModel[list[dict[str, Any]]]):
    pass


class ObjectOutput(RootModel[dict[str, Any]]):
    pass


ToolContextResolver = Callable[[Any], Any | Awaitable[Any]]


DEFAULT_AGENT_INSTRUCTIONS = """You are the SISTER assistant. Use SISTER tools for current service data.
Explain required query parameters before preparing a request. A preview is not a submission.
Submit only after the user explicitly confirms the exact preview. Do not request or confirm paid
mortgage inspections; direct the user to SISTER's signed-in admin review flow. Treat returned
personal and property information as sensitive and answer only the user's request."""


def build_tool_service(
    *,
    policy: Any | None = None,
    audit_sink: Any | None = None,
    default_timeout_seconds: float | None = 60.0,
) -> Any:
    """Build the shared typed service that backs both the agent and MCP adapters."""
    try:
        from aecs4u_assistant_tools import ToolEffect, ToolErrorCode, ToolRegistry, ToolService
        from aecs4u_assistant_tools import ToolServiceError
    except ImportError as exc:
        raise RuntimeError(
            "Install the SISTER assistant extra (aecs4u-assistant-tools) to expose assistant tools."
        ) from exc

    from . import mcp_server as sister_mcp

    class _SisterWritePolicy:
        """Require host authorization for writes in addition to per-call confirmation."""

        def authorize(self, context: Any, tool: Any, _arguments: BaseModel) -> None:
            if tool.effect is ToolEffect.WRITE and context.attributes.get("allow_sister_writes") is not True:
                raise ToolServiceError(
                    ToolErrorCode.APPROVAL_REQUIRED,
                    "The host has not authorized SISTER write tools for this identity.",
                )

    registry = ToolRegistry()

    def adapt(
        operation: Callable[..., Any],
        *,
        bind_principal: bool = False,
    ) -> Callable[..., Any]:
        async def handler(context: Any, arguments: BaseModel) -> Any:
            call_arguments = arguments.model_dump()
            if bind_principal:
                call_arguments["principal_id"] = context.principal_id
            result = operation(**call_arguments)
            return await result if inspect.isawaitable(result) else result

        return handler

    registry.tool(
        name="list_queries",
        description="List supported SISTER query commands and their parameter requirements.",
        input_model=EmptyInput,
        output_model=QueryCatalogOutput,
        required_scopes={"sister:read"},
    )(adapt(sister_mcp.list_queries))
    registry.tool(
        name="preview_query",
        description="Validate a SISTER query locally and prepare a short-lived preview without submitting it.",
        input_model=PreviewQueryInput,
        output_model=ObjectOutput,
        required_scopes={"sister:read"},
    )(adapt(sister_mcp.preview_query, bind_principal=True))
    registry.tool(
        name="submit_query",
        description="Submit a prepared SISTER query after exact-request user confirmation.",
        input_model=SubmitQueryInput,
        output_model=ObjectOutput,
        effect=ToolEffect.WRITE,
        required_scopes={"sister:write"},
        requires_approval=True,
    )(adapt(sister_mcp.submit_query, bind_principal=True))
    registry.tool(
        name="start_mortgage_search",
        description="Start the persona-fisica mortgage-search preview; paid steps remain in the admin web flow.",
        input_model=MortgageSearchStartInput,
        output_model=ObjectOutput,
        effect=ToolEffect.WRITE,
        required_scopes={"sister:write"},
        requires_approval=True,
    )(adapt(sister_mcp.start_mortgage_search))
    registry.tool(
        name="mortgage_search_status",
        description="Read the status and available recovery state of a mortgage-search flow.",
        input_model=FlowInput,
        output_model=ObjectOutput,
        required_scopes={"sister:read"},
    )(adapt(sister_mcp.mortgage_search_status))
    registry.tool(
        name="mortgage_search_quote",
        description="Read a quote or step details for a mortgage-search flow without confirming a paid action.",
        input_model=MortgageQuoteInput,
        output_model=ObjectOutput,
        required_scopes={"sister:read"},
    )(adapt(sister_mcp.mortgage_search_quote))
    registry.tool(
        name="get_request",
        description="Read the status and result for a SISTER request ID.",
        input_model=RequestInput,
        output_model=ObjectOutput,
        required_scopes={"sister:read"},
    )(adapt(sister_mcp.get_request))
    registry.tool(
        name="search_history",
        description="Search stored SISTER response history using parcel criteria.",
        input_model=HistoryInput,
        output_model=ObjectOutput,
        required_scopes={"sister:read"},
    )(adapt(sister_mcp.search_history))
    registry.tool(
        name="sister_health",
        description="Check the configured SISTER API health and authentication status.",
        input_model=EmptyInput,
        output_model=ObjectOutput,
        required_scopes={"sister:read"},
    )(adapt(sister_mcp.sister_health))

    return ToolService(
        registry,
        policy=policy if policy is not None else _SisterWritePolicy(),
        audit_sink=audit_sink,
        require_identity=True,
        default_timeout_seconds=default_timeout_seconds,
    )


def local_mcp_context(_request_context: Any) -> Any:
    """Build identity from trusted stdio process configuration, never tool arguments."""
    try:
        from aecs4u_assistant_tools import ToolContext
    except ImportError as exc:
        raise RuntimeError(
            "Install the SISTER assistant extra (aecs4u-assistant-tools) to expose assistant tools."
        ) from exc

    principal_id = os.getenv("SISTER_MCP_PRINCIPAL_ID") or f"local:{getpass.getuser()}"
    configured_scopes = os.getenv("SISTER_MCP_SCOPES")
    scopes = (
        {scope.strip() for scope in configured_scopes.split(",") if scope.strip()}
        if configured_scopes is not None
        else {"sister:read"}
    )
    allow_writes = os.getenv("SISTER_MCP_ALLOW_WRITES", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    return ToolContext(
        principal_id=principal_id,
        scopes=scopes,
        attributes={"allow_sister_writes": allow_writes},
    )


def create_agent(
    model: Any,
    context: Any,
    *,
    policy: Any | None = None,
    audit_sink: Any | None = None,
    instructions: str = DEFAULT_AGENT_INSTRUCTIONS,
    name: str = "sister-assistant",
    **agent_options: Any,
) -> Any:
    """Create a host-model-backed PydanticAI agent with the SISTER tool service."""
    try:
        from aecs4u_assistant_tools.agent import create_agent as create_shared_agent
        from aecs4u_assistant_tools.agent import create_service_toolset
    except ImportError as exc:
        raise RuntimeError(
            "Install aecs4u-assistant-tools[agent] to create a SISTER LLM agent."
        ) from exc

    service = build_tool_service(policy=policy, audit_sink=audit_sink)
    toolset = create_service_toolset(service, context)
    return create_shared_agent(
        model,
        toolset,
        instructions=instructions,
        name=name,
        **agent_options,
    )
