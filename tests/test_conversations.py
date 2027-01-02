import asyncio
import json
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.agents.registry import AgentCard, AgentRegistry
from app.api.chat import ChatRequest, chat_completions
from app.config import get_settings
from app.main import app
from app.persistence.approvals import ApprovalRecord, utcnow
from app.persistence.conversations import (
    ChatMessage,
    ConversationConflictError,
    InMemoryConversationStore,
    conversation_title,
    new_conversation_id,
    new_message_id,
    valid_conversation_id,
)
from app.security.context import UserContext
from app.services.chat_history import latest_user_content, record_approval_resume
from app.services.redaction import (
    sanitize_approval_metadata,
    sanitize_stored_chat_content,
)
from app.services.tracing import trace_url_for

USER_TOKEN = "user-token"


def _enable_auth(monkeypatch) -> None:
    monkeypatch.setenv("BRASS_AUTH_ENABLED", "true")
    monkeypatch.setenv("BRASS_API_TOKENS", f"brass-web:{USER_TOKEN}")
    monkeypatch.setenv("BRASS_FORWARDED_IDENTITY_CLIENTS", "brass-web")
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("APPROVAL_BACKEND", "webhook")
    monkeypatch.setenv("APPROVAL_URL", "")
    monkeypatch.setenv("ROUTING_ENABLED", "false")
    get_settings.cache_clear()


def _user_headers(user_id: str = "alice") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {USER_TOKEN}",
        "X-OpenWebUI-User-Id": user_id,
        "X-OpenWebUI-User-Name": user_id.title(),
        "X-OpenWebUI-User-Role": "user",
    }


def _completion_response(content: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=None,
    )


def _fake_client(create):
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=create)
    client.close = AsyncMock()
    return client


def test_in_memory_conversation_store_lifecycle_and_ownership():
    store = InMemoryConversationStore()
    asyncio.run(store.ensure_schema())
    created = asyncio.run(
        store.create(
            "user:alice",
            conversation_id=new_conversation_id(),
            title="",
            model="brass",
        )
    )
    assert created.title == "New conversation"
    assert asyncio.run(store.list_conversations("user:alice")) == [created]
    assert asyncio.run(store.list_conversations("user:bob")) == []

    with pytest.raises(ConversationConflictError):
        asyncio.run(store.create("user:alice", conversation_id=created.id))

    first = ChatMessage(
        id=new_message_id(),
        conversation_id=created.id,
        role="user",
        content="hello",
    )
    asyncio.run(store.append("user:alice", created.id, first, title_hint="hello world"))
    # Same conversation id for another actor is an independent actor-scoped thread.
    asyncio.run(
        store.append(
            "user:bob",
            created.id,
            ChatMessage(
                id=new_message_id(),
                conversation_id=created.id,
                role="user",
                content="bob turn",
            ),
            title_hint="bob title",
        )
    )
    bob_messages = asyncio.run(store.messages("user:bob", created.id))
    assert [message.content for message in bob_messages] == ["bob turn"]
    alice_messages = asyncio.run(store.messages("user:alice", created.id))
    assert [message.content for message in alice_messages] == ["hello"]
    approval = {"id": "apr_1", "status": "pending", "tool": "exec"}
    asyncio.run(
        store.append(
            "user:alice",
            created.id,
            ChatMessage(
                id=new_message_id(),
                conversation_id=created.id,
                role="assistant",
                content="approval needed",
                approval=approval,
            ),
        )
    )
    asyncio.run(
        store.update_approval(
            "user:alice",
            created.id,
            "apr_1",
            status="approved",
            decided_by="user:alice",
            reason="ok",
        )
    )
    messages = asyncio.run(store.messages("user:alice", created.id))
    assert [message.role for message in messages] == ["user", "assistant"]
    assert messages[1].approval["status"] == "approved"
    assert messages[1].approval["reason"] == "ok"
    conversation = asyncio.run(store.get("user:alice", created.id))
    assert conversation is not None and conversation.title == "hello world"
    assert asyncio.run(store.delete("user:bob", created.id)) is True
    assert asyncio.run(store.get("user:bob", created.id)) is None
    assert asyncio.run(store.get("user:alice", created.id)) is not None
    assert asyncio.run(store.delete("user:alice", created.id)) is True
    assert asyncio.run(store.get("user:alice", created.id)) is None


