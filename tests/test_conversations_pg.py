import os
import uuid

import pytest

from app.persistence.conversations import (
    ChatMessage,
    PostgresConversationStore,
    new_conversation_id,
    new_message_id,
)

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="set TEST_DATABASE_URL to run PostgreSQL tests"
)


async def test_postgres_conversation_store_schema_isolation_and_approval_update():
    assert TEST_DATABASE_URL
    store = PostgresConversationStore(TEST_DATABASE_URL)
    await store.ensure_schema()
    await store.ensure_schema()

    alice = f"user:test-{uuid.uuid4().hex}"
    bob = f"user:test-{uuid.uuid4().hex}"
    conversation_id = new_conversation_id()
    await store.create(alice, conversation_id=conversation_id, title="Chat")
    await store.append(
        alice,
        conversation_id,
        ChatMessage(
            id=new_message_id(),
            conversation_id=conversation_id,
            role="user",
            content="hello",
        ),
        title_hint="hello",
    )
    await store.append(
        bob,
        conversation_id,
        ChatMessage(
            id=new_message_id(),
            conversation_id=conversation_id,
            role="user",
            content="bob hello",
        ),
        title_hint="bob",
    )
    await store.append(
        alice,
        conversation_id,
        ChatMessage(
            id=new_message_id(),
            conversation_id=conversation_id,
            role="assistant",
            content="approval needed",
            approval={"id": "apr-pg", "status": "pending", "tool": "exec"},
        ),
    )
    await store.update_approval(
        alice,
        conversation_id,
        "apr-pg",
        status="approved",
        decided_by=alice,
        reason="ok",
    )
    await store.update_approval(
        alice,
        conversation_id,
        "apr-pg",
        status="expired",
    )

    alice_messages = await store.messages(alice, conversation_id)
    assert [message.content for message in alice_messages] == [
        "hello",
        "approval needed",
    ]
    assert alice_messages[1].approval is not None
    assert alice_messages[1].approval["status"] == "expired"
    assert alice_messages[1].approval["decided_by"] == alice
    assert alice_messages[1].approval["reason"] == "ok"
    bob_messages = await store.messages(bob, conversation_id)
    assert [message.content for message in bob_messages] == ["bob hello"]
    assert [item.title for item in await store.list_conversations(alice)] == ["Chat"]
    assert await store.get(alice, conversation_id) is not None
    assert await store.get(bob, conversation_id) is not None
    assert await store.delete(alice, conversation_id) is True
    assert await store.get(alice, conversation_id) is None
    assert await store.get(bob, conversation_id) is not None
    await store.delete(bob, conversation_id)
