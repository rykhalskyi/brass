"""Persistent core registry store (PostgreSQL, startup DDL per D-44)."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal, Protocol

import psycopg
from psycopg.types.json import Jsonb

_SCHEMA_VERSION = 4
_SCHEMA_LOCK_KEY = 734632199
_SEED_LOCK_KEY = 734632200
_WRITE_LOCK_KEY = 734632201

_COLUMNS = (
    "kind",
    "id",
    "spec",
    "enabled",
    "labels",
    "version",
    "source",
    "updated_by",
    "created_at",
    "updated_at",
)
_SELECT_COLUMNS = ", ".join(_COLUMNS)
_HISTORY_COLUMNS = (*_COLUMNS, "deleted")

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS brass_registry_records (
        kind text NOT NULL,
        id text NOT NULL,
        spec jsonb NOT NULL,
        enabled boolean NOT NULL DEFAULT true,
        labels jsonb NOT NULL DEFAULT '{}'::jsonb,
        version integer NOT NULL DEFAULT 1,
        source text NOT NULL DEFAULT 'yaml_seed',
        updated_by text NOT NULL DEFAULT 'system',
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (kind, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS brass_registry_record_versions (
        kind text NOT NULL,
        id text NOT NULL,
        version integer NOT NULL,
        spec jsonb NOT NULL,
        enabled boolean NOT NULL,
        labels jsonb NOT NULL DEFAULT '{}'::jsonb,
        source text NOT NULL,
        updated_by text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        deleted boolean NOT NULL DEFAULT false,
        PRIMARY KEY (kind, id, version)
    )
    """,
    """
    ALTER TABLE brass_registry_records
        ADD COLUMN IF NOT EXISTS labels jsonb NOT NULL DEFAULT '{}'::jsonb
    """,
    """
    ALTER TABLE brass_registry_record_versions
        ADD COLUMN IF NOT EXISTS deleted boolean NOT NULL DEFAULT false
    """,
    """
    ALTER TABLE brass_registry_record_versions
        ADD COLUMN IF NOT EXISTS labels jsonb NOT NULL DEFAULT '{}'::jsonb
    """,
    """
    CREATE TABLE IF NOT EXISTS brass_registry_seed_state (
        name text PRIMARY KEY,
        seeded_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS brass_schema_meta (
        name text PRIMARY KEY,
        version integer NOT NULL,
        updated_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS brass_registry_records_kind_enabled_idx
        ON brass_registry_records (kind, enabled, id)
    """,
)


_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def valid_id(value: Any) -> bool:
    """Shared slug validation for registry record IDs across YAML/API/CLI."""
    return isinstance(value, str) and _ID_RE.fullmatch(value) is not None


class RegistryKind(StrEnum):
    AGENT = "agent"
    WORKFLOW = "workflow"
    MCP = "mcp"
    SKILL = "skill"
    SCRIPT = "script"
    SANDBOX_PROFILE = "sandbox_profile"
    SECURITY_POLICY = "security_policy"
    PROMPT = "prompt"
    MODEL_ALIAS = "model_alias"
    ROUTING_SETTINGS = "routing_settings"
    SANDBOX_SETTINGS = "sandbox_settings"


class RegistryStoreError(Exception):
    pass


class RegistryConflict(RegistryStoreError):
    pass


class RegistryNotFound(RegistryStoreError):
    pass


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass
class RegistryRecord:
    kind: RegistryKind
    id: str
    spec: dict[str, Any]
    enabled: bool = True
    labels: dict[str, str] = field(default_factory=dict)
    version: int = 1
    source: str = "api"
    updated_by: str = "system"
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)
    deleted: bool = False


@dataclass(frozen=True)
class RegistryBatchChange:
    kind: RegistryKind
    id: str
    action: Literal["update", "delete"] = "update"
    spec: dict[str, Any] | None = None
    enabled: bool | None = None
    labels: dict[str, str] | None = None