def test_conversation_helpers_validate_ids_and_titles():
    assert valid_conversation_id(new_conversation_id())
    assert not valid_conversation_id("")
    assert not valid_conversation_id("../etc")
    assert not valid_conversation_id("x" * 129)
    assert conversation_title("  hello\n world  ") == "hello world"
    trimmed = conversation_title("a" * 200)
    assert len(trimmed) == 80 and trimmed.endswith("…")
    assert (
        latest_user_content(
            [
                {"role": "user", "content": "one"},
                {"role": "assistant", "content": "x"},
                {"role": "user", "content": "two"},
            ]
        )
        == "two"
    )


def test_chat_models_lists_gateway_agents_and_workflows(monkeypatch):
    _enable_auth(monkeypatch)
    with TestClient(app) as client:
        assert client.get("/api/chat/models").status_code == 401
        response = client.get("/api/chat/models", headers=_user_headers())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["default_model"] == "brass"
    kinds = {item["kind"] for item in body["items"]}
    assert {"gateway", "agent", "workflow"} <= kinds
    gateway = next(item for item in body["items"] if item["id"] == "brass")
    assert gateway["kind"] == "gateway"
    agent = next(item for item in body["items"] if item["id"] == "general_assistant")
    assert agent["kind"] == "agent"
    assert agent["name"] == "General Assistant"
    assert all(
        item["id"] != "bug_fix_local" or item["kind"] == "workflow" for item in body["items"]
    )


def test_chat_completion_persists_user_scoped_history(monkeypatch):
    async def create(**kwargs):
        return _completion_response("hello from brass")

    _enable_auth(monkeypatch)
    with (
        patch("app.main.make_client", return_value=_fake_client(create)),
        patch("app.agents.generic.resolve_prompt", return_value="test prompt"),
    ):
        with TestClient(app) as client:
            chat = client.post(
                "/v1/chat/completions",
                json={
                    "model": "brass",
                    "conversation_id": "conv-history-1",
                    "messages": [{"role": "user", "content": "remember this"}],
                },
                headers=_user_headers("alice"),
            )
            assert chat.status_code == 200, chat.text
            body = chat.json()
            assert body["brass"]["conversation_id"] == "conv-history-1"
            assert body["brass"]["trace_id"] is None
            assert body["brass"]["trace_url"] is None

            listed = client.get("/api/conversations", headers=_user_headers("alice"))
            assert listed.status_code == 200, listed.text
            items = listed.json()["items"]
            assert [item["id"] for item in items] == ["conv-history-1"]
            assert items[0]["title"] == "remember this"

            detail = client.get("/api/conversations/conv-history-1", headers=_user_headers("alice"))
            assert detail.status_code == 200, detail.text
            payload = detail.json()
            assert payload["conversation"]["id"] == "conv-history-1"
            messages = payload["messages"]
            assert [(m["role"], m["content"]) for m in messages] == [
                ("user", "remember this"),
                ("assistant", "hello from brass"),
            ]
            assert messages[1]["status"] == "ok"
            assert messages[1]["agent_id"] == "general_assistant"

            messages_only = client.get(
                "/api/conversations/conv-history-1/messages",
                headers=_user_headers("alice"),
            )
            assert messages_only.status_code == 200
            assert messages_only.json()["total"] == 2

            # Another user cannot list, read, delete or append to Alice's conversation.
            assert (
                client.get("/api/conversations", headers=_user_headers("bob")).json()["items"] == []
            )
            assert (
                client.get(
                    "/api/conversations/conv-history-1", headers=_user_headers("bob")
                ).status_code
                == 404
            )
            assert (
                client.delete(
                    "/api/conversations/conv-history-1", headers=_user_headers("bob")
                ).status_code
                == 404
            )
            # Conversation IDs are actor-scoped: Bob using the same id gets his own
            # thread/history and never sees or mutates Alice's.
            bob_chat = client.post(
                "/v1/chat/completions",
                json={
                    "conversation_id": "conv-history-1",
                    "messages": [{"role": "user", "content": "hi from bob"}],
                },
                headers=_user_headers("bob"),
            )
            assert bob_chat.status_code == 200
            bob_detail = client.get(
                "/api/conversations/conv-history-1", headers=_user_headers("bob")
            )
            assert bob_detail.status_code == 200
            assert [m["content"] for m in bob_detail.json()["messages"]] == [
                "hi from bob",
                "hello from brass",
            ]
            alice_detail = client.get(
                "/api/conversations/conv-history-1", headers=_user_headers("alice")
            )
            assert [m["content"] for m in alice_detail.json()["messages"]] == [
                "remember this",
                "hello from brass",
            ]

            created = client.post(
                "/api/conversations",
                json={"title": "Empty chat"},
                headers=_user_headers("alice"),
            )
            assert created.status_code == 201, created.text
            new_id = created.json()["id"]
            assert (
                client.get(f"/api/conversations/{new_id}", headers=_user_headers("alice")).json()[
                    "messages"
                ]
                == []
            )
            deleted = client.delete(f"/api/conversations/{new_id}", headers=_user_headers("alice"))
            assert deleted.status_code == 200
            assert deleted.json() == {"deleted": True}


