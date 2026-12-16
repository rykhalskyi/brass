"""
title: Brass Approval Buttons
author: brass
author_url: https://github.com/rykhalskyi
description: Renders Brass approval messages as Open WebUI embeds with buttons and fallback link.
version: 0.2
required_open_webui_version: 0.4.0
"""

# Brass Section — Open WebUI approval buttons (D-45).
#
# Brass emits a harmless content marker after an approval-required tool call:
#   <!-- brass:approval:{"id": "...", "preview": {...}, ...} -->
#
# Open WebUI renders assistant markdown with HTML sanitized/escaped, so raw HTML
# in the content does not render as buttons. This filter instead strips the
# marker and emits an Open WebUI "embeds" event containing a small HTML document
# rendered in an allow-forms iframe with Approve/Deny buttons posting to Brass.
#
# Install: Open WebUI Admin Panel -> Functions -> Create, paste this file, Save,
# then enable it globally or on the `brass` model.

from __future__ import annotations

import html
import inspect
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


def render_approval_embed(approval: dict[str, Any]) -> str:
    """Render a self-contained HTML document for an Open WebUI iframe embed."""
    tool = f"{approval.get('server', '')}__{approval.get('tool', '')}"
    preview = html.escape(
        json.dumps(approval.get("preview") or {}, indent=2, sort_keys=True, default=str)
    )
    parts = [
        "<!doctype html><html><head><meta charset='utf-8'>",
        "<style>",
        "html,body{margin:0;padding:0;font-family:system-ui,sans-serif;color:#111;background:#fff}",
        ".wrap{padding:10px 12px}",
        "p{margin:4px 0}",
        "pre{background:#f4f4f4;padding:8px;overflow:auto;white-space:pre-wrap;"
        "margin:6px 0;font-size:12px}",
        "button{padding:6px 14px;margin-right:8px;cursor:pointer}",
        ".deny{background:#fee}",
        ".meta{font-size:12px;color:#555}",
        "a{color:#2563eb}",
        "</style></head><body><div class='wrap'>",
        f"<p><strong>Approval required:</strong> <code>{html.escape(tool)}</code></p>",
        f"<pre>{preview}</pre>",
        f"<p class='meta'>Expires: {html.escape(str(approval.get('expires_at', '')))}</p>",
    ]
    form_action = approval.get("form_action")
    link_token = approval.get("token")
    csrf = approval.get("csrf")
    if approval.get("inline") and form_action and link_token and csrf:
        action = html.escape(str(form_action), quote=True)
        token_value = html.escape(str(link_token), quote=True)
        csrf_value = html.escape(str(csrf), quote=True)
        parts.extend(
            [
                f'<form method="post" action="{action}" target="_self">',
                f'<input type="hidden" name="token" value="{token_value}">',
                f'<input type="hidden" name="csrf" value="{csrf_value}">',
                '<button type="submit" name="decision" value="approve">Approve</button>',
                '<button type="submit" name="decision" value="deny" class="deny">Deny</button>',
                "</form>",
            ]
        )
    fallback_url = approval.get("fallback_url")
    if fallback_url:
        href = html.escape(str(fallback_url), quote=True)
        parts.append(
            f'<p><a href="{href}" target="_blank" rel="noopener noreferrer">'
            "Review and approve in Brass</a></p>"
        )
    parts.append("</div></body></html>")
    return "".join(parts)


def render_approval_card(approval: dict[str, Any]) -> str:
    """Backwards-compatible alias for the embed HTML renderer."""
    return render_approval_embed(approval)


def transform_approval_content(content: str) -> str:
    """Strip approval markers from content (for unit tests/compatibility)."""
    cleaned, _ = extract_approval_markers(content)
    return cleaned


def _transform_value(container: dict[str, Any], key: str) -> list[dict[str, Any]]:
    value = container.get(key)
    if isinstance(value, str) and "brass:approval:" in value:
        cleaned, payloads = extract_approval_markers(value)
        container[key] = cleaned
        return payloads
    return []


def _transform_messages(messages: Any) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    if not isinstance(messages, list):
        return payloads
    for message in messages:
        if isinstance(message, dict):
            payloads.extend(_transform_value(message, "content"))
    return payloads


async def _emit_embeds(
    event_emitter: Any, payloads: list[dict[str, Any]]
) -> None:
    if not payloads or not callable(event_emitter):
        return
    embeds = [render_approval_embed(payload) for payload in payloads]
    try:
        result = event_emitter({"type": "embeds", "data": {"embeds": embeds}})
        if inspect.isawaitable(result):
            await result
    except Exception:
        # Rendering fallback link in the message must still work if embeds fail.
        return


class Filter:
    def __init__(self):
        self._buffers: dict[str, str] = {}

    async def outlet(
        self,
        body: dict,
        __event_emitter__: Any = None,
        **_: Any,
    ) -> dict:
        if not isinstance(body, dict):
            return body
        payloads: list[dict[str, Any]] = []
        payloads.extend(_transform_value(body, "content"))
        payloads.extend(_transform_messages(body.get("messages")))
        for choice in body.get("choices") or []:
            if isinstance(choice, dict):
                message = choice.get("message")
                if isinstance(message, dict):
                    payloads.extend(_transform_value(message, "content"))
                delta = choice.get("delta")
                if isinstance(delta, dict):
                    payloads.extend(_transform_value(delta, "content"))
        await _emit_embeds(__event_emitter__, payloads)
        return body

    async def stream(self, event: dict, __event_emitter__: Any = None):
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
                        cleaned, payloads = extract_approval_markers(combined)
                        self._buffers.pop(key, None)
                        delta["content"] = cleaned
                        await _emit_embeds(__event_emitter__, payloads)
                    elif _partial_marker_start(combined) is not None and len(
                        combined
                    ) <= _MAX_BUFFER_CHARS:
                        self._buffers[key] = combined
                        delta["content"] = ""
                    else:
                        self._buffers.pop(key, None)
                        delta["content"] = combined
                elif _MARKER_RE.search(content):
                    cleaned, payloads = extract_approval_markers(content)
                    delta["content"] = cleaned
                    await _emit_embeds(__event_emitter__, payloads)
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
