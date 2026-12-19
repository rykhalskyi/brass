import json
import secrets
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from ..persistence.approvals import (
    ApprovalConflict,
    ApprovalRecord,
    ApprovalStore,
    new_approval_id,
    utcnow,
)
from ..services.audit import arguments_digest, audit_security_event
from ..services.redaction import sanitize_arguments
from .context import UserContext


@dataclass(frozen=True)
class ApprovalRequest:
    actor: str
    agent_id: str
    server: str
    tool: str
    arguments: dict[str, Any]
    request_id: str | None = None
    conversation_id: str | None = None
    sandbox_id: str | None = None
    workflow_id: str | None = None
    node_id: str | None = None
    call_id: str | None = None
    resume: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class ApprovalDecision:
    allowed: bool
    reason: str = ""


class ApprovalPending(Exception):
    """Raised when a durable approval record is created or already pending."""

    def __init__(self, record: ApprovalRecord) -> None:
        super().__init__(record.id)
        self.record = record


class Approver(Protocol):
    async def approve(self, request: ApprovalRequest) -> ApprovalDecision: ...


def maybe_request(
    *,
    approver: Approver | None,
    user: UserContext,
    agent_id: str,
    server: str,
    tool: str,
    arguments: dict[str, Any],
    request_id: str | None,
    conversation_id: str | None,
    sandbox_id: str | None = None,
    workflow_id: str | None = None,
    node_id: str | None = None,
    call_id: str | None = None,
    resume: dict[str, Any] | None = None,
) -> ApprovalRequest:
    return ApprovalRequest(
        actor=user.actor,
        agent_id=agent_id,
        server=server,
        tool=tool,
        arguments=arguments,
        request_id=request_id,
        conversation_id=conversation_id,
        sandbox_id=sandbox_id,
        workflow_id=workflow_id,
        node_id=node_id,
        call_id=call_id,
        resume=resume or {},
    )


