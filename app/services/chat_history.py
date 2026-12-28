"""Helpers that persist chat turns and approval resumes into conversation history."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from ..persistence.approvals import ApprovalRecord
from ..persistence.conversations import (
    ChatMessage,
    ConversationAccessError,
    ConversationError,
    ConversationStore,
    new_message_id,
    valid_conversation_id,
)

logger = logging.getLogger(__name__)


def latest_user_content(messages: list[dict[str, Any]]) -> str | None:
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        if content is not None:
            return str(content)
    return None


def _now() -> datetime:
    return datetime.now(UTC)


async def record_chat_turn(
    store: ConversationStore | None,
    *,
    actor: str,
    conversation_id: str,
    model: str | None,
    messages: list[dict[str, Any]],
    assistant_content: str | None,
    request_id: str | None,
    trace_id: str | None = None,
    agent_id: str | None = None,
    workflow_id: str | None = None,
    status: str | None = None,
    citations: list[dict[str, Any]] | None = None,
    approval: dict[str, Any] | None = None,
) -> None:
    """Append the latest user turn and assistant reply; never break chat on store errors."""
    if store is None or not valid_conversation_id(conversation_id):
        return
    user_content = latest_user_content(messages)
    title_hint = user_content or ""
    try:
        if user_content:
            await store.append(
                actor,
                conversation_id,
                ChatMessage(
                    id=new_message_id(),
                    conversation_id=conversation_id,
                    role="user",
                    content=user_content,
                    created_at=_now(),
                    request_id=request_id,
                ),
                title_hint=title_hint,
                model=model,
            )
        if assistant_content:
            await store.append(
                actor,
                conversation_id,
                ChatMessage(
                    id=new_message_id(),
                    conversation_id=conversation_id,
                    role="assistant",
                    content=assistant_content,
                    created_at=_now(),
                    request_id=request_id,
                    trace_id=trace_id,
                    agent_id=agent_id,
                    workflow_id=workflow_id,
                    status=status,
                    citations=list(citations or []),
                    approval=approval,
                ),
                title_hint=title_hint,
                model=model,
            )
    except ConversationAccessError:
        logger.warning(
            "skipping chat persistence for conversation=%s; actor mismatch",
            conversation_id,
        )
    except ConversationError:
        logger.warning(
            "skipping chat persistence for conversation=%s; invalid identifier",
            conversation_id,
        )
    except Exception:
        logger.exception("failed to persist chat turn for conversation=%s", conversation_id)


async def record_approval_resume(
    store: ConversationStore | None,
    record: ApprovalRecord,
    resumed: dict[str, Any] | None,
    *,
    trace_id: str | None = None,
) -> None:
    """Update the approval card and append the resumed assistant result."""
    conversation_id = record.conversation_id
    if store is None or not conversation_id or not valid_conversation_id(conversation_id):
        return
    try:
        if record.status not in ("pending", ""):
            await store.update_approval(
                record.actor,
                conversation_id,
                record.id,
                status=record.status,
                decided_by=record.decided_by,
                reason=record.reason or None,
            )
        if not resumed:
            return
        content = resumed.get("final")
        status = resumed.get("status")
        if not content or status == "failed":
            return
        await store.append(
            record.actor,
            conversation_id,
            ChatMessage(
                id=new_message_id(),
                conversation_id=conversation_id,
                role="assistant",
                content=str(content),
                created_at=_now(),
                request_id=record.request_id,
                trace_id=trace_id or resumed.get("trace_id"),
                agent_id=resumed.get("agent_id") or record.agent_id,
                workflow_id=resumed.get("workflow_id") or record.workflow_id,
                status=status,
                citations=list(resumed.get("citations") or []),
                approval=resumed.get("approval"),
            ),
        )
    except ConversationAccessError:
        logger.warning(
            "skipping approval result persistence for conversation=%s; actor mismatch",
            conversation_id,
        )
    except Exception:
        logger.exception("failed to persist approval result for conversation=%s", conversation_id)