def test_streaming_chat_persists_and_emits_brass_metadata(monkeypatch):
    chunks = [
        {
            "id": "chatcmpl-test",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"content": token}}],
        }
        for token in ("hello", " ", "stream")
    ]

    async def create(**kwargs):
        async def stream():
            for chunk in chunks:
                yield SimpleNamespace(model_dump=lambda chunk=chunk: chunk)

        return stream()

    @contextmanager
    def fake_trace(name, **kwargs):
        yield SimpleNamespace(trace_id="trace-stream-1", update=lambda **_: None)

    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://langfuse.test")
    _enable_auth(monkeypatch)
    monkeypatch.setattr("app.api.chat.request_trace", fake_trace)
    with (
        patch("app.main.make_client", return_value=_fake_client(create)),
        patch("app.agents.generic.resolve_prompt", return_value="test prompt"),
    ):
        with TestClient(app) as client:
            response = client.post(
                "/v1/chat/completions",
                json={
                    "conversation_id": "conv-stream-1",
                    "stream": True,
                    "messages": [{"role": "user", "content": "stream please"}],
                },
                headers=_user_headers("alice"),
            )
            assert response.status_code == 200, response.text
            frames = [
                json.loads(line.removeprefix("data: "))
                for line in response.text.splitlines()
                if line.startswith("data: ") and line != "data: [DONE]"
            ]
            metadata = next(frame["brass"] for frame in frames if "brass" in frame)
            assert metadata["conversation_id"] == "conv-stream-1"
            assert metadata["status"] == "ok"
            assert metadata["trace_id"] == "trace-stream-1"
            assert metadata["trace_url"] == "https://langfuse.test/trace/trace-stream-1"
            assert metadata["route"]["agent_id"] == "general_assistant"
            assert [event["text"] for event in metadata["activity"]] == [
                "Agent General Assistant is working…",
                "Agent General Assistant finished",
            ]

            detail = client.get("/api/conversations/conv-stream-1", headers=_user_headers("alice"))
            assert detail.status_code == 200
            messages = detail.json()["messages"]
            assert [m["role"] for m in messages] == ["user", "assistant"]
            assert messages[1]["content"] == "hello stream"
            assert messages[1]["trace_id"] == "trace-stream-1"
            assert messages[1]["trace_url"] == "https://langfuse.test/trace/trace-stream-1"
            assert messages[1]["route"]["agent_id"] == "general_assistant"
            assert [event["text"] for event in messages[1]["activity"]] == [
                "Agent General Assistant is working…",
                "Agent General Assistant finished",
            ]


