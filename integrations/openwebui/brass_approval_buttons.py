"""
title: Brass Approval Buttons
author: brass
author_url: https://github.com/rykhalskyi
description: Shows Open WebUI status updates and native approval dialog for Brass.
version: 0.4
required_open_webui_version: 0.4.0
"""

# Brass Section — Open WebUI approval buttons (D-45).
#
# Brass emits a harmless content marker after an approval-required tool call:
#   <!-- brass:approval:{"id": "...", "preview": {...}, ...} -->
#
# It also converts Brass's streamed status chunks (``brass_status``) into
# Open WebUI status events so workflow/agent progress appears as small status
# lines above the assistant response. This filter strips the approval marker and
# asks for confirmation through Open WebUI's __event_call__ confirmation event.
# Using the tool_call payload renders the native Tool Permissions dialog with
# Allow/Deny buttons. After the decision the filter submits it to Brass's
# capability form endpoint and appends the result to the assistant message.

from __future__ import annotations

import html
import inspect
import json
import logging
import re
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

_MARKER_RE = re.compile(r"<!--\s*brass:approval:(.*?)\s*-->", re.DOTALL)
_MARKER_PREFIX = "brass:approval:"
_MAX_BUFFER_CHARS = 20_000
_CONFIRMATION_TIMEOUT_MS = 240_000
_DECISION_TIMEOUT_SECONDS = 120.0
_H1_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.DOTALL | re.IGNORECASE)
_RESULT_RE = re.compile(
    r"<h2[^>]*>\s*Result\s*</h2>\s*<pre[^>]*>(.*?)</pre>",
    re.DOTALL | re.IGNORECASE,
)
_TAG_RE = re.compile(r"<[^>]+>")

logger = logging.getLogger(__name__)


async def _emit_status(
    event_emitter: Any, description: str, done: bool = False
) -> None:
    if not callable(event_emitter):
        return
    try:
        result = event_emitter(
            {
                "type": "status",
                "data": {
                    "action": "brass",
                    "description": description,
                    "done": done,
                },
            }
        )
        if inspect.isawaitable(result):
            await result
    except Exception:
        logger.debug("failed to emit Open WebUI status", exc_info=True)


def _partial_marker_start(text: str) -> int | None:
    """Return the start index of an incomplete brass approval marker, if any."""
    index = text.rfind("<!--")
    if index == -1:
        return None
    tail = text[index + 4 :]
    if "-->" in tail:
        return None
    stripped = tail.lstrip()
    if not stripped:
        return index
    if _MARKER_PREFIX.startswith(stripped) or stripped.startswith(_MARKER_PREFIX):
        return index
    return None


def extract_approval_markers(content: str) -> tuple[str, list[dict[str, Any]]]:
    """Remove valid approval markers and return parsed payloads."""
    if not isinstance(content, str):
        return content, []
    payloads: list[dict[str, Any]] = []

    def replace(match: re.Match[str]) -> str:
        try:
            payload = json.loads(match.group(1))
        except (TypeError, ValueError):
            return match.group(0)
        if not isinstance(payload, dict):
            return match.group(0)
        payloads.append(payload)
        return ""

    cleaned = _MARKER_RE.sub(replace, content)
    return cleaned.strip(), payloads


def parse_approval_marker(content: str) -> tuple[str, dict[str, Any] | None]:
    """Return content with the first approval marker removed plus parsed payload."""
    cleaned, payloads = extract_approval_markers(content)
    return cleaned, payloads[0] if payloads else None


def transform_approval_content(content: str) -> str:
    """Strip approval markers from content."""
    cleaned, _ = extract_approval_markers(content)
    return cleaned


def _tool_name(approval: dict[str, Any]) -> str:
    server = str(approval.get("server") or "").strip()
    tool = str(approval.get("tool") or "").strip()
    if server and tool:
        return f"{server}__{tool}"
    return tool or server or "tool"


def build_confirmation_request(approval: dict[str, Any]) -> dict[str, Any]:
    """Build an Open WebUI confirmation event that renders the native Allow/Deny dialog."""
    preview = approval.get("preview")
    if not isinstance(preview, dict):
        preview = {"preview": preview}
    return {
        "type": "confirmation",
        "data": {
            "title": "Tool Permissions",
            "tool_call": {
                "id": str(approval.get("id") or _tool_name(approval)),
                "name": _tool_name(approval),
                "arguments": preview,
            },
            "timeout_ms": _CONFIRMATION_TIMEOUT_MS,
        },
    }


def _plain_text(fragment: str) -> str:
    return html.unescape(_TAG_RE.sub("", fragment)).strip()


def _parse_decision_page(document: str) -> tuple[str, str]:
    title_match = _H1_RE.search(document or "")
    title = _plain_text(title_match.group(1)) if title_match else ""
    result_match = _RESULT_RE.search(document or "")
    result = html.unescape(result_match.group(1)).strip() if result_match else ""
    return title, result


