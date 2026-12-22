from typing import Any, TypedDict


class OrchestratorState(TypedDict, total=False):
    """Shared graph state (§8.1).

    `agent_results` is an additive list so multi-agent workflows are additive
    later without a schema migration (D-02).
    """

    request_id: str
    conversation_id: str
    stream: bool
    messages: list[dict[str, Any]]
    route: dict[str, Any] | None
    explicit_agent_id: str | None
    explicit_workflow_id: str | None
    agent_id: str | None
    workflow_id: str | None
    workflow_results: list[dict[str, Any]]
    config_version: str | None
    sandbox_id: str | None
    agent_results: list[dict[str, Any]]
    script_results: list[dict[str, Any]]
    citations: list[dict[str, Any]]
    tool_calls: list[dict[str, Any]]
    status: str
    final: str | None
    approval: dict[str, Any] | None
    approval_id: str | None
    approval_resume: dict[str, Any] | None
