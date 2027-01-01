"""LangGraph request lifecycle: single-agent and multi-agent workflow paths.

START -> route -> (run_agent | run_workflow -> aggregate) -> END. Compiled once
with the configured checkpointer; workflow cards carry a config_version recorded
on runs/checkpoints.
"""

import asyncio
import copy
import json
import logging
import re
from dataclasses import asdict, replace
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from ..agents.factory import AgentFactory
from ..agents.registry import AgentRegistry
from ..agents.resolver import resolve_dependencies
from ..agents.runtime import emit_event, run_agent
from ..config import get_settings
from ..persistence.approvals import ApprovalConflict
from ..registries.mcp_registry import McpRegistry
from ..registries.skill_registry import SkillRegistry
from ..security.approval import (
    ApprovalPending,
    Approver,
    approval_payload,
    format_approval_message,
)
from ..security.context import UserContext
from ..security.policy import Authorizer
from ..services.audit import audit_security_event
from ..services.citations import (
    citation_from_dict,
    citations_requested,
    format_sources_footer,
)
from ..services.prompts import PromptRegistry
from ..services.sandbox import SandboxManager
from ..services.tracing import span
from .expressions import ExpressionError
from .router import Router, RoutingDecision, select_basic
from .state import OrchestratorState
from .workflows import (
    WorkflowRegistry,
    WorkflowRegistryManager,
    resolve_workflow_registry,
    workflow_agent_ids,
    workflow_sandbox_profile,
)

logger = logging.getLogger(__name__)


def _user_from_config(config: RunnableConfig | None) -> UserContext:
    configurable = (config or {}).get("configurable") or {}
    return UserContext.from_dict(configurable.get("user"))


def _notify_sandbox(config: RunnableConfig | None, sandbox_id: str | None) -> None:
    if not sandbox_id:
        return
    configurable = (config or {}).get("configurable") or {}
    callback = configurable.get("sandbox_callback")
    if not callable(callback):
        return
    try:
        callback(sandbox_id)
    except Exception:
        logger.debug("sandbox callback failed", exc_info=True)


def _route_dict(decision: RoutingDecision) -> dict[str, Any]:
    return asdict(decision)


def _citation_key(citation: dict[str, Any]) -> tuple[Any, ...]:
    server = citation.get("server")
    tool = citation.get("tool")
    document_id = citation.get("document_id")
    if server or tool or document_id:
        return (server, tool, document_id)
    return (
        "__fallback__",
        citation.get("title"),
        citation.get("source"),
        citation.get("url"),
        json.dumps(citation.get("metadata") or {}, sort_keys=True, default=str),
    )


