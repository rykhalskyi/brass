import asyncio

import pytest

from app.services.runs import RunManager, normalize_run_status


class _FakeSession:
    def __init__(self, session_id: str) -> None:
        self.id = session_id


class _FakeApprovalStore:
    def __init__(self) -> None:
        self.cancelled: list[dict] = []

    async def cancel_for_request(
        self,
        request_id,
        *,
        approval_id=None,
        actor,
        reason="",
        now=None,
    ):
        self.cancelled.append(
            {
                "request_id": request_id,
                "approval_id": approval_id,
                "actor": actor,
                "reason": reason,
            }
        )
        return []


class _FakeSandboxManager:
    def __init__(self, *session_ids: str) -> None:
        self.sessions = {session_id: _FakeSession(session_id) for session_id in session_ids}
        self.closed: list[str] = []
        self.close_all_calls = 0

    def get(self, session_id: str | None):
        if not session_id:
            return None
        return self.sessions.get(session_id)

    async def close(self, session) -> None:
        self.closed.append(session.id)
        self.sessions.pop(session.id, None)

    async def close_all(self) -> None:
        self.close_all_calls += 1
        self.closed.extend(sorted(self.sessions))
        self.sessions.clear()


def test_run_manager_tracks_filters_and_finishes():
    manager = RunManager()
    manager.start(
        "req-1",
        conversation_id="conv-1",
        workflow_id="bug_fix",
        agent_id="developer",
        actor="user:alice",
    )
    manager.start("req-2", conversation_id="conv-2", agent_id="general_assistant")
    manager.finish("req-2", "ok")

    active = manager.list_runs(status="active")
    assert [record.request_id for record in active] == ["req-1"]
    assert active[0].workflow_id == "bug_fix"
    assert active[0].status == "running"

    completed = manager.list_runs(status="completed")
    assert [record.request_id for record in completed] == ["req-2"]

    only_wf = manager.list_runs(status="all", workflow_id="bug_fix")
    assert [record.request_id for record in only_wf] == ["req-1"]

    manager.finish("req-1", "ok")
    record = manager.get("req-1")
    assert record is not None
    assert record.status == "completed"
    payload = record.public_dict()
    assert payload["request_id"] == "req-1"
    assert payload["actor"] == "user:alice"
    assert "task" not in payload


def test_finish_honors_cancel_requested():
    manager = RunManager()
    record = manager.start("req-1")
    record.cancel_requested = True
    manager.finish("req-1", "failed")
    assert record.status == "cancelled"


def test_normalize_run_status_explicit_max_iterations_mapping():
    assert normalize_run_status("max_iterations") == "failed"


def test_stale_finish_with_old_token_is_ignored():
    manager = RunManager()
    first = manager.start("req-1", agent_id="developer")
    first_token = first.token
    second = manager.start("req-1", agent_id="reviewer")
    assert second.token is not first_token
    manager.finish("req-1", "completed", token=first_token)
    assert second.status == "running"
    manager.finish("req-1", "completed", token=second.token)
    assert second.status == "completed"


@pytest.mark.asyncio
async def test_cancel_cancels_task_closes_sandbox_and_marks_cancelled():
    sandboxes = _FakeSandboxManager("sbx-1")
    manager = RunManager(sandboxes)

    async def worker() -> None:
        await asyncio.sleep(30)

    task = asyncio.create_task(worker())
    await asyncio.sleep(0)
    record = manager.start("req-1", workflow_id="bug_fix", task=task)
    manager.update_sandbox("req-1", "sbx-1")

    outcome = await manager.cancel("req-1", actor="admin:bob")

    assert outcome.as_dict() == {
        "cancelled": 1,
        "request_ids": ["req-1"],
        "skipped": [],
    }
    assert task.cancelled()
    assert record.status == "cancelled"
    assert record.task is None
    assert sandboxes.closed == ["sbx-1"]


@pytest.mark.asyncio
async def test_cancel_waiting_approval_closes_retained_sandbox_and_is_idempotent():
    sandboxes = _FakeSandboxManager("sbx-retained")
    approvals = _FakeApprovalStore()
    manager = RunManager(sandboxes, approvals)
    record = manager.start("req-wait", workflow_id="bug_fix")
    manager.update_sandbox("req-wait", "sbx-retained")
    manager.finish("req-wait", "approval_required", approval_id="apr-1")

    assert record.status == "waiting_approval"
    assert record.approval_id == "apr-1"

    first = await manager.cancel("req-wait", actor="admin:bob")
    assert first.as_dict()["cancelled"] == 1
    assert sandboxes.closed == ["sbx-retained"]
    assert record.status == "cancelled"
    assert manager.is_cancelled("req-wait") is True
    assert approvals.cancelled == [
        {
            "request_id": "req-wait",
            "approval_id": "apr-1",
            "actor": "admin:bob",
            "reason": "run cancelled",
        }
    ]

    second = await manager.cancel("req-wait")
    assert second.as_dict() == {
        "cancelled": 0,
        "request_ids": [],
        "skipped": [{"request_id": "req-wait", "reason": "cancelled"}],
    }
    assert sandboxes.closed == ["sbx-retained"]


@pytest.mark.asyncio
async def test_cancel_all_cancels_active_runs_and_closes_all_sandboxes():
    sandboxes = _FakeSandboxManager("sbx-1", "sbx-2", "sbx-other")
    manager = RunManager(sandboxes)

    async def worker() -> None:
        await asyncio.sleep(30)

    task_one = asyncio.create_task(worker())
    task_two = asyncio.create_task(worker())
    await asyncio.sleep(0)
    manager.start("req-1", task=task_one)
    manager.update_sandbox("req-1", "sbx-1")
    manager.start("req-2", task=task_two)
    manager.update_sandbox("req-2", "sbx-2")
    manager.start("req-done")
    manager.finish("req-done", "ok")

    outcome = await manager.cancel_all(actor="admin:bob")

    assert outcome.as_dict() == {
        "cancelled": 2,
        "request_ids": ["req-1", "req-2"],
        "skipped": [],
    }
    assert task_one.cancelled() and task_two.cancelled()
    assert sandboxes.close_all_calls == 0
    assert sorted(sandboxes.closed) == ["sbx-1", "sbx-2"]
    assert "sbx-other" in sandboxes.sessions
    assert manager.get("req-done").status == "completed"


@pytest.mark.asyncio
async def test_cancel_unknown_run_is_skipped():
    manager = RunManager()
    outcome = await manager.cancel("missing")
    assert outcome.as_dict() == {
        "cancelled": 0,
        "request_ids": [],
        "skipped": [{"request_id": "missing", "reason": "not_found"}],
    }
