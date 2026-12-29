"""Sanitize tool arguments for approval previews and public API payloads."""

import json
import re
from typing import Any

_MAX_STRING_CHARS = 300
_MAX_DEPTH = 5
_MAX_ITEMS = 20
_MAX_PREVIEW_CHARS = 2_000

_SENSITIVE_KEY_RE = re.compile(
    r"(token|secret|password|passwd|authorization|auth|credential|cookie|session|"
    r"api[_-]?key|private[_-]?key|access[_-]?key|client[_-]?secret)",
    re.IGNORECASE,
)
_SECRET_VALUE_RE = re.compile(
    r"("
    r"ghp_[A-Za-z0-9]{8,}"
    r"|github_pat_[A-Za-z0-9_]{8,}"
    r"|pln_[A-Za-z0-9_\-]{6,}"
    r"|ragt_[A-Za-z0-9_\-]{6,}"
    r"|sk-[A-Za-z0-9_\-]{8,}"
    r"|Bearer\s+[A-Za-z0-9._~+/=\-]{4,}"
    r")"
)
_URL_CREDENTIALS_RE = re.compile(
    r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@"
)
_AUTH_HEADER_RE = re.compile(
    r"((?:authorization|proxy-authorization)[\"']?\s*[:=]\s*[\"']?)"
    r"(?:(?:basic|bearer|token|digest)\s+)?[^\s\"',}]+",
    re.IGNORECASE,
)
_SENSITIVE_ASSIGNMENT_RE = re.compile(
    r"\b([A-Za-z0-9_-]*(?:token|secret|password|passwd|api[_-]?key|"
    r"private[_-]?key|access[_-]?key|credential)[A-Za-z0-9_-]*)="
    r"([^\s\"']+)",
    re.IGNORECASE,
)


def _redact_value_patterns(text: str) -> str:
    text = _URL_CREDENTIALS_RE.sub(r"\1[redacted]@", text)
    text = _AUTH_HEADER_RE.sub(r"\1[redacted]", text)
    text = _SENSITIVE_ASSIGNMENT_RE.sub(r"\1=[redacted]", text)
    return _SECRET_VALUE_RE.sub("[redacted]", text)


def _truncate(value: str, limit: int = _MAX_STRING_CHARS) -> str:
    if len(value) <= limit:
        return value
    return f"{value[:limit]}...[truncated {len(value) - limit} chars]"


def _sanitize_string(value: str) -> str:
    return _truncate(_redact_value_patterns(value))


def _sanitize_value(value: Any, depth: int) -> Any:
    if depth > _MAX_DEPTH:
        return "[truncated]"
    if isinstance(value, str):
        return _sanitize_string(value)
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= _MAX_ITEMS:
                result["_truncated_keys"] = len(value) - _MAX_ITEMS
                break
            key_text = str(key)
            if _SENSITIVE_KEY_RE.search(key_text):
                result[_sanitize_string(key_text)] = "[redacted]"
            else:
                result[_sanitize_string(key_text)] = _sanitize_value(item, depth + 1)
        return result
    if isinstance(value, list):
        items = [_sanitize_value(item, depth + 1) for item in value[:_MAX_ITEMS]]
        if len(value) > _MAX_ITEMS:
            items.append(f"...[truncated {len(value) - _MAX_ITEMS} items]")
        return items
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    return _sanitize_string(str(value))


