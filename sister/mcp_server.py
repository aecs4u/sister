"""SISTER operations exposed through the shared assistant tool service."""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from .environment import load_environment

load_environment()

from .client import VisuraClient  # noqa: E402
from .query_forms import QUERY_FORMS, get_query_form, validate_params  # noqa: E402

PREVIEW_TTL_SECONDS = 15 * 60
MAX_PREVIEWS = 100
_SIDE_EFFECT_WARNING = (
    "This sends a request to the SISTER portal. Depending on the operation, it may incur fees and may require a human "
    "to solve a CAPTCHA."
)


@dataclass(frozen=True)
class PreparedQuery:
    command: str
    params: dict[str, str]
    created_at: float
    principal_id: str | None = None


_prepared_queries: dict[str, PreparedQuery] = {}


def _client() -> VisuraClient:
    return VisuraClient(
        base_url=os.getenv("VISURA_API_URL"),
        api_key=os.getenv("VISURA_API_KEY") or os.getenv("API_KEY"),
    )


def _normalise_params(params: dict[str, Any]) -> dict[str, str]:
    if not isinstance(params, dict):
        raise ValueError("params must be an object mapping query parameter names to values")

    normalized: dict[str, str] = {}
    for name, value in params.items():
        if value is None:
            continue
        if isinstance(value, bool):
            normalized[str(name)] = "true" if value else "false"
        elif isinstance(value, (str, int, float)):
            normalized[str(name)] = str(value)
        else:
            raise ValueError(f"parameter {name!r} must be a string, number, or boolean")
    return normalized


def _query_description(spec) -> dict[str, Any]:
    fields = []
    seen: set[str] = set()
    for field in spec.fields:
        if field.param in seen:
            continue
        seen.add(field.param)
        fields.append(
            {
                "name": field.param,
                "type": field.kind,
                "description": field.help,
                "choices": field.choices,
                "required": field.param in spec.required,
                "requires": list(field.requires) if field.requires else None,
            }
        )
    return {
        "command": spec.command,
        "description": spec.summary,
        "api_path": f"/api/v1{spec.path}",
        "requests_documents": spec.documents or None,
        "paid": spec.paid,
        "parameters": fields,
        "required_any": [list(group) for group in spec.required_any],
    }


def _prune_previews(now: float) -> None:
    expired = [key for key, value in _prepared_queries.items() if now - value.created_at > PREVIEW_TTL_SECONDS]
    for key in expired:
        _prepared_queries.pop(key, None)

    while len(_prepared_queries) > MAX_PREVIEWS:
        oldest = min(_prepared_queries, key=lambda key: _prepared_queries[key].created_at)
        _prepared_queries.pop(oldest, None)


def list_queries() -> list[dict[str, Any]]:
    """List supported SISTER query commands and their parameters."""
    return [_query_description(QUERY_FORMS[name]) for name in sorted(QUERY_FORMS)]


def preview_query(
    command: str,
    params: dict[str, Any],
    *,
    principal_id: str | None = None,
) -> dict[str, Any]:
    """Validate a query locally and prepare a short-lived submission preview."""
    spec = get_query_form(command)
    if spec is None:
        return {
            "valid": False,
            "error": f"Unknown query command: {command}",
            "available_commands": sorted(QUERY_FORMS),
        }

    try:
        normalized = _normalise_params(params)
    except ValueError as exc:
        return {"valid": False, "command": spec.command, "error": str(exc)}

    allowed = {field.param for field in spec.fields}
    unknown = sorted(set(normalized) - allowed)
    if unknown:
        return {
            "valid": False,
            "command": spec.command,
            "error": f"Unknown parameters for '{spec.command}': {', '.join(unknown)}",
        }

    try:
        validate_params(spec.command, normalized)
    except ValueError as exc:
        return {
            "valid": False,
            "command": spec.command,
            "description": spec.summary,
            "api_path": f"/api/v1{spec.path}",
            "error": str(exc),
            "requirements": {
                "required": list(spec.required),
                "required_any": [list(group) for group in spec.required_any],
            },
        }

    now = time.monotonic()
    _prune_previews(now)
    preview_id = uuid4().hex
    _prepared_queries[preview_id] = PreparedQuery(spec.command, normalized, now, principal_id)
    _prune_previews(now)
    return {
        "valid": True,
        "preview_id": preview_id,
        "expires_in_seconds": PREVIEW_TTL_SECONDS,
        "command": spec.command,
        "description": spec.summary,
        "api_path": f"/api/v1{spec.path}",
        "paid": spec.paid,
        "parameters": normalized,
        "side_effects": _SIDE_EFFECT_WARNING,
        "submit_requires_explicit_confirmation": True,
    }


