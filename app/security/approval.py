from dataclasses import dataclass
from typing import Any, Protocol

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
