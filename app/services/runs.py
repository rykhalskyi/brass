"""In-process registry of active workflow/agent runs and cancellation helpers.

Phase 5 / A5.5: gives the Admin API a way to inspect in-flight requests and
cancel long-running or broken runs. State is process-local (single Brass
replica); sandbox cleanup goes through the shared ``SandboxManager``.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..agents.runtime import emit_event
from ..persistence.approvals import ApprovalStore
from .audit import audit_security_event
from .sandbox import SandboxManager

logger = logging.getLogger(__name__)

ACTIVE_STATUSES = frozenset({"running", "cancelling", "waiting_approval"})
TERMINAL_STATUSES = frozenset({"completed", "failed", "timeout", "cancelled"})
_VALID_STATUSES = ACTIVE_STATUSES | TERMINAL_STATUSES

_STATUS_MAP = {
    "ok": "completed",
    "approval_required": "waiting_approval",
    "forbidden": "failed",
    "approval_conflict": "failed",
    "no_agent": "failed",
    "no_workflow": "failed",
    "stale_config": "failed",
    "max_iterations": "failed",
}

_MAX_RETAINED_RECORDS = 256


def normalize_run_status(value: str | None) -> str:
    if not value:
        return "completed"
    if value in _STATUS_MAP:
        return _STATUS_MAP[value]
    if value in _VALID_STATUSES:
        return value
    return "failed"


@dataclass
class RunRecord:
    request_id: str
    conversation_id: str | None = None
    workflow_id: str | None = None
    agent_id: str | None = None
    actor: str | None = None
    status: str = "running"
    sandbox_id: str | None = None
    approval_id: str | None = None
    trace_id: str | None = None
    cancel_requested: bool = False
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    task: asyncio.Task[Any] | None = field(default=None, repr=False, compare=False)
    token: object = field(default_factory=object, repr=False, compare=False)

    def public_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "conversation_id": self.conversation_id,
            "workflow_id": self.workflow_id,
            "agent_id": self.agent_id,
            "actor": self.actor,
            "status": self.status,
            "sandbox_id": self.sandbox_id,
            "approval_id": self.approval_id,
            "trace_id": self.trace_id,
            "cancel_requested": self.cancel_requested,
            "started_at": self.started_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


@dataclass(frozen=True)
class CancelOutcome:
    cancelled: list[str] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "cancelled": len(self.cancelled),
            "request_ids": list(self.cancelled),
            "skipped": list(self.skipped),
        }


class RunManager:
    def __init__(
        self,
        sandbox_manager: SandboxManager | None = None,
        approval_store: ApprovalStore | None = None,
        *,
        cancel_wait_seconds: float = 5.0,
    ) -> None:
        self._records: dict[str, RunRecord] = {}
        self._cancelled_request_ids: set[str] = set()
        self._sandbox_manager = sandbox_manager
        self._approval_store = approval_store
        self._cancel_wait_seconds = cancel_wait_seconds

    def start(
        self,
        request_id: str,
        *,
        conversation_id: str | None = None,
        workflow_id: str | None = None,
        agent_id: str | None = None,
        actor: str | None = None,
        task: asyncio.Task[Any] | None = None,
    ) -> RunRecord:
        now = datetime.now(UTC)
        current_task = task
        if current_task is None:
            try:
                current_task = asyncio.current_task()
            except RuntimeError:
                current_task = None
        existing = self._records.get(request_id)
        if existing is not None and existing.status in ACTIVE_STATUSES:
            existing.conversation_id = conversation_id or existing.conversation_id
            existing.workflow_id = workflow_id or existing.workflow_id
            existing.agent_id = agent_id or existing.agent_id
            existing.actor = actor or existing.actor
            existing.status = "running"
            existing.cancel_requested = False
            existing.task = current_task
            existing.token = object()
            existing.updated_at = now
            return existing
        record = RunRecord(
            request_id=request_id,
            conversation_id=conversation_id,
            workflow_id=workflow_id,
            agent_id=agent_id,
            actor=actor,
            task=current_task,
            started_at=now,
            updated_at=now,
        )
        self._records[request_id] = record
        self._prune()
        return record

    def get(self, request_id: str) -> RunRecord | None:
        return self._records.get(request_id)

    def is_cancelled(self, request_id: str | None) -> bool:
        return bool(request_id and request_id in self._cancelled_request_ids)

    def _token_matches(self, record: RunRecord, token: object | None) -> bool:
        return token is None or record.token is token

    def update_route(
        self,
        request_id: str,
        *,
        workflow_id: str | None = None,
        agent_id: str | None = None,
        token: object | None = None,
    ) -> None:
        record = self._records.get(request_id)
        if record is None or not self._token_matches(record, token):
            return
        if workflow_id:
            record.workflow_id = workflow_id
        if agent_id:
            record.agent_id = agent_id
        record.updated_at = datetime.now(UTC)

    def update_trace(
        self,
        request_id: str,
        trace_id: str | None,
        *,
        token: object | None = None,
    ) -> None:
        record = self._records.get(request_id)
        if record is None or not trace_id or not self._token_matches(record, token):
            return
        record.trace_id = trace_id
        record.updated_at = datetime.now(UTC)

    def update_sandbox(
        self,
        request_id: str,
        sandbox_id: str | None,
        *,
        token: object | None = None,
    ) -> None:
        record = self._records.get(request_id)
        if record is None or not sandbox_id or not self._token_matches(record, token):
            return
        record.sandbox_id = sandbox_id
        record.updated_at = datetime.now(UTC)

    def finish(
        self,
        request_id: str,
        status: str | None,
        *,
        approval_id: str | None = None,
        token: object | None = None,
    ) -> None:
        record = self._records.get(request_id)
        if record is None or not self._token_matches(record, token):
            return
        if approval_id is not None:
            record.approval_id = approval_id
        if record.cancel_requested:
            record.status = "cancelled"
        else:
            record.status = normalize_run_status(status)
        record.task = None
        record.updated_at = datetime.now(UTC)

    def list_runs(
        self,
        *,
        status: str | None = "active",
        workflow_id: str | None = None,
        conversation_id: str | None = None,
    ) -> list[RunRecord]:
        records = list(self._records.values())
        if status and status != "all":
            if status == "active":
                records = [item for item in records if item.status in ACTIVE_STATUSES]
            else:
                records = [item for item in records if item.status == status]
        if workflow_id:
            records = [item for item in records if item.workflow_id == workflow_id]
        if conversation_id:
            records = [
                item for item in records if item.conversation_id == conversation_id
            ]
        records.sort(key=lambda item: item.started_at)
        return records

    async def cancel(self, request_id: str, *, actor: str | None = None) -> CancelOutcome:
        record = self._records.get(request_id)
        if record is None:
            return CancelOutcome(
                skipped=[{"request_id": request_id, "reason": "not_found"}]
            )
        if record.status not in ACTIVE_STATUSES:
            return CancelOutcome(
                skipped=[{"request_id": request_id, "reason": record.status}]
            )
        logger.info(
            "cancelling run request_id=%s actor=%s status=%s",
            request_id,
            actor or "unknown",
            record.status,
        )
        await self._cancel_records([record], actor=actor)
        return CancelOutcome(cancelled=[request_id])

    async def cancel_all(self, *, actor: str | None = None) -> CancelOutcome:
        records = [
            item for item in self._records.values() if item.status in ACTIVE_STATUSES
        ]
        if records:
            logger.info(
                "cancelling %d active runs actor=%s",
                len(records),
                actor or "unknown",
            )
            await self._cancel_records(records, actor=actor)
        return CancelOutcome(cancelled=[item.request_id for item in records])

    async def _cancel_records(
        self, records: list[RunRecord], *, actor: str | None = None
    ) -> None:
        now = datetime.now(UTC)
        cancel_actor = actor or "system:cancel"
        tasks: list[asyncio.Task[Any]] = []
        current_task = asyncio.current_task()
        for record in records:
            record.cancel_requested = True
            record.status = "cancelling"
            record.updated_at = now
            self._cancelled_request_ids.add(record.request_id)
            task = record.task
            if task is not None and not task.done() and task is not current_task:
                task.cancel()
                tasks.append(task)
        for record in records:
            await self._cancel_approvals(record, actor=cancel_actor)
        if tasks:
            try:
                await asyncio.wait(tasks, timeout=self._cancel_wait_seconds)
            except Exception:
                logger.debug("waiting for cancelled tasks failed", exc_info=True)
        for record in records:
            await self._close_sandbox(record.sandbox_id)
            if record.status in ACTIVE_STATUSES:
                record.status = "cancelled"
                record.task = None
                record.updated_at = datetime.now(UTC)
            emit_event(
                "run_cancelled",
                request_id=record.request_id,
                conversation_id=record.conversation_id,
                workflow_id=record.workflow_id,
                agent_id=record.agent_id,
                sandbox_id=record.sandbox_id,
                approval_id=record.approval_id,
                actor=cancel_actor,
            )
            audit_security_event(
                event="run_cancelled",
                outcome="cancelled",
                actor=cancel_actor,
                reason="cancel_requested",
                agent_id=record.agent_id,
                resource="run",
                request_id=record.request_id,
                conversation_id=record.conversation_id,
                sandbox_id=record.sandbox_id,
                workflow_id=record.workflow_id,
                approval_id=record.approval_id,
            )

    async def _cancel_approvals(self, record: RunRecord, *, actor: str) -> None:
        if self._approval_store is None:
            return
        try:
            await self._approval_store.cancel_for_request(
                record.request_id,
                approval_id=record.approval_id,
                actor=actor,
                reason="run cancelled",
            )
        except Exception:
            logger.exception(
                "failed to cancel approvals for run %s", record.request_id
            )

    async def _close_sandbox(self, sandbox_id: str | None) -> None:
        if not sandbox_id or self._sandbox_manager is None:
            return
        session = self._sandbox_manager.get(sandbox_id)
        if session is None:
            return
        try:
            await self._sandbox_manager.close(session)
        except Exception:
            logger.exception("failed to close sandbox %s during cancel", sandbox_id)

    def _prune(self) -> None:
        if len(self._records) <= _MAX_RETAINED_RECORDS:
            return
        terminal = sorted(
            (
                item
                for item in self._records.values()
                if item.status not in ACTIVE_STATUSES
            ),
            key=lambda item: item.started_at,
        )
        for item in terminal:
            if len(self._records) <= _MAX_RETAINED_RECORDS:
                break
            self._records.pop(item.request_id, None)