def _merge_citations(
    results: list[dict[str, Any]], citations: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    source = [
        citation
        for result in results
        for citation in (result.get("citations") or [])
        if isinstance(citation, dict)
    ] + [citation for citation in citations if isinstance(citation, dict)]
    merged: list[dict[str, Any]] = []
    seen: set[tuple[Any, Any, Any]] = set()
    for citation in source:
        if not isinstance(citation, dict):
            continue
        key = _citation_key(citation)
        if key in seen:
            continue
        seen.add(key)
        entry = dict(citation)
        entry["id"] = f"S{len(merged) + 1}"
        merged.append(entry)
        if len(merged) >= 12:
            break
    return merged


_SOURCES_FOOTER_RE = re.compile(r"\n*\nSources:\n(?:- \[S\d+\] .*\n?)+\s*$")
_INLINE_CITATION_RE = re.compile(r"\[S(\d+)\]")


def _strip_sources_footer(output: str) -> str:
    return _SOURCES_FOOTER_RE.sub("", output).rstrip()


def _rewrite_result_outputs(
    results: list[dict[str, Any]], merged: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    global_by_key = {_citation_key(citation): citation["id"] for citation in merged}
    rewritten: list[dict[str, Any]] = []
    for result in results:
        entry = dict(result)
        local_map: dict[str, str] = {}
        rewritten_citations: list[dict[str, Any]] = []
        for citation in result.get("citations") or []:
            if not isinstance(citation, dict):
                continue
            updated = dict(citation)
            local_id = citation.get("id")
            global_id = global_by_key.get(_citation_key(citation))
            if isinstance(local_id, str) and global_id is not None:
                local_map[local_id] = global_id
            if global_id is not None:
                updated["id"] = global_id
            rewritten_citations.append(updated)
        entry["citations"] = rewritten_citations
        output = result.get("output")
        if isinstance(output, str) and output:
            text = _strip_sources_footer(output)

            def replace(
                match: re.Match[str], mapping: dict[str, str] = local_map
            ) -> str:
                local_id = f"S{match.group(1)}"
                return f"[{mapping.get(local_id, local_id)}]"

            entry["output"] = _INLINE_CITATION_RE.sub(replace, text)
        rewritten.append(entry)
    return rewritten


def _reset_run_fields() -> dict[str, Any]:
    return {
        "workflow_results": [],
        "agent_results": [],
        "script_results": [],
        "citations": [],
        "final": None,
        "sandbox_id": None,
        "status": "",
        "approval": None,
        "approval_id": None,
    }


def _write_stream_content(agent_id: str, content: str, *, stop: bool = True) -> None:
    writer = _stream_writer()
    writer(
        {
            "id": f"chatcmpl-{agent_id}",
            "object": "chat.completion.chunk",
            "choices": [
                {"index": 0, "delta": {"content": content}, "finish_reason": None}
            ],
        }
    )
    if stop:
        writer(
            {
                "id": f"chatcmpl-{agent_id}",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            }
        )


def _stream_status_chunk(description: str, done: bool = False) -> dict[str, Any]:
    return {
        "id": "chatcmpl-status",
        "object": "chat.completion.chunk",
        "choices": [],
        "brass_status": {
            "action": "brass",
            "description": description,
            "done": done,
        },
    }


def _write_stream_status(description: str, done: bool = False) -> None:
    _stream_writer()(_stream_status_chunk(description, done))


def _stream_progress_chunk(content: str) -> dict[str, Any]:
    return {
        "id": "chatcmpl-progress",
        "object": "chat.completion.chunk",
        "choices": [
            {"index": 0, "delta": {"content": content}, "finish_reason": None}
        ],
    }


def _format_stream_progress(
    content: str | None, *, final: bool = False
) -> str | None:
    if not content or not get_settings().progress_messages:
        return None
    line = content if content.startswith("> ") else f"> {content}"
    suffix = "\n\n" if final else "\n"
    return f"{line}{suffix}"


def _write_stream_progress(content: str | None, *, final: bool = False) -> None:
    text = _format_stream_progress(content, final=final)
    if text:
        _stream_writer()(_stream_progress_chunk(text))


def _display_name(card: Any) -> str:
    return getattr(card, "name", "") or getattr(card, "id", "")


def _format_script_result(script: dict[str, Any]) -> str:
    node_id = str(script.get("node_id") or "script")
    status = str(script.get("status") or "ok")
    output = str(script.get("output") or "").rstrip()
    stderr = str(script.get("stderr") or "").rstrip()
    if status == "ok":
        return output
    exit_code = script.get("exit_code")
    header = f"Script {node_id} {status}"
    if exit_code is not None:
        header = f"{header} (exit_code {exit_code})"
    parts = [f"{header}:"]
    if output:
        parts.append(output)
    if stderr and stderr not in output:
        parts.append(stderr if "\n" not in stderr else f"stderr:\n{stderr}")
    return "\n".join(parts)


def _emit_workflow_final(
    state: OrchestratorState,
    workflow_name: str,
    status: str,
    *,
    denied: bool = False,
) -> None:
    if not state.get("stream"):
        return
    if status == "approval_required" and not denied:
        return
    if denied:
        description, verb = f"Workflow {workflow_name} stopped", "stopped"
    elif status == "ok":
        description, verb = f"Workflow {workflow_name} finished", "finished"
    elif status == "timeout":
        description, verb = f"Workflow {workflow_name} timed out", "timed out"
    else:
        description, verb = f"Workflow {workflow_name} failed", "failed"
    _write_stream_status(description, done=True)
    _write_stream_progress(f"**Workflow {workflow_name}** {verb}", final=True)


def _agent_resume_state(
    state: OrchestratorState,
    user: UserContext,
    agent_id: str,
    *,
    sandbox_id: str | None = None,
) -> dict[str, Any]:
    workflow_id = state.get("workflow_id")
    prior = state.get("approval_resume")
    resume: dict[str, Any] = {
        "request_id": state.get("request_id"),
        "conversation_id": state.get("conversation_id"),
        "messages": state.get("messages") or [],
        "user": user.to_dict(),
        "explicit_agent_id": None if workflow_id else agent_id,
        "explicit_workflow_id": workflow_id,
        "workflow_id": workflow_id,
        "stream": False,
    }
    if isinstance(prior, dict):
        for key in ("agent", "workflow"):
            if isinstance(prior.get(key), dict):
                resume[key] = prior[key]
        if prior.get("sandbox_id"):
            resume["sandbox_id"] = prior["sandbox_id"]
    if sandbox_id:
        resume["sandbox_id"] = sandbox_id
    return resume


def _approval_update(
    record: Any,
    *,
    state: OrchestratorState,
    agent_id: str | None,
    sandbox_id: str | None,
    write_stream: bool,
) -> dict[str, Any]:
    settings = get_settings()
    payload = approval_payload(record, settings)
    message = format_approval_message(record, settings)
    if state.get("stream"):
        _write_stream_status("Waiting for approval…")
        _write_stream_progress("Waiting for approval…", final=True)
        if write_stream:
            _write_stream_content(agent_id or "approval", message)
    return {
        "status": "approval_required",
        "final": message,
        "approval": payload,
        "approval_id": record.id,
        "agent_results": [],
        "workflow_results": [],
        "citations": [],
        "sandbox_id": sandbox_id,
    }


def _workflow_chunks(
    workflow_id: str,
    content: str,
    usage: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    if content:
        pieces = [
            content[index : index + 200] for index in range(0, len(content), 200)
        ]
        chunks.extend(
            {
                "id": f"chatcmpl-{workflow_id}",
                "object": "chat.completion.chunk",
                "choices": [
                    {"index": 0, "delta": {"content": piece}, "finish_reason": None}
                ],
            }
            for piece in pieces
        )
    chunks.append(
        {
            "id": f"chatcmpl-{workflow_id}",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }
    )
    if usage:
        chunks.append(
            {
                "id": f"chatcmpl-{workflow_id}",
                "object": "chat.completion.chunk",
                "choices": [],
                "usage": usage,
            }
        )
    return chunks


def _workflow_usage(results: list[dict[str, Any]]) -> dict[str, int]:
    totals: dict[str, int] = {}
    for result in results:
        usage = result.get("usage")
        if not isinstance(usage, dict):
            continue
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = usage.get(key)
            if isinstance(value, int):
                totals[key] = totals.get(key, 0) + value
    if totals and "total_tokens" not in totals and (
        "prompt_tokens" in totals or "completion_tokens" in totals
    ):
        totals["total_tokens"] = totals.get("prompt_tokens", 0) + totals.get(
            "completion_tokens", 0
        )
    return totals


def build_graph(
    registry: AgentRegistry,
    factory: AgentFactory,
    checkpointer: BaseCheckpointSaver | None = None,
    router: Router | None = None,
    mcp_registry: McpRegistry | None = None,
    skill_registry: SkillRegistry | None = None,
    authorizer: Authorizer | None = None,
    approver: Approver | None = None,
    workflow_registry: WorkflowRegistry | WorkflowRegistryManager | None = None,
    sandbox_manager: SandboxManager | None = None,
    prompt_registry: PromptRegistry | None = None,
):
    def _workflows() -> WorkflowRegistry | None:
        return resolve_workflow_registry(workflow_registry)

    async def route_node(
        state: OrchestratorState, config: RunnableConfig | None = None
    ) -> dict[str, Any]:
        messages = state.get("messages", [])
        explicit_agent = state.get("explicit_agent_id")
        explicit_workflow = state.get("explicit_workflow_id")
        user = _user_from_config(config)
        workflows = _workflows()
        if explicit_agent and workflows is not None:
            explicit_agent_card = registry.get(explicit_agent)
            if (
                (explicit_agent_card is None or not explicit_agent_card.is_routable)
                and workflows.get(explicit_agent) is not None
            ):
                explicit_workflow = explicit_workflow or explicit_agent
                explicit_agent = None
        config_version = workflows.config_version if workflows is not None else None
        prior_version = state.get("config_version")
        if config_version and prior_version and prior_version != config_version:
            route = {
                "agent_id": None,
                "workflow_id": None,
                "reason": "config_changed",
                "confidence": 0.0,
            }
            return {
                **_reset_run_fields(),
                "route": route,
                "agent_id": None,
                "workflow_id": None,
                "explicit_agent_id": None,
                "explicit_workflow_id": None,
                "config_version": prior_version,
                "status": "stale_config",
            }

        allowed_agents: set[str] | None = None
        allowed_workflows: set[str] | None = None
        if authorizer is not None:
            allowed_agents = {
                card.id
                for card in registry.all()
                if authorizer.can_use_agent(user, card.id)
            }
            if workflows is not None:
                allowed_workflows = {
                    card.id
                    for card in workflows.all()
                    if all(
                        authorizer.can_use_agent(user, agent_id)
                        for agent_id in workflow_agent_ids(card)
                    )
                }
            if (
                explicit_agent
                and registry.get(explicit_agent)
                and explicit_agent not in allowed_agents
            ):
                forbidden = {
                    "agent_id": None,
                    "workflow_id": None,
                    "reason": "forbidden",
                    "confidence": 0.0,
                }
                audit_security_event(
                    event="authorization_denial",
                    outcome="denied",
                    user=user,
                    agent_id=explicit_agent,
                    resource="agent",
                    reason="agent_not_authorized",
                    request_id=state.get("request_id"),
                    conversation_id=state.get("conversation_id"),
                    workflow_id=explicit_workflow,
                )
                with span("route", input=messages) as route_span:
                    route_span.update(output=forbidden, metadata={"agent_id": None})
                return {
                    **_reset_run_fields(),
                    "route": forbidden,
                    "agent_id": None,
                    "workflow_id": None,
                    "explicit_agent_id": None,
                    "explicit_workflow_id": None,
                    "status": "forbidden",
                    "config_version": config_version,
                }
            if (
                explicit_workflow
                and workflows is not None
                and workflows.get(explicit_workflow)
                and allowed_workflows is not None
                and explicit_workflow not in allowed_workflows
            ):
                forbidden = {
                    "agent_id": None,
                    "workflow_id": None,
                    "reason": "forbidden",
                    "confidence": 0.0,
                }
                audit_security_event(
                    event="authorization_denial",
                    outcome="denied",
                    user=user,
                    agent_id=explicit_workflow,
                    resource="workflow",
                    reason="workflow_not_authorized",
                    request_id=state.get("request_id"),
                    conversation_id=state.get("conversation_id"),
                    workflow_id=explicit_workflow,
                )
                with span("route", input=messages) as route_span:
                    route_span.update(output=forbidden, metadata={"agent_id": None})
                return {
                    **_reset_run_fields(),
                    "route": forbidden,
                    "agent_id": None,
                    "workflow_id": None,
                    "explicit_agent_id": None,
                    "explicit_workflow_id": None,
                    "status": "forbidden",
                    "config_version": config_version,
                }

        with span("route", input=messages) as route_span:
            if router is None:
                decision = select_basic(
                    messages,
                    registry,
                    workflows,
                    explicit_agent_id=explicit_agent,
                    explicit_workflow_id=explicit_workflow,
                    sticky=state.get("agent_id"),
                    sticky_workflow=state.get("workflow_id"),
                    allowed_agents=allowed_agents,
                    allowed_workflows=allowed_workflows,
                    settings=get_settings().routing,
                )
                route = _route_dict(decision)
                update: dict[str, Any] = {
                    **_reset_run_fields(),
                    "route": route,
                    "agent_id": decision.agent_id,
                    "workflow_id": decision.workflow_id,
                    "explicit_agent_id": None,
                    "explicit_workflow_id": None,
                    "config_version": config_version,
                }
            else:
                routing, extra = await router.route(
                    messages,
                    explicit=explicit_agent,
                    sticky=state.get("agent_id"),
                    prior_confidence=(state.get("route") or {}).get("confidence"),
                    last_status=state.get("status"),
                    allowed_agents=allowed_agents,
                    explicit_workflow=explicit_workflow,
                    sticky_workflow=state.get("workflow_id"),
                    allowed_workflows=allowed_workflows,
                )
                update = {
                    **_reset_run_fields(),
                    "route": asdict(routing),
                    "agent_id": routing.agent_id,
                    "workflow_id": routing.workflow_id,
                    "explicit_agent_id": None,
                    "explicit_workflow_id": None,
                    "config_version": config_version,
                    **extra,
                }
            route_span.update(
                output=update["route"],
                metadata={
                    "agent_id": update.get("agent_id"),
                    "workflow_id": update.get("workflow_id"),
                },
            )
        return update

    async def run_agent_node(
        state: OrchestratorState, config: RunnableConfig | None = None
    ) -> dict[str, Any]:
        agent_id = state.get("agent_id")
        card = registry.get(agent_id) if agent_id else None
        user = _user_from_config(config)
        span_name = "agent.stream" if state.get("stream") else "agent.run"
        with span(span_name, metadata={"agent_id": agent_id}) as agent_span:
            if state.get("status") == "stale_config":
                message = "Configuration changed; start a new conversation."
                agent_span.update(output=message)
                return {
                    "status": "stale_config",
                    "final": message,
                    "citations": [],
                    "workflow_results": [],
                    "agent_results": [],
                    "sandbox_id": None,
                }
            if state.get("status") == "forbidden" or (
                authorizer is not None
                and card is not None
                and not authorizer.can_use_agent(user, card.id)
            ):
                message = "You are not authorized to use the requested agent."
                if state.get("status") != "forbidden":
                    audit_security_event(
                        event="authorization_denial",
                        outcome="denied",
                        user=user,
                        agent_id=agent_id,
                        resource="agent",
                        reason="agent_not_authorized",
                        request_id=state.get("request_id"),
                        conversation_id=state.get("conversation_id"),
                    )
                agent_span.update(output=message)
                return {"status": "forbidden", "final": message, "citations": []}
            if card is None:
                agent_span.update(output="No agent available.")
                return {"status": "no_agent", "final": "No agent available.", "citations": []}

            with span("resolve_dependencies", metadata={"agent_id": agent_id}) as resolve_span:
                bundle = resolve_dependencies(
                    card, mcp_registry, skill_registry, prompt_registry
                )
                resolve_span.update(
                    output={
                        "mcp": [server.id for server in bundle.mcp],
                        "skills": [skill.id for skill in bundle.skills],
                        "sandbox": card.resources.sandbox,
                    }
                )

            sandbox = None
            sandbox_id = None
            keep_sandbox = False
            if card.resources.sandbox:
                if sandbox_manager is None:
                    return {
                        "status": "failed",
                        "final": "Sandbox is not configured.",
                        "citations": [],
                    }
                prior = state.get("approval_resume")
                prior_sandbox_id = (
                    prior.get("sandbox_id") if isinstance(prior, dict) else None
                )
                try:
                    getter = getattr(sandbox_manager, "get", None)
                    if prior_sandbox_id and callable(getter):
                        sandbox = getter(prior_sandbox_id)
                    if sandbox is None:
                        sandbox = await sandbox_manager.open(card.resources.sandbox)
                except Exception as exc:
                    logger.exception("failed to start sandbox for agent %s", card.id)
                    return {
                        "status": "failed",
                        "final": f"Sandbox unavailable: {type(exc).__name__}.",
                        "citations": [],
                    }
                sandbox_id = sandbox.id
                _notify_sandbox(config, sandbox_id)
                bundle = replace(bundle, sandbox=sandbox)
            agent_name = _display_name(card)
            progress_callback = None
            status_sent = False
            if state.get("stream"):

                def progress_callback(kind: str, message: str) -> None:
                    nonlocal status_sent
                    status_message = str(message).replace("`", "")
                    _write_stream_status(
                        f"Agent {agent_name}: {status_message}"
                    )
                    _write_stream_progress(f"**{agent_name}** {message}")
                    status_sent = True

            try:
                agent = factory.build(
                    card,
                    bundle,
                    user=user,
                    request_id=state.get("request_id"),
                    conversation_id=state.get("conversation_id"),
                    authorizer=authorizer,
                    approver=approver,
                    sandbox_id=sandbox_id,
                    workflow_id=state.get("workflow_id"),
                    resume_state=_agent_resume_state(
                        state, user, card.id, sandbox_id=sandbox_id
                    ),
                    progress_callback=progress_callback,
                )
                messages = state.get("messages", [])
                on_chunk = None
                if state.get("stream"):
                    writer = _stream_writer()

                    def on_chunk(chunk: dict[str, Any]) -> None:
                        nonlocal status_sent
                        if not status_sent:
                            _write_stream_status(
                                f"Agent {agent_name} is working…"
                            )
                            status_sent = True
                        writer(chunk)

                try:
                    result = await run_agent(card, agent, messages, on_chunk=on_chunk)
                except ApprovalPending as pending:
                    keep_sandbox = True
                    if sandbox is not None and sandbox_manager is not None:
                        retain = getattr(sandbox_manager, "retain_until", None)
                        if callable(retain):
                            retain(sandbox, pending.record.expires_at)
                    return _approval_update(
                        pending.record,
                        state=state,
                        agent_id=card.id,
                        sandbox_id=sandbox_id,
                        write_stream=True,
                    )
                except ApprovalConflict:
                    message = "Approval decision was already used; start a new request."
                    if state.get("stream"):
                        _write_stream_status(
                            f"Agent {agent_name} failed", done=True
                        )
                        _write_stream_content(card.id, message)
                    return {
                        "status": "approval_conflict",
                        "final": message,
                        "approval": None,
                        "approval_id": None,
                        "citations": [],
                    }
            finally:
                if (
                    sandbox is not None
                    and sandbox_manager is not None
                    and not keep_sandbox
                ):
                    await sandbox_manager.close(sandbox)
            if state.get("stream"):
                if result.get("status") == "timeout":
                    _write_stream_status(f"Agent {agent_name} timed out", done=True)
                elif result.get("status") == "ok":
                    _write_stream_status(f"Agent {agent_name} finished", done=True)
                else:
                    _write_stream_status(f"Agent {agent_name} failed", done=True)
            citations = result.get("citations") or []
            agent_span.update(
                output=result["output"],
                metadata={"status": result["status"], "citations": citations},
            )
            update: dict[str, Any] = {
                "agent_results": [result],
                "workflow_results": [],
                "final": result["output"],
                "status": result["status"],
                "citations": citations,
                "sandbox_id": sandbox_id,
            }
            return update

    async def run_workflow_node(
        state: OrchestratorState, config: RunnableConfig | None = None
    ) -> dict[str, Any]:
        workflow_id = state.get("workflow_id")
        workflows = _workflows()
        compiled = (
            workflows.get_compiled(workflow_id)
            if workflows is not None and workflow_id
            else None
        )
        if compiled is None:
            return {
                "status": "no_workflow",
                "final": "No workflow available.",
                "workflow_results": [],
                "citations": [],
            }
        card = compiled.card
        if (
            workflows is not None
            and state.get("config_version")
            and state.get("config_version") != workflows.config_version
        ):
            return {
                "status": "stale_config",
                "final": "Configuration changed; start a new conversation.",
                "workflow_results": [],
                "citations": [],
                "agent_results": [],
                "sandbox_id": None,
            }
        user = _user_from_config(config)
        if authorizer is not None and any(
            not authorizer.can_use_agent(user, agent_id)
            for agent_id in workflow_agent_ids(card)
        ):
            audit_security_event(
                event="authorization_denial",
                outcome="denied",
                user=user,
                agent_id=card.id,
                resource="workflow",
                reason="workflow_not_authorized",
                request_id=state.get("request_id"),
                conversation_id=state.get("conversation_id"),
                workflow_id=card.id,
            )
            return {
                "status": "forbidden",
                "final": "You are not authorized to use the requested workflow.",
                "workflow_results": [],
                "citations": [],
            }
        workflow_name = _display_name(card)
        with span(
            "workflow.run",
            metadata={
                "workflow_id": card.id,
                "config_version": workflows.config_version if workflows else None,
            },
        ) as workflow_span:
            if state.get("stream"):
                _write_stream_status(f"Workflow {workflow_name} started")
                _write_stream_progress(f"**Workflow {workflow_name}** started")
            profile = workflow_sandbox_profile(card, registry)
            sandbox = None
            sandbox_id = None
            keep_sandbox = False
            prior = state.get("approval_resume")
            if not isinstance(prior, dict):
                prior = {}
            if profile:
                if sandbox_manager is None:
                    message = "Sandbox is not configured."
                    workflow_span.update(output=message)
                    _emit_workflow_final(state, workflow_name, "failed")
                    return {
                        "status": "failed",
                        "final": message,
                        "workflow_results": [],
                        "citations": [],
                    }
                prior_sandbox_id = prior.get("sandbox_id")
                try:
                    getter = getattr(sandbox_manager, "get", None)
                    if prior_sandbox_id and callable(getter):
                        sandbox = getter(prior_sandbox_id)
                    if sandbox is None:
                        sandbox = await sandbox_manager.open(profile)
                except Exception as exc:
                    logger.exception("failed to start sandbox for workflow %s", card.id)
                    message = f"Sandbox unavailable: {type(exc).__name__}."
                    workflow_span.update(output=message)
                    _emit_workflow_final(state, workflow_name, "failed")
                    return {
                        "status": "failed",
                        "final": message,
                        "workflow_results": [],
                        "citations": [],
                    }
                sandbox_id = sandbox.id
                _notify_sandbox(config, sandbox_id)
            workflow_prior = prior.get("workflow")
            if not isinstance(workflow_prior, dict):
                workflow_prior = {}
            nodes_progress = workflow_prior.get("nodes")
            if not isinstance(nodes_progress, dict):
                nodes_progress = {}
            initial_nodes_state: dict[str, Any] = {}
            initial_agent_results: list[dict[str, Any]] = []
            initial_script_results: list[dict[str, Any]] = []
            initial_citations: list[dict[str, Any]] = []
            for entry in nodes_progress.values():
                if not isinstance(entry, dict):
                    continue
                node_state = entry.get("nodes_state")
                if isinstance(node_state, dict):
                    initial_nodes_state.update(node_state)
                node_results = entry.get("agent_results")
                if isinstance(node_results, list):
                    initial_agent_results.extend(node_results)
                node_scripts = entry.get("script_results")
                if isinstance(node_scripts, list):
                    initial_script_results.extend(node_scripts)
                node_citations = entry.get("citations")
                if isinstance(node_citations, list):
                    initial_citations.extend(node_citations)
            progress = copy.deepcopy(nodes_progress)
            try:
                outer_configurable = (config or {}).get("configurable") or {}
                inner_configurable: dict[str, Any] = {
                    "user": outer_configurable.get("user"),
                    "workflow_progress": progress,
                    "approval_prior": prior,
                }
                progress_observer = outer_configurable.get("workflow_progress_observer")
                if callable(progress_observer):
                    inner_configurable["workflow_progress_observer"] = progress_observer
                if sandbox is not None:
                    inner_configurable["sandbox_session"] = sandbox
                if state.get("stream"):
                    writer = _stream_writer()

                    def emit_status(
                        description: str,
                        done: bool = False,
                        chat: str | None = None,
                    ) -> None:
                        writer(_stream_status_chunk(description, done))
                        text = _format_stream_progress(chat)
                        if text:
                            writer(_stream_progress_chunk(text))

                    inner_configurable["status_emitter"] = emit_status
                initial = {
                    "request_id": state.get("request_id"),
                    "conversation_id": state.get("conversation_id"),
                    "messages": state.get("messages", []),
                    "workflow_id": card.id,
                    "nodes_state": initial_nodes_state,
                    "agent_results": initial_agent_results,
                    "script_results": initial_script_results,
                    "citations": initial_citations,
                    "approval_resume": prior,
                }
                timeout_cm = asyncio.timeout(card.execution.timeout_seconds)
                try:
                    async with timeout_cm:
                        result = await compiled.graph.ainvoke(
                            initial, config={"configurable": inner_configurable}
                        )
                except ApprovalPending as pending:
                    keep_sandbox = True
                    if sandbox is not None and sandbox_manager is not None:
                        retain = getattr(sandbox_manager, "retain_until", None)
                        if callable(retain):
                            retain(sandbox, pending.record.expires_at)
                    # Refresh the stored continuation with sibling-branch
                    # progress accumulated while the pending result unwound.
                    continuation = copy.deepcopy(pending.record.continuation or {})
                    workflow_cont = continuation.get("workflow")
                    if not isinstance(workflow_cont, dict):
                        workflow_cont = {}
                    workflow_cont["workflow_id"] = card.id
                    workflow_cont["nodes"] = copy.deepcopy(progress)
                    continuation["workflow"] = workflow_cont
                    pending.record.continuation = continuation
                    updater = getattr(approver, "update_continuation", None)
                    if callable(updater):
                        try:
                            await updater(pending.record.id, continuation)
                        except Exception:
                            logger.exception(
                                "failed to update continuation for approval %s",
                                pending.record.id,
                            )
                    emit_event(
                        "workflow_completed",
                        workflow_id=card.id,
                        status="approval_required",
                    )
                    workflow_span.update(
                        output=f"Approval required for workflow {card.id}.",
                        metadata={"status": "approval_required"},
                    )
                    return {
                        **_approval_update(
                            pending.record,
                            state=state,
                            agent_id=None,
                            sandbox_id=sandbox_id,
                            write_stream=False,
                        ),
                        "workflow_id": card.id,
                    }
                except ApprovalConflict:
                    message = "Approval decision was already used; start a new request."
                    workflow_span.update(output=message)
                    _emit_workflow_final(state, workflow_name, "failed")
                    return {
                        "status": "approval_conflict",
                        "final": message,
                        "workflow_results": [],
                        "agent_results": [],
                        "citations": [],
                        "sandbox_id": sandbox_id,
                    }
                except TimeoutError:
                    if not timeout_cm.expired():
                        emit_event(
                            "workflow_completed",
                            workflow_id=card.id,
                            status="error",
                        )
                        raise
                    message = (
                        f"Workflow timed out after {card.execution.timeout_seconds}s."
                    )
                    emit_event(
                        "workflow_completed",
                        workflow_id=card.id,
                        status="timeout",
                    )
                    workflow_span.update(output=message)
                    _emit_workflow_final(state, workflow_name, "timeout")
                    return {
                        "status": "timeout",
                        "final": message,
                        "workflow_results": [],
                        "citations": [],
                        "sandbox_id": sandbox_id,
                    }
                except ExpressionError:
                    message = "Workflow expression failed."
                    emit_event(
                        "workflow_completed",
                        workflow_id=card.id,
                        status="error",
                    )
                    workflow_span.update(output=message)
                    _emit_workflow_final(state, workflow_name, "failed")
                    return {
                        "status": "failed",
                        "final": message,
                        "workflow_results": [],
                        "citations": [],
                        "sandbox_id": sandbox_id,
                    }
            finally:
                if (
                    sandbox is not None
                    and sandbox_manager is not None
                    and not keep_sandbox
                ):
                    await sandbox_manager.close(sandbox)

            results = list(result.get("agent_results") or [])
            script_results = list(result.get("script_results") or [])
            citations = list(result.get("citations") or [])
            if result.get("approval_denied"):
                status = "approval_required"
            else:
                bad = [
                    item.get("status")
                    for item in results
                    if item.get("status") != "ok"
                ]
                script_node_ids = {
                    node.id for node in card.nodes if node.kind == "script"
                }
                for node_id, entry in (result.get("nodes_state") or {}).items():
                    if node_id not in script_node_ids or not isinstance(entry, dict):
                        continue
                    entry_status = entry.get("status")
                    if entry_status in ("failed", "forbidden", "timeout", "error"):
                        bad.append(entry_status)
                if not bad:
                    status = "ok"
                elif "forbidden" in bad:
                    status = "forbidden"
                elif "timeout" in bad:
                    status = "timeout"
                else:
                    status = str(bad[-1] or "failed")
            emit_event(
                "workflow_completed",
                workflow_id=card.id,
                status=status,
                agent_results=len(results),
            )
            workflow_span.update(
                output=result.get("final"),
                metadata={"status": status, "agents": len(results)},
            )
            _emit_workflow_final(
                state,
                workflow_name,
                status,
                denied=bool(result.get("approval_denied")),
            )
            update: dict[str, Any] = {
                "workflow_results": results,
                "agent_results": results,
                "script_results": script_results,
                "citations": citations,
                "status": status,
                "workflow_id": card.id,
                "sandbox_id": sandbox_id,
                "final": None,
            }
            return update

    async def aggregate_node(
        state: OrchestratorState, config: RunnableConfig | None = None
    ) -> dict[str, Any]:
        workflow_id = state.get("workflow_id")
        workflows = _workflows()
        if (
            workflows is None
            or not workflow_id
            or workflows.get(workflow_id) is None
        ):
            return {}
        if state.get("status") == "forbidden":
            return {
                "final": state.get("final")
                or "You are not authorized to use the requested workflow.",
                "citations": [],
            }
        results = list(state.get("workflow_results") or [])
        script_results = list(state.get("script_results") or [])
        current_citations = list(state.get("citations") or [])
        citations = _merge_citations(results, current_citations)
        rewritten_results = _rewrite_result_outputs(results, citations)
        final: str
        if state.get("status") in ("approval_required", "approval_conflict"):
            final = (
                state.get("final")
                or "Approval required to continue this workflow."
            )
        elif state.get("status") == "timeout" and state.get("final"):
            final = state.get("final") or ""
        elif state.get("status") == "failed" and state.get("final") and not results:
            final = state.get("final") or ""
        else:
            outputs = [
                (result.get("agent_id"), result.get("output") or "")
                for result in rewritten_results
                if result.get("output")
            ]
            for script_result in script_results:
                if not isinstance(script_result, dict):
                    continue
                script_output = _format_script_result(script_result)
                if script_output:
                    node_id = script_result.get("node_id") or "script"
                    outputs.append((f"script:{node_id}", script_output))
            if len(outputs) == 1:
                final = outputs[0][1]
            elif outputs:
                final = "\n\n".join(
                    f"## {agent_id}\n{output}" if agent_id else output
                    for agent_id, output in outputs
                )
            else:
                final = ""
        workflow_card = workflows.get(workflow_id)
        node_cards = (
            [registry.get(agent_id) for agent_id in workflow_agent_ids(workflow_card)]
            if workflow_card is not None
            else []
        )
        citations_on = citations_requested(state.get("messages") or []) or any(
            card is not None and card.execution.citations != "off"
            for card in node_cards
        )
        if citations_on:
            footer = format_sources_footer(
                [citation_from_dict(citation) for citation in citations]
            )
            if footer:
                final = f"{final}{footer}" if final else footer.lstrip("\n")
        if state.get("stream"):
            writer = _stream_writer()
            for chunk in _workflow_chunks(
                workflow_id, final, _workflow_usage(results)
            ):
                writer(chunk)
        return {
            "final": final,
            "citations": citations,
            "workflow_results": rewritten_results,
            "agent_results": rewritten_results,
            "script_results": script_results,
            "approval": state.get("approval"),
            "approval_id": state.get("approval_id"),
        }

    def _after_route(state: OrchestratorState) -> str:
        if state.get("status") in ("forbidden", "stale_config"):
            return "run_agent"
        workflows = _workflows()
        workflow_id = state.get("workflow_id")
        if (
            workflows is not None
            and workflow_id
            and workflows.get(workflow_id) is not None
        ):
            return "run_workflow"
        return "run_agent"

    graph = StateGraph(OrchestratorState)
    graph.add_node("route", route_node)
    graph.add_node("run_agent", run_agent_node)
    graph.add_node("run_workflow", run_workflow_node)
    graph.add_node("aggregate", aggregate_node)
    graph.add_edge(START, "route")
    graph.add_conditional_edges(
        "route",
        _after_route,
        {"run_agent": "run_agent", "run_workflow": "run_workflow"},
    )
    graph.add_edge("run_agent", END)
    graph.add_edge("run_workflow", "aggregate")
    graph.add_edge("aggregate", END)
    return graph.compile(checkpointer=checkpointer or MemorySaver())


def _stream_writer():
    from langgraph.config import get_stream_writer

    return get_stream_writer()
