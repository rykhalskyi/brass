import importlib.util
import json
import secrets
from datetime import timedelta
from pathlib import Path

import pytest

from app.config import get_settings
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


def _enable_inline(monkeypatch):
    from app.config import get_settings

    monkeypatch.setenv("APPROVAL_PUBLIC_URL", "https://brass.test")
    monkeypatch.setenv("APPROVAL_INLINE_BUTTONS", "true")
    monkeypatch.setenv("APPROVAL_FALLBACK_LINK", "true")
    monkeypatch.setenv("APPROVAL_HTML_ENABLED", "true")
    get_settings.cache_clear()
    return get_settings()


class _Response:
    def __init__(self, status_code: int, text: str):
        self.status_code = status_code
        self.text = text


def _patch_decision(monkeypatch, plugin, *, status: int = 200, text: str = ""):
    calls = []

    async def fake_post(action, data, timeout):
        calls.append((action, data, timeout))
        return _Response(status, text)

    monkeypatch.setattr(plugin, "_post_decision_form", fake_post)
    return calls


def test_parse_marker_and_build_confirmation_request(monkeypatch):
    settings = _enable_inline(monkeypatch)
    plugin = _load_plugin()
    record = _record()
    message = format_approval_message(record, settings)

    cleaned, payload = plugin.parse_approval_marker(message)
    assert "brass:approval:" not in cleaned
    assert payload is not None
    assert payload["id"] == record.id

    request = plugin.build_confirmation_request(payload)
    assert request["type"] == "confirmation"
    tool_call = request["data"]["tool_call"]
    assert tool_call["name"] == "sandbox__exec"
    assert tool_call["arguments"]["cmd"] == "echo hi"
    assert "TOP_SECRET" not in json.dumps(request)
    assert record.link_token not in json.dumps(request)
    assert "<form" not in plugin.transform_approval_content(message)
    assert "brass:approval:" not in plugin.transform_approval_content(message)


def test_marker_without_inline_buttons_is_stripped(monkeypatch):
    from app.config import get_settings

    monkeypatch.setenv("APPROVAL_PUBLIC_URL", "https://brass.test")
    monkeypatch.setenv("APPROVAL_INLINE_BUTTONS", "false")
    monkeypatch.setenv("APPROVAL_FALLBACK_LINK", "true")
    monkeypatch.setenv("APPROVAL_HTML_ENABLED", "true")
    get_settings.cache_clear()
    plugin = _load_plugin()
    record = _record()
    payload = approval_payload(record, get_settings())
    assert "form_action" not in payload

    marker = approval_marker(payload)
    transformed = plugin.transform_approval_content(f"text {marker}")
    assert transformed == "text"
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_submit_decision_falls_back_to_public_url(monkeypatch):
    plugin = _load_plugin()
    record = _record()
    payload = {
        "id": record.id,
        "form_action": "https://brass.test/approvals/" + record.id + "/decision",
        "token": record.link_token,
        "csrf": record.csrf_token,
    }
    calls = []

    async def fake_post(action, data, timeout):
        calls.append(action)
        if action.startswith("http://brass.brass.svc.cluster.local"):
            raise RuntimeError("internal url unreachable")
        return _Response(200, "<h1>Approval approved</h1><h2>Result</h2><pre>ok</pre>")

    monkeypatch.setattr(plugin, "_post_decision_form", fake_post)
    result = await plugin.submit_decision(
        payload,
        "approve",
        base_urls=[
            "http://brass.brass.svc.cluster.local:8000",
            "https://brass.test",
        ],
    )
    assert "Approval approved" in result
    assert len(calls) == 2
    assert calls[0].startswith("http://brass.brass.svc.cluster.local:8000/approvals/")
    assert calls[1] == payload["form_action"]


