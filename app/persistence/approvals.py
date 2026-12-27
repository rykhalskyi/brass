"""Durable approval records (PostgreSQL, startup DDL per D-44)."""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

import psycopg
from psycopg.types.json import Jsonb

from ..services.approval_crypto import ContinuationCipher, ContinuationDecryptError

_SCHEMA_VERSION = 2

logger = logging.getLogger(__name__)
_SCHEMA_LOCK_KEY = 734632198

_COLUMNS = (
    "id",
    "request_id",
    "conversation_id",
    "actor",
    "agent_id",
    "workflow_id",
    "node_id",
    "call_id",
    "sandbox_id",
    "server",
    "tool",
    "args_preview",
    "args_digest",
    "status",
    "created_at",
    "expires_at",
    "decided_by",
    "decided_at",
    "reason",
    "consumed_at",
    "continuation",
    "link_token",
    "csrf_token",
    "resume_status",
    "resume_error",
)
_SELECT_COLUMNS = ", ".join(_COLUMNS)

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS brass_approvals (
        id text PRIMARY KEY,
        request_id text,
        conversation_id text,
        actor text NOT NULL,
        agent_id text NOT NULL,
        workflow_id text,
        node_id text,
        call_id text,
        sandbox_id text,
        server text NOT NULL,
        tool text NOT NULL,
        args_preview jsonb NOT NULL DEFAULT '{}'::jsonb,
        args_digest text NOT NULL,
        status text NOT NULL DEFAULT 'pending',
        created_at timestamptz NOT NULL,
        expires_at timestamptz NOT NULL,
        decided_by text,
        decided_at timestamptz,
        reason text NOT NULL DEFAULT '',
        consumed_at timestamptz,
        continuation jsonb NOT NULL DEFAULT '{}'::jsonb,
        link_token text NOT NULL DEFAULT '',
        csrf_token text NOT NULL DEFAULT '',
        resume_status text NOT NULL DEFAULT 'not_started',
        resume_error text NOT NULL DEFAULT ''
    )
    """,
    # Additive upgrades for databases created before these columns existed.
    "ALTER TABLE brass_approvals ADD COLUMN IF NOT EXISTS call_id text",
    "ALTER TABLE brass_approvals ADD COLUMN IF NOT EXISTS sandbox_id text",
    "ALTER TABLE brass_approvals ADD COLUMN IF NOT EXISTS continuation "
    "jsonb NOT NULL DEFAULT '{}'::jsonb",
    "ALTER TABLE brass_approvals ADD COLUMN IF NOT EXISTS link_token "
    "text NOT NULL DEFAULT ''",
    "ALTER TABLE brass_approvals ADD COLUMN IF NOT EXISTS csrf_token "
    "text NOT NULL DEFAULT ''",
    "ALTER TABLE brass_approvals ADD COLUMN IF NOT EXISTS resume_status "
    "text NOT NULL DEFAULT 'not_started'",
    "ALTER TABLE brass_approvals ADD COLUMN IF NOT EXISTS resume_error "
    "text NOT NULL DEFAULT ''",
    """
    CREATE INDEX IF NOT EXISTS brass_approvals_actor_status_idx
        ON brass_approvals (actor, status, expires_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS brass_approvals_signature_idx
        ON brass_approvals (request_id, actor, server, tool, args_digest)
    """,
    """
    CREATE TABLE IF NOT EXISTS brass_schema_meta (
        name text PRIMARY KEY,
        version integer NOT NULL,
        updated_at timestamptz NOT NULL DEFAULT now()
    )
    """,
)


def utcnow() -> datetime:
    return datetime.now(UTC)


class ApprovalError(Exception):
    pass


class ApprovalNotFound(ApprovalError):
    pass


class ApprovalConflict(ApprovalError):
    pass


class ApprovalExpired(ApprovalError):
    pass


@dataclass
class ApprovalRecord:
    id: str
    request_id: str | None
    conversation_id: str | None
    actor: str
    agent_id: str
    server: str
    tool: str
    args_preview: dict[str, Any]
    args_digest: str
    status: str
    created_at: datetime
    expires_at: datetime
    workflow_id: str | None = None
    node_id: str | None = None
    call_id: str | None = None
    sandbox_id: str | None = None
    decided_by: str | None = None
    decided_at: datetime | None = None
    reason: str = ""
    consumed_at: datetime | None = None
    continuation: dict[str, Any] = field(default_factory=dict)
    link_token: str = ""
    csrf_token: str = ""
    resume_status: str = "not_started"
    resume_error: str = ""
    continuation_error: str = ""

    def is_expired(self, now: datetime | None = None) -> bool:
        return self.expires_at <= (now or utcnow())

    def public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status,
            "request_id": self.request_id,
            "conversation_id": self.conversation_id,
            "actor": self.actor,
            "agent_id": self.agent_id,
            "workflow_id": self.workflow_id,
            "node_id": self.node_id,
            "call_id": self.call_id,
            "sandbox_id": self.sandbox_id,
            "server": self.server,
            "tool": self.tool,
            "preview": self.args_preview,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "decided_by": self.decided_by,
            "decided_at": self.decided_at.isoformat() if self.decided_at else None,
            "reason": self.reason,
            "resume_status": self.resume_status,
        }


_ApprovalRecordList = list["ApprovalRecord"]


class ApprovalStore(Protocol):
    async def ensure_schema(self) -> None: ...

    async def create(self, record: ApprovalRecord) -> ApprovalRecord: ...

    async def get(self, approval_id: str) -> ApprovalRecord | None: ...

    async def list(
        self,
        *,
        status: str | None = None,
        actor: str | None = None,
        limit: int = 100,
    ) -> list[ApprovalRecord]: ...

    async def count(
        self,
        *,
        status: str | None = None,
        actor: str | None = None,
    ) -> int: ...

    async def find_by_signature(
        self,
        *,
        request_id: str | None,
        actor: str,
        agent_id: str,
        server: str,
        tool: str,
        args_digest: str,
        workflow_id: str | None,
        node_id: str | None,
        call_id: str | None = None,
        now: datetime | None = None,
    ) -> ApprovalRecord | None: ...

    async def decide(
        self,
        approval_id: str,
        *,
        status: str,
        decided_by: str,
        reason: str = "",
        now: datetime | None = None,
    ) -> ApprovalRecord: ...

    async def consume(
        self, approval_id: str, *, now: datetime | None = None
    ) -> ApprovalRecord | None: ...

    async def update_resume(
        self, approval_id: str, *, status: str, error: str = ""
    ) -> None: ...

    async def update_continuation(
        self, approval_id: str, continuation: dict[str, Any]
    ) -> None: ...

    async def cancel_for_request(
        self,
        request_id: str | None,
        *,
        approval_id: str | None = None,
        actor: str,
        reason: str = "",
        now: datetime | None = None,
    ) -> _ApprovalRecordList: ...


def _row_to_record(
    row: Any, cipher: ContinuationCipher | None = None
) -> ApprovalRecord:
    if not isinstance(row, dict):
        row = dict(zip(_COLUMNS, row, strict=True))
    preview = row["args_preview"]
    if isinstance(preview, str):
        try:
            preview = json.loads(preview)
        except ValueError:
            preview = {"value": preview}
    continuation = row["continuation"]
    if isinstance(continuation, str):
        try:
            continuation = json.loads(continuation)
        except ValueError:
            continuation = {}
    continuation_error = ""
    if cipher is not None:
        try:
            continuation = cipher.decrypt(continuation)
        except ContinuationDecryptError as exc:
            logger.warning(
                "approval continuation decrypt failed for %s: %s",
                row["id"],
                type(exc).__name__,
            )
            continuation = {}
            continuation_error = str(exc)
    return ApprovalRecord(
        id=str(row["id"]),
        request_id=row["request_id"],
        conversation_id=row["conversation_id"],
        actor=row["actor"],
        agent_id=row["agent_id"],
        workflow_id=row["workflow_id"],
        node_id=row["node_id"],
        call_id=row["call_id"],
        sandbox_id=row["sandbox_id"],
        server=row["server"],
        tool=row["tool"],
        args_preview=preview if isinstance(preview, dict) else {"value": preview},
        args_digest=row["args_digest"],
        status=row["status"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        decided_by=row["decided_by"],
        decided_at=row["decided_at"],
        reason=row["reason"] or "",
        consumed_at=row["consumed_at"],
        continuation=continuation if isinstance(continuation, dict) else {},
        link_token=row["link_token"] or "",
        csrf_token=row["csrf_token"] or "",
        resume_status=row["resume_status"] or "not_started",
        resume_error=row["resume_error"] or "",
        continuation_error=continuation_error,
    )


def _normalize_time(value: datetime | None) -> datetime:
    now = value or utcnow()
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now


class PostgresApprovalStore:
    """PostgreSQL approval store; the only production persistence path (D-44)."""

    def __init__(
        self,
        database_url: str | None,
        *,
        encryption_key: str | None = None,
    ) -> None:
        self._database_url = database_url
        self._cipher = ContinuationCipher(database_url, encryption_key)

    def _require_url(self) -> str:
        if not self._database_url:
            raise RuntimeError("DATABASE_URL is required for durable approvals")
        return self._database_url

    async def _connect(self) -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(self._require_url())

    async def ensure_schema(self) -> None:
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
                for statement in _SCHEMA_STATEMENTS:
                    await cur.execute(statement)
                await cur.execute(
                    """
                    INSERT INTO brass_schema_meta (name, version, updated_at)
                    VALUES ('approvals', %s, now())
                    ON CONFLICT (name) DO UPDATE
                    SET version = GREATEST(brass_schema_meta.version, EXCLUDED.version),
                        updated_at = now()
                    """,
                    (_SCHEMA_VERSION,),
                )
            await conn.commit()

    async def _expire_stale(self, conn: psycopg.AsyncConnection, now: datetime) -> None:
        await conn.execute(
            """
            UPDATE brass_approvals
            SET status = 'expired'
            WHERE status IN ('pending', 'approved', 'denied')
              AND consumed_at IS NULL
              AND expires_at <= %s
            """,
            (now,),
        )

    async def create(self, record: ApprovalRecord) -> ApprovalRecord:
        async with await self._connect() as conn:
            await conn.execute(
                f"""
                INSERT INTO brass_approvals ({_SELECT_COLUMNS}) VALUES (
                    {", ".join(["%s"] * len(_COLUMNS))}
                )
                """,
                (
                    record.id,
                    record.request_id,
                    record.conversation_id,
                    record.actor,
                    record.agent_id,
                    record.workflow_id,
                    record.node_id,
                    record.call_id,
                    record.sandbox_id,
                    record.server,
                    record.tool,
                    Jsonb(record.args_preview),
                    record.args_digest,
                    record.status,
                    record.created_at,
                    record.expires_at,
                    record.decided_by,
                    record.decided_at,
                    record.reason,
                    record.consumed_at,
                    Jsonb(self._cipher.encrypt(record.continuation)),
                    record.link_token,
                    record.csrf_token,
                    record.resume_status,
                    record.resume_error,
                ),
            )
            await conn.commit()
        return record

    async def get(self, approval_id: str) -> ApprovalRecord | None:
        now = utcnow()
        async with await self._connect() as conn:
            await self._expire_stale(conn, now)
            async with conn.cursor() as cur:
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM brass_approvals WHERE id = %s",
                    (approval_id,),
                )
                row = await cur.fetchone()
            await conn.commit()
        return _row_to_record(row, self._cipher) if row else None

    async def list(
        self,
        *,
        status: str | None = None,
        actor: str | None = None,
        limit: int = 100,
    ) -> list[ApprovalRecord]:
        now = utcnow()
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = %s")
            params.append(status)
        if actor is not None:
            clauses.append("actor = %s")
            params.append(actor)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 500)))
        async with await self._connect() as conn:
            await self._expire_stale(conn, now)
            async with conn.cursor() as cur:
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM brass_approvals {where} "
                    "ORDER BY created_at DESC LIMIT %s",
                    tuple(params),
                )
                rows = await cur.fetchall()
            await conn.commit()
        return [_row_to_record(row, self._cipher) for row in rows]

    async def count(
        self,
        *,
        status: str | None = None,
        actor: str | None = None,
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = %s")
            params.append(status)
        if actor is not None:
            clauses.append("actor = %s")
            params.append(actor)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        async with await self._connect() as conn:
            await self._expire_stale(conn, utcnow())
            async with conn.cursor() as cur:
                await cur.execute(
                    f"SELECT count(*) FROM brass_approvals {where}",
                    tuple(params),
                )
                row = await cur.fetchone()
            await conn.commit()
        return int(row[0]) if row else 0

    async def find_by_signature(
        self,
        *,
        request_id: str | None,
        actor: str,
        agent_id: str,
        server: str,
        tool: str,
        args_digest: str,
        workflow_id: str | None,
        node_id: str | None,
        call_id: str | None = None,
        now: datetime | None = None,
    ) -> ApprovalRecord | None:
        now = _normalize_time(now)
        async with await self._connect() as conn:
            await self._expire_stale(conn, now)
            async with conn.cursor() as cur:
                await cur.execute(
                    f"""
                    SELECT {_SELECT_COLUMNS} FROM brass_approvals
                    WHERE request_id IS NOT DISTINCT FROM %s
                      AND actor = %s
                      AND agent_id = %s
                      AND server = %s
                      AND tool = %s
                      AND args_digest = %s
                      AND workflow_id IS NOT DISTINCT FROM %s
                      AND node_id IS NOT DISTINCT FROM %s
                      AND call_id IS NOT DISTINCT FROM %s
                      AND status IN ('pending', 'approved', 'denied', 'cancelled')
                      AND (consumed_at IS NOT NULL OR expires_at > %s)
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (
                        request_id,
                        actor,
                        agent_id,
                        server,
                        tool,
                        args_digest,
                        workflow_id,
                        node_id,
                        call_id,
                        now,
                    ),
                )
                row = await cur.fetchone()
            await conn.commit()
        return _row_to_record(row, self._cipher) if row else None

    async def decide(
        self,
        approval_id: str,
        *,
        status: str,
        decided_by: str,
        reason: str = "",
        now: datetime | None = None,
    ) -> ApprovalRecord:
        now = _normalize_time(now)
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM brass_approvals "
                    "WHERE id = %s FOR UPDATE",
                    (approval_id,),
                )
                row = await cur.fetchone()
                if row is None:
                    raise ApprovalNotFound(approval_id)
                record = _row_to_record(row, self._cipher)
                if record.status in ("pending", "approved", "denied") and record.expires_at <= now:
                    if record.status == "pending":
                        await cur.execute(
                            "UPDATE brass_approvals SET status = 'expired' WHERE id = %s",
                            (approval_id,),
                        )
                        await conn.commit()
                    raise ApprovalExpired(approval_id)
                if record.status in ("expired", "cancelled"):
                    raise ApprovalExpired(approval_id)
                if record.status != "pending" or record.consumed_at is not None:
                    raise ApprovalConflict(approval_id)
                await cur.execute(
                    f"""
                    UPDATE brass_approvals
                    SET status = %s, decided_by = %s, decided_at = %s, reason = %s
                    WHERE id = %s
                    RETURNING {_SELECT_COLUMNS}
                    """,
                    (status, decided_by, now, reason, approval_id),
                )
                updated = await cur.fetchone()
            await conn.commit()
        assert updated is not None
        return _row_to_record(updated, self._cipher)

    async def consume(
        self, approval_id: str, *, now: datetime | None = None
    ) -> ApprovalRecord | None:
        now = _normalize_time(now)
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"""
                    UPDATE brass_approvals
                    SET consumed_at = %s, continuation = '{{}}'::jsonb
                    WHERE id = %s
                      AND consumed_at IS NULL
                      AND status IN ('approved', 'denied')
                      AND expires_at > %s
                    RETURNING {_SELECT_COLUMNS}
                    """,
                    (now, approval_id, now),
                )
                row = await cur.fetchone()
            await conn.commit()
        return _row_to_record(row, self._cipher) if row else None

    async def update_resume(
        self, approval_id: str, *, status: str, error: str = ""
    ) -> None:
        async with await self._connect() as conn:
            await conn.execute(
                "UPDATE brass_approvals SET resume_status = %s, resume_error = %s "
                "WHERE id = %s",
                (status, error[:500], approval_id),
            )
            await conn.commit()

    async def update_continuation(
        self, approval_id: str, continuation: dict[str, Any]
    ) -> None:
        async with await self._connect() as conn:
            await conn.execute(
                "UPDATE brass_approvals SET continuation = %s "
                "WHERE id = %s AND status = 'pending'",
                (Jsonb(self._cipher.encrypt(continuation)), approval_id),
            )
            await conn.commit()

    async def cancel_for_request(
        self,
        request_id: str | None,
        *,
        approval_id: str | None = None,
        actor: str,
        reason: str = "",
        now: datetime | None = None,
    ) -> _ApprovalRecordList:
        if not request_id and not approval_id:
            return []
        now = _normalize_time(now)
        label = reason[:500]
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"""
                    UPDATE brass_approvals
                    SET status = 'cancelled',
                        decided_by = %s,
                        decided_at = %s,
                        reason = %s,
                        consumed_at = %s,
                        continuation = '{{}}'::jsonb,
                        resume_status = 'cancelled',
                        resume_error = %s
                    WHERE consumed_at IS NULL
                      AND status IN ('pending', 'approved', 'denied')
                      AND (
                          (%s::text IS NOT NULL AND request_id = %s::text)
                          OR (%s::text IS NOT NULL AND id = %s::text)
                      )
                    RETURNING {_SELECT_COLUMNS}
                    """,
                    (
                        actor,
                        now,
                        label,
                        now,
                        label,
                        request_id,
                        request_id,
                        approval_id,
                        approval_id,
                    ),
                )
                rows = await cur.fetchall()
            await conn.commit()
        return [_row_to_record(row, self._cipher) for row in rows]


def make_approval_store(
    database_url: str | None, *, encryption_key: str | None = None
) -> PostgresApprovalStore:
    return PostgresApprovalStore(database_url, encryption_key=encryption_key)


def new_approval_id() -> str:
    return f"apr_{uuid.uuid4().hex}"
