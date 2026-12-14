"""Structured, secret-safe auditing for tool execution (Phase 4.5)."""

import hashlib
import json
import logging
from typing import Any

from ..security.context import UserContext
from .tracing import span

audit_logger = logging.getLogger("brass.audit")


def arguments_digest(arguments: Any) -> str:
    if isinstance(arguments, str):
        payload = arguments
    else:
        payload = json.dumps(arguments or {}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def audit_tool_call(
    *,
    request_id: str | None,
    conversation_id: str | None,
    agent_id: str,
    user: UserContext | None,
    server: str | None,
    tool: str,
    arguments: Any,
    outcome: str,
    latency_ms: float,
    error_type: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    user = user or UserContext()
    record: dict[str, Any] = {
        "event": "tool_call",
        "request_id": request_id,
        "conversation_id": conversation_id,
        "agent_id": agent_id,
        "actor": user.actor,
        "auth_method": user.auth_method,
        "server": server,
        "tool": tool,
        "args_digest": arguments_digest(arguments),
        "outcome": outcome,
        "latency_ms": round(latency_ms, 3),
    }
    if error_type:
        record["error_type"] = error_type
    if reason:
        record["reason"] = reason
    audit_logger.info("audit %s", json.dumps(record, sort_keys=True, separators=(",", ":")))
    with span("audit.tool_call", metadata=record):
        pass
    return record