def sanitize_arguments(arguments: Any) -> Any:
    """Return a redacted, bounded copy of tool arguments for display/storage."""
    if not isinstance(arguments, dict):
        return {"value": _sanitize_value(arguments, 0)}
    sanitized = _sanitize_value(arguments, 0)
    try:
        encoded = json.dumps(sanitized, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        encoded = ""
    if len(encoded) <= _MAX_PREVIEW_CHARS:
        return sanitized
    return {
        "_truncated": True,
        "preview": encoded[:_MAX_PREVIEW_CHARS] + "...[truncated]",
    }


_APPROVAL_MARKER_RE = re.compile(r"<!--\s*brass:approval:.*?-->", re.DOTALL)
_APPROVAL_LINK_LINE_RE = re.compile(
    r"(?m)^\s*\[Review and approve\]\([^)]*\)\s*$", re.IGNORECASE
)
_QUERY_TOKEN_RE = re.compile(r"([?&#](?:token|csrf)=)[^&\s)\]]+", re.IGNORECASE)
_DISPLAY_APPROVAL_FIELDS = (
    "id",
    "status",
    "server",
    "tool",
    "preview",
    "expires_at",
    "decided_by",
    "reason",
    "workflow_id",
    "node_id",
)


def scrub_approval_secrets(value: str) -> str:
    """Remove approval markers/capability values before logging or persistence."""
    if not isinstance(value, str):
        return value
    text = _APPROVAL_MARKER_RE.sub("[approval requested]", value)
    return _QUERY_TOKEN_RE.sub(r"\1[redacted]", text)


def sanitize_stored_chat_content(content: str) -> str:
    """Return assistant content safe for conversation-history storage/display."""
    if not isinstance(content, str):
        return ""
    had_marker = bool(_APPROVAL_MARKER_RE.search(content))
    text = _APPROVAL_MARKER_RE.sub("", content)
    text = _APPROVAL_LINK_LINE_RE.sub("", text)
    text = scrub_approval_secrets(text)
    if had_marker:
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def sanitize_approval_metadata(approval: Any) -> dict[str, Any] | None:
    """Keep only display-safe approval fields (no capability tokens or URLs)."""
    if not isinstance(approval, dict):
        return None
    clean: dict[str, Any] = {}
    for key in _DISPLAY_APPROVAL_FIELDS:
        if key not in approval or approval[key] is None:
            continue
        value = approval[key]
        if key == "preview":
            clean[key] = _sanitize_value(value, 0)
        else:
            clean[key] = str(value)
    return clean or None


_ROUTE_DISPLAY_FIELDS = ("agent_id", "workflow_id", "reason")
_ROUTE_NUMERIC_FIELDS = ("confidence",)
_ROUTE_INT_FIELDS = ("tier",)
_ROUTE_BOOL_FIELDS = ("switched",)


def sanitize_route_metadata(route: Any) -> dict[str, Any] | None:
    """Keep only display-safe router decision fields for history/API responses."""
    if not isinstance(route, dict):
        return None
    clean: dict[str, Any] = {}
    for key in _ROUTE_DISPLAY_FIELDS:
        value = route.get(key)
        if value is not None:
            clean[key] = redact_text(value, 128)
    for key in _ROUTE_NUMERIC_FIELDS:
        value = route.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            clean[key] = float(value)
    for key in _ROUTE_INT_FIELDS:
        value = route.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            clean[key] = value
    for key in _ROUTE_BOOL_FIELDS:
        value = route.get(key)
        if isinstance(value, bool):
            clean[key] = value
    return clean or None


def sanitize_activity(activity: Any, *, limit: int = 100) -> list[dict[str, Any]]:
    """Bound and redact streamed status/activity meta messages for display/storage."""
    if not isinstance(activity, list):
        return []
    clean: list[dict[str, Any]] = []
    for item in activity[-limit:]:
        if not isinstance(item, dict):
            continue
        text = redact_text(item.get("text"), 300)
        if not text:
            continue
        entry: dict[str, Any] = {
            "kind": redact_text(item.get("kind") or "status", 32),
            "text": text,
            "done": bool(item.get("done")),
        }
        created_at = item.get("created_at")
        if isinstance(created_at, str) and created_at:
            entry["created_at"] = created_at[:64]
        clean.append(entry)
    return clean


def redact_text(value: Any, limit: int = 200) -> str:
    """Return a one-line, secret-redacted, bounded string for user-facing progress."""
    text = _redact_value_patterns(scrub_approval_secrets(str(value)))
    text = " ".join(text.replace("\x00", " ").split())
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return f"{text[: limit - 3]}..."
