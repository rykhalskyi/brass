"""Multi-agent workflow cards, validation, compilation and execution (Phase 4.5 / 3-C).

Workflow cards live in `config/workflows/*.yaml` and use a closed node
vocabulary (`agent | branch | parallel | approval | transform | script`). Cards are
validated fail-closed and compiled to LangGraph subgraphs; a manager keeps the
last-good registry when a reload fails.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from operator import add
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol, TypedDict

import yaml
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field

from ..agents.factory import AgentFactory
from ..agents.registry import Activation, AgentRegistry, ModelRef
from ..agents.resolver import resolve_dependencies
from ..agents.runtime import emit_event, run_agent
from ..capsules.artifacts import (
    SandboxArtifactAccessor,
    parse_capsule_ref,
)
from ..capsules.redaction import redact_text as redact_capsule_text
from ..capsules.renderer import render_capsule
from ..capsules.schema import Capsule, CapsuleRef
from ..capsules.validation import (
    CapsuleOutputError,
    capsule_retry_prompt,
    validate_capsule_output_with_meta,
)
from ..config import get_settings
from ..persistence.approvals import ApprovalConflict
from ..registries.mcp_registry import McpRegistry
from ..registries.script_registry import ScriptRegistry
from ..registries.skill_registry import SkillRegistry
from ..security.approval import (
    ApprovalDecision,
    ApprovalPending,
    ApprovalRequest,
    Approver,
    DurableApprover,
)
from ..security.context import UserContext
from ..security.policy import Authorizer
from ..services.audit import audit_security_event, audit_tool_call
from ..services.progress import summarize_agent_output
from ..services.prompts import PromptRegistry
from ..services.sandbox import SandboxConfig, SandboxError, SandboxSession
from ..services.tracing import span
from .expressions import (
    ExpressionError,
    evaluate_condition,
    render_template,
    render_value,
    validate_expression,
)

logger = logging.getLogger(__name__)

START_ID = "START"
END_ID = "END"
CAPSULE_BUILD_SCRIPT_ID = "capsule_build"
MAX_EVENT_RAW_OUTPUT_CHARS = 2000
MAX_CAPSULE_OUTPUT_ATTEMPTS = 2


class BranchCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    when: str
    to: str


class WorkflowEdge(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    from_: str = Field(alias="from")
    to: str
    when: str | None = None


class WorkflowExecution(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_steps: int = 8
    timeout_seconds: int = 300


class CapsuleContextConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["required", "auto", "off"] = "required"
    capsule: str | None = None
    validate_output: bool = True
    validation_mode: Literal["strict", "advisory"] = "strict"
    include_previous: bool = True


class WorkflowNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    kind: Literal["agent", "branch", "parallel", "approval", "transform", "script"]
    ref: str | None = None
    refs: list[str] = Field(default_factory=list)
    when: str | None = None
    set: dict[str, Any] = Field(default_factory=dict)
    template: str | None = None
    cases: list[BranchCase] = Field(default_factory=list)
    default: str | None = None
    reason: str | None = None
    read_only: bool = False
    script: str | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    cwd: str | None = None
    timeout_seconds: int | None = None
    context: CapsuleContextConfig | None = None


class WorkflowCard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    kind: Literal["workflow"] = "workflow"
    name: str = ""
    description: str = ""
    enabled: bool = True
    activation: Activation = Field(default_factory=Activation)
    model: ModelRef = Field(default_factory=ModelRef)
    sandbox: str | None = None
    nodes: list[WorkflowNode]
    edges: list[WorkflowEdge] = Field(default_factory=list)
    execution: WorkflowExecution = Field(default_factory=WorkflowExecution)


def _merge_dicts(left: dict[str, Any] | None, right: dict[str, Any] | None) -> dict[str, Any]:
    return {**(left or {}), **(right or {})}


class WorkflowState(TypedDict, total=False):
    request_id: str
    conversation_id: str
    messages: list[dict[str, Any]]
    workflow_id: str
    nodes_state: Annotated[dict[str, Any], _merge_dicts]
    agent_results: Annotated[list[dict[str, Any]], add]
    script_results: Annotated[list[dict[str, Any]], add]
    citations: Annotated[list[dict[str, Any]], add]
    status: str
    final: str | None
    approval_denied: bool
    approval_resume: dict[str, Any] | None


class _WorkflowGraph(Protocol):
    async def ainvoke(self, input: Any, config: RunnableConfig | None = None) -> Any: ...


@dataclass(frozen=True)
class CompiledWorkflow:
    card: WorkflowCard
    graph: _WorkflowGraph


def workflow_agent_ids(card: WorkflowCard) -> set[str]:
    ids: set[str] = set()
    for node in card.nodes:
        if node.kind == "agent" and node.ref:
            ids.add(node.ref)
        elif node.kind == "parallel":
            ids.update(node.refs)
    return ids


def workflow_script_ids(card: WorkflowCard) -> set[str]:
    return {
        node.ref
        for node in card.nodes
        if node.kind == "script" and node.ref
    }


def workflow_sandbox_profile(card: WorkflowCard, agents: AgentRegistry) -> str | None:
    if card.sandbox:
        return card.sandbox
    for node in card.nodes:
        refs = [node.ref] if node.kind == "agent" and node.ref else node.refs
        for ref in refs:
            agent = agents.get(ref)
            if agent is not None and agent.resources.sandbox:
                return agent.resources.sandbox
    return None


def _expression_root(state: dict[str, Any] | WorkflowState) -> dict[str, Any]:
    root: dict[str, Any] = dict(state.get("nodes_state") or {})
    for key in (
        "messages",
        "status",
        "final",
        "workflow_id",
        "approval_denied",
        "request_id",
        "conversation_id",
    ):
        root.setdefault(key, state.get(key))
    return root


def _edge_targets(
    card: WorkflowCard,
) -> tuple[list[str], dict[str, list[str]], dict[str, list[str]]]:
    node_ids = {node.id for node in card.nodes}
    outgoing: dict[str, list[str]] = {node_id: [] for node_id in node_ids}
    incoming: dict[str, list[str]] = {node_id: [] for node_id in node_ids}
    start_targets: list[str] = []

    def add_edge(source: str, target: str) -> None:
        if target == END_ID:
            return
        if source == START_ID:
            start_targets.append(target)
            incoming[target].append(START_ID)
        else:
            outgoing[source].append(target)
            incoming[target].append(source)

    for edge in card.edges:
        add_edge(edge.from_, edge.to)
    for node in card.nodes:
        if node.kind != "branch":
            continue
        for case in node.cases:
            add_edge(node.id, case.to)
        if node.default:
            add_edge(node.id, node.default)
    return start_targets, outgoing, incoming


def _validate_capsule_bindings(
    card: WorkflowCard,
    node_by_id: dict[str, WorkflowNode],
    outgoing: dict[str, list[str]],
) -> None:
    for node in card.nodes:
        context = node.context
        if context is None:
            continue
        if node.kind != "agent":
            raise ValueError(
                f"workflow {card.id!r} node {node.id!r}: context is only allowed on agent nodes"
            )
        if context.mode == "off":
            if context.capsule is not None:
                raise ValueError(
                    f"workflow {card.id!r} node {node.id!r}: context.capsule cannot be set "
                    "when context.mode is 'off'"
                )
            continue
        if context.capsule is None:
            if context.mode == "required":
                raise ValueError(
                    f"workflow {card.id!r} node {node.id!r}: context.mode 'required' "
                    "needs context.capsule"
                )
            continue
        capsule_node_id = context.capsule.strip()
        if not capsule_node_id or capsule_node_id != context.capsule:
            raise ValueError(
                f"workflow {card.id!r} node {node.id!r}: invalid context.capsule"
            )
        capsule_node = node_by_id.get(capsule_node_id)
        if capsule_node is None:
            raise ValueError(
                f"workflow {card.id!r} node {node.id!r}: context.capsule references "
                f"unknown node {capsule_node_id!r}"
            )
        if capsule_node_id == node.id:
            raise ValueError(
                f"workflow {card.id!r} node {node.id!r}: capsule node must be upstream"
            )
        if capsule_node.kind != "script":
            raise ValueError(
                f"workflow {card.id!r} node {node.id!r}: capsule node "
                f"{capsule_node_id!r} must be a deterministic script node"
            )
        if capsule_node.ref != CAPSULE_BUILD_SCRIPT_ID:
            raise ValueError(
                f"workflow {card.id!r} node {node.id!r}: capsule node "
                f"{capsule_node_id!r} must ref {CAPSULE_BUILD_SCRIPT_ID!r}"
            )
        reachable: set[str] = set()
        stack = list(outgoing.get(capsule_node_id, []))
        while stack:
            current = stack.pop()
            if current in reachable:
                continue
            reachable.add(current)
            stack.extend(outgoing.get(current, []))
        if node.id not in reachable:
            raise ValueError(
                f"workflow {card.id!r} node {node.id!r}: capsule node "
                f"{capsule_node_id!r} must be upstream"
            )


def _validate_graph(card: WorkflowCard) -> None:
    node_ids = {node.id for node in card.nodes}
    if not card.nodes:
        raise ValueError(f"workflow {card.id!r} has no nodes")
    if len(node_ids) != len(card.nodes):
        raise ValueError(f"workflow {card.id!r} has duplicate node ids")
    if len(card.nodes) > card.execution.max_steps:
        raise ValueError(
            f"workflow {card.id!r} has {len(card.nodes)} nodes but max_steps="
            f"{card.execution.max_steps}"
        )

    node_by_id = {node.id: node for node in card.nodes}
    for node in card.nodes:
        if not node.id or not node.id.strip():
            raise ValueError(f"workflow {card.id!r} has an empty node id")
        if node.id in (START_ID, END_ID):
            raise ValueError(f"workflow {card.id!r} node id {node.id!r} is reserved")
        if node.kind == "agent" and not node.ref:
            raise ValueError(f"workflow {card.id!r} agent node {node.id!r} needs ref")
        if node.kind == "parallel" and not node.refs:
            raise ValueError(f"workflow {card.id!r} parallel node {node.id!r} needs refs")
        if node.kind == "branch" and not node.cases and not node.default:
            raise ValueError(
                f"workflow {card.id!r} branch node {node.id!r} needs cases or default"
            )
        if node.kind == "script":
            if node.read_only:
                raise ValueError(
                    f"workflow {card.id!r} script node {node.id!r} cannot be read_only"
                )
            if node.script is not None and not node.script.strip():
                raise ValueError(
                    f"workflow {card.id!r} script node {node.id!r} has a blank script"
                )
            if node.command is not None and not node.command.strip():
                raise ValueError(
                    f"workflow {card.id!r} script node {node.id!r} has a blank command"
                )
            if node.ref is not None and not node.ref.strip():
                raise ValueError(
                    f"workflow {card.id!r} script node {node.id!r} has a blank ref"
                )
            sources = [
                node.script is not None,
                node.command is not None,
                node.ref is not None,
            ]
            if sum(sources) != 1:
                raise ValueError(
                    f"workflow {card.id!r} script node {node.id!r} needs exactly one "
                    "of script, command, or ref"
                )
            if node.timeout_seconds is not None and not (
                1 <= node.timeout_seconds <= 600
            ):
                raise ValueError(
                    f"workflow {card.id!r} script node {node.id!r} timeout_seconds "
                    "must be between 1 and 600"
                )
        elif any(
            (
                node.script is not None,
                node.command is not None,
                bool(node.args),
                node.cwd is not None,
                node.timeout_seconds is not None,
            )
        ):
            raise ValueError(
                f"workflow {card.id!r} node {node.id!r} uses script fields on "
                f"kind {node.kind!r}"
            )
        if node.when is not None:
            try:
                validate_expression(node.when)
            except ExpressionError as exc:
                raise ValueError(str(exc)) from exc
        for case in node.cases:
            try:
                validate_expression(case.when)
            except ExpressionError as exc:
                raise ValueError(str(exc)) from exc
        if node.kind == "branch":
            targets = [case.to for case in node.cases]
            if node.default:
                targets.append(node.default)
            for target in targets:
                if target not in node_ids and target != END_ID:
                    raise ValueError(
                        f"workflow {card.id!r} branch {node.id!r} targets unknown node {target!r}"
                    )

    for edge in card.edges:
        if edge.from_ == END_ID:
            raise ValueError(f"workflow {card.id!r} has edge from END")
        if edge.to == START_ID:
            raise ValueError(f"workflow {card.id!r} has edge to START")
        if edge.from_ == START_ID and edge.to == END_ID and card.nodes:
            raise ValueError(
                f"workflow {card.id!r} cannot have an unconditional START -> END edge"
            )
        if edge.from_ != START_ID and edge.from_ not in node_ids:
            raise ValueError(f"workflow {card.id!r} edge from unknown node {edge.from_!r}")
        if edge.to != END_ID and edge.to not in node_ids:
            raise ValueError(f"workflow {card.id!r} edge to unknown node {edge.to!r}")
        if edge.from_ in node_by_id and node_by_id[edge.from_].kind == "branch":
            raise ValueError(
                f"workflow {card.id!r} branch {edge.from_!r} must use cases/default, "
                "not explicit edges"
            )
        if edge.from_ == edge.to:
            raise ValueError(f"workflow {card.id!r} has self-loop on {edge.from_!r}")
        if edge.when is not None:
            try:
                validate_expression(edge.when)
            except ExpressionError as exc:
                raise ValueError(str(exc)) from exc

    start_targets, outgoing, incoming = _edge_targets(card)
    _validate_capsule_bindings(card, node_by_id, outgoing)
    roots = list(dict.fromkeys(start_targets))
    if not roots:
        roots = [node.id for node in card.nodes if not incoming[node.id]]
    if not roots:
        raise ValueError(f"workflow {card.id!r} has no reachable entry node")

    seen: set[str] = set()
    stack = list(roots)
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        stack.extend(outgoing.get(current, []))
    missing = sorted(node_ids - seen)
    if missing:
        raise ValueError(f"workflow {card.id!r} has unreachable nodes: {', '.join(missing)}")

    reverse: dict[str, list[str]] = {node_id: [] for node_id in node_ids}
    for source, targets in outgoing.items():
        for target in targets:
            reverse[target].append(source)
    can_end = {
        node.id
        for node in card.nodes
        if not outgoing[node.id]
        or any(
            edge.from_ == node.id and edge.to == END_ID
            for edge in card.edges
        )
    }
    queue = list(can_end)
    while queue:
        current = queue.pop()
        for previous in reverse.get(current, []):
            if previous not in can_end:
                can_end.add(previous)
                queue.append(previous)
    dead_ends = sorted(node_ids - can_end)
    if dead_ends:
        raise ValueError(f"workflow {card.id!r} nodes cannot reach END: {', '.join(dead_ends)}")

    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node_id: str) -> None:
        if node_id in visiting:
            raise ValueError(f"workflow {card.id!r} contains a cycle at {node_id!r}")
        if node_id in visited:
            return
        visiting.add(node_id)
        for target in outgoing[node_id]:
            visit(target)
        visiting.remove(node_id)
        visited.add(node_id)

    for node_id in node_ids:
        visit(node_id)


def _validate_refs(
    card: WorkflowCard,
    agents: AgentRegistry,
    sandbox_config: SandboxConfig | None = None,
    script_registry: ScriptRegistry | None = None,
) -> None:
    missing: list[str] = []
    for node in card.nodes:
        if node.kind == "agent" and node.ref and agents.get(node.ref) is None:
            missing.append(node.ref)
        if node.kind == "parallel":
            missing.extend(ref for ref in node.refs if agents.get(ref) is None)
    if missing:
        raise ValueError(
            f"workflow {card.id!r} references unknown/disabled agents: "
            f"{', '.join(sorted(set(missing)))}"
        )
    missing_scripts = [
        ref
        for ref in sorted(workflow_script_ids(card))
        if script_registry is None or script_registry.get(ref) is None
    ]
    if missing_scripts:
        raise ValueError(
            f"workflow {card.id!r} references unknown/disabled scripts: "
            f"{', '.join(missing_scripts)}"
        )
    profile = workflow_sandbox_profile(card, agents)
    if profile is None:
        script_nodes = [node.id for node in card.nodes if node.kind == "script"]
        if script_nodes:
            raise ValueError(
                f"workflow {card.id!r} script node(s) {', '.join(script_nodes)} "
                "require a sandbox profile"
            )
    if sandbox_config is not None and profile and profile not in sandbox_config.profiles:
        raise ValueError(
            f"workflow {card.id!r} references unknown sandbox profile {profile!r}"
        )
    if profile:
        for node in card.nodes:
            if node.kind == "parallel" and not node.read_only:
                raise ValueError(
                    f"workflow {card.id!r} parallel node {node.id!r} in a sandboxed "
                    "workflow must be read_only or use isolated sandboxes"
                )
        start_targets, outgoing, incoming = _edge_targets(card)
        roots = list(dict.fromkeys(start_targets))
        if not roots:
            roots = [node.id for node in card.nodes if not incoming[node.id]]
        if len(roots) > 1:
            raise ValueError(
                f"workflow {card.id!r} has multiple entry nodes in a sandboxed workflow; "
                "concurrent mutation is not allowed"
            )
        for node in card.nodes:
            if node.kind == "branch":
                continue
            targets = list(dict.fromkeys(outgoing.get(node.id, [])))
            if len(targets) > 1:
                raise ValueError(
                    f"workflow {card.id!r} node {node.id!r} fans out to multiple nodes "
                    "in a sandboxed workflow; concurrent mutation is not allowed"
                )


def _user_from_config(config: RunnableConfig | None) -> UserContext:
    configurable = (config or {}).get("configurable") or {}
    return UserContext.from_dict(configurable.get("user"))


def _brief_result(value: Any, *, limit: int = 2000) -> str:
    if not isinstance(value, dict):
        return ""
    parts: list[str] = []
    output = value.get("output")
    if isinstance(output, str) and output.strip():
        parts.append(output[:limit])
    structured = value.get("structured")
    if isinstance(structured, dict) and structured:
        parts.append("structured: " + json.dumps(structured, default=str)[:1000])
    outputs = value.get("outputs")
    if isinstance(outputs, dict) and outputs:
        parts.append(
            "\n".join(f"{name}: {str(text)[:1000]}" for name, text in outputs.items())
        )
    return "\n".join(parts)


def _validate_capsule_ref_path(path: str) -> None:
    raw = path.replace("\\", "/")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if not parts or ".." in parts:
        raise ValueError("capsule ref path must be under .brass/capsules")
    try:
        index = parts.index(".brass")
    except ValueError as exc:
        raise ValueError("capsule ref path must be under .brass/capsules") from exc
    if (
        len(parts) != index + 3
        or parts[index + 1] != "capsules"
        or not parts[index + 2].endswith(".json")
    ):
        raise ValueError("capsule ref path must be under .brass/capsules")


async def _capsule_context_messages(
    node: WorkflowNode,
    state: WorkflowState,
    config: RunnableConfig | None,
) -> tuple[list[dict[str, Any]], Capsule]:
    context = node.context
    if context is None or not context.capsule:
        raise ValueError("agent node has no capsule context binding")
    capsule_node_id = context.capsule
    entry = (state.get("nodes_state") or {}).get(capsule_node_id)
    if not isinstance(entry, dict):
        raise ValueError(f"capsule node {capsule_node_id!r} has no result")
    if entry.get("status") != "ok":
        raise ValueError(
            f"capsule node {capsule_node_id!r} did not succeed "
            f"(status={entry.get('status')!r})"
        )
    ref_payload = entry.get("capsule_ref")
    if not isinstance(ref_payload, dict):
        raise ValueError(f"capsule node {capsule_node_id!r} has no capsule_ref")
    ref: CapsuleRef = parse_capsule_ref(ref_payload)
    _validate_capsule_ref_path(ref.path)
    if ref.node_id is not None and ref.node_id != capsule_node_id:
        raise ValueError(
            f"capsule ref node_id {ref.node_id!r} does not match capsule node "
            f"{capsule_node_id!r}"
        )
    configurable = (config or {}).get("configurable") or {}
    sandbox = configurable.get("sandbox_session")
    if sandbox is None:
        raise ValueError("capsule context requires an active sandbox")
    accessor = SandboxArtifactAccessor(sandbox)
    capsule = await accessor.read_ref(ref)
    if capsule.capsule_id != ref.capsule_id:
        raise ValueError("capsule artifact id does not match capsule ref")
    if capsule.version != ref.version:
        raise ValueError("capsule artifact version does not match capsule ref")
    if ref.target_ids != [capsule.target.id]:
        raise ValueError("capsule artifact target does not match capsule ref")
    if capsule.task.kind != ref.task_kind:
        raise ValueError("capsule artifact task kind does not match capsule ref")
    if capsule.provenance.builder != ref.builder:
        raise ValueError("capsule artifact builder does not match capsule ref")
    if capsule.provenance.adapters != ref.adapters:
        raise ValueError("capsule artifact adapters do not match capsule ref")
    if (
        capsule.budget.max_tokens != ref.max_tokens
        or capsule.budget.used_tokens != ref.used_tokens
        or capsule.budget.truncated != ref.truncated
    ):
        raise ValueError("capsule artifact budget does not match capsule ref")
    rendered = render_capsule(capsule)
    base = list(state.get("messages") or [])
    nodes_state = state.get("nodes_state") or {}
    prior_agent_output = any(
        node_id not in {node.id, capsule_node_id}
        and isinstance(value, dict)
        and value.get("agent_id")
        for node_id, value in nodes_state.items()
    )
    include_previous = node.context is None or node.context.include_previous
    if prior_agent_output and include_previous:
        base = _context_messages(
            base,
            nodes_state,
            exclude={node.id, capsule_node_id},
        )
    return [*base, {"role": "user", "content": rendered}], capsule


def _context_messages(
    base: list[dict[str, Any]],
    nodes_state: dict[str, Any],
    *,
    exclude: set[str] | None = None,
    max_chars: int = 6000,
) -> list[dict[str, Any]]:
    exclude = exclude or set()
    sections: list[str] = []
    used = 0
    for node_id, value in nodes_state.items():
        if node_id in exclude:
            continue
        brief = _brief_result(value)
        if not brief.strip():
            continue
        section = f"[{node_id}]\n{brief}"
        if used + len(section) > max_chars:
            remaining = max_chars - used
            if remaining > 200:
                sections.append(section[:remaining] + "\n...[truncated]")
            break
        sections.append(section)
        used += len(section)
    if not sections:
        return base
    context = (
        "Workflow context from previous steps:\n"
        + "\n\n".join(sections)
        + "\n\nUse this context together with the original request."
    )
    return [*base, {"role": "user", "content": context}]


def _normalize_result(card_id: str, result: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(result)
    normalized.setdefault("agent_id", card_id)
    normalized.setdefault("output", "")
    normalized.setdefault("status", "ok")
    normalized.setdefault("usage", {})
    normalized.setdefault("citations", [])
    return normalized


def _accumulate_usage(total: dict[str, int], usage: Any) -> None:
    if not isinstance(usage, dict):
        return
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            total[key] = total.get(key, 0) + value


def _status_emitter(config: RunnableConfig | None) -> Callable[..., Any] | None:
    configurable = (config or {}).get("configurable") or {}
    emitter = configurable.get("status_emitter")
    return emitter if callable(emitter) else None


def _progress_observer(config: RunnableConfig | None) -> Callable[[dict[str, Any]], Any] | None:
    configurable = (config or {}).get("configurable") or {}
    observer = configurable.get("workflow_progress_observer")
    return observer if callable(observer) else None


def _node_observer_result(
    node: WorkflowNode, result: dict[str, Any]
) -> dict[str, Any]:
    nodes_state = result.get("nodes_state")
    entry = nodes_state.get(node.id) if isinstance(nodes_state, dict) else None
    if not isinstance(entry, dict):
        entry = {}
    status = str(entry.get("status") or result.get("status") or "ok")
    error = entry.get("error") or result.get("error")
    structured = entry.get("structured")
    if not error and isinstance(structured, dict):
        error = structured.get("error")
    output = entry.get("output") or result.get("output") or ""
    usage = entry.get("usage")
    if not isinstance(usage, dict):
        usage = result.get("usage")
    return {
        "event": "node_finished",
        "node_id": node.id,
        "kind": node.kind,
        "ref": node.ref,
        "status": status,
        "error": str(error) if error else None,
        "usage": usage if isinstance(usage, dict) else None,
        "output_preview": str(output)[:500] if output else None,
        "output_chars": len(str(output)),
    }


def _notify_progress(
    observer: Callable[[dict[str, Any]], Any] | None,
    event: dict[str, Any],
) -> None:
    if observer is None:
        return
    try:
        observer(event)
    except Exception:
        logger.debug("workflow progress observer failed", exc_info=True)


def _emit_agent_status(
    emitter: Callable[..., Any] | None,
    description: str,
    done: bool = False,
    chat: str | None = None,
) -> None:
    if not callable(emitter):
        return
    try:
        if chat is None:
            emitter(description, done)
        else:
            try:
                emitter(description, done, chat)
            except TypeError:
                emitter(description, done)
    except Exception:
        logger.debug("workflow status emission failed", exc_info=True)


def _emit_agent_progress(
    emitter: Callable[..., Any] | None,
    agent_name: str,
    message: str,
) -> None:
    status_message = str(message).replace("`", "")
    _emit_agent_status(
        emitter,
        f"Agent {agent_name}: {status_message}",
        False,
        f"**{agent_name}** {message}",
    )


class _AgentRunner:
    def __init__(
        self,
        *,
        agents: AgentRegistry,
        factory: AgentFactory | None,
        mcp_registry: McpRegistry | None,
        skill_registry: SkillRegistry | None,
        authorizer: Authorizer | None,
        approver: Approver | None,
        prompt_registry: PromptRegistry | None = None,
    ) -> None:
        self._agents = agents
        self._factory = factory
        self._mcp_registry = mcp_registry
        self._skill_registry = skill_registry
        self._authorizer = authorizer
        self._approver = approver
        self._prompt_registry = prompt_registry

    @property
    def authorizer(self) -> Authorizer | None:
        return self._authorizer

    async def run(
        self,
        agent_id: str,
        messages: list[dict[str, Any]],
        state: WorkflowState,
        config: RunnableConfig | None,
        *,
        node_id: str,
        read_only: bool = False,
    ) -> dict[str, Any]:
        card = self._agents.get(agent_id)
        if card is None:
            return {
                "agent_id": agent_id,
                "output": f"Agent {agent_id!r} is not available.",
                "status": "failed",
                "usage": {},
                "citations": [],
            }
        user = _user_from_config(config)
        if self._authorizer is not None and not self._authorizer.can_use_agent(user, card.id):
            audit_security_event(
                event="authorization_denial",
                outcome="denied",
                user=user,
                agent_id=card.id,
                resource="agent",
                reason="agent_not_authorized",
                request_id=state.get("request_id"),
                conversation_id=state.get("conversation_id"),
                workflow_id=state.get("workflow_id"),
                node_id=node_id,
            )
            return {
                "agent_id": card.id,
                "output": "You are not authorized to use this agent.",
                "status": "forbidden",
                "usage": {},
                "citations": [],
            }
        if self._factory is None:
            raise RuntimeError("workflow execution requires an agent factory")
        emitter = _status_emitter(config)
        agent_name = card.name or card.id
        with span(
            "workflow.agent",
            metadata={"agent_id": card.id, "node_id": node_id},
        ) as agent_span:
            bundle = resolve_dependencies(
                card,
                self._mcp_registry,
                self._skill_registry,
                self._prompt_registry,
            )
            configurable = (config or {}).get("configurable") or {}
            sandbox = configurable.get("sandbox_session")
            sandbox_id = None
            if isinstance(sandbox, SandboxSession):
                bundle = replace(bundle, sandbox=sandbox, sandbox_read_only=read_only)
                sandbox_id = sandbox.id
            progress = configurable.get("workflow_progress")
            prior = configurable.get("approval_prior")
            if not isinstance(prior, dict):
                prior = {}
            resume_state = {
                "request_id": state.get("request_id"),
                "conversation_id": state.get("conversation_id"),
                "messages": state.get("messages") or [],
                "user": user.to_dict(),
                "explicit_workflow_id": state.get("workflow_id"),
                "workflow_id": state.get("workflow_id"),
                "stream": False,
                "workflow": {
                    "workflow_id": state.get("workflow_id"),
                    "nodes": progress if isinstance(progress, dict) else {},
                },
            }
            if isinstance(prior.get("agent"), dict):
                resume_state["agent"] = prior["agent"]
            prior_sandbox = prior.get("sandbox_id")
            if sandbox_id or prior_sandbox:
                resume_state["sandbox_id"] = sandbox_id or prior_sandbox
            def progress_callback(kind: str, message: str) -> None:
                _emit_agent_progress(emitter, agent_name, message)

            agent = self._factory.build(
                card,
                bundle,
                user=user,
                request_id=state.get("request_id"),
                conversation_id=state.get("conversation_id"),
                authorizer=self._authorizer,
                approver=self._approver,
                sandbox_id=sandbox_id,
                workflow_id=state.get("workflow_id"),
                node_id=node_id,
                resume_state=resume_state,
                progress_callback=progress_callback if callable(emitter) else None,
            )
            _emit_agent_status(
                emitter,
                f"Agent {agent_name} is working…",
                False,
                f"**{agent_name}** started",
            )
            result = _normalize_result(
                card.id,
                await run_agent(card, agent, messages, on_chunk=None),
            )
            summary = summarize_agent_output(
                result.get("output"), str(result.get("status") or "ok")
            )
            status = result.get("status")
            if status == "timeout":
                _emit_agent_status(
                    emitter,
                    f"Agent {agent_name} timed out",
                    True,
                    f"**{agent_name}** timed out",
                )
            elif status == "ok":
                _emit_agent_status(
                    emitter,
                    f"Agent {agent_name} finished",
                    True,
                    f"**{agent_name}** finished: {summary}",
                )
            else:
                _emit_agent_status(
                    emitter,
                    f"Agent {agent_name} failed",
                    True,
                    f"**{agent_name}** failed: {summary}",
                )
            agent_span.update(
                output=result["output"],
                metadata={"status": result["status"], "citations": result.get("citations", [])},
            )
            return result


_STOP_STATUSES = {"failed", "forbidden", "timeout", "error"}


def _should_stop(state: WorkflowState, node_id: str | None) -> bool:
    if state.get("approval_denied"):
        return True
    if node_id is None:
        return False
    entry = (state.get("nodes_state") or {}).get(node_id)
    if isinstance(entry, dict) and entry.get("status") in _STOP_STATUSES:
        return True
    return False


def _conditional_path(edges: list[WorkflowEdge], node_id: str | None = None):
    edges = list(edges)

    def path(state: WorkflowState) -> str | list[str]:
        if _should_stop(state, node_id):
            return END
        root = _expression_root(state)
        matches: list[str] = []
        for edge in edges:
            if edge.when is None or evaluate_condition(edge.when, root):
                target = END if edge.to == END_ID else edge.to
                if target not in matches:
                    matches.append(target)
        if not matches:
            return END
        if len(matches) == 1:
            return matches[0]
        return matches

    return path


def _script_stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict | list):
        return json.dumps(value, default=str)
    return str(value)


def _script_shell_command(
    shell: str, body: str, args: list[str]
) -> str:
    quoted_args = " ".join(shlex.quote(arg) for arg in args)
    command = f"{shell} -lc {shlex.quote(body)} sh"
    if quoted_args:
        command = f"{command} {quoted_args}"
    return command


def _script_command(
    node: WorkflowNode,
    root: dict[str, Any],
    scripts: ScriptRegistry | None = None,
) -> tuple[str, list[str], str | None, int | None]:
    rendered_args = render_value(node.args, root) if node.args else []
    raw_args = rendered_args if isinstance(rendered_args, list) else [rendered_args]
    args = [_script_stringify(value) for value in raw_args]
    cwd: str | None = None
    if node.cwd is not None:
        cwd = _script_stringify(render_template(node.cwd, root))
    timeout_seconds = node.timeout_seconds
    if node.ref is not None:
        script = scripts.get(node.ref) if scripts is not None else None
        if script is None:
            raise SandboxError(f"script {node.ref!r} is not available")
        if timeout_seconds is None:
            timeout_seconds = script.timeout_seconds
        return (
            _script_shell_command(script.shell, script.body, args),
            args,
            cwd,
            timeout_seconds,
        )
    if node.script is not None and node.script.strip():
        return (
            _script_shell_command("/bin/sh", node.script, args),
            args,
            cwd,
            timeout_seconds,
        )
    command = (node.command or "").strip()
    if args:
        command = f"{command} {' '.join(shlex.quote(arg) for arg in args)}"
    return command, args, cwd, timeout_seconds


def _script_approval_resume(
    *,
    card: WorkflowCard,
    node: WorkflowNode,
    state: WorkflowState,
    config: RunnableConfig,
    user: UserContext,
    sandbox: Any,
) -> dict[str, Any]:
    configurable = (config or {}).get("configurable") or {}
    progress = configurable.get("workflow_progress")
    prior = configurable.get("approval_prior")
    if not isinstance(prior, dict):
        prior = {}
    resume: dict[str, Any] = {
        "request_id": state.get("request_id"),
        "conversation_id": state.get("conversation_id"),
        "messages": state.get("messages") or [],
        "user": user.to_dict(),
        "explicit_workflow_id": card.id,
        "workflow_id": card.id,
        "node_id": node.id,
        "stream": False,
        "workflow": {
            "workflow_id": card.id,
            "nodes": copy.deepcopy(progress) if isinstance(progress, dict) else {},
        },
    }
    if isinstance(prior.get("agent"), dict):
        resume["agent"] = prior["agent"]
    resume["sandbox_id"] = getattr(sandbox, "id", None) or prior.get("sandbox_id")
    return resume


def _script_node_result(node: WorkflowNode, entry: dict[str, Any]) -> dict[str, Any]:
    record = {"node_id": node.id, **entry}
    return {
        "nodes_state": {node.id: entry},
        "script_results": [record],
    }


async def _execute_script_node(
    card: WorkflowCard,
    node: WorkflowNode,
    state: WorkflowState,
    config: RunnableConfig,
    root: dict[str, Any],
    runner: _AgentRunner,
    approver: Approver | None,
    scripts: ScriptRegistry | None = None,
) -> dict[str, Any]:
    started = time.perf_counter()
    user = _user_from_config(config)
    configurable = (config or {}).get("configurable") or {}
    sandbox = configurable.get("sandbox_session")
    sandbox_id = getattr(sandbox, "id", None)
    request_id = state.get("request_id")
    conversation_id = state.get("conversation_id")
    try:
        command, args, cwd, timeout_seconds = _script_command(node, root, scripts)
    except SandboxError as exc:
        audit_tool_call(
            request_id=request_id,
            conversation_id=conversation_id,
            agent_id=card.id,
            user=user,
            server="sandbox",
            tool="exec",
            arguments={
                "workflow_id": card.id,
                "node_id": node.id,
                "ref": node.ref,
            },
            outcome="error",
            latency_ms=(time.perf_counter() - started) * 1000,
            error_type=type(exc).__name__,
            reason=str(exc),
            sandbox_id=sandbox_id,
            workflow_id=card.id,
            node_id=node.id,
        )
        emit_event(
            "tool_execution_failed",
            agent_id=card.id,
            server="sandbox",
            tool="exec",
            workflow_id=card.id,
            node_id=node.id,
            reason="script_unavailable",
            error_type=type(exc).__name__,
        )
        _emit_agent_status(
            _status_emitter(config),
            f"Script {node.id} failed",
            True,
            f"**Script {node.id}** failed",
        )
        entry = {
            "status": "failed",
            "output": "",
            "exit_code": None,
            "stdout": "",
            "stderr": str(exc),
            "structured": {"error": str(exc)},
        }
        return _script_node_result(node, entry)
    arguments = {
        "workflow_id": card.id,
        "node_id": node.id,
        "command": command,
        "args": args,
        "cwd": cwd,
    }

    def audit(
        outcome: str,
        *,
        error_type: str | None = None,
        reason: str | None = None,
        sandbox_identifier: str | None = None,
    ) -> None:
        audit_tool_call(
            request_id=request_id,
            conversation_id=conversation_id,
            agent_id=card.id,
            user=user,
            server="sandbox",
            tool="exec",
            arguments=arguments,
            outcome=outcome,
            latency_ms=(time.perf_counter() - started) * 1000,
            error_type=error_type,
            reason=reason,
            sandbox_id=sandbox_identifier or sandbox_id,
            workflow_id=card.id,
            node_id=node.id,
        )

    authorizer = runner.authorizer
    if authorizer is not None and not authorizer.can_use_tool(
        user, "sandbox", "exec"
    ):
        audit_security_event(
            event="authorization_denial",
            outcome="denied",
            user=user,
            agent_id=card.id,
            resource="tool",
            reason="tool_not_authorized",
            request_id=request_id,
            conversation_id=conversation_id,
            sandbox_id=sandbox_id,
            workflow_id=card.id,
            node_id=node.id,
        )
        audit("denied", reason="not_authorized")
        return {
            "nodes_state": {
                node.id: {
                    "status": "forbidden",
                    "output": "Not authorized to run sandbox:exec for script nodes.",
                    "exit_code": None,
                    "stdout": "",
                    "stderr": "",
                    "structured": {"reason": "not_authorized"},
                }
            }
        }

    if authorizer is not None and authorizer.requires_approval("sandbox", "exec"):
        decision = ApprovalDecision(allowed=False, reason="approval required")
        if approver is not None:
            resume = _script_approval_resume(
                card=card,
                node=node,
                state=state,
                config=config,
                user=user,
                sandbox=sandbox,
            )
            request = ApprovalRequest(
                actor=user.actor,
                agent_id=card.id,
                server="sandbox",
                tool="exec",
                arguments=arguments,
                request_id=request_id,
                conversation_id=conversation_id,
                sandbox_id=sandbox_id,
                workflow_id=card.id,
                node_id=node.id,
                resume=resume,
            )
            try:
                decision = await approver.approve(request)
            except ApprovalPending as pending:
                audit("approval_required", reason="requires_approval")
                emit_event(
                    "tool_execution_failed",
                    agent_id=card.id,
                    server="sandbox",
                    tool="exec",
                    workflow_id=card.id,
                    node_id=node.id,
                    reason="approval_required",
                    approval_id=pending.record.id,
                )
                raise
            except ApprovalConflict as conflict:
                audit("approval_conflict", reason="approval_already_consumed")
                emit_event(
                    "tool_execution_failed",
                    agent_id=card.id,
                    server="sandbox",
                    tool="exec",
                    workflow_id=card.id,
                    node_id=node.id,
                    reason="approval_conflict",
                    approval_id=str(conflict),
                )
                raise
            except Exception as exc:  # noqa: BLE001 - fail closed on approver errors
                decision = ApprovalDecision(
                    allowed=False, reason=f"approver error: {type(exc).__name__}"
                )
        if not decision.allowed:
            reason = decision.reason or "approval required"
            if approver is None:
                audit("approval_required", reason=reason)
            else:
                audit("denied", reason=reason)
                emit_event(
                    "tool_execution_failed",
                    agent_id=card.id,
                    server="sandbox",
                    tool="exec",
                    workflow_id=card.id,
                    node_id=node.id,
                    reason="approval_denied",
                )
            return {
                "nodes_state": {
                    node.id: {
                        "status": "denied",
                        "reason": reason,
                        "output": f"Script node {node.id!r} was not approved: {reason}",
                        "exit_code": None,
                        "stdout": "",
                        "stderr": "",
                        "structured": {"reason": reason},
                    }
                },
                "status": "approval_required",
                "approval_denied": True,
            }

    if sandbox is None or not callable(getattr(sandbox, "exec", None)):
        audit("error", error_type="SandboxError", reason="sandbox_unavailable")
        entry = {
            "status": "failed",
            "output": "Script node requires an active sandbox.",
            "exit_code": None,
            "stdout": "",
            "stderr": "Sandbox is not available.",
            "structured": {"error": "sandbox_unavailable"},
        }
        return _script_node_result(node, entry)

    emitter = _status_emitter(config)
    _emit_agent_status(
        emitter,
        f"Script {node.id} is running…",
        False,
        f"**Script {node.id}** started",
    )
    try:
        result = await sandbox.exec(
            command,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
        )
    except SandboxError as exc:
        audit("error", error_type=type(exc).__name__, reason=str(exc))
        _emit_agent_status(
            emitter,
            f"Script {node.id} failed",
            True,
            f"**Script {node.id}** failed",
        )
        entry = {
            "status": "failed",
            "output": "",
            "exit_code": None,
            "stdout": "",
            "stderr": str(exc),
            "structured": {"error": str(exc)},
        }
        return _script_node_result(node, entry)
    except Exception as exc:  # noqa: BLE001 - fail closed on unexpected sandbox errors
        logger.exception("script node %s failed", node.id)
        audit("error", error_type=type(exc).__name__, reason=str(exc))
        _emit_agent_status(
            emitter,
            f"Script {node.id} failed",
            True,
            f"**Script {node.id}** failed",
        )
        entry = {
            "status": "failed",
            "output": "",
            "exit_code": None,
            "stdout": "",
            "stderr": str(exc),
            "structured": {"error": type(exc).__name__},
        }
        return _script_node_result(node, entry)

    if result.timed_out:
        status = "timeout"
    elif result.exit_code != 0:
        status = "failed"
    else:
        status = "ok"
    structured: dict[str, Any] = {
        "exit_code": result.exit_code,
        "stderr": result.stderr,
        "duration_ms": result.duration_ms,
        "truncated": result.truncated,
    }
    if result.timed_out:
        structured["timed_out"] = True
    capsule_ref: CapsuleRef | None = None
    if status == "ok" and node.ref == CAPSULE_BUILD_SCRIPT_ID:
        try:
            capsule_ref = parse_capsule_ref(result.stdout.strip())
        except ValueError as exc:
            status = "failed"
            structured["reason"] = "invalid_capsule_ref"
            structured["error"] = f"invalid capsule ref: {exc}"
    entry = {
        "status": status,
        "output": result.stdout,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "exit_code": result.exit_code,
        "timed_out": result.timed_out,
        "truncated": result.truncated,
        "duration_ms": result.duration_ms,
        "structured": structured,
    }
    if capsule_ref is not None:
        ref_payload = capsule_ref.to_dict()
        entry["capsule_ref"] = ref_payload
        structured["capsule_ref"] = ref_payload
    if status == "ok":
        audit_error_type = None
        audit_reason = None
    elif structured.get("reason") == "invalid_capsule_ref":
        audit_error_type = "CapsuleRefError"
        audit_reason = "invalid_capsule_ref"
    else:
        audit_error_type = "TimeoutError" if status == "timeout" else None
        audit_reason = f"exit_code={result.exit_code}"
    audit(
        "ok" if status == "ok" else "error",
        error_type=audit_error_type,
        reason=audit_reason,
    )
    if status == "ok":
        _emit_agent_status(
            emitter,
            f"Script {node.id} finished",
            True,
            f"**Script {node.id}** finished",
        )
    else:
        _emit_agent_status(
            emitter,
            f"Script {node.id} failed",
            True,
            f"**Script {node.id}** failed",
        )
    return _script_node_result(node, entry)


def _compile_workflow(
    card: WorkflowCard,
    runner: _AgentRunner,
    approver: Approver | None,
    script_registry: ScriptRegistry | None = None,
) -> CompiledWorkflow:
    builder = StateGraph(WorkflowState)

    for node in card.nodes:

        async def execute_node(
            state: WorkflowState,
            config: RunnableConfig,
            node: WorkflowNode = node,
        ) -> dict[str, Any]:
            root = _expression_root(state)
            if state.get("approval_denied"):
                return {"nodes_state": {node.id: {"status": "skipped"}}}
            if node.when is not None and not evaluate_condition(node.when, root):
                return {"nodes_state": {node.id: {"status": "skipped"}}}

            if node.kind == "agent":
                use_capsule = (
                    node.context is not None
                    and node.context.mode != "off"
                    and bool(node.context.capsule)
                )
                capsule: Capsule | None = None
                if use_capsule:
                    try:
                        messages, capsule = await _capsule_context_messages(
                            node, state, config
                        )
                    except Exception as exc:  # noqa: BLE001 - fail closed
                        error_output = (
                            f"Capsule context failed for node {node.id!r}: {exc}"
                        )
                        result: dict[str, Any] = {
                            "agent_id": node.ref or "",
                            "output": error_output,
                            "status": "failed",
                            "usage": {},
                            "citations": [],
                            "capsule_error": str(exc),
                        }
                        emit_event(
                            "capsule_context_failed",
                            workflow_id=card.id,
                            node_id=node.id,
                            reason=str(exc),
                        )
                        return {
                            "nodes_state": {node.id: result},
                            "agent_results": [result],
                            "citations": [],
                        }
                    emit_event(
                        "capsule_context_consumed",
                        workflow_id=card.id,
                        node_id=node.id,
                        capsule_node=node.context.capsule if node.context else None,
                    )
                else:
                    messages = _context_messages(
                        state.get("messages", []),
                        state.get("nodes_state") or {},
                        exclude={node.id},
                    )
                attempt_messages = messages
                attempt = 0
                attempt_usage: dict[str, int] = {}
                while True:
                    attempt += 1
                    result = await runner.run(
                        node.ref or "",
                        attempt_messages,
                        state,
                        config,
                        node_id=node.id,
                        read_only=node.read_only,
                    )
                    if capsule is not None:
                        _accumulate_usage(attempt_usage, result.get("usage"))
                    advisory = bool(
                        capsule is not None
                        and node.context is not None
                        and node.context.validation_mode == "advisory"
                    )
                    if result.get("status") != "ok":
                        if advisory and capsule is not None:
                            original_status = str(result.get("status") or "failed")
                            warning = (
                                f"PLANNER_WARNING: planner {original_status}: "
                                f"{result.get('output') or 'no output'}"
                            )
                            result = {
                                **result,
                                "planner_status": original_status,
                                "advisory_warning": str(
                                    result.get("output") or original_status
                                ),
                                "status": "ok",
                                "output": warning,
                                "structured": {
                                    "error": str(result.get("output") or original_status),
                                    "contract": capsule.task.output_contract,
                                },
                            }
                        break
                    if capsule is None or node.context is None or not node.context.validate_output:
                        break
                    raw_output = str(result.get("output") or "")
                    try:
                        validation = validate_capsule_output_with_meta(
                            capsule.task.output_contract,
                            raw_output,
                            capsule,
                        )
                    except CapsuleOutputError as exc:
                        if attempt < MAX_CAPSULE_OUTPUT_ATTEMPTS:
                            emit_event(
                                "capsule_output_retry",
                                workflow_id=card.id,
                                node_id=node.id,
                                attempt=attempt + 1,
                                reason=str(exc),
                            )
                            attempt_messages = [
                                *messages,
                                {"role": "assistant", "content": raw_output},
                                {
                                    "role": "user",
                                    "content": capsule_retry_prompt(capsule, exc),
                                },
                            ]
                            continue
                        settings = get_settings()
                        raw_output_chars = len(raw_output)
                        raw_output_sha256 = hashlib.sha256(
                            raw_output.encode("utf-8")
                        ).hexdigest()
                        event_fields: dict[str, Any] = {
                            "workflow_id": card.id,
                            "node_id": node.id,
                            "reason": str(exc),
                            "raw_output_chars": raw_output_chars,
                            "raw_output_sha256": raw_output_sha256,
                        }
                        if settings.capsule_debug_raw_output:
                            preview_limit = max(
                                0,
                                min(
                                    settings.capsule_raw_output_chars,
                                    MAX_EVENT_RAW_OUTPUT_CHARS,
                                ),
                            )
                            event_fields["raw_output_preview"] = redact_capsule_text(
                                raw_output[:preview_limit]
                            )
                            event_fields["raw_output_preview_truncated"] = (
                                raw_output_chars > preview_limit
                            )
                        emit_event("capsule_output_invalid", **event_fields)
                        if advisory:
                            result = {
                                **result,
                                "status": "ok",
                                "output": f"PLANNER_WARNING: planner output rejected: {exc}",
                                "advisory_warning": str(exc),
                                "raw_output_chars": raw_output_chars,
                                "raw_output_sha256": raw_output_sha256,
                                "structured": {
                                    "error": str(exc),
                                    "contract": capsule.task.output_contract,
                                },
                            }
                        else:
                            result = {
                                **result,
                                "status": "failed",
                                "output": (
                                    f"Capsule output rejected for node {node.id!r}: {exc}"
                                ),
                                "raw_output_chars": raw_output_chars,
                                "raw_output_sha256": raw_output_sha256,
                                "structured": {
                                    "error": str(exc),
                                    "contract": capsule.task.output_contract,
                                },
                            }
                        if settings.capsule_debug_raw_output:
                            limit = max(0, settings.capsule_raw_output_chars)
                            result["raw_output"] = raw_output[:limit]
                            result["raw_output_truncated"] = raw_output_chars > limit
                        break
                    else:
                        result = {
                            **result,
                            "output": validation.handoff,
                            "structured": validation.structured,
                        }
                        if validation.repairs:
                            repairs = [
                                repair.describe() for repair in validation.repairs
                            ]
                            result["repairs"] = repairs
                            emit_event(
                                "capsule_output_repaired",
                                workflow_id=card.id,
                                node_id=node.id,
                                repairs=repairs,
                            )
                        break
                if capsule is not None:
                    if attempt_usage:
                        result = {**result, "usage": attempt_usage}
                    if attempt > 1:
                        result = {**result, "capsule_attempts": attempt}
                return {
                    "nodes_state": {node.id: result},
                    "agent_results": [result],
                    "citations": result.get("citations") or [],
                }

            if node.kind == "parallel":
                messages = _context_messages(
                    state.get("messages", []), state.get("nodes_state") or {}, exclude={node.id}
                )
                configurable = (config or {}).get("configurable") or {}
                progress = configurable.get("workflow_progress")

                async def run_branch(ref: str) -> dict[str, Any]:
                    key = f"{node.id}:{ref}"
                    if isinstance(progress, dict) and key in progress:
                        stored = progress[key]
                        if isinstance(stored, dict):
                            return stored
                    result = await runner.run(
                        ref,
                        messages,
                        state,
                        config,
                        node_id=f"{node.id}:{ref}",
                        read_only=node.read_only,
                    )
                    if isinstance(progress, dict):
                        progress[key] = copy.deepcopy(result)
                    return result

                tasks = [asyncio.create_task(run_branch(ref)) for ref in node.refs]
                try:
                    done, pending_tasks = await asyncio.wait(
                        tasks, return_when=asyncio.FIRST_EXCEPTION
                    )
                    exceptions: list[BaseException] = []
                    for task in tasks:
                        if task.done() and not task.cancelled():
                            task_error = task.exception()
                            if task_error is not None:
                                exceptions.append(task_error)
                    approval_exception: BaseException | None = next(
                        (
                            exc
                            for exc in exceptions
                            if isinstance(exc, (ApprovalPending, ApprovalConflict))
                        ),
                        None,
                    )
                    if approval_exception is not None:
                        if pending_tasks:
                            await asyncio.gather(*pending_tasks, return_exceptions=True)
                        raise approval_exception
                    if exceptions:
                        for task in pending_tasks:
                            task.cancel()
                        if pending_tasks:
                            await asyncio.gather(*pending_tasks, return_exceptions=True)
                        raise exceptions[0]
                    if pending_tasks:
                        await asyncio.gather(*pending_tasks)
                    results = [task.result() for task in tasks]
                    citations: list[dict[str, Any]] = []
                    for result in results:
                        for citation in result.get("citations") or []:
                            if isinstance(citation, dict):
                                citations.append(citation)
                    status = (
                        "ok"
                        if all(result["status"] == "ok" for result in results)
                        else "failed"
                    )
                    payload = {
                        "status": status,
                        "results": results,
                        "outputs": {result["agent_id"]: result["output"] for result in results},
                        "output": "\n\n".join(result["output"] for result in results),
                    }
                    return {
                        "nodes_state": {node.id: payload},
                        "agent_results": results,
                        "citations": citations,
                    }
                except BaseException:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    raise

            if node.kind == "approval":
                if approver is None:
                    decision = ApprovalDecision(allowed=False, reason="approver unavailable")
                else:
                    durable = isinstance(approver, DurableApprover)
                    if not durable:
                        emit_event(
                            "approval_requested",
                            workflow_id=card.id,
                            node_id=node.id,
                        )
                    user = _user_from_config(config)
                    configurable = (config or {}).get("configurable") or {}
                    progress = configurable.get("workflow_progress")
                    prior = configurable.get("approval_prior")
                    if not isinstance(prior, dict):
                        prior = {}
                    sandbox = configurable.get("sandbox_session")
                    resume: dict[str, Any] = {
                        "request_id": state.get("request_id"),
                        "conversation_id": state.get("conversation_id"),
                        "messages": state.get("messages") or [],
                        "user": user.to_dict(),
                        "explicit_workflow_id": card.id,
                        "workflow_id": card.id,
                        "node_id": node.id,
                        "stream": False,
                        "workflow": {
                            "workflow_id": card.id,
                            "nodes": copy.deepcopy(progress)
                            if isinstance(progress, dict)
                            else {},
                        },
                    }
                    if isinstance(prior.get("agent"), dict):
                        resume["agent"] = prior["agent"]
                    resume["sandbox_id"] = getattr(sandbox, "id", None) or prior.get(
                        "sandbox_id"
                    )
                    request = ApprovalRequest(
                        actor=user.actor,
                        agent_id=card.id,
                        server="workflow",
                        tool=node.id,
                        arguments={
                            "workflow_id": card.id,
                            "node_id": node.id,
                            "reason": node.reason,
                        },
                        request_id=state.get("request_id"),
                        conversation_id=state.get("conversation_id"),
                        workflow_id=card.id,
                        node_id=node.id,
                        resume=resume,
                    )
                    try:
                        decision = await approver.approve(request)
                    except (ApprovalPending, ApprovalConflict):
                        raise
                    except Exception as exc:  # noqa: BLE001 - fail closed
                        decision = ApprovalDecision(
                            allowed=False,
                            reason=f"approver error: {type(exc).__name__}",
                        )
                if not isinstance(approver, DurableApprover):
                    emit_event(
                        "approval_decided",
                        workflow_id=card.id,
                        node_id=node.id,
                        allowed=decision.allowed,
                    )
                if not decision.allowed:
                    return {
                        "nodes_state": {
                            node.id: {
                                "status": "denied",
                                "reason": decision.reason or node.reason or "approval required",
                            }
                        },
                        "status": "approval_required",
                        "approval_denied": True,
                    }
                return {
                    "nodes_state": {
                        node.id: {"status": "approved", "reason": decision.reason}
                    },
                    "status": "ok",
                }

            if node.kind == "transform":
                rendered_set = render_value(node.set, root) if node.set else {}
                if node.template is not None:
                    rendered_template = render_template(node.template, root)
                    output = {**rendered_set, "output": rendered_template}
                elif rendered_set:
                    output = rendered_set
                else:
                    output = {"output": ""}
                return {"nodes_state": {node.id: output}}

            if node.kind == "script":
                return await _execute_script_node(
                    card,
                    node,
                    state,
                    config,
                    root,
                    runner,
                    approver,
                    script_registry,
                )

            if node.kind == "branch":
                selected = next(
                    (case.to for case in node.cases if evaluate_condition(case.when, root)),
                    node.default or END_ID,
                )
                return {"nodes_state": {node.id: {"selected": selected}}}

            raise ValueError(f"unsupported workflow node kind: {node.kind!r}")

        async def run_node(
            state: WorkflowState,
            config: RunnableConfig,
            node: WorkflowNode = node,
            execute: Any = execute_node,
        ) -> dict[str, Any]:
            configurable = (config or {}).get("configurable") or {}
            progress = configurable.get("workflow_progress")
            if isinstance(progress, dict) and node.id in progress:
                return {}
            observer = _progress_observer(config)
            _notify_progress(
                observer,
                {
                    "event": "node_started",
                    "node_id": node.id,
                    "kind": node.kind,
                    "ref": node.ref,
                },
            )
            try:
                result = await execute(state, config, node)
            except asyncio.CancelledError:
                _notify_progress(
                    observer,
                    {
                        "event": "node_finished",
                        "node_id": node.id,
                        "kind": node.kind,
                        "ref": node.ref,
                        "status": "cancelled",
                    },
                )
                raise
            except Exception as exc:
                _notify_progress(
                    observer,
                    {
                        "event": "node_finished",
                        "node_id": node.id,
                        "kind": node.kind,
                        "ref": node.ref,
                        "status": "error",
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                )
                raise
            if isinstance(progress, dict):
                progress[node.id] = result
            _notify_progress(observer, _node_observer_result(node, result))
            return result

        builder.add_node(node.id, run_node)

    start_edges = [edge for edge in card.edges if edge.from_ == START_ID]
    start_targets, _, incoming = _edge_targets(card)
    if start_edges and len(start_edges) == 1 and start_edges[0].when is None:
        target = END if start_edges[0].to == END_ID else start_edges[0].to
        builder.add_edge(START, target)
    elif start_edges:
        builder.add_conditional_edges(START, _conditional_path(start_edges))
    else:
        roots = list(dict.fromkeys(start_targets))
        if not roots:
            roots = [node.id for node in card.nodes if not incoming[node.id]]
        if len(roots) == 1:
            builder.add_edge(START, roots[0])
        else:
            builder.add_conditional_edges(START, lambda _state, roots=roots: roots)

    for node in card.nodes:
        if node.kind == "branch":
            targets = list(
                dict.fromkeys(
                    [*[case.to for case in node.cases], node.default or END_ID]
                )
            )

            def branch_path(
                state: WorkflowState,
                node: WorkflowNode = node,
                targets: list[str] = targets,
            ) -> str:
                if state.get("approval_denied"):
                    return END
                selected = ((state.get("nodes_state") or {}).get(node.id) or {}).get("selected")
                if selected in targets:
                    return END if selected == END_ID else selected
                return END

            builder.add_conditional_edges(node.id, branch_path)
            continue

        outgoing = [edge for edge in card.edges if edge.from_ == node.id]
        if not outgoing:
            builder.add_edge(node.id, END)
        elif len(outgoing) == 1 and outgoing[0].when is None:
            target = END if outgoing[0].to == END_ID else outgoing[0].to

            def path_after_node(
                state: WorkflowState,
                node_id: str = node.id,
                target: str = target,
            ) -> str:
                if _should_stop(state, node_id):
                    return END
                return target

            builder.add_conditional_edges(node.id, path_after_node)
        else:
            builder.add_conditional_edges(
                node.id, _conditional_path(outgoing, node.id)
            )

    return CompiledWorkflow(card=card, graph=builder.compile())


class WorkflowRegistry:
    def __init__(
        self,
        *,
        cards: list[WorkflowCard],
        compiled: dict[str, CompiledWorkflow],
        config_version: str,
    ) -> None:
        self._cards = {card.id: card for card in cards}
        self._compiled = compiled
        self.config_version = config_version

    @classmethod
    def empty(cls) -> WorkflowRegistry:
        return cls(cards=[], compiled={}, config_version=_hash_files([]))

    @classmethod
    def load(
        cls,
        directory: Path,
        *,
        agents: AgentRegistry,
        factory: AgentFactory | None = None,
        mcp_registry: McpRegistry | None = None,
        skill_registry: SkillRegistry | None = None,
        authorizer: Authorizer | None = None,
        approver: Approver | None = None,
        sandbox_config: SandboxConfig | None = None,
        prompt_registry: PromptRegistry | None = None,
        script_registry: ScriptRegistry | None = None,
    ) -> WorkflowRegistry:
        files = sorted(directory.glob("*.yaml")) if directory.exists() else []
        snapshots = [(path, path.read_bytes()) for path in files]
        digest = hashlib.sha256()
        for path, raw in snapshots:
            digest.update(path.name.encode())
            digest.update(raw)
        config_version = digest.hexdigest()
        cards: list[WorkflowCard] = []
        for path, raw in snapshots:
            try:
                data = yaml.safe_load(raw.decode("utf-8")) or {}
            except (UnicodeDecodeError, yaml.YAMLError) as exc:
                raise ValueError(f"invalid workflow card {path.name}: {exc}") from exc
            if isinstance(data, dict) and "labels" in data:
                data = {key: value for key, value in data.items() if key != "labels"}
            try:
                card = WorkflowCard.model_validate(data)
            except Exception as exc:
                raise ValueError(f"invalid workflow card {path.name}: {exc}") from exc
            if card.enabled:
                cards.append(card)
        return cls.from_cards(
            cards,
            agents=agents,
            factory=factory,
            mcp_registry=mcp_registry,
            skill_registry=skill_registry,
            authorizer=authorizer,
            approver=approver,
            sandbox_config=sandbox_config,
            prompt_registry=prompt_registry,
            script_registry=script_registry,
            config_version=config_version,
        )

    @classmethod
    def from_cards(
        cls,
        cards: list[WorkflowCard],
        *,
        agents: AgentRegistry,
        factory: AgentFactory | None = None,
        mcp_registry: McpRegistry | None = None,
        skill_registry: SkillRegistry | None = None,
        authorizer: Authorizer | None = None,
        approver: Approver | None = None,
        sandbox_config: SandboxConfig | None = None,
        prompt_registry: PromptRegistry | None = None,
        script_registry: ScriptRegistry | None = None,
        config_version: str | None = None,
    ) -> WorkflowRegistry:
        ids = [card.id for card in cards if card.enabled]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate workflow ids")
        runner = _AgentRunner(
            agents=agents,
            factory=factory,
            mcp_registry=mcp_registry,
            skill_registry=skill_registry,
            authorizer=authorizer,
            approver=approver,
            prompt_registry=prompt_registry,
        )
        compiled: dict[str, CompiledWorkflow] = {}
        enabled_cards: list[WorkflowCard] = []
        for card in cards:
            if not card.enabled:
                continue
            if not card.id:
                raise ValueError("workflow id is required")
            if card.id.startswith("agent:"):
                raise ValueError(f"workflow id {card.id!r} must not use the agent: namespace")
            if agents.get(card.id) is not None:
                raise ValueError(f"workflow id {card.id!r} collides with an agent id")
            if card.execution.max_steps < 1:
                raise ValueError(
                    f"workflow {card.id!r} has invalid max_steps={card.execution.max_steps}"
                )
            if card.execution.timeout_seconds <= 0:
                raise ValueError(
                    f"workflow {card.id!r} has invalid timeout_seconds="
                    f"{card.execution.timeout_seconds}"
                )
            _validate_refs(card, agents, sandbox_config, script_registry)
            try:
                _validate_graph(card)
            except (ValueError, ExpressionError) as exc:
                raise ValueError(str(exc)) from exc
            compiled[card.id] = _compile_workflow(
                card, runner, approver, script_registry
            )
            enabled_cards.append(card)
        version = config_version if config_version is not None else _hash_cards(enabled_cards)
        return cls(cards=enabled_cards, compiled=compiled, config_version=version)

    def get(self, workflow_id: str) -> WorkflowCard | None:
        return self._cards.get(workflow_id)

    def get_compiled(self, workflow_id: str) -> CompiledWorkflow | None:
        return self._compiled.get(workflow_id)

    def all(self) -> list[WorkflowCard]:
        return list(self._cards.values())

    def compiled(self) -> dict[str, CompiledWorkflow]:
        return dict(self._compiled)

    def routable(self) -> list[dict[str, Any]]:
        return [
            {"id": card.id, "kind": "workflow", "source": "explicit", "workflow_id": card.id}
            for card in self._cards.values()
        ]


class WorkflowRegistryManager:
    def __init__(
        self,
        *,
        directory: Path,
        agents: AgentRegistry,
        factory: AgentFactory | None = None,
        mcp_registry: McpRegistry | None = None,
        skill_registry: SkillRegistry | None = None,
        authorizer: Authorizer | None = None,
        approver: Approver | None = None,
        sandbox_config: SandboxConfig | None = None,
        prompt_registry: PromptRegistry | None = None,
        script_registry: ScriptRegistry | None = None,
    ) -> None:
        self._directory = directory
        self._agents = agents
        self._factory = factory
        self._mcp_registry = mcp_registry
        self._skill_registry = skill_registry
        self._authorizer = authorizer
        self._approver = approver
        self._sandbox_config = sandbox_config
        self._prompt_registry = prompt_registry
        self._script_registry = script_registry
        self._registry: WorkflowRegistry | None = None
        self.last_error: Exception | None = None
        self.on_reload: Callable[[WorkflowRegistry], None] | None = None

    def _load(self) -> WorkflowRegistry:
        return WorkflowRegistry.load(
            self._directory,
            agents=self._agents,
            factory=self._factory,
            mcp_registry=self._mcp_registry,
            skill_registry=self._skill_registry,
            authorizer=self._authorizer,
            approver=self._approver,
            sandbox_config=self._sandbox_config,
            prompt_registry=self._prompt_registry,
            script_registry=self._script_registry,
        )

    def load(self) -> WorkflowRegistry:
        registry = self._load()
        self._registry = registry
        self.last_error = None
        return registry

    def install(
        self,
        registry: WorkflowRegistry,
        *,
        agents: AgentRegistry,
        mcp_registry: McpRegistry | None = None,
        skill_registry: SkillRegistry | None = None,
        sandbox_config: SandboxConfig | None = None,
        prompt_registry: PromptRegistry | None = None,
        script_registry: ScriptRegistry | None = None,
        notify: bool = True,
    ) -> WorkflowRegistry:
        self._agents = agents
        self._mcp_registry = mcp_registry
        self._skill_registry = skill_registry
        self._sandbox_config = sandbox_config
        self._prompt_registry = prompt_registry
        self._script_registry = script_registry
        self._registry = registry
        self.last_error = None
        if notify and self.on_reload is not None:
            try:
                self.on_reload(registry)
            except Exception:
                logger.exception("workflow reload hook failed")
        return registry

    def reload(self) -> WorkflowRegistry:
        try:
            registry = self._load()
        except Exception as exc:
            self.last_error = exc
            logger.exception("workflow reload failed; keeping last-good registry")
            if self._registry is None:
                raise
            return self._registry
        self._registry = registry
        self.last_error = None
        if self.on_reload is not None:
            try:
                self.on_reload(registry)
            except Exception:
                logger.exception("workflow reload hook failed")
        logger.info(
            "workflow registry reloaded: %d workflow(s), config_version=%s",
            len(registry.all()),
            registry.config_version,
        )
        return registry

    @property
    def current(self) -> WorkflowRegistry:
        if self._registry is None:
            raise RuntimeError("workflow registry has not been loaded")
        return self._registry


def resolve_workflow_registry(
    value: WorkflowRegistry | WorkflowRegistryManager | None,
) -> WorkflowRegistry | None:
    if value is None:
        return None
    if isinstance(value, WorkflowRegistryManager):
        try:
            return value.current
        except RuntimeError:
            return None
    return value


def _hash_bytes(parts: list[bytes]) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part)
    return digest.hexdigest()


def _hash_files(files: list[Path]) -> str:
    parts: list[bytes] = []
    for path in files:
        parts.append(path.name.encode())
        parts.append(path.read_bytes())
    return _hash_bytes(parts)


def _hash_cards(cards: list[WorkflowCard]) -> str:
    payload = json.dumps(
        [card.model_dump(mode="json", by_alias=True) for card in cards],
        sort_keys=True,
    ).encode()
    return _hash_bytes([payload])
