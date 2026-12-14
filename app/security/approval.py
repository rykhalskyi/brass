from dataclasses import asdict, dataclass
from typing import Any, Protocol

import httpx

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


@dataclass(frozen=True)
class ApprovalDecision:
    allowed: bool
    reason: str = ""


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
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                response = await client.post(
                    self._url, json=asdict(request), headers=headers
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
