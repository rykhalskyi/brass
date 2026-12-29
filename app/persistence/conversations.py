"""User-scoped chat conversation history (PostgreSQL with in-memory fallback)."""

from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

import psycopg
from psycopg.types.json import Jsonb

logger = logging.getLogger(__name__)

_SCHEMA_VERSION = 2
_SCHEMA_LOCK_KEY = 734632202

_CONVERSATION_COLUMNS = (
    "id",
    "actor",
    "title",
    "model",
    "created_at",
    "updated_at",
)
_CONVERSATION_SELECT = ", ".join(_CONVERSATION_COLUMNS)
_MESSAGE_COLUMNS = (
    "id",
    "conversation_id",
    "role",
    "content",
    "request_id",
    "trace_id",
    "agent_id",
    "workflow_id",
    "status",
    "citations",
    "approval",
    "route",
    "activity",
    "created_at",
)
_MESSAGE_SELECT = ", ".join(_MESSAGE_COLUMNS)
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_DEFAULT_TITLE = "New conversation"
_MAX_TITLE_CHARS = 80

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS brass_chat_conversations (
        actor text NOT NULL,
        id text NOT NULL,
        title text NOT NULL DEFAULT '',
        model text NOT NULL DEFAULT 'brass',
        created_at timestamptz NOT NULL,
        updated_at timestamptz NOT NULL,
        PRIMARY KEY (actor, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS brass_chat_messages (
        sequence bigserial NOT NULL,
        id text PRIMARY KEY,
        actor text NOT NULL,
        conversation_id text NOT NULL,
        role text NOT NULL,
        content text NOT NULL,
        request_id text,
        trace_id text,
        agent_id text,
        workflow_id text,
        status text,
        citations jsonb NOT NULL DEFAULT '[]'::jsonb,
        approval jsonb,
        route jsonb,
        activity jsonb NOT NULL DEFAULT '[]'::jsonb,
        created_at timestamptz NOT NULL,
        FOREIGN KEY (actor, conversation_id)
            REFERENCES brass_chat_conversations (actor, id) ON DELETE CASCADE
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
    CREATE INDEX IF NOT EXISTS brass_chat_conversations_actor_updated_idx
        ON brass_chat_conversations (actor, updated_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS brass_chat_messages_conversation_sequence_idx
        ON brass_chat_messages (actor, conversation_id, sequence)
    """,
    """
    ALTER TABLE brass_chat_messages
        ADD COLUMN IF NOT EXISTS route jsonb
    """,
    """
    ALTER TABLE brass_chat_messages
        ADD COLUMN IF NOT EXISTS activity jsonb NOT NULL DEFAULT '[]'::jsonb
    """,
)


def utcnow() -> datetime:
    return datetime.now(UTC)


def valid_conversation_id(value: Any) -> bool:
    return isinstance(value, str) and _ID_RE.fullmatch(value) is not None


def new_conversation_id() -> str:
    return f"conv-{uuid.uuid4().hex}"


def new_message_id() -> str:
    return f"msg_{uuid.uuid4().hex}"


def conversation_title(text: str, *, limit: int = _MAX_TITLE_CHARS) -> str:
    normalized = " ".join(str(text or "").split())
    if not normalized:
        return _DEFAULT_TITLE
    if len(normalized) <= limit:
        return normalized
    return f"{normalized[: limit - 1].rstrip()}…"


class ConversationError(Exception):
    pass


class ConversationConflictError(ConversationError):
    pass


class ConversationAccessError(ConversationError):
    pass


@dataclass
class Conversation:
    id: str
    actor: str
    title: str = _DEFAULT_TITLE
    model: str = "brass"
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)

    def public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title or _DEFAULT_TITLE,
            "model": self.model,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass
class ChatMessage:
    id: str
    conversation_id: str
    role: str
    content: str
    created_at: datetime = field(default_factory=utcnow)
    request_id: str | None = None
    trace_id: str | None = None
    agent_id: str | None = None
    workflow_id: str | None = None
    status: str | None = None
    citations: list[dict[str, Any]] = field(default_factory=list)
    approval: dict[str, Any] | None = None
    route: dict[str, Any] | None = None
    activity: list[dict[str, Any]] = field(default_factory=list)

    def public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "conversation_id": self.conversation_id,
            "role": self.role,
            "content": self.content,
            "created_at": self.created_at,
            "request_id": self.request_id,
            "trace_id": self.trace_id,
            "agent_id": self.agent_id,
            "workflow_id": self.workflow_id,
            "status": self.status,
            "citations": list(self.citations),
            "approval": self.approval,
            "route": self.route,
            "activity": list(self.activity),
        }


class ConversationStore(Protocol):
    async def ensure_schema(self) -> None: ...

    async def create(
        self,
        actor: str,
        *,
        conversation_id: str | None = None,
        title: str = "",
        model: str = "brass",
    ) -> Conversation: ...

    async def get(self, actor: str, conversation_id: str) -> Conversation | None: ...

    async def list_conversations(self, actor: str, *, limit: int = 100) -> list[Conversation]: ...

    async def messages(self, actor: str, conversation_id: str) -> list[ChatMessage]: ...

    async def append(
        self,
        actor: str,
        conversation_id: str,
        message: ChatMessage,
        *,
        title_hint: str = "",
        model: str | None = None,
    ) -> ChatMessage: ...

    async def update_approval(
        self,
        actor: str,
        conversation_id: str,
        approval_id: str,
        *,
        status: str,
        decided_by: str | None = None,
        reason: str | None = None,
    ) -> None: ...

    async def delete(self, actor: str, conversation_id: str) -> bool: ...


class InMemoryConversationStore:
    """Process-local conversation store for tests and DB-less local development."""

    def __init__(self) -> None:
        self._conversations: dict[tuple[str, str], Conversation] = {}
        self._messages: dict[tuple[str, str], list[ChatMessage]] = {}

    async def ensure_schema(self) -> None:
        return None

    async def create(
        self,
        actor: str,
        *,
        conversation_id: str | None = None,
        title: str = "",
        model: str = "brass",
    ) -> Conversation:
        identifier = conversation_id or new_conversation_id()
        if not valid_conversation_id(identifier):
            raise ConversationError("invalid conversation id")
        key = (actor, identifier)
        if key in self._conversations:
            raise ConversationConflictError(identifier)
        now = utcnow()
        conversation = Conversation(
            id=identifier,
            actor=actor,
            title=title or _DEFAULT_TITLE,
            model=model or "brass",
            created_at=now,
            updated_at=now,
        )
        self._conversations[key] = conversation
        self._messages[key] = []
        return conversation

    async def get(self, actor: str, conversation_id: str) -> Conversation | None:
        return self._conversations.get((actor, conversation_id))

    async def list_conversations(self, actor: str, *, limit: int = 100) -> list[Conversation]:
        conversations = [
            conversation
            for (owner, _), conversation in self._conversations.items()
            if owner == actor
        ]
        conversations.sort(key=lambda item: item.updated_at, reverse=True)
        return conversations[: max(1, min(limit, 500))]

    async def messages(self, actor: str, conversation_id: str) -> list[ChatMessage]:
        return list(self._messages.get((actor, conversation_id), []))

    async def append(
        self,
        actor: str,
        conversation_id: str,
        message: ChatMessage,
        *,
        title_hint: str = "",
        model: str | None = None,
    ) -> ChatMessage:
        if not valid_conversation_id(conversation_id):
            raise ConversationError("invalid conversation id")
        key = (actor, conversation_id)
        conversation = self._conversations.get(key)
        now = utcnow()
        if conversation is None:
            conversation = Conversation(
                id=conversation_id,
                actor=actor,
                title=conversation_title(title_hint),
                model=model or "brass",
                created_at=now,
                updated_at=now,
            )
            self._conversations[key] = conversation
            self._messages[key] = []
        else:
            if conversation.actor != actor:
                raise ConversationAccessError(conversation_id)
            if title_hint and conversation.title in ("", _DEFAULT_TITLE):
                conversation.title = conversation_title(title_hint)
            if model:
                conversation.model = model
            conversation.updated_at = now
        message.conversation_id = conversation_id
        if not message.id:
            message.id = new_message_id()
        if message.created_at is None:
            message.created_at = now
        self._messages.setdefault(key, []).append(message)
        return message

    async def update_approval(
        self,
        actor: str,
        conversation_id: str,
        approval_id: str,
        *,
        status: str,
        decided_by: str | None = None,
        reason: str | None = None,
    ) -> None:
        matched = False
        for message in self._messages.get((actor, conversation_id), []):
            approval = message.approval
            if not isinstance(approval, dict) or approval.get("id") != approval_id:
                continue
            updated = dict(approval)
            updated["status"] = status
            if decided_by is not None:
                updated["decided_by"] = decided_by
            if reason is not None:
                updated["reason"] = reason
            message.approval = updated
            matched = True
        if matched:
            conversation = self._conversations.get((actor, conversation_id))
            if conversation is not None:
                conversation.updated_at = utcnow()

    async def delete(self, actor: str, conversation_id: str) -> bool:
        key = (actor, conversation_id)
        if key not in self._conversations:
            return False
        self._conversations.pop(key, None)
        self._messages.pop(key, None)
        return True


def _row_to_conversation(row: Any) -> Conversation:
    if not isinstance(row, dict):
        row = dict(zip(_CONVERSATION_COLUMNS, row, strict=True))
    return Conversation(
        id=str(row["id"]),
        actor=str(row["actor"]),
        title=str(row["title"] or _DEFAULT_TITLE),
        model=str(row["model"] or "brass"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _json_value(value: Any, fallback: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return fallback
    return value if value is not None else fallback


def _row_to_message(row: Any) -> ChatMessage:
    if not isinstance(row, dict):
        row = dict(zip(_MESSAGE_COLUMNS, row, strict=True))
    approvals = _json_value(row["approval"], None)
    citations = _json_value(row["citations"], [])
    if not isinstance(citations, list):
        citations = []
    route = _json_value(row["route"], None)
    activity = _json_value(row["activity"], [])
    if not isinstance(activity, list):
        activity = []
    return ChatMessage(
        id=str(row["id"]),
        conversation_id=str(row["conversation_id"]),
        role=str(row["role"]),
        content=str(row["content"]),
        created_at=row["created_at"],
        request_id=row["request_id"],
        trace_id=row["trace_id"],
        agent_id=row["agent_id"],
        workflow_id=row["workflow_id"],
        status=row["status"],
        citations=citations,
        approval=approvals if isinstance(approvals, dict) else None,
        route=route if isinstance(route, dict) else None,
        activity=[item for item in activity if isinstance(item, dict)],
    )


class PostgresConversationStore:
    """PostgreSQL conversation store using the shared startup DDL pattern."""

    def __init__(self, database_url: str) -> None:
        self._database_url = database_url

    async def _connect(self) -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(self._database_url)

    async def ensure_schema(self) -> None:
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
                for statement in _SCHEMA_STATEMENTS:
                    await cur.execute(statement)
                await cur.execute(
                    """
                    INSERT INTO brass_schema_meta (name, version, updated_at)
                    VALUES ('conversations', %s, now())
                    ON CONFLICT (name) DO UPDATE
                    SET version = GREATEST(brass_schema_meta.version, EXCLUDED.version),
                        updated_at = now()
                    """,
                    (_SCHEMA_VERSION,),
                )
            await conn.commit()

    async def create(
        self,
        actor: str,
        *,
        conversation_id: str | None = None,
        title: str = "",
        model: str = "brass",
    ) -> Conversation:
        identifier = conversation_id or new_conversation_id()
        if not valid_conversation_id(identifier):
            raise ConversationError("invalid conversation id")
        now = utcnow()
        conversation = Conversation(
            id=identifier,
            actor=actor,
            title=title or _DEFAULT_TITLE,
            model=model or "brass",
            created_at=now,
            updated_at=now,
        )
        async with await self._connect() as conn:
            try:
                await conn.execute(
                    f"""
                    INSERT INTO brass_chat_conversations ({_CONVERSATION_SELECT})
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (
                        conversation.id,
                        conversation.actor,
                        conversation.title,
                        conversation.model,
                        conversation.created_at,
                        conversation.updated_at,
                    ),
                )
            except psycopg.errors.UniqueViolation as exc:
                await conn.rollback()
                raise ConversationConflictError(identifier) from exc
            await conn.commit()
        return conversation

    async def get(self, actor: str, conversation_id: str) -> Conversation | None:
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"SELECT {_CONVERSATION_SELECT} FROM brass_chat_conversations "
                    "WHERE actor = %s AND id = %s",
                    (actor, conversation_id),
                )
                row = await cur.fetchone()
            await conn.commit()
        return _row_to_conversation(row) if row else None

    async def list_conversations(self, actor: str, *, limit: int = 100) -> list[Conversation]:
        bounded = max(1, min(limit, 500))
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"SELECT {_CONVERSATION_SELECT} FROM brass_chat_conversations "
                    "WHERE actor = %s ORDER BY updated_at DESC, id ASC LIMIT %s",
                    (actor, bounded),
                )
                rows = await cur.fetchall()
            await conn.commit()
        return [_row_to_conversation(row) for row in rows]

    async def messages(self, actor: str, conversation_id: str) -> list[ChatMessage]:
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"SELECT {_MESSAGE_SELECT} FROM brass_chat_messages "
                    "WHERE actor = %s AND conversation_id = %s "
                    "ORDER BY sequence ASC",
                    (actor, conversation_id),
                )
                rows = await cur.fetchall()
            await conn.commit()
        return [_row_to_message(row) for row in rows]

    async def append(
        self,
        actor: str,
        conversation_id: str,
        message: ChatMessage,
        *,
        title_hint: str = "",
        model: str | None = None,
    ) -> ChatMessage:
        if not valid_conversation_id(conversation_id):
            raise ConversationError("invalid conversation id")
        now = utcnow()
        if not message.id:
            message.id = new_message_id()
        if message.created_at is None:
            message.created_at = now
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO brass_chat_conversations
                        (id, actor, title, model, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (actor, id) DO NOTHING
                    """,
                    (
                        conversation_id,
                        actor,
                        conversation_title(title_hint),
                        model or "brass",
                        now,
                        now,
                    ),
                )
                await cur.execute(
                    "SELECT title FROM brass_chat_conversations "
                    "WHERE actor = %s AND id = %s FOR UPDATE",
                    (actor, conversation_id),
                )
                row = await cur.fetchone()
                if row is None:
                    await conn.rollback()
                    raise ConversationError("conversation could not be created")
                existing_title = row[0]
                updates = ["updated_at = %s"]
                params: list[Any] = [now]
                if title_hint and not existing_title:
                    updates.append("title = %s")
                    params.append(conversation_title(title_hint))
                if model:
                    updates.append("model = %s")
                    params.append(model)
                params.extend([actor, conversation_id])
                await cur.execute(
                    f"UPDATE brass_chat_conversations SET {', '.join(updates)} "
                    "WHERE actor = %s AND id = %s",
                    tuple(params),
                )
                await cur.execute(
                    """
                    INSERT INTO brass_chat_messages (
                        id, actor, conversation_id, role, content, request_id,
                        trace_id, agent_id, workflow_id, status, citations,
                        approval, route, activity, created_at
                    )
                    VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s
                    )
                    """,
                    (
                        message.id,
                        actor,
                        conversation_id,
                        message.role,
                        message.content,
                        message.request_id,
                        message.trace_id,
                        message.agent_id,
                        message.workflow_id,
                        message.status,
                        Jsonb(message.citations),
                        Jsonb(message.approval) if message.approval is not None else None,
                        Jsonb(message.route) if message.route is not None else None,
                        Jsonb(message.activity),
                        message.created_at,
                    ),
                )
            await conn.commit()
        message.conversation_id = conversation_id
        return message

    async def update_approval(
        self,
        actor: str,
        conversation_id: str,
        approval_id: str,
        *,
        status: str,
        decided_by: str | None = None,
        reason: str | None = None,
    ) -> None:
        now = utcnow()
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE brass_chat_messages
                    SET approval = coalesce(approval, '{}'::jsonb)
                        || jsonb_build_object('status', %s::text)
                        || CASE
                            WHEN %s::text IS NOT NULL
                            THEN jsonb_build_object('decided_by', %s::text)
                            ELSE '{}'::jsonb
                        END
                        || CASE
                            WHEN %s::text IS NOT NULL
                            THEN jsonb_build_object('reason', %s::text)
                            ELSE '{}'::jsonb
                        END
                    WHERE actor = %s
                      AND conversation_id = %s
                      AND approval->>'id' = %s
                    """,
                    (
                        status,
                        decided_by,
                        decided_by,
                        reason,
                        reason,
                        actor,
                        conversation_id,
                        approval_id,
                    ),
                )
                matched = cur.rowcount > 0
                if matched:
                    await cur.execute(
                        "UPDATE brass_chat_conversations "
                        "SET updated_at = %s WHERE actor = %s AND id = %s",
                        (now, actor, conversation_id),
                    )
            await conn.commit()

    async def delete(self, actor: str, conversation_id: str) -> bool:
        async with await self._connect() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "DELETE FROM brass_chat_conversations WHERE actor = %s AND id = %s",
                    (actor, conversation_id),
                )
                deleted = cur.rowcount > 0
            await conn.commit()
        return deleted


def make_conversation_store(database_url: str | None) -> ConversationStore:
    if database_url:
        return PostgresConversationStore(database_url)
    return InMemoryConversationStore()
