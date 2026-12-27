"""Structured, secret-safe auditing for tool execution and security decisions."""

import copy
import hashlib
import json
import logging
from collections import deque
from datetime import UTC, datetime
from typing import Any

from ..security.context import UserContext
from .tracing import span

audit_logger = logging.getLogger("brass.audit")

_MAX_IDENTIFIER_CHARS = 128
_MAX_REASON_CHARS = 200
_MAX_RECENT_EVENTS = 500

_recent_events: deque[dict[str, Any]] = deque(maxlen=_MAX_RECENT_EVENTS)


def recent_audit_events(
    *, limit: int = 100, event: str | None = None
) -> tuple[list[dict[str, Any]], int]:
    """Return the most recent in-process audit records (newest first) and total matching."""
    bounded = max(1, min(int(limit), _MAX_RECENT_EVENTS))
    records = list(_recent_events)
    if event:
        records = [record for record in records if record.get("event") == event]
    total = len(records)
    return [copy.deepcopy(record) for record in reversed(records[-bounded:])], total


def clear_recent_audit_events() -> None:
    """Test/helper reset for the process-local audit ring buffer."""
    _recent_events.clear()


def sanitize_text(value: Any, limit: int) -> str:
    text = "".join(char if char.isprintable() else " " for char in str(value))
    return text[:limit]


def arguments_digest(arguments: Any) -> str:
    if isinstance(arguments, str):
        payload = arguments
    else:
        payload = json.dumps(arguments or {}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _emit(record: dict[str, Any], span_name: str) -> dict[str, Any]:
    audit_logger.info("audit %s", json.dumps(record, sort_keys=True, separators=(",", ":")))
    buffered = copy.deepcopy(record)
    buffered["timestamp"] = datetime.now(UTC).isoformat()
    _recent_events.append(buffered)
    with span(span_name, metadata=record):
        pass
    return record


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
    sandbox_id: str | None = None,
    workflow_id: str | None = None,
    node_id: str | None = None,
) -> dict[str, Any]:
    user = user or UserContext()
    record: dict[str, Any] = {
        "event": "tool_call",
        "request_id": sanitize_text(request_id, _MAX_IDENTIFIER_CHARS)
        if request_id is not None
        else None,
        "conversation_id": sanitize_text(conversation_id, _MAX_IDENTIFIER_CHARS)
        if conversation_id is not None
        else None,
        "agent_id": sanitize_text(agent_id, _MAX_IDENTIFIER_CHARS),
        "actor": user.actor,
        "auth_method": user.auth_method,
        "server": sanitize_text(server, _MAX_IDENTIFIER_CHARS) if server is not None else None,
        "tool": sanitize_text(tool, _MAX_IDENTIFIER_CHARS),
        "args_digest": arguments_digest(arguments),
        "outcome": sanitize_text(outcome, _MAX_IDENTIFIER_CHARS),
        "latency_ms": round(latency_ms, 3),
    }
    for key, value in (
        ("sandbox_id", sandbox_id),
        ("workflow_id", workflow_id),
        ("node_id", node_id),
    ):
        if value is not None:
            record[key] = sanitize_text(value, _MAX_IDENTIFIER_CHARS)
    if error_type:
        record["error_type"] = sanitize_text(error_type, _MAX_IDENTIFIER_CHARS)
    if reason:
        record["reason"] = sanitize_text(reason, _MAX_REASON_CHARS)
    return _emit(record, "audit.tool_call")


def audit_security_event(
    *,
    event: str,
    outcome: str,
    user: UserContext | None = None,
    actor: str | None = None,
    auth_method: str | None = None,
    reason: str | None = None,
    agent_id: str | None = None,
    resource: str | None = None,
    path: str | None = None,
    method: str | None = None,
    request_id: str | None = None,
    conversation_id: str | None = None,
    sandbox_id: str | None = None,
    workflow_id: str | None = None,
    node_id: str | None = None,
    approval_id: str | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "event": sanitize_text(event, _MAX_IDENTIFIER_CHARS),
        "outcome": sanitize_text(outcome, _MAX_IDENTIFIER_CHARS),
        "actor": user.actor if user is not None else (actor or "anonymous"),
        "auth_method": user.auth_method if user is not None else (auth_method or "unknown"),
    }
    for key, value in (
        ("agent_id", agent_id),
        ("resource", resource),
        ("path", path),
        ("method", method),
        ("request_id", request_id),
        ("conversation_id", conversation_id),
        ("sandbox_id", sandbox_id),
        ("workflow_id", workflow_id),
        ("node_id", node_id),
        ("approval_id", approval_id),
    ):
        if value is not None:
            record[key] = sanitize_text(value, _MAX_IDENTIFIER_CHARS)
    if reason:
        record["reason"] = sanitize_text(reason, _MAX_REASON_CHARS)
    return _emit(record, "audit.security_event")


def _audit_detail(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (list, tuple)):
        return [
            sanitize_text(item, _MAX_IDENTIFIER_CHARS) if item is not None else None
            for item in list(value)[:50]
        ]
    return sanitize_text(value, _MAX_IDENTIFIER_CHARS)


def audit_admin_event(
    *,
    event: str,
    outcome: str,
    actor: str | None = None,
    role: str | None = None,
    reason: str | None = None,
    resource: str | None = None,
    path: str | None = None,
    method: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    actor_value = actor or "anonymous"
    record: dict[str, Any] = {
        "event": sanitize_text(event, _MAX_IDENTIFIER_CHARS),
        "outcome": sanitize_text(outcome, _MAX_IDENTIFIER_CHARS),
        "actor": sanitize_text(actor_value, _MAX_IDENTIFIER_CHARS),
        "auth_method": "admin_bearer" if actor_value != "anonymous" else "unknown",
    }
    if role is not None:
        record["role"] = sanitize_text(role, _MAX_IDENTIFIER_CHARS)
    for key, value in (("resource", resource), ("path", path), ("method", method)):
        if value is not None:
            record[key] = sanitize_text(value, _MAX_IDENTIFIER_CHARS)
    if reason:
        record["reason"] = sanitize_text(reason, _MAX_REASON_CHARS)
    if details:
        for key, value in details.items():
            if isinstance(key, str) and key:
                record[sanitize_text(key, _MAX_IDENTIFIER_CHARS)] = _audit_detail(value)
    return _emit(record, f"audit.{record['event']}")


def audit_admin_action(
    *,
    outcome: str,
    actor: str,
    role: str | None = None,
    resource: str | None = None,
    reason: str | None = None,
    path: str | None = None,
    method: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return audit_admin_event(
        event="admin_action",
        outcome=outcome,
        actor=actor,
        role=role,
        resource=resource,
        reason=reason,
        path=path,
        method=method,
        details=details,
    )