def test_stream_failure_before_first_chunk_persists_failed_turn(monkeypatch):
    class _FailingGraph:
        async def astream(self, state, config, stream_mode):
            raise RuntimeError("workflow failed before first chunk")
            yield {}

        async def aget_state(self, config):
            return SimpleNamespace(values={})

    _enable_auth(monkeypatch)
    with TestClient(app) as client:
        app.state.graph = _FailingGraph()
        response = client.post(
            "/v1/chat/completions",
            json={
                "conversation_id": "conv-failed-1",
                "stream": True,
                "messages": [{"role": "user", "content": "fix the bug"}],
            },
            headers=_user_headers("alice"),
        )
        assert response.status_code == 502
        assert response.json() == {"error": "upstream failure"}

        listed = client.get("/api/conversations", headers=_user_headers("alice"))
        assert listed.status_code == 200
        assert [item["id"] for item in listed.json()["items"]] == ["conv-failed-1"]

        detail = client.get(
            "/api/conversations/conv-failed-1", headers=_user_headers("alice")
        )
        assert detail.status_code == 200
        messages = detail.json()["messages"]
        assert [(m["role"], m["content"], m["status"]) for m in messages] == [
            ("user", "fix the bug", None),
            ("assistant", "Run failed.", "failed"),
        ]
        assert messages[1]["activity"] == []


def test_stream_midstream_failure_without_content_persists_failed_turn(monkeypatch):
    class _MidstreamFailingGraph:
        async def astream(self, state, config, stream_mode):
            yield {
                "id": "chatcmpl-status",
                "object": "chat.completion.chunk",
                "choices": [],
                "brass_status": {
                    "action": "brass",
                    "description": "Workflow Bug Fix (Local) failed",
                    "done": True,
                },
            }
            raise RuntimeError("workflow failed mid-stream")

        async def aget_state(self, config):
            return SimpleNamespace(values={})

    _enable_auth(monkeypatch)
    monkeypatch.setenv("PROGRESS_MESSAGES", "false")
    get_settings.cache_clear()
    try:
        with TestClient(app) as client:
            app.state.graph = _MidstreamFailingGraph()
            response = client.post(
                "/v1/chat/completions",
                json={
                    "conversation_id": "conv-failed-mid",
                    "stream": True,
                    "messages": [{"role": "user", "content": "fix the bug"}],
                },
                headers=_user_headers("alice"),
            )
            assert response.status_code == 200, response.text
            assert ": error" in response.text
            assert response.text.endswith("data: [DONE]\n\n")

            detail = client.get(
                "/api/conversations/conv-failed-mid", headers=_user_headers("alice")
            )
            assert detail.status_code == 200
            messages = detail.json()["messages"]
            assert [(m["role"], m["content"], m["status"]) for m in messages] == [
                ("user", "fix the bug", None),
                ("assistant", "Run failed.", "failed"),
            ]
            assert [event["text"] for event in messages[1]["activity"]] == [
                "Workflow Bug Fix (Local) failed"
            ]
    finally:
        get_settings.cache_clear()


def test_non_stream_failure_persists_failed_turn(monkeypatch):
    class _FailingGraph:
        async def ainvoke(self, state, config):
            raise RuntimeError("workflow failed")

        async def aget_state(self, config):
            return SimpleNamespace(values={})

    _enable_auth(monkeypatch)
    with TestClient(app) as client:
        app.state.graph = _FailingGraph()
        response = client.post(
            "/v1/chat/completions",
            json={
                "conversation_id": "conv-failed-nonstream",
                "messages": [{"role": "user", "content": "fix the bug"}],
            },
            headers=_user_headers("alice"),
        )
        assert response.status_code == 502
        assert response.json() == {"error": "upstream failure"}

        detail = client.get(
            "/api/conversations/conv-failed-nonstream",
            headers=_user_headers("alice"),
        )
        assert detail.status_code == 200
        messages = detail.json()["messages"]
        assert [(m["role"], m["content"], m["status"]) for m in messages] == [
            ("user", "fix the bug", None),
            ("assistant", "Run failed.", "failed"),
        ]
        assert messages[1]["activity"] == []