class WebhookApprover:
    """Call an external approval endpoint; fails closed on errors or bad payloads."""

    def __init__(
        self,
        url: str,
        *,
        token: str | None = None,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._url = url
        self._token = token
        self._timeout = timeout
        self._transport = transport

    async def approve(self, request: ApprovalRequest) -> ApprovalDecision:
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        payload = asdict(request)
        payload.pop("resume", None)
        payload["arguments"] = sanitize_arguments(request.arguments)
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                response = await client.post(
                    self._url, json=payload, headers=headers
                )
            if response.status_code >= 400:
                return ApprovalDecision(
                    allowed=False, reason=f"approver HTTP {response.status_code}"
                )
            data = response.json()
        except Exception as exc:  # noqa: BLE001 - fail closed on transport/parse errors
            return ApprovalDecision(
                allowed=False, reason=f"approver error: {type(exc).__name__}"
            )
        if not isinstance(data, dict) or not isinstance(data.get("allowed"), bool):
            return ApprovalDecision(allowed=False, reason="invalid approval response")
        reason = data.get("reason")
        return ApprovalDecision(
            allowed=bool(data["allowed"]),
            reason=str(reason)[:200] if reason is not None else "",
        )


def build_approver(url: str | None, token: str | None = None) -> Approver | None:
    if not url:
        return None
    return WebhookApprover(url, token=token)


def approval_link(record: ApprovalRecord, settings: Any) -> str | None:
    if not settings.approval_fallback_link:
        return None
    base = str(settings.approval_public_url).rstrip("/")
    # Tokens live in the URL fragment: browsers do not send fragments to the
    # server/access logs or referrers, and the page reads them via JS.
    return (
        f"{base}/approvals/{record.id}"
        f"#token={quote(record.link_token, safe='')}"
        f"&csrf={quote(record.csrf_token, safe='')}"
    )


def approval_payload(record: ApprovalRecord, settings: Any) -> dict[str, Any]:
    link = approval_link(record, settings)
    payload: dict[str, Any] = {
        "id": record.id,
        "status": record.status,
        "server": record.server,
        "tool": record.tool,
        "preview": record.args_preview,
        "expires_at": record.expires_at.isoformat(),
        "conversation_id": record.conversation_id,
        "workflow_id": record.workflow_id,
        "node_id": record.node_id,
        "fallback_url": link,
    }
    if settings.approval_inline_buttons and settings.approval_html_enabled:
        base = str(settings.approval_public_url).rstrip("/")
        payload["inline"] = True
        payload["form_action"] = f"{base}/approvals/{record.id}/decision"
        payload["token"] = record.link_token
        payload["csrf"] = record.csrf_token
    return payload


def approval_marker(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    encoded = encoded.replace("--", "\\u002d\\u002d")
    return f"<!-- brass:approval:{encoded} -->"


def format_approval_message(
    record: ApprovalRecord,
    settings: Any,
    *,
    include_marker: bool = True,
) -> str:
    tool_name = f"{record.server}__{record.tool}"
    preview = json.dumps(record.args_preview, indent=2, sort_keys=True, default=str)
    if len(preview) > 1200:
        preview = preview[:1200] + "...[truncated]"
    lines = [
        f"**Approval required:** `{tool_name}` needs confirmation before it can run.",
        "",
        "```json",
        preview,
        "```",
        "",
        f"Expires: {record.expires_at.isoformat()}",
    ]
    link = approval_link(record, settings)
    if link:
        lines.extend(["", f"[Review and approve]({link})"])
    if (
        include_marker
        and settings.approval_inline_buttons
        and settings.approval_html_enabled
    ):
        lines.extend(["", approval_marker(approval_payload(record, settings))])
    return "\n".join(lines)


class DurableApprover:
    """Approver that pauses on a durable PostgreSQL-backed approval record."""

    def __init__(
        self,
        store: ApprovalStore,
        *,
        ttl_seconds: int = 600,
    ) -> None:
        self._store = store
        self._ttl_seconds = max(1, ttl_seconds)

    async def update_continuation(
        self, approval_id: str, continuation: dict[str, Any]
    ) -> None:
        await self._store.update_continuation(approval_id, continuation)

    async def approve(self, request: ApprovalRequest) -> ApprovalDecision:
        digest = arguments_digest(request.arguments)
        existing = await self._store.find_by_signature(
            request_id=request.request_id,
            actor=request.actor,
            agent_id=request.agent_id,
            server=request.server,
            tool=request.tool,
            args_digest=digest,
            workflow_id=request.workflow_id,
            node_id=request.node_id,
            call_id=request.call_id,
        )
        if existing is not None:
            if existing.status == "pending":
                raise ApprovalPending(existing)
            if existing.status == "cancelled":
                return ApprovalDecision(allowed=False, reason="approval cancelled")
            if existing.status in ("approved", "denied"):
                if existing.consumed_at is not None:
                    raise ApprovalConflict(existing.id)
                consumed = await self._store.consume(existing.id)
                if consumed is None:
                    raise ApprovalConflict(existing.id)
                return ApprovalDecision(
                    allowed=consumed.status == "approved",
                    reason=consumed.reason
                    or ("approved" if consumed.status == "approved" else "denied"),
                )
        now = utcnow()
        record = ApprovalRecord(
            id=new_approval_id(),
            request_id=request.request_id,
            conversation_id=request.conversation_id,
            actor=request.actor,
            agent_id=request.agent_id,
            workflow_id=request.workflow_id,
            node_id=request.node_id,
            call_id=request.call_id,
            sandbox_id=request.sandbox_id,
            server=request.server,
            tool=request.tool,
            args_preview=sanitize_arguments(request.arguments),
            args_digest=digest,
            status="pending",
            created_at=now,
            expires_at=now + timedelta(seconds=self._ttl_seconds),
            continuation=request.resume,
            link_token=secrets.token_urlsafe(24),
            csrf_token=secrets.token_urlsafe(24),
        )
        created = await self._store.create(record)
        audit_security_event(
            event="approval_requested",
            outcome="pending",
            actor=request.actor,
            agent_id=request.agent_id,
            resource="approval",
            reason=f"{request.server}:{request.tool}",
            request_id=request.request_id,
            conversation_id=request.conversation_id,
            sandbox_id=request.sandbox_id,
            workflow_id=request.workflow_id,
            node_id=request.node_id,
            approval_id=created.id,
        )
        try:
            from ..agents.runtime import emit_event

            emit_event(
                "approval_requested",
                approval_id=created.id,
                agent_id=request.agent_id,
                workflow_id=request.workflow_id,
                node_id=request.node_id,
                server=request.server,
                tool=request.tool,
            )
        except Exception:  # noqa: BLE001 - lifecycle telemetry must not break approvals
            pass
        raise ApprovalPending(created)
