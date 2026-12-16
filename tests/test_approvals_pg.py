import os
import uuid
from datetime import timedelta

import pytest

from app.persistence.approvals import (
    ApprovalConflict,
    ApprovalExpired,
    ApprovalRecord,
    PostgresApprovalStore,
    new_approval_id,
    utcnow,
)

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="set TEST_DATABASE_URL to run PostgreSQL tests"
)


@pytest.mark.asyncio
async def test_postgres_approval_store_schema_lifecycle_and_single_use():
    store = PostgresApprovalStore(TEST_DATABASE_URL)
    await store.ensure_schema()
    await store.ensure_schema()

    actor = f"user:test-{uuid.uuid4().hex}"
    request_id = f"req-{uuid.uuid4().hex}"
    now = utcnow()
    record = ApprovalRecord(
        id=new_approval_id(),
        request_id=request_id,
        conversation_id="conv-pg",
        actor=actor,
        agent_id="general_assistant",
        server="sandbox",
        tool="exec",
        args_preview={"cmd": "echo hi"},
        args_digest="digest",
        status="pending",
        created_at=now,
        expires_at=now + timedelta(seconds=600),
        continuation={"messages": [{"role": "user", "content": "hi"}]},
        link_token="link",
        csrf_token="csrf",
    )
    try:
        created = await store.create(record)
        fetched = await store.get(created.id)
        assert fetched is not None
        assert fetched.continuation["messages"][0]["content"] == "hi"

        found = await store.find_by_signature(
            request_id=request_id,
            actor=actor,
            agent_id="general_assistant",
            server="sandbox",
            tool="exec",
            args_digest="digest",
            workflow_id=None,
            node_id=None,
        )
        assert found is not None and found.id == created.id

        decided = await store.decide(
            created.id, status="approved", decided_by=actor, reason="ok"
        )
        assert decided.status == "approved"
        with pytest.raises(ApprovalConflict):
            await store.decide(created.id, status="denied", decided_by=actor)

        consumed = await store.consume(created.id)
        assert consumed is not None
        assert consumed.continuation == {}
        assert await store.consume(created.id) is None

        expired = ApprovalRecord(
            id=new_approval_id(),
            request_id=request_id,
            conversation_id="conv-pg",
            actor=actor,
            agent_id="general_assistant",
            server="sandbox",
            tool="exec",
            args_preview={},
            args_digest="digest-2",
            status="pending",
            created_at=now,
            expires_at=now - timedelta(seconds=1),
        )
        await store.create(expired)
        with pytest.raises(ApprovalExpired):
            await store.decide(expired.id, status="approved", decided_by=actor)
    finally:
        # Keep the test data isolated; each actor uses a unique UUID.
        pass