def test_stream_midstream_failure_preserves_partial_content(monkeypatch):
    class _PartialFailingGraph:
        async def astream(self, state, config, stream_mode):
            yield {
                "id": "chatcmpl-partial",
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "partial answer"},
                        "finish_reason": None,
                    }
                ],
            }
            raise RuntimeError("workflow failed after partial output")

        async def aget_state(self, config):
            return SimpleNamespace(values={})

    _enable_auth(monkeypatch)
    with TestClient(app) as client:
        app.state.graph = _PartialFailingGraph()
        response = client.post(
            "/v1/chat/completions",
            json={
                "conversation_id": "conv-failed-partial",
                "stream": True,
                "messages": [{"role": "user", "content": "fix the bug"}],
            },
            headers=_user_headers("alice"),
        )
        assert response.status_code == 200, response.text
        assert "partial answer" in response.text
        assert ": error" in response.text
        assert response.text.endswith("data: [DONE]\n\n")

        detail = client.get(
            "/api/conversations/conv-failed-partial",
            headers=_user_headers("alice"),
        )
        assert detail.status_code == 200
        messages = detail.json()["messages"]
        assert [(m["role"], m["content"], m["status"]) for m in messages] == [
            ("user", "fix the bug", None),
            ("assistant", "partial answer", "failed"),
        ]
        assert [event["text"] for event in messages[1]["activity"]] == ["Run failed."]


def test_approval_resume_appends_result_and_updates_card():
    store = InMemoryConversationStore()
    conversation = asyncio.run(store.create("user:alice"))
    approval = {"id": "apr_123", "status": "pending", "tool": "exec"}
    asyncio.run(
        store.append(
            "user:alice",
            conversation.id,
            ChatMessage(
                id=new_message_id(),
                conversation_id=conversation.id,
                role="assistant",
                content="**Approval required**",
                approval=approval,
            ),
        )
    )
    now = utcnow()
    record = ApprovalRecord(
        id="apr_123",
        request_id="req-1",
        conversation_id=conversation.id,
        actor="user:alice",
        agent_id="general_assistant",
        server="sandbox",
        tool="exec",
        args_preview={},
        args_digest="digest",
        status="approved",
        created_at=now,
        expires_at=now + timedelta(seconds=600),
        decided_by="user:alice",
        reason="ok",
    )
    asyncio.run(
        record_approval_resume(
            store,
            record,
            {
                "status": "ok",
                "final": "approved and done",
                "agent_id": "general_assistant",
                "trace_id": "trace-resume",
                "citations": [],
                "approval": None,
            },
        )
    )
    messages = asyncio.run(store.messages("user:alice", conversation.id))
    assert [m.role for m in messages] == ["assistant", "assistant"]
    assert messages[0].approval is not None
    assert messages[0].approval["status"] == "approved"
    assert messages[0].approval["decided_by"] == "user:alice"
    assert messages[1].content == "approved and done"
    assert messages[1].trace_id == "trace-resume"