@pytest.mark.asyncio
async def test_submit_decision_ignores_untrusted_form_action_origin(monkeypatch):
    plugin = _load_plugin()
    record = _record()
    payload = {
        "id": record.id,
        "form_action": "http://attacker.invalid/collect",
        "token": record.link_token,
        "csrf": record.csrf_token,
    }
    calls = []

    async def fake_post(action, data, timeout):
        calls.append(action)
        return _Response(200, "<h1>Approval approved</h1><h2>Result</h2><pre>ok</pre>")

    monkeypatch.setattr(plugin, "_post_decision_form", fake_post)
    result = await plugin.submit_decision(
        payload,
        "approve",
        base_urls=["http://brass.test"],
    )
    assert "Approval approved" in result
    assert calls == [
        "http://brass.test/approvals/" + record.id + "/decision"
    ]


@pytest.mark.asyncio
async def test_submit_decision_requires_configured_origin(monkeypatch):
    plugin = _load_plugin()
    record = _record()
    payload = {
        "id": record.id,
        "form_action": "http://attacker.invalid/collect",
        "token": record.link_token,
        "csrf": record.csrf_token,
    }
    calls = []

    async def fake_post(action, data, timeout):
        calls.append(action)
        return _Response(200, "<h1>Approval approved</h1>")

    monkeypatch.setattr(plugin, "_post_decision_form", fake_post)
    result = await plugin.submit_decision(payload, "approve", base_urls=[""])
    assert calls == []
    assert "No allowed Brass URL" in result


@pytest.mark.asyncio
async def test_stream_converts_brass_status_to_openwebui_status():
    plugin = _load_plugin()
    emitted = []

    async def event_emitter(event):
        emitted.append(event)

    event = {
        "id": "chatcmpl-status",
        "object": "chat.completion.chunk",
        "choices": [],
        "brass_status": {
            "action": "brass",
            "description": "Workflow Developer Review started",
            "done": False,
        },
    }
    result = await plugin.Filter().stream(event, __event_emitter__=event_emitter)
    assert "brass_status" not in result
    assert emitted == [
        {
            "type": "status",
            "data": {
                "action": "brass",
                "description": "Workflow Developer Review started",
                "done": False,
            },
        }
    ]


def test_format_decision_response_parses_result_and_errors():
    plugin = _load_plugin()
    approved = plugin.format_decision_response(
        200,
        "<html><body><h1>Approval approved</h1>"
        "<h2>Result</h2><pre>exit 0\nok</pre></body></html>",
    )
    assert "Approval approved" in approved
    assert "exit 0\nok" in approved

    failed = plugin.format_decision_response(
        409, "<html><body><h1>Approval already decided</h1></body></html>"
    )
    assert "Approval already decided" in failed

    unexpected = plugin.format_decision_response(
        200, "<html><body><h1>Sign in</h1></body></html>"
    )
    assert "not recognized" in unexpected


