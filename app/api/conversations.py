"""User-scoped chat conversation history and picker metadata (Phase 5 / A6 Chat)."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..orchestration.workflows import (
    resolve_workflow_registry,
    workflow_agent_ids,
)
from ..persistence.conversations import (
    ChatMessage,
    Conversation,
    ConversationConflictError,
    ConversationStore,
    new_conversation_id,
    valid_conversation_id,
)
from ..security.auth import require_user
from ..security.context import UserContext
from ..services.redaction import (
    sanitize_activity,
    sanitize_approval_metadata,
    sanitize_route_metadata,
    sanitize_stored_chat_content,
)
from ..services.tracing import trace_url_for

router = APIRouter()
logger = logging.getLogger(__name__)


class ChatModelOption(BaseModel):
    id: str
    kind: Literal["gateway", "agent", "workflow"]
    name: str
    description: str = ""
    model: str | None = None


class ChatModelsResponse(BaseModel):
    default_model: str
    items: list[ChatModelOption]


class ConversationCreateRequest(BaseModel):
    id: str | None = Field(default=None, max_length=128)
    title: str | None = Field(default=None, max_length=200)
    model: str | None = Field(default=None, max_length=128)


class ConversationView(BaseModel):
    id: str
    title: str
    model: str
    created_at: datetime
    updated_at: datetime


class ConversationListResponse(BaseModel):
    items: list[ConversationView]
    total: int


class ChatMessageView(BaseModel):
    id: str
    conversation_id: str
    role: str
    content: str
    created_at: datetime
    request_id: str | None = None
    trace_id: str | None = None
    trace_url: str | None = None
    agent_id: str | None = None
    workflow_id: str | None = None
    status: str | None = None
    citations: list[dict[str, Any]] = Field(default_factory=list)
    approval: dict[str, Any] | None = None
    route: dict[str, Any] | None = None
    activity: list[dict[str, Any]] = Field(default_factory=list)


class ConversationDetailResponse(BaseModel):
    conversation: ConversationView
    messages: list[ChatMessageView]


class ConversationMessagesResponse(BaseModel):
    messages: list[ChatMessageView]
    total: int


class ConversationDeletedResponse(BaseModel):
    deleted: bool


def _store(request: Request) -> ConversationStore | None:
    return getattr(request.app.state, "conversation_store", None)


def _error(status: int, error: str, detail: str | None = None) -> JSONResponse:
    payload: dict[str, Any] = {"error": error}
    if detail is not None:
        payload["detail"] = detail
    return JSONResponse(
        status_code=status,
        content=payload,
        headers={"Cache-Control": "no-store"},
    )


def _unavailable() -> JSONResponse:
    return _error(
        503,
        "conversation_store_unavailable",
        "conversation history is not available",
    )


def _conversation_view(conversation: Conversation) -> ConversationView:
    return ConversationView.model_validate(conversation.public_dict())


def _message_view(message: ChatMessage) -> ChatMessageView:
    payload = message.public_dict()
    if message.role == "assistant":
        payload["content"] = sanitize_stored_chat_content(message.content)
    payload["approval"] = sanitize_approval_metadata(message.approval)
    payload["route"] = sanitize_route_metadata(message.route)
    payload["activity"] = sanitize_activity(message.activity)
    payload["trace_url"] = trace_url_for(message.trace_id)
    return ChatMessageView.model_validate(payload)


async def _owned_conversation(
    store: ConversationStore, user: UserContext, conversation_id: str
) -> Conversation | None:
    if not valid_conversation_id(conversation_id):
        return None
    conversation = await store.get(user.actor, conversation_id)
    if conversation is None or conversation.actor != user.actor:
        return None
    return conversation


@router.get("/api/conversations", response_model=ConversationListResponse)
async def list_conversations(
    request: Request,
    user: Annotated[UserContext, Depends(require_user)],
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> ConversationListResponse | JSONResponse:
    store = _store(request)
    if store is None:
        return _unavailable()
    try:
        conversations = await store.list_conversations(user.actor, limit=limit)
    except Exception:
        logger.exception("failed to list conversations")
        return _unavailable()
    items = [_conversation_view(item) for item in conversations]
    return ConversationListResponse(items=items, total=len(items))


@router.post(
    "/api/conversations",
    response_model=ConversationView,
    status_code=201,
)
async def create_conversation(
    request: Request,
    user: Annotated[UserContext, Depends(require_user)],
    body: ConversationCreateRequest | None = None,
) -> ConversationView | JSONResponse:
    store = _store(request)
    if store is None:
        return _unavailable()
    payload = body or ConversationCreateRequest()
    conversation_id = payload.id or new_conversation_id()
    if not valid_conversation_id(conversation_id):
        return _error(422, "validation_failed", "invalid conversation id")
    try:
        conversation = await store.create(
            user.actor,
            conversation_id=conversation_id,
            title=(payload.title or "").strip(),
            model=(payload.model or "brass").strip() or "brass",
        )
    except ConversationConflictError:
        return _error(409, "conflict", "conversation already exists")
    except Exception:
        logger.exception("failed to create conversation")
        return _unavailable()
    return _conversation_view(conversation)


@router.get(
    "/api/conversations/{conversation_id}",
    response_model=ConversationDetailResponse,
)
async def get_conversation(
    conversation_id: str,
    request: Request,
    user: Annotated[UserContext, Depends(require_user)],
) -> ConversationDetailResponse | JSONResponse:
    store = _store(request)
    if store is None:
        return _unavailable()
    try:
        conversation = await _owned_conversation(store, user, conversation_id)
        if conversation is None:
            return _error(404, "not_found", "conversation not found")
        messages = await store.messages(user.actor, conversation_id)
    except Exception:
        logger.exception("failed to read conversation %s", conversation_id)
        return _unavailable()
    return ConversationDetailResponse(
        conversation=_conversation_view(conversation),
        messages=[_message_view(message) for message in messages],
    )


@router.get(
    "/api/conversations/{conversation_id}/messages",
    response_model=ConversationMessagesResponse,
)
async def get_conversation_messages(
    conversation_id: str,
    request: Request,
    user: Annotated[UserContext, Depends(require_user)],
) -> ConversationMessagesResponse | JSONResponse:
    store = _store(request)
    if store is None:
        return _unavailable()
    try:
        conversation = await _owned_conversation(store, user, conversation_id)
        if conversation is None:
            return _error(404, "not_found", "conversation not found")
        stored = await store.messages(user.actor, conversation_id)
        messages = [_message_view(item) for item in stored]
    except Exception:
        logger.exception("failed to read conversation messages %s", conversation_id)
        return _unavailable()
    return ConversationMessagesResponse(messages=messages, total=len(messages))


@router.delete(
    "/api/conversations/{conversation_id}",
    response_model=ConversationDeletedResponse,
)
async def delete_conversation(
    conversation_id: str,
    request: Request,
    user: Annotated[UserContext, Depends(require_user)],
) -> ConversationDeletedResponse | JSONResponse:
    store = _store(request)
    if store is None:
        return _unavailable()
    try:
        deleted = await store.delete(user.actor, conversation_id)
    except Exception:
        logger.exception("failed to delete conversation %s", conversation_id)
        return _unavailable()
    if not deleted:
        return _error(404, "not_found", "conversation not found")
    return ConversationDeletedResponse(deleted=True)


@router.get("/api/chat/models", response_model=ChatModelsResponse)
async def list_chat_models(
    request: Request,
    user: Annotated[UserContext, Depends(require_user)],
) -> ChatModelsResponse:
    registry = request.app.state.registry
    authorizer = getattr(request.app.state, "authorizer", None)
    cards = registry.routable_cards()
    if authorizer is not None:
        cards = [card for card in cards if authorizer.can_use_agent(user, card.id)]
    items = [
        ChatModelOption(
            id="brass",
            kind="gateway",
            name="Brass router",
            description=("Automatic routing across enabled specialists and workflows."),
        )
    ]
    for card in cards:
        items.append(
            ChatModelOption(
                id=card.id,
                kind="agent",
                name=card.name or card.id,
                description=card.activation.description or card.description,
                model=card.model.name,
            )
        )
    workflows = resolve_workflow_registry(getattr(request.app.state, "workflow_registry", None))
    if workflows is not None:
        for workflow in workflows.all():
            if authorizer is not None and not all(
                authorizer.can_use_agent(user, agent_id)
                for agent_id in workflow_agent_ids(workflow)
            ):
                continue
            items.append(
                ChatModelOption(
                    id=workflow.id,
                    kind="workflow",
                    name=workflow.name or workflow.id,
                    description=workflow.activation.description or workflow.description,
                    model=workflow.model.name,
                )
            )
    return ChatModelsResponse(default_model="brass", items=items)