async def submit_query(
    preview_id: str,
    confirm_submission: bool,
    force: bool = False,
    *,
    principal_id: str | None = None,
) -> dict[str, Any]:
    """Submit an exact preview only after explicit user confirmation."""
    now = time.monotonic()
    _prune_previews(now)
    prepared = _prepared_queries.get(preview_id)
    if prepared is None or prepared.principal_id != principal_id:
        return {
            "submitted": False,
            "error": "Preview not found or expired. Call preview_query again before submitting.",
        }
    if not confirm_submission:
        return {
            "submitted": False,
            "preview_id": preview_id,
            "error": "Submission refused. Ask the user to confirm this exact query first.",
        }

    spec = QUERY_FORMS[prepared.command]
    if spec.paid:
        return {
            "submitted": False,
            "preview_id": preview_id,
            "paid": True,
            "error": "Paid inspections must go through the signed-in admin review flow.",
        }

    # Consume the preview before network I/O so the same token cannot submit twice.
    _prepared_queries.pop(preview_id, None)
    async with _client() as client:
        result = await client.submit(
            prepared.command,
            prepared.params,
            force=force,
            reuse_previous=not force,
        )

    ids = VisuraClient.request_ids(result)
    cached_results = result.get("cached_results") or []
    stale = bool(result.get("stale")) or any(item.get("stale") for item in cached_results)
    used_previous_result = (
        result.get("status") == "cached"
        or bool(cached_results)
        or stale
        or (result.get("timestamp") is not None and "data" in result)
    )
    new_request_sent = result.get("status") in {"queued", "processing"} or (bool(ids) and not used_previous_result)
    return {
        "submitted": new_request_sent,
        "used_previous_result": used_previous_result,
        "stale": stale,
        "status": result.get("status", "unknown"),
        "request_ids": ids,
        **(
            {
                "flow_id": result["flow_id"],
                "admin_review": f"/admin/mortgage-searches/{result['flow_id']}",
            }
            if result.get("flow_id") is not None
            else {}
        ),
        "message": (
            "New request(s) accepted; some results were reused."
            if new_request_sent and used_previous_result
            else (
                "A previous result was returned; no new request was sent."
                if used_previous_result
                else result.get("message", "SISTER accepted the query.")
            )
        ),
        "force": force,
    }


async def start_mortgage_search(
    provincia: str,
    codice_fiscale: str,
    confirm_start: bool,
) -> dict[str, Any]:
    """Start the persona-fisica preview; paid steps remain in the admin web flow."""
    if not confirm_start:
        return {"started": False, "error": "Preview start requires explicit user confirmation."}
    from .fiscal_code import valid_codice_fiscale

    if not valid_codice_fiscale(codice_fiscale):
        return {"started": False, "error": "Invalid codice fiscale."}
    async with _client() as client:
        result = await client.mortgage_search_start(provincia=provincia, codice_fiscale=codice_fiscale)
    return {"started": True, **result, "paid_confirmation_available_here": False}


async def mortgage_search_status(flow_id: int) -> dict[str, Any]:
    """Read the preview, typed formalità, pending requests, and paid-action recovery state."""
    async with _client() as client:
        return await client.mortgage_search_status(flow_id)


async def mortgage_search_quote(
    flow_id: int,
    step: str = "accept",
    ordinals: list[int] | None = None,
    ordinal: int | None = None,
    portal_request_id: str | None = None,
    document_format: str = "PDF",
) -> dict[str, Any]:
    """Read a mortgage-search quote; this tool never confirms paid actions."""
    async with _client() as client:
        return await client.mortgage_search_quote(
            flow_id,
            step=step,
            ordinals=ordinals,
            ordinal=ordinal,
            portal_request_id=portal_request_id,
            format=document_format,
        )


async def get_request(request_id: str) -> dict[str, Any]:
    """Read the current status and result data for a SISTER request ID."""
    async with _client() as client:
        return await client.get_result(request_id)


async def search_history(
    provincia: str | None = None,
    comune: str | None = None,
    foglio: str | None = None,
    particella: str | None = None,
    tipo_catasto: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Search stored SISTER response history; results can contain sensitive data."""
    if not 1 <= limit <= 50:
        return {"error": "limit must be between 1 and 50"}
    async with _client() as client:
        return await client.history(
            provincia=provincia,
            comune=comune,
            foglio=foglio,
            particella=particella,
            tipo_catasto=tipo_catasto,
            limit=limit,
        )


async def sister_health() -> dict[str, Any]:
    """Check whether the configured SISTER API is reachable and healthy."""
    async with _client() as client:
        return await client.health()


def create_server(
    context_resolver: Any | None = None,
    *,
    service: Any | None = None,
    policy: Any | None = None,
    audit_sink: Any | None = None,
) -> Any:
    """Build the shared assistant-tools MCP server for SISTER's typed tools."""
    try:
        from aecs4u_assistant_tools.mcp_server import create_mcp_server
    except ImportError as exc:
        raise RuntimeError("Install aecs4u-assistant-tools[mcp] to enable the SISTER MCP server.") from exc

    from .assistant import build_tool_service, local_mcp_context

    return create_mcp_server(
        service if service is not None else build_tool_service(policy=policy, audit_sink=audit_sink),
        context_resolver if context_resolver is not None else local_mcp_context,
        name="SISTER",
        version="1.2.0",
        instructions=(
            "Use list_queries and preview_query before submitting. Writes require host authorization, "
            "and the exact-request confirmation argument. The client should request user confirmation "
            "for the exact action before setting that argument. Paid inspections remain "
            "in SISTER's signed-in admin review flow."
        ),
    )


def run() -> None:
    """Run the shared assistant-tools MCP server over local stdio."""
    try:
        from aecs4u_assistant_tools.mcp_server import run_stdio
    except ImportError as exc:
        raise SystemExit("Install the SISTER MCP extra: uv sync --extra mcp") from exc

    asyncio.run(run_stdio(create_server()))


if __name__ == "__main__":
    run()