def format_decision_response(status_code: int, document: str) -> str:
    """Turn Brass's decision response page into a chat message fragment."""
    title, result = _parse_decision_page(document)
    if status_code >= 400:
        heading = title or "Approval request failed"
        return f"\n\n**{heading}.**"
    heading = title or "Approval decision submitted"
    if result:
        return f"\n\n**{heading}.**\n\n{result}"
    return f"\n\n**{heading}.**"


async def _post_decision_form(action: str, data: dict[str, str], timeout: float) -> Any:
    import httpx

    async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
        return await client.post(action, data=data, headers={"Accept": "text/html"})


def _decision_actions(approval: dict[str, Any], base_url: str) -> list[str]:
    action = str(approval.get("form_action") or "")
    if not action:
        return []
    actions: list[str] = []
    if base_url:
        parsed = urlsplit(action)
        candidate = base_url.rstrip("/") + parsed.path
        if parsed.query:
            candidate = f"{candidate}?{parsed.query}"
        actions.append(candidate)
    if action not in actions:
        actions.append(action)
    return actions


def _inline_ready(approval: dict[str, Any]) -> bool:
    return bool(
        approval.get("form_action")
        and approval.get("token")
        and approval.get("csrf")
    )


async def submit_decision(
    approval: dict[str, Any],
    decision: str,
    *,
    timeout: float = _DECISION_TIMEOUT_SECONDS,
    base_url: str = "",
) -> str:
    """Submit the approval decision to Brass's capability form endpoint."""
    if not _inline_ready(approval):
        return "\n\n_Approval cannot be submitted inline; use the Brass link above._"
    data = {
        "token": str(approval["token"]),
        "csrf": str(approval["csrf"]),
        "decision": decision,
    }
    last_error: Exception | None = None
    for action in _decision_actions(approval, base_url):
        try:
            response = await _post_decision_form(action, data, timeout)
        except Exception as exc:
            last_error = exc
            logger.warning(
                "Brass approval decision request to %s failed: %s: %s",
                action,
                type(exc).__name__,
                exc,
            )
            continue
        return format_decision_response(
            int(getattr(response, "status_code", 0) or 0),
            str(getattr(response, "text", "") or ""),
        )
    if last_error is not None:
        logger.warning(
            "All Brass approval decision requests failed: %s: %s",
            type(last_error).__name__,
            last_error,
        )
    return "\n\n**Approval was not submitted.** Use the Brass link above to review it."


async def request_confirmation(
    approval: dict[str, Any], event_call: Any
) -> tuple[str | None, str]:
    """Ask Open WebUI for Allow/Deny and return the decision or a status note."""
    if not callable(event_call):
        return None, ""
    try:
        result = event_call(build_confirmation_request(approval))
        if inspect.isawaitable(result):
            result = await result
    except Exception:
        return (
            None,
            "\n\n**Approval confirmation failed.** Use the Brass link above to review it.",
        )
    if result is True:
        return "approve", ""
    if result is False:
        return "deny", ""
    if isinstance(result, dict):
        error = result.get("error")
        if error:
            return None, f"\n\n**Approval not completed:** {error}"
    return None, "\n\n**Approval not completed.** Use the Brass link above to review it."


async def handle_approval(
    approval: dict[str, Any],
    event_call: Any,
    *,
    event_emitter: Any = None,
    base_url: str = "",
    timeout: float = _DECISION_TIMEOUT_SECONDS,
) -> str:
    if not callable(event_call) or not _inline_ready(approval):
        return ""
    decision, note = await request_confirmation(approval, event_call)
    if decision is None:
        return note
    if decision == "approve":
        await _emit_status(event_emitter, "Approved, continuing…", True)
    else:
        await _emit_status(event_emitter, "Denied.", True)
    return await submit_decision(
        approval, decision, base_url=base_url, timeout=timeout
    )


def _payload_key(approval: dict[str, Any]) -> str:
    approval_id = approval.get("id")
    if approval_id:
        return str(approval_id)
    return json.dumps(approval, sort_keys=True, default=str)


async def _resolve_markers(
    text: str,
    event_call: Any,
    seen: set[str] | None = None,
    *,
    event_emitter: Any = None,
    base_url: str = "",
    timeout: float = _DECISION_TIMEOUT_SECONDS,
) -> str:
    cleaned, payloads = extract_approval_markers(text)
    if not payloads:
        return text
    if seen is None:
        seen = set()
    additions: list[str] = []
    for payload in payloads:
        key = _payload_key(payload)
        if key in seen:
            continue
        seen.add(key)
        addition = await handle_approval(
            payload,
            event_call,
            event_emitter=event_emitter,
            base_url=base_url,
            timeout=timeout,
        )
        if addition:
            additions.append(addition)
    return f"{cleaned}{''.join(additions)}"