@pytest.mark.asyncio
async def test_stream_handles_split_marker_and_submits_decision(monkeypatch):
    settings = _enable_inline(monkeypatch)
    plugin = _load_plugin()
    record = _record()
    marker = approval_marker(approval_payload(record, settings))
    split_at = marker.index("brass:approval:") + 5
    chunks = ["hello ", marker[:split_at], marker[split_at:], " world"]
    calls = _patch_decision(
        monkeypatch,
        plugin,
        text=(
            "<html><body><h1>Approval approved</h1>"
            "<h2>Result</h2><pre>exit 0\ngithub ok</pre></body></html>"
        ),
    )
    seen_requests = []
    statuses = []

    async def event_call(request):
        seen_requests.append(request)
        return True

    async def event_emitter(event):
        statuses.append(event)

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
        result = await filt.stream(
            event,
            __event_call__=event_call,
            __event_emitter__=event_emitter,
        )
        outputs.append(result["choices"][0]["delta"]["content"])
    combined = "".join(outputs)
    assert "brass:approval:" not in combined
    assert "hello" in combined and "world" in combined
    assert "Approval approved" in combined
    assert "github ok" in combined
    assert "<form" not in combined
    assert len(seen_requests) == 1
    assert seen_requests[0]["type"] == "confirmation"
    assert seen_requests[0]["data"]["tool_call"]["name"] == "sandbox__exec"
    assert len(calls) == 1
    action, data, _ = calls[0]
    assert action == (
        "http://brass.brass.svc.cluster.local:8000/approvals/"
        + record.id
        + "/decision"
    )
    assert data["decision"] == "approve"
    assert data["token"] == record.link_token
    assert data["csrf"] == record.csrf_token
    assert any(
        event["type"] == "status"
        and event["data"]["description"] == "Approved, continuing…"
        for event in statuses
    )
    assert filt._buffers == {}
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_stream_deny_submits_deny(monkeypatch):
    settings = _enable_inline(monkeypatch)
    plugin = _load_plugin()
    record = _record()
    marker = approval_marker(approval_payload(record, settings))
    calls = _patch_decision(
        monkeypatch,
        plugin,
        text=(
            "<html><body><h1>Approval denied</h1>"
            "<h2>Result</h2><pre>Denied by user</pre></body></html>"
        ),
    )

    async def event_call(_request):
        return False

    event = {
        "id": "stream-deny",
        "choices": [
            {
                "index": 0,
                "delta": {"content": marker},
                "finish_reason": "stop",
            }
        ],
    }
    result = await plugin.Filter().stream(event, __event_call__=event_call)
    content = result["choices"][0]["delta"]["content"]
    assert "Approval denied" in content
    assert "Denied by user" in content
    assert calls[0][1]["decision"] == "deny"
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_stream_cancelled_confirmation_does_not_submit(monkeypatch):
    settings = _enable_inline(monkeypatch)
    plugin = _load_plugin()
    record = _record()
    marker = approval_marker(approval_payload(record, settings))
    calls = _patch_decision(monkeypatch, plugin)

    async def event_call(_request):
        return {"error": "Event call timed out."}

    event = {
        "id": "stream-cancel",
        "choices": [
            {
                "index": 0,
                "delta": {"content": marker},
                "finish_reason": "stop",
            }
        ],
    }
    result = await plugin.Filter().stream(event, __event_call__=event_call)
    content = result["choices"][0]["delta"]["content"]
    assert "Approval not completed" in content
    assert "brass:approval:" not in content
    assert calls == []
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_stream_without_event_call_strips_marker_only(monkeypatch):
    settings = _enable_inline(monkeypatch)
    plugin = _load_plugin()
    record = _record()
    message = format_approval_message(record, settings)
    event = {
        "id": "stream-no-call",
        "choices": [
            {
                "index": 0,
                "delta": {"content": message},
                "finish_reason": "stop",
            }
        ],
    }
    result = await plugin.Filter().stream(event)
    content = result["choices"][0]["delta"]["content"]
    assert "brass:approval:" not in content
    assert "Approval required" in content
    assert "Approval approved" not in content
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


@pytest.mark.asyncio
async def test_outlet_processes_marker_and_appends_result(monkeypatch):
    settings = _enable_inline(monkeypatch)
    plugin = _load_plugin()
    record = _record()
    message = format_approval_message(record, settings)
    calls = _patch_decision(
        monkeypatch,
        plugin,
        text=(
            "<html><body><h1>Approval approved</h1>"
            "<h2>Result</h2><pre>command output</pre></body></html>"
        ),
    )
    seen = []

    async def event_call(request):
        seen.append(request)
        return True

    body = {
        "messages": [
            {"id": "m1", "role": "assistant", "content": message},
        ]
    }
    result = await plugin.Filter().outlet(body, __event_call__=event_call)
    content = result["messages"][0]["content"]
    assert "brass:approval:" not in content
    assert "<form" not in content
    assert "Approval required" in content
    assert "Approval approved" in content
    assert "command output" in content
    assert len(seen) == 1
    assert calls[0][1]["decision"] == "approve"
    assert calls[0][1]["token"] == record.link_token
    get_settings.cache_clear()