def test_sanitization_helpers_strip_approval_capabilities():
    token = "capability-token-secret"
    csrf = "csrf-secret"
    marker = json.dumps(
        {
            "id": "apr_1",
            "status": "pending",
            "server": "sandbox",
            "tool": "exec",
            "preview": {"cmd": "echo hi"},
            "token": token,
            "csrf": csrf,
            "fallback_url": (
                f"https://brass.test/approvals/apr_1#token={token}&csrf={csrf}"
            ),
            "form_action": "https://brass.test/approvals/apr_1/decision",
            "inline": True,
        }
    )
    content = (
        "**Approval required:** `sandbox__exec`\n\n"
        f"[Review and approve](https://brass.test/approvals/apr_1#token={token}&csrf={csrf})\n\n"
        f"<!-- brass:approval:{marker} -->\n\nKeep reading."
    )
    cleaned = sanitize_stored_chat_content(content)
    assert "brass:approval:" not in cleaned
    assert token not in cleaned
    assert csrf not in cleaned
    assert "Review and approve" not in cleaned
    assert "Keep reading." in cleaned

    sanitized = sanitize_approval_metadata(json.loads(marker))
    assert sanitized is not None
    assert set(sanitized) == {"id", "status", "server", "tool", "preview"}
    assert sanitized["id"] == "apr_1"
    assert "token" not in sanitized
    assert "csrf" not in sanitized
    assert "fallback_url" not in sanitized
    assert "form_action" not in sanitized
    encoded = json.dumps(sanitized)
    assert token not in encoded
    assert csrf not in encoded


def test_chat_approval_turn_is_persisted_without_capability_secrets(monkeypatch):
    token = "capability-token-123"
    csrf = "csrf-456"
    approval = {
        "id": "apr_cap_1",
        "status": "pending",
        "server": "sandbox",
        "tool": "exec",
        "preview": {"cmd": "echo hi", "api_key": "super-secret"},
        "expires_at": "2026-12-28T12:00:00+00:00",
        "conversation_id": "conv-cap-1",
        "workflow_id": "wf-1",
        "node_id": "approve",
        "token": token,
        "csrf": csrf,
        "fallback_url": (
            f"https://brass.test/approvals/apr_cap_1#token={token}&csrf={csrf}"
        ),
        "form_action": "https://brass.test/approvals/apr_cap_1/decision",
        "inline": True,
    }
    marker = (
        f"<!-- brass:approval:{json.dumps(approval, sort_keys=True)} -->"
    )
    final = (
        "**Approval required:** `sandbox__exec`\n\n"
        f"[Review and approve](https://brass.test/approvals/apr_cap_1#token={token}&csrf={csrf})"
        f"\n\n{marker}\n\nWaiting for your decision."
    )

    class _ApprovalGraph:
        async def ainvoke(self, state, config):
            return {
                "status": "approval_required",
                "final": final,
                "agent_id": "general_assistant",
                "approval": approval,
                "approval_id": approval["id"],
                "citations": [],
            }

    _enable_auth(monkeypatch)
    with TestClient(app) as client:
        app.state.graph = _ApprovalGraph()
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "general_assistant",
                "conversation_id": "conv-cap-1",
                "messages": [{"role": "user", "content": "run it"}],
            },
            headers=_user_headers("alice"),
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert "brass:approval:" in body["choices"][0]["message"]["content"]
        assert body["brass"]["approval"]["id"] == "apr_cap_1"
        assert "token" not in body["brass"]["approval"]
        assert "csrf" not in body["brass"]["approval"]
        assert "fallback_url" not in body["brass"]["approval"]
        assert "form_action" not in body["brass"]["approval"]

        detail = client.get("/api/conversations/conv-cap-1", headers=_user_headers("alice"))
        assert detail.status_code == 200, detail.text
        assistant = detail.json()["messages"][-1]
        assert "brass:approval:" not in assistant["content"]
        assert token not in assistant["content"]
        assert csrf not in assistant["content"]
        assert "Review and approve" not in assistant["content"]
        assert "Waiting for your decision." in assistant["content"]
        stored_approval = assistant["approval"]
        assert set(stored_approval) == {
            "id",
            "status",
            "server",
            "tool",
            "preview",
            "expires_at",
            "workflow_id",
            "node_id",
        }
        assert stored_approval["id"] == "apr_cap_1"
        assert stored_approval["status"] == "pending"
        assert stored_approval["server"] == "sandbox"
        assert stored_approval["tool"] == "exec"
        assert stored_approval["workflow_id"] == "wf-1"
        assert stored_approval["node_id"] == "approve"
        assert stored_approval["preview"]["api_key"] == "[redacted]"
        for key in ("token", "csrf", "fallback_url", "form_action", "inline"):
            assert key not in stored_approval
        serialized = json.dumps(detail.json())
        assert token not in serialized
        assert csrf not in serialized
        assert "super-secret" not in serialized


