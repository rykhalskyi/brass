"""Agent factory: instantiate an implementation by `card.kind` (D-01).

The kernel knows the fixed set of kinds, never specific agent ids.
"""

from collections.abc import Callable

from openai import AsyncOpenAI

from ..security.approval import Approver
from ..security.context import UserContext
from ..security.policy import Authorizer
from ..services.tool_selection import ToolSelector
from .generic import GenericAgent
from .registry import AgentCard
from .resolver import ResourceBundle


class AgentFactory:
    def __init__(
        self,
        client: AsyncOpenAI,
        tool_selector: ToolSelector | None = None,
    ) -> None:
        self._client = client
        self._tool_selector = tool_selector

    def set_tool_selector(self, tool_selector: ToolSelector | None) -> None:
        self._tool_selector = tool_selector

    def build(
        self,
        card: AgentCard,
        bundle: ResourceBundle | None = None,
        *,
        user: UserContext | None = None,
        request_id: str | None = None,
        conversation_id: str | None = None,
        authorizer: Authorizer | None = None,
        approver: Approver | None = None,
        sandbox_id: str | None = None,
        workflow_id: str | None = None,
        node_id: str | None = None,
        resume_state: dict | None = None,
        progress_callback: Callable[[str, str], None] | None = None,
    ):
        if card.kind == "generic":
            return GenericAgent(
                card,
                self._client,
                bundle,
                user=user,
                request_id=request_id,
                conversation_id=conversation_id,
                authorizer=authorizer,
                approver=approver,
                sandbox_id=sandbox_id,
                workflow_id=workflow_id,
                node_id=node_id,
                resume_state=resume_state,
                progress_callback=progress_callback,
                tool_selector=self._tool_selector,
            )
        raise ValueError(f"unsupported agent kind: {card.kind!r}")