@dataclass(frozen=True)
class SeedResult:
    ran: bool
    inserted: int
    skipped: int


class RegistryStore(Protocol):
    async def ensure_schema(self) -> None: ...

    async def get(self, kind: RegistryKind, record_id: str) -> RegistryRecord | None: ...

    async def list_records(
        self, kind: RegistryKind, *, include_disabled: bool = True
    ) -> list[RegistryRecord]: ...

    async def count(self, kind: RegistryKind | None = None) -> int: ...

    async def create(self, record: RegistryRecord) -> RegistryRecord: ...

    async def update(
        self,
        kind: RegistryKind,
        record_id: str,
        *,
        spec: dict[str, Any] | None = None,
        enabled: bool | None = None,
        labels: dict[str, str] | None = None,
        source: str = "api",
        updated_by: str = "system",
    ) -> RegistryRecord: ...

    async def set_enabled(
        self,
        kind: RegistryKind,
        record_id: str,
        *,
        enabled: bool,
        source: str = "api",
        updated_by: str = "system",
    ) -> RegistryRecord: ...

    async def delete(
        self,
        kind: RegistryKind,
        record_id: str,
        *,
        source: str = "api",
        updated_by: str = "system",
    ) -> bool: ...

    async def apply_changes(
        self,
        changes: Sequence[RegistryBatchChange],
        *,
        source: str = "api",
        updated_by: str = "system",
    ) -> list[RegistryRecord]: ...

    def write_lock(self) -> AbstractAsyncContextManager[None]: ...

    async def history(self, kind: RegistryKind, record_id: str) -> list[RegistryRecord]: ...

    async def has_seed(self, name: str) -> bool: ...

    async def seed(self, records: Sequence[RegistryRecord]) -> SeedResult: ...

    async def seed_once(self, name: str, records: Sequence[RegistryRecord]) -> SeedResult: ...


