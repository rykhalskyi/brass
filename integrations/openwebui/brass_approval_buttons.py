"""
title: Brass Approval Buttons
author: brass
author_url: https://github.com/rykhalskyi
description: Renders Brass approval messages with inline Approve/Deny buttons and fallback link.
version: 0.1
required_open_webui_version: 0.4.0
"""

# Brass Section — Open WebUI approval buttons (D-45).
#
# Brass emits a harmless content marker after an approval-required tool call:
#   <!-- brass:approval:{"id": "...", "preview": {...}, ...} -->
#
# This filter strips the marker and renders an approval card. When Brass includes
# inline form metadata (APPROVAL_INLINE_BUTTONS/APPROVAL_HTML_ENABLED), the card
# posts directly to the Brass fallback decision endpoint with a capability token
# and CSRF token. Otherwise the hosted fallback link from the marker is kept.
#
# Install: Open WebUI Admin Panel -> Functions -> Create, paste this file, Save,
# then enable it globally or on the `brass` model. Functions persist in the
# Open WebUI data PVC (same workflow as brass_conversation_id.py).

from __future__ import annotations

import html
import json
import re
from typing import Any

_MARKER_RE = re.compile(r"<!--\s*brass:approval:(.*?)\s*-->", re.DOTALL)
_MARKER_PREFIX = "brass:approval:"
_MAX_BUFFER_CHARS = 20_000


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


def parse_approval_marker(content: str) -> tuple[str, dict[str, Any] | None]:
    """Return content with the first approval marker removed plus parsed payload."""
    if not isinstance(content, str):
        return content, None
    match = _MARKER_RE.search(content)
    if match is None:
        return content, None
    try:
        payload = json.loads(match.group(1))
    except (TypeError, ValueError):
        return content, None
    if not isinstance(payload, dict):
        return content, None
    cleaned = (content[: match.start()] + content[match.end() :]).strip()
    return cleaned, payload


def render_approval_card(approval: dict[str, Any]) -> str:
    tool = f"{approval.get('server', '')}__{approval.get('tool', '')}"
    preview = html.escape(
        json.dumps(approval.get("preview") or {}, indent=2, sort_keys=True, default=str)
    )
    lines = [
        "<div class=\"brass-approval\">",
        f"<p><strong>Approval required:</strong> <code>{html.escape(tool)}</code></p>",
        f"<pre>{preview}</pre>",
        f"<p><strong>Expires:</strong> {html.escape(str(approval.get('expires_at', '')))}</p>",
    ]
    form_action = approval.get("form_action")
    link_token = approval.get("token")
    csrf = approval.get("csrf")
    if approval.get("inline") and form_action and link_token and csrf:
        action = html.escape(str(form_action), quote=True)
        token_value = html.escape(str(link_token), quote=True)
        csrf_value = html.escape(str(csrf), quote=True)
        lines.extend(
            [
                f'<form method="post" action="{action}">',
                f'<input type="hidden" name="token" value="{token_value}">',
                f'<input type="hidden" name="csrf" value="{csrf_value}">',
                '<button type="submit" name="decision" value="approve">Approve</button>',
                '<button type="submit" name="decision" value="deny">Deny</button>',
                "</form>",
            ]
        )
    fallback_url = approval.get("fallback_url")
    if fallback_url:
        lines.append(
            f'<p><a href="{html.escape(str(fallback_url), quote=True)}">Review and approve</a></p>'
        )
    lines.append("</div>")
    return "\n".join(lines)


def transform_approval_content(content: str) -> str:
    if not isinstance(content, str):
        return content

    def replace(match: re.Match[str]) -> str:
        try:
            payload = json.loads(match.group(1))
        except (TypeError, ValueError):
            return match.group(0)
        if not isinstance(payload, dict):
            return match.group(0)
        return "\n\n" + render_approval_card(payload)

    return _MARKER_RE.sub(replace, content).strip()


def _transform_value(container: dict[str, Any], key: str) -> bool:
    value = container.get(key)
    if isinstance(value, str) and "brass:approval:" in value:
        container[key] = transform_approval_content(value)
        return True
    return False


def _transform_messages(messages: Any) -> None:
    if not isinstance(messages, list):
        return
    for message in messages:
        if isinstance(message, dict):
            _transform_value(message, "content")


class Filter:
    def __init__(self):
        self._buffers: dict[str, str] = {}

    async def outlet(self, body: dict) -> dict:
        if not isinstance(body, dict):
            return body
        _transform_value(body, "content")
        _transform_messages(body.get("messages"))
        for choice in body.get("choices") or []:
            if isinstance(choice, dict):
                message = choice.get("message")
                if isinstance(message, dict):
                    _transform_value(message, "content")
                delta = choice.get("delta")
                if isinstance(delta, dict):
                    _transform_value(delta, "content")
        return body

    async def stream(self, event: dict):
        if not isinstance(event, dict):
            return event
        choices = event.get("choices") or []
        key = str(event.get("id") or event.get("chat_id") or "_default")
        if len(self._buffers) > 128 and key not in self._buffers:
            self._buffers.clear()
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
                if buffered:
                    combined = buffered + content
                    if _MARKER_RE.search(combined):
                        self._buffers.pop(key, None)
                        delta["content"] = transform_approval_content(combined)
                    elif _partial_marker_start(combined) is not None and len(
                        combined
                    ) <= _MAX_BUFFER_CHARS:
                        self._buffers[key] = combined
                        delta["content"] = ""
                    else:
                        self._buffers.pop(key, None)
                        delta["content"] = combined
                elif _MARKER_RE.search(content):
                    delta["content"] = transform_approval_content(content)
                elif (
                    _partial_marker_start(content) is not None
                    and len(content) <= _MAX_BUFFER_CHARS
                ):
                    self._buffers[key] = content
                    delta["content"] = ""
            if finish_reason is not None:
                pending = self._buffers.pop(key, "")
                if pending:
                    existing = delta.get("content")
                    if isinstance(existing, str) and existing:
                        delta["content"] = f"{existing}{pending}"
                    else:
                        delta["content"] = pending
        return event