async def _transform_value(
    container: dict[str, Any],
    key: str,
    event_call: Any,
    seen: set[str],
    *,
    event_emitter: Any = None,
    base_url: str = "",
    timeout: float = _DECISION_TIMEOUT_SECONDS,
) -> None:
    value = container.get(key)
    if isinstance(value, str) and "brass:approval:" in value:
        container[key] = await _resolve_markers(
            value,
            event_call,
            seen,
            event_emitter=event_emitter,
            base_url=base_url,
            timeout=timeout,
        )


async def _transform_messages(
    messages: Any,
    event_call: Any,
    seen: set[str],
    *,
    event_emitter: Any = None,
    base_url: str = "",
    timeout: float = _DECISION_TIMEOUT_SECONDS,
) -> None:
    if not isinstance(messages, list):
        return
    for message in messages:
        if isinstance(message, dict):
            await _transform_value(
                message,
                "content",
                event_call,
                seen,
                event_emitter=event_emitter,
                base_url=base_url,
                timeout=timeout,
            )


class Filter:
    class Valves(BaseModel):
        brass_internal_url: str = Field(
            default="http://brass.brass.svc.cluster.local:8000",
            description=(
                "Brass base URL reachable from Open WebUI's backend. "
                "Leave empty to use the public form_action URL from Brass."
            ),
        )
        decision_timeout_seconds: float = Field(
            default=120.0,
            description="Timeout for submitting the approval decision to Brass.",
        )

    def __init__(self):
        self.valves = self.Valves()
        self._buffers: dict[str, str] = {}

    async def outlet(
        self,
        body: dict,
        __event_call__: Any = None,
        __event_emitter__: Any = None,
        **_: Any,
    ) -> dict:
        if not isinstance(body, dict):
            return body
        base_url = self.valves.brass_internal_url
        timeout = self.valves.decision_timeout_seconds
        seen: set[str] = set()
        await _transform_value(
            body,
            "content",
            __event_call__,
            seen,
            event_emitter=__event_emitter__,
            base_url=base_url,
            timeout=timeout,
        )
        await _transform_messages(
            body.get("messages"),
            __event_call__,
            seen,
            event_emitter=__event_emitter__,
            base_url=base_url,
            timeout=timeout,
        )
        for choice in body.get("choices") or []:
            if isinstance(choice, dict):
                message = choice.get("message")
                if isinstance(message, dict):
                    await _transform_value(
                        message,
                        "content",
                        __event_call__,
                        seen,
                        event_emitter=__event_emitter__,
                        base_url=base_url,
                        timeout=timeout,
                    )
                delta = choice.get("delta")
                if isinstance(delta, dict):
                    await _transform_value(
                        delta,
                        "content",
                        __event_call__,
                        seen,
                        event_emitter=__event_emitter__,
                        base_url=base_url,
                        timeout=timeout,
                    )
        return body

    async def stream(
        self,
        event: dict,
        __event_call__: Any = None,
        __event_emitter__: Any = None,
        **_: Any,
    ):
        if not isinstance(event, dict):
            return event
        status = event.pop("brass_status", None)
        if isinstance(status, dict):
            description = status.get("description")
            if isinstance(description, str) and description.strip():
                await _emit_status(
                    __event_emitter__,
                    description.strip(),
                    bool(status.get("done")),
                )
        choices = event.get("choices") or []
        key = str(event.get("id") or event.get("chat_id") or "_default")
        if len(self._buffers) > 128 and key not in self._buffers:
            self._buffers.clear()
        base_url = self.valves.brass_internal_url
        timeout = self.valves.decision_timeout_seconds
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            finish_reason = choice.get("finish_reason")
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                if finish_reason is not None:
                    pending = self._buffers.pop(key, "")
                    if pending:
                        delta = {"content": pending}
                        choice["delta"] = delta
                continue
            content = delta.get("content")
            buffered = self._buffers.get(key)
            if isinstance(content, str):
                combined = f"{buffered}{content}" if buffered else content
                if _MARKER_RE.search(combined):
                    if buffered:
                        self._buffers.pop(key, None)
                    delta["content"] = await _resolve_markers(
                        combined,
                        __event_call__,
                        event_emitter=__event_emitter__,
                        base_url=base_url,
                        timeout=timeout,
                    )
                elif (
                    _partial_marker_start(combined) is not None
                    and len(combined) <= _MAX_BUFFER_CHARS
                ):
                    self._buffers[key] = combined
                    delta["content"] = ""
                else:
                    if buffered:
                        self._buffers.pop(key, None)
                    delta["content"] = combined
            if finish_reason is not None:
                pending = self._buffers.pop(key, "")
                if pending:
                    existing = delta.get("content")
                    if isinstance(existing, str) and existing:
                        delta["content"] = f"{existing}{pending}"
                    else:
                        delta["content"] = pending
        return event