def _row_to_record(row: Any, *, columns: tuple[str, ...] = _COLUMNS) -> RegistryRecord:
    if not isinstance(row, dict):
        row = dict(zip(columns, row, strict=True))
    raw_labels = row.get("labels")
    labels = (
        {str(key): str(value) for key, value in raw_labels.items()}
        if isinstance(raw_labels, dict)
        else {}
    )
    return RegistryRecord(
        kind=RegistryKind(row["kind"]),
        id=str(row["id"]),
        spec=row["spec"] if isinstance(row["spec"], dict) else {},
        enabled=bool(row["enabled"]),
        labels=labels,
        version=int(row["version"]),
        source=str(row["source"]),
        updated_by=str(row["updated_by"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        deleted=bool(row.get("deleted", False)),
    )


def _insert_record(record: RegistryRecord, now: datetime, *, version: int = 1) -> RegistryRecord:
    return RegistryRecord(
        kind=record.kind,
        id=record.id,
        spec=record.spec,
        enabled=record.enabled,
        labels=dict(record.labels),
        version=version,
        source=record.source,
        updated_by=record.updated_by,
        created_at=now,
        updated_at=now,
    )


class PostgresRegistryStore:
    def __init__(self, database_url: str | None) -> None:
        self._database_url = database_url

    def _require_url(self) -> str:
        if not self._database_url:
            raise RuntimeError("DATABASE_URL is required for the PostgreSQL registry store")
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
                    VALUES ('registry_store', %s, now())
                    ON CONFLICT (name) DO UPDATE
                    SET version = GREATEST(brass_schema_meta.version, EXCLUDED.version),
                        updated_at = now()
                    """,
                    (_SCHEMA_VERSION,),
                )
            await conn.commit()

    async def get(self, kind: RegistryKind, record_id: str) -> RegistryRecord | None:
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM brass_registry_records "
                    "WHERE kind = %s AND id = %s",
                    (kind.value, record_id),
                )
                row = await cur.fetchone()
            await conn.commit()
        return _row_to_record(row) if row else None

    async def list_records(
        self, kind: RegistryKind, *, include_disabled: bool = True
    ) -> list[RegistryRecord]:
        where = "WHERE kind = %s" if include_disabled else "WHERE kind = %s AND enabled"
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM brass_registry_records "
                    f"{where} ORDER BY id",
                    (kind.value,),
                )
                rows = await cur.fetchall()
            await conn.commit()
        return [_row_to_record(row) for row in rows]

    async def count(self, kind: RegistryKind | None = None) -> int:
        sql = "SELECT count(*) FROM brass_registry_records"
        params: tuple[Any, ...] = ()
        if kind is not None:
            sql += " WHERE kind = %s"
            params = (kind.value,)
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, params)
                row = await cur.fetchone()
            await conn.commit()
        return int(row[0]) if row else 0

    async def create(self, record: RegistryRecord) -> RegistryRecord:
        now = utcnow()
        try:
            async with await self._connect() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT COALESCE(MAX(version), 0) "
                        "FROM brass_registry_record_versions "
                        "WHERE kind = %s AND id = %s",
                        (record.kind.value, record.id),
                    )
                    row = await cur.fetchone()
                    next_version = int(row[0]) + 1 if row else 1
                    created = _insert_record(record, now, version=next_version)
                    await cur.execute(
                        f"""
                        INSERT INTO brass_registry_records ({_SELECT_COLUMNS})
                        VALUES ({", ".join(["%s"] * len(_COLUMNS))})
                        """,
                        (
                            created.kind.value,
                            created.id,
                            Jsonb(created.spec),
                            created.enabled,
                            Jsonb(created.labels),
                            created.version,
                            created.source,
                            created.updated_by,
                            created.created_at,
                            created.updated_at,
                        ),
                    )
                    await self._insert_version(cur, created, created.version)
                await conn.commit()
        except psycopg.errors.UniqueViolation as exc:
            raise RegistryConflict(
                f"{record.kind.value} {record.id!r} already exists"
            ) from exc
        return created

    async def update(
        self,
        kind: RegistryKind,
        record_id: str,
        *,
        spec: dict[str, Any] | None = None,
        enabled: bool | None = None,
        labels: dict[str, str] | None = None,
        source: str = "api",
        updated_by: str = "system",
    ) -> RegistryRecord:
        now = utcnow()
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM brass_registry_records "
                    "WHERE kind = %s AND id = %s FOR UPDATE",
                    (kind.value, record_id),
                )
                row = await cur.fetchone()
                if row is None:
                    raise RegistryNotFound(f"{kind.value} {record_id!r} not found")
                current = _row_to_record(row)
                updated = RegistryRecord(
                    kind=kind,
                    id=record_id,
                    spec=spec if spec is not None else current.spec,
                    enabled=enabled if enabled is not None else current.enabled,
                    labels=dict(labels) if labels is not None else current.labels,
                    version=current.version + 1,
                    source=source,
                    updated_by=updated_by,
                    created_at=current.created_at,
                    updated_at=now,
                )
                await cur.execute(
                    """
                    UPDATE brass_registry_records
                    SET spec = %s, enabled = %s, labels = %s, version = %s,
                        source = %s, updated_by = %s, updated_at = %s
                    WHERE kind = %s AND id = %s
                    """,
                    (
                        Jsonb(updated.spec),
                        updated.enabled,
                        Jsonb(updated.labels),
                        updated.version,
                        updated.source,
                        updated.updated_by,
                        updated.updated_at,
                        kind.value,
                        record_id,
                    ),
                )
                await self._insert_version(cur, updated, updated.version)
            await conn.commit()
        return updated

    async def set_enabled(
        self,
        kind: RegistryKind,
        record_id: str,
        *,
        enabled: bool,
        source: str = "api",
        updated_by: str = "system",
    ) -> RegistryRecord:
        return await self.update(
            kind,
            record_id,
            enabled=enabled,
            source=source,
            updated_by=updated_by,
        )

    async def delete(
        self,
        kind: RegistryKind,
        record_id: str,
        *,
        source: str = "api",
        updated_by: str = "system",
    ) -> bool:
        now = utcnow()
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM brass_registry_records "
                    "WHERE kind = %s AND id = %s FOR UPDATE",
                    (kind.value, record_id),
                )
                row = await cur.fetchone()
                if row is None:
                    await conn.commit()
                    return False
                current = _row_to_record(row)
                tombstone = RegistryRecord(
                    kind=kind,
                    id=record_id,
                    spec=current.spec,
                    enabled=current.enabled,
                    labels=dict(current.labels),
                    version=current.version + 1,
                    source=source,
                    updated_by=updated_by,
                    created_at=current.created_at,
                    updated_at=now,
                    deleted=True,
                )
                await self._insert_version(cur, tombstone, tombstone.version)
                await cur.execute(
                    "DELETE FROM brass_registry_records WHERE kind = %s AND id = %s",
                    (kind.value, record_id),
                )
            await conn.commit()
        return True

    async def apply_changes(
        self,
        changes: Sequence[RegistryBatchChange],
        *,
        source: str = "api",
        updated_by: str = "system",
    ) -> list[RegistryRecord]:
        if not changes:
            return []
        now = utcnow()
        results: list[RegistryRecord] = []
        async with await self._connect() as conn:
            try:
                async with conn.cursor() as cur:
                    for change in changes:
                        await cur.execute(
                            f"SELECT {_SELECT_COLUMNS} FROM brass_registry_records "
                            "WHERE kind = %s AND id = %s FOR UPDATE",
                            (change.kind.value, change.id),
                        )
                        row = await cur.fetchone()
                        if row is None:
                            raise RegistryNotFound(
                                f"{change.kind.value} {change.id!r} not found"
                            )
                        current = _row_to_record(row)
                        if change.action == "delete":
                            result = RegistryRecord(
                                kind=change.kind,
                                id=change.id,
                                spec=current.spec,
                                enabled=current.enabled,
                                labels=dict(current.labels),
                                version=current.version + 1,
                                source=source,
                                updated_by=updated_by,
                                created_at=current.created_at,
                                updated_at=now,
                                deleted=True,
                            )
                            await self._insert_version(cur, result, result.version)
                            await cur.execute(
                                "DELETE FROM brass_registry_records "
                                "WHERE kind = %s AND id = %s",
                                (change.kind.value, change.id),
                            )
                        else:
                            result = RegistryRecord(
                                kind=change.kind,
                                id=change.id,
                                spec=(
                                    change.spec
                                    if change.spec is not None
                                    else current.spec
                                ),
                                enabled=(
                                    change.enabled
                                    if change.enabled is not None
                                    else current.enabled
                                ),
                                labels=(
                                    dict(change.labels)
                                    if change.labels is not None
                                    else current.labels
                                ),
                                version=current.version + 1,
                                source=source,
                                updated_by=updated_by,
                                created_at=current.created_at,
                                updated_at=now,
                            )
                            await cur.execute(
                                """
                                UPDATE brass_registry_records
                                SET spec = %s, enabled = %s, labels = %s,
                                    version = %s, source = %s, updated_by = %s,
                                    updated_at = %s
                                WHERE kind = %s AND id = %s
                                """,
                                (
                                    Jsonb(result.spec),
                                    result.enabled,
                                    Jsonb(result.labels),
                                    result.version,
                                    result.source,
                                    result.updated_by,
                                    result.updated_at,
                                    change.kind.value,
                                    change.id,
                                ),
                            )
                            await self._insert_version(cur, result, result.version)
                        results.append(result)
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        return results

    async def history(self, kind: RegistryKind, record_id: str) -> list[RegistryRecord]:
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT kind, id, spec, enabled, labels, version, source,
                           updated_by, created_at, created_at, deleted
                    FROM brass_registry_record_versions
                    WHERE kind = %s AND id = %s
                    ORDER BY version ASC
                    """,
                    (kind.value, record_id),
                )
                rows = await cur.fetchall()
            await conn.commit()
        return [_row_to_record(row, columns=_HISTORY_COLUMNS) for row in rows]

    @asynccontextmanager
    async def write_lock(self) -> AsyncIterator[None]:
        async with await psycopg.AsyncConnection.connect(
            self._require_url(), autocommit=True
        ) as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT pg_advisory_lock(%s)", (_WRITE_LOCK_KEY,))
            try:
                yield
            finally:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT pg_advisory_unlock(%s)", (_WRITE_LOCK_KEY,))

    async def _insert_version(
        self, cur: psycopg.AsyncCursor, record: RegistryRecord, version: int
    ) -> None:
        await cur.execute(
            """
            INSERT INTO brass_registry_record_versions
                (kind, id, version, spec, enabled, labels, source, updated_by,
                 created_at, deleted)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                record.kind.value,
                record.id,
                version,
                Jsonb(record.spec),
                record.enabled,
                Jsonb(record.labels),
                record.source,
                record.updated_by,
                record.updated_at,
                record.deleted,
            ),
        )

    async def _seed_with_cursor(
        self, cur: psycopg.AsyncCursor, records: Sequence[RegistryRecord], now: datetime
    ) -> tuple[int, int]:
        inserted = 0
        skipped = 0
        for record in records:
            await cur.execute(
                "SELECT COALESCE(MAX(version), 0) "
                "FROM brass_registry_record_versions "
                "WHERE kind = %s AND id = %s",
                (record.kind.value, record.id),
            )
            row = await cur.fetchone()
            next_version = int(row[0]) + 1 if row else 1
            candidate = _insert_record(record, now, version=next_version)
            await cur.execute(
                f"""
                INSERT INTO brass_registry_records ({_SELECT_COLUMNS})
                VALUES ({", ".join(["%s"] * len(_COLUMNS))})
                ON CONFLICT (kind, id) DO NOTHING
                RETURNING version
                """,
                (
                    candidate.kind.value,
                    candidate.id,
                    Jsonb(candidate.spec),
                    candidate.enabled,
                    Jsonb(candidate.labels),
                    candidate.version,
                    candidate.source,
                    candidate.updated_by,
                    candidate.created_at,
                    candidate.updated_at,
                ),
            )
            row = await cur.fetchone()
            if row is None:
                skipped += 1
                continue
            await self._insert_version(cur, candidate, candidate.version)
            inserted += 1
        return inserted, skipped

    async def has_seed(self, name: str) -> bool:
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT 1 FROM brass_registry_seed_state WHERE name = %s",
                    (name,),
                )
                row = await cur.fetchone()
            await conn.commit()
        return row is not None

    async def seed(self, records: Sequence[RegistryRecord]) -> SeedResult:
        now = utcnow()
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                inserted, skipped = await self._seed_with_cursor(cur, records, now)
            await conn.commit()
        return SeedResult(ran=True, inserted=inserted, skipped=skipped)

    async def seed_once(self, name: str, records: Sequence[RegistryRecord]) -> SeedResult:
        now = utcnow()
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SEED_LOCK_KEY,))
                await cur.execute(
                    "SELECT 1 FROM brass_registry_seed_state WHERE name = %s",
                    (name,),
                )
                if await cur.fetchone() is not None:
                    await conn.commit()
                    return SeedResult(ran=False, inserted=0, skipped=0)
                inserted, skipped = await self._seed_with_cursor(cur, records, now)
                await cur.execute(
                    "INSERT INTO brass_registry_seed_state (name, seeded_at) VALUES (%s, %s)",
                    (name, now),
                )
            await conn.commit()
        return SeedResult(ran=True, inserted=inserted, skipped=skipped)


def make_registry_store(database_url: str | None) -> PostgresRegistryStore:
    return PostgresRegistryStore(database_url)