def test_chat_rejects_invalid_conversation_ids(monkeypatch):
    _enable_auth(monkeypatch)
    with TestClient(app) as client:
        bad_body = client.post(
            "/v1/chat/completions",
            json={
                "conversation_id": "bad id!",
                "messages": [{"role": "user", "content": "hi"}],
            },
            headers=_user_headers("alice"),
        )
        assert bad_body.status_code == 422
        assert bad_body.json() == {"error": "invalid conversation_id"}
        bad_header = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hi"}]},
            headers={**_user_headers("alice"), "X-Conversation-Id": "../escape"},
        )
        assert bad_header.status_code == 422
        assert bad_header.json() == {"error": "invalid conversation_id"}
        listed = client.get("/api/conversations", headers=_user_headers("alice"))
        assert listed.status_code == 200
        assert listed.json()["items"] == []


def test_in_memory_update_approval_preserves_fields_and_bumps_updated_at(monkeypatch):
    from datetime import timedelta as _timedelta

    store = InMemoryConversationStore()
    conversation = asyncio.run(store.create("user:alice"))
    asyncio.run(
        store.append(
            "user:alice",
            conversation.id,
            ChatMessage(
                id=new_message_id(),
                conversation_id=conversation.id,
                role="assistant",
                content="approval",
                approval={"id": "apr_1", "status": "pending", "tool": "exec"},
            ),
        )
    )
    asyncio.run(
        store.update_approval(
            "user:alice",
            conversation.id,
            "apr_1",
            status="approved",
            decided_by="admin:carol",
            reason="ok",
        )
    )
    first = asyncio.run(store.get("user:alice", conversation.id))
    assert first is not None
    future = first.updated_at + _timedelta(seconds=30)
    monkeypatch.setattr("app.persistence.conversations.utcnow", lambda: future)
    asyncio.run(
        store.update_approval(
            "user:alice",
            conversation.id,
            "apr_1",
            status="expired",
        )
    )
    messages = asyncio.run(store.messages("user:alice", conversation.id))
    assert messages[0].approval is not None
    assert messages[0].approval["status"] == "expired"
    assert messages[0].approval["decided_by"] == "admin:carol"
    assert messages[0].approval["reason"] == "ok"
    refreshed = asyncio.run(store.get("user:alice", conversation.id))
    assert refreshed is not None
    assert refreshed.updated_at == future


async def test_stream_disconnect_persists_cancelled_turn():
    conversation_store = InMemoryConversationStore()
    graph_cancelled = asyncio.Event()

    class _SlowGraph:
        async def astream(self, state, config, stream_mode):
            try:
                yield {
                    "id": "chatcmpl-slow",
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": "partial answer"},
                            "finish_reason": None,
                        }
                    ],
                }
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                graph_cancelled.set()
                raise

    state = SimpleNamespace(
        registry=AgentRegistry(
            [AgentCard(id="general_assistant", name="General", routable=True)]
        ),
        workflow_registry=None,
        graph=_SlowGraph(),
        run_manager=None,
        authorizer=None,
        conversation_store=conversation_store,
    )
    request = SimpleNamespace(
        app=SimpleNamespace(state=state),
        headers={},
    )
    response = await chat_completions(
        ChatRequest(
            conversation_id="conv-abort-1",
            stream=True,
            messages=[{"role": "user", "content": "start"}],
        ),
        request,  # type: ignore[arg-type]
        UserContext(user_id="alice", auth_method="forwarded"),
    )
    iterator = response.body_iterator
    first_frame = await anext(iterator)
    assert "partial answer" in first_frame

    await iterator.aclose()
    await asyncio.wait_for(graph_cancelled.wait(), timeout=1)

    messages = await conversation_store.messages("user:alice", "conv-abort-1")
    assert [(message.role, message.content, message.status) for message in messages] == [
        ("user", "start", None),
        ("assistant", "partial answer", "cancelled"),
    ]


