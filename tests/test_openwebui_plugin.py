import importlib.util
import secrets
from datetime import timedelta
from pathlib import Path

import pytest

from app.persistence.approvals import new_approval_id, utcnow
from app.security.approval import (
    ApprovalRecord,
    approval_marker,
    approval_payload,
    format_approval_message,
)


def _load_plugin():
    path = (
        Path(__file__).resolve().parents[1]
        / "integrations"
        / "openwebui"
        / "brass_approval_buttons.py"
    )
    spec = importlib.util.spec_from_file_location("brass_approval_buttons", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _record():
    now = utcnow()
    return ApprovalRecord(
        id=new_approval_id(),
        request_id="req-1",
        conversation_id="conv-1",
        actor="user:alice",
        agent_id="general_assistant",
        server="sandbox",
        tool="exec",
        args_preview={"cmd": "echo hi", "token": "[redacted]"},
        args_digest="digest",
        status="pending",
        created_at=now,
        expires_at=now + timedelta(seconds=600),
        link_token=secrets.token_urlsafe(16),
        csrf_token=secrets.token_urlsafe(16),
    )


def test_parse_and_render_inline_approval_marker(monkeypatch):
    from app.config import get_settings

    monkeypatch.setenv("APPROVAL_PUBLIC_URL", "https://brass.test")
    monkeypatch.setenv("APPROVAL_INLINE_BUTTONS", "true")
    monkeypatch.setenv("APPROVAL_FALLBACK_LINK", "true")
    monkeypatch.setenv("APPROVAL_HTML_ENABLED", "true")
    get_settings.cache_clear()
    plugin = _load_plugin()
    record = _record()
    settings = get_settings()
    message = format_approval_message(record, settings)

    cleaned, payload = plugin.parse_approval_marker(message)
    assert "brass:approval:" not in cleaned
    assert payload is not None
    assert payload["id"] == record.id

    card = plugin.render_approval_card(payload)
    assert "<form" in card
    assert 'value="approve"' in card
    assert 'value="deny"' in card
    assert "Review and approve" in card
    assert "TOP_SECRET" not in card
    assert plugin.transform_approval_content(message).count("<form") == 1
    get_settings.cache_clear()


def test_marker_without_inline_buttons_keeps_fallback_link(monkeypatch):
    from app.config import get_settings

    monkeypatch.setenv("APPROVAL_PUBLIC_URL", "https://brass.test")
    monkeypatch.setenv("APPROVAL_INLINE_BUTTONS", "false")
    monkeypatch.setenv("APPROVAL_FALLBACK_LINK", "true")
    monkeypatch.setenv("APPROVAL_HTML_ENABLED", "true")
    get_settings.cache_clear()
    plugin = _load_plugin()
    record = _record()
    payload = approval_payload(record, get_settings())
    card = plugin.render_approval_card(payload)
    assert "<form" not in card
    assert "Review and approve" in card
    marker = approval_marker(payload)
    transformed = plugin.transform_approval_content(f"text {marker}")
    assert "brass:approval:" not in transformed
    assert "Review and approve" in transformed
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_stream_handles_split_marker_and_clears_buffer(monkeypatch):
    from app.config import get_settings

    monkeypatch.setenv("APPROVAL_PUBLIC_URL", "https://brass.test")
    monkeypatch.setenv("APPROVAL_INLINE_BUTTONS", "true")
    monkeypatch.setenv("APPROVAL_FALLBACK_LINK", "true")
    monkeypatch.setenv("APPROVAL_HTML_ENABLED", "true")
    get_settings.cache_clear()
    plugin = _load_plugin()
    record = _record()
    settings = get_settings()
    marker = approval_marker(approval_payload(record, settings))
    split_at = marker.index("brass:approval:") + 5
    chunks = ["hello ", marker[:split_at], marker[split_at:], " world"]
    filt = plugin.Filter()
    outputs = []
    for index, chunk in enumerate(chunks):
        event = {
            "id": "stream-1",
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": chunk},
                    "finish_reason": "stop" if index == len(chunks) - 1 else None,
                }
            ],
        }
        result = await filt.stream(event)
        outputs.append(result["choices"][0]["delta"]["content"])
    combined = "".join(outputs)
    assert "brass:approval:" not in combined
    assert "<form" in combined
    assert "hello" in combined and "world" in combined
    assert filt._buffers == {}
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_stream_does_not_swallow_normal_html_comment_chunks():
    plugin = _load_plugin()
    filt = plugin.Filter()
    first = {
        "id": "stream-2",
        "choices": [
            {
                "index": 0,
                "delta": {"content": "before <!-- normal comment"},
                "finish_reason": None,
            }
        ],
    }
    out = await filt.stream(first)
    assert out["choices"][0]["delta"]["content"] == "before <!-- normal comment"
    assert filt._buffers == {}

    second = {
        "id": "stream-2",
        "choices": [
            {"index": 0, "delta": {"content": " tail -->"}, "finish_reason": "stop"}
        ],
    }
    out2 = await filt.stream(second)
    assert out2["choices"][0]["delta"]["content"] == " tail -->"
    assert filt._buffers == {}


@pytest.mark.asyncio
async def test_stream_flushes_pending_partial_marker_on_finish():
    plugin = _load_plugin()
    filt = plugin.Filter()
    partial = {
        "id": "stream-3",
        "choices": [
            {"index": 0, "delta": {"content": "x <!-- brass:appro"}, "finish_reason": None}
        ],
    }
    out = await filt.stream(partial)
    assert out["choices"][0]["delta"]["content"] == ""
    finished = {
        "id": "stream-3",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    out2 = await filt.stream(finished)
    assert "<!-- brass:appro" in out2["choices"][0]["delta"]["content"]
    assert filt._buffers == {}