def test_lifespan_fails_when_configured_conversation_store_schema_fails(monkeypatch):
    class _BrokenConversationStore:
        async def ensure_schema(self):
            raise RuntimeError("conversation store unavailable")

    monkeypatch.setenv("DATABASE_URL", "postgresql://fake/brass")
    monkeypatch.setenv("APPROVAL_BACKEND", "webhook")
    monkeypatch.setenv("APPROVAL_URL", "")
    monkeypatch.setenv("ROUTING_ENABLED", "false")
    monkeypatch.setattr(
        "app.main.make_conversation_store",
        lambda _url: _BrokenConversationStore(),
    )
    get_settings.cache_clear()
    with pytest.raises(RuntimeError, match="conversation store unavailable"):
        with TestClient(app):
            pass


def test_trace_url_for_builds_langfuse_link(monkeypatch):
    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://langfuse.test/")
    get_settings.cache_clear()
    assert trace_url_for(None) is None
    assert trace_url_for("abc") == "https://langfuse.test/trace/abc"
    monkeypatch.setenv("LANGFUSE_PUBLIC_URL", "https://langfuse.lan.test/")
    get_settings.cache_clear()
    assert trace_url_for("abc") == "https://langfuse.lan.test/trace/abc"
    monkeypatch.setenv("LANGFUSE_BASE_URL", "")
    monkeypatch.setenv("LANGFUSE_PUBLIC_URL", "")
    get_settings.cache_clear()
    assert trace_url_for("abc") is None


def test_approval_decision_updates_conversation_card_and_result(monkeypatch):
    from tests.test_approvals import FakeApprovalStore, _record

    approval_store = FakeApprovalStore()
    record = _record(
        actor="user:alice",
        continuation={
            "request_id": "req-approval-1",
            "conversation_id": "conv-approval-1",
            "messages": [{"role": "user", "content": "run it"}],
            "user": {"user_id": "alice", "auth_method": "forwarded"},
            "explicit_agent_id": "general_assistant",
        },
    )
    record.conversation_id = "conv-approval-1"
    approval_store.records[record.id] = record
    _enable_auth(monkeypatch)
    monkeypatch.setattr(
        "app.main.make_approval_store",
        lambda _database_url, **_kwargs: approval_store,
    )
    get_settings.cache_clear()

    class _RecordingGraph:
        async def ainvoke(self, state, config):
            return {
                "status": "ok",
                "final": "resumed answer",
                "agent_id": "general_assistant",
                "citations": [],
            }

    with TestClient(app) as client:
        conversation_store = app.state.conversation_store
        app.state.graph = _RecordingGraph()
        asyncio.run(
            conversation_store.append(
                "user:alice",
                "conv-approval-1",
                ChatMessage(
                    id=new_message_id(),
                    conversation_id="conv-approval-1",
                    role="assistant",
                    content="**Approval required:** sandbox:exec",
                    approval={
                        "id": record.id,
                        "status": "pending",
                        "server": "sandbox",
                        "tool": "exec",
                    },
                ),
            )
        )
        decision = client.post(
            f"/api/approvals/{record.id}/decision",
            json={"decision": "approve", "reason": "looks safe"},
            headers=_user_headers("alice"),
        )
        assert decision.status_code == 200, decision.text
        assert decision.json()["final"] == "resumed answer"
        detail = client.get("/api/conversations/conv-approval-1", headers=_user_headers("alice"))
        assert detail.status_code == 200
        messages = detail.json()["messages"]
        assert messages[0]["approval"]["status"] == "approved"
        assert messages[0]["approval"]["reason"] == "looks safe"
        assert messages[-1]["content"] == "resumed answer"
        assert messages[-1]["status"] == "ok"
