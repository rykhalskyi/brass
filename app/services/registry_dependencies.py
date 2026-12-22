"""Dependency inspection and safe workflow teardown planning."""

from __future__ import annotations

import copy
import hashlib
import json
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ..agents.registry import AgentCard
from ..orchestration.workflows import WorkflowCard, workflow_agent_ids, workflow_script_ids
from ..persistence.registry import RegistryKind, RegistryRecord
from .registry_validation import record_spec_payload

NodeKey = tuple[RegistryKind, str]

CASCADE_KINDS = frozenset(
    {
        RegistryKind.WORKFLOW,
        RegistryKind.AGENT,
        RegistryKind.SCRIPT,
        RegistryKind.PROMPT,
    }
)
PROTECTED_KINDS = frozenset(
    {
        RegistryKind.MCP,
        RegistryKind.SKILL,
        RegistryKind.SANDBOX_PROFILE,
        RegistryKind.MODEL_ALIAS,
        RegistryKind.SECURITY_POLICY,
        RegistryKind.ROUTING_SETTINGS,
        RegistryKind.SANDBOX_SETTINGS,
    }
)


class DependencyTargetNotFound(LookupError):
    pass


class DependencyPlanError(ValueError):
    pass


@dataclass
class DependencyGraph:
    records: dict[NodeKey, RegistryRecord]
    references: dict[NodeKey, list[NodeKey]]
    referenced_by: dict[NodeKey, list[NodeKey]]
    missing: list[dict[str, Any]]
    external: list[dict[str, Any]]


def _key(kind: RegistryKind, record_id: str) -> NodeKey:
    return (kind, record_id)


def _key_dict(key: NodeKey, records: dict[NodeKey, RegistryRecord] | None = None) -> dict[str, Any]:
    kind, record_id = key
    payload: dict[str, Any] = {"kind": kind.value, "id": record_id}
    if records is not None and key in records:
        payload["enabled"] = records[key].enabled
    return payload


def _sorted_keys(keys: Sequence[NodeKey] | set[NodeKey]) -> list[NodeKey]:
    return sorted(keys, key=lambda item: (item[0].value, item[1]))


def _record_label(key: NodeKey, record: RegistryRecord) -> dict[str, Any]:
    return {
        "kind": key[0].value,
        "id": key[1],
        "enabled": record.enabled,
        "version": record.version,
    }


def _add_ref(
    references: dict[NodeKey, list[NodeKey]],
    records: dict[NodeKey, RegistryRecord],
    missing: list[dict[str, Any]],
    source: NodeKey,
    target_kind: RegistryKind,
    target_id: str | None,
) -> None:
    if not target_id:
        return
    target = _key(target_kind, target_id)
    if target not in records:
        missing.append(
            {
                "kind": target_kind.value,
                "id": target_id,
                "from": _key_dict(source),
            }
        )
        return
    if target not in references.setdefault(source, []):
        references[source].append(target)


def _agent_mcp_refs(card: AgentCard) -> set[str]:
    refs = set(card.resources.mcp)
    for pattern in card.resources.tools or []:
        server = pattern.split(":", 1)[0]
        if any(char in server for char in "*?["):
            continue
        if server in {"sandbox", "brass"}:
            continue
        refs.add(server)
    return refs


def build_dependency_graph(records: Sequence[RegistryRecord]) -> DependencyGraph:
    by_key: dict[NodeKey, RegistryRecord] = {
        _key(record.kind, record.id): record for record in records
    }
    references: dict[NodeKey, list[NodeKey]] = {}
    missing: list[dict[str, Any]] = []
    external: list[dict[str, Any]] = []

    prompt_ids = {
        key[1] for key in by_key if key[0] is RegistryKind.PROMPT
    }
    agents_by_id: dict[str, AgentCard] = {}
    agent_cards: list[AgentCard] = []
    for key, record in by_key.items():
        if key[0] is not RegistryKind.AGENT:
            continue
        try:
            parsed_agent = AgentCard.model_validate(record_spec_payload(record))
        except Exception:
            continue
        agents_by_id[parsed_agent.id] = parsed_agent
        agent_cards.append(parsed_agent)

    for key, record in by_key.items():
        if record.kind is RegistryKind.AGENT:
            card = agents_by_id.get(record.id)
            if card is None:
                continue
            for mcp_id in sorted(_agent_mcp_refs(card)):
                _add_ref(
                    references,
                    by_key,
                    missing,
                    key,
                    RegistryKind.MCP,
                    mcp_id,
                )
            for skill_id in card.resources.skills:
                _add_ref(
                    references,
                    by_key,
                    missing,
                    key,
                    RegistryKind.SKILL,
                    skill_id,
                )
            if card.resources.sandbox:
                _add_ref(
                    references,
                    by_key,
                    missing,
                    key,
                    RegistryKind.SANDBOX_PROFILE,
                    card.resources.sandbox,
                )
            prompt_candidates = [card.id]
            if card.prompt.name and card.prompt.name not in prompt_candidates:
                prompt_candidates.append(card.prompt.name)
            matched_prompt = False
            for candidate in prompt_candidates:
                if candidate in prompt_ids:
                    _add_ref(
                        references,
                        by_key,
                        missing,
                        key,
                        RegistryKind.PROMPT,
                        candidate,
                    )
                    matched_prompt = True
            if card.prompt.provider == "langfuse" and not matched_prompt:
                external.append(
                    {
                        "kind": "prompt",
                        "id": card.prompt.name or card.id,
                        "provider": card.prompt.provider,
                        "from": _key_dict(key),
                    }
                )
            elif card.prompt.provider != "langfuse" and not matched_prompt:
                missing.append(
                    {
                        "kind": "prompt",
                        "id": card.prompt.name or card.id,
                        "from": _key_dict(key),
                    }
                )
        elif record.kind is RegistryKind.WORKFLOW:
            try:
                workflow_card = WorkflowCard.model_validate(record_spec_payload(record))
            except Exception:
                continue
            for agent_id in sorted(workflow_agent_ids(workflow_card)):
                _add_ref(
                    references,
                    by_key,
                    missing,
                    key,
                    RegistryKind.AGENT,
                    agent_id,
                )
            for script_id in sorted(workflow_script_ids(workflow_card)):
                _add_ref(
                    references,
                    by_key,
                    missing,
                    key,
                    RegistryKind.SCRIPT,
                    script_id,
                )
            profile = workflow_card.sandbox
            if profile is None:
                for node in workflow_card.nodes:
                    refs = (
                        [node.ref]
                        if node.kind == "agent" and node.ref
                        else (node.refs if node.kind == "parallel" else [])
                    )
                    for agent_id in refs:
                        agent = agents_by_id.get(agent_id)
                        if agent is not None and agent.resources.sandbox:
                            profile = agent.resources.sandbox
                            break
                    if profile:
                        break
            if profile:
                _add_ref(
                    references,
                    by_key,
                    missing,
                    key,
                    RegistryKind.SANDBOX_PROFILE,
                    profile,
                )

    referenced_by: dict[NodeKey, list[NodeKey]] = {}
    for source, targets in references.items():
        for target in targets:
            referenced_by.setdefault(target, []).append(source)
    for source in references:
        references[source] = _sorted_keys(references[source])
    for target in referenced_by:
        referenced_by[target] = _sorted_keys(referenced_by[target])

    # Deduplicate missing/external while keeping deterministic order.
    def _ref_sort_key(item: dict[str, Any]) -> tuple[str, str, str]:
        return (
            str(item.get("kind", "")),
            str(item.get("id", "")),
            json.dumps(item.get("from", {}), sort_keys=True),
        )

    missing = sorted(
        {json.dumps(item, sort_keys=True): item for item in missing}.values(),
        key=_ref_sort_key,
    )
    external = sorted(
        {json.dumps(item, sort_keys=True): item for item in external}.values(),
        key=_ref_sort_key,
    )
    return DependencyGraph(
        records=by_key,
        references=references,
        referenced_by=referenced_by,
        missing=missing,
        external=external,
    )


def _reachable_keys(graph: DependencyGraph, start: NodeKey) -> set[NodeKey]:
    reachable: set[NodeKey] = {start}
    queue: deque[NodeKey] = deque([start])
    while queue:
        current = queue.popleft()
        for child in graph.references.get(current, []):
            if child not in reachable:
                reachable.add(child)
                queue.append(child)
    return reachable


def dependency_view(graph: DependencyGraph, workflow_id: str) -> dict[str, Any]:
    target = _key(RegistryKind.WORKFLOW, workflow_id)
    if target not in graph.records:
        raise DependencyTargetNotFound(workflow_id)
    reachable = _reachable_keys(graph, target)
    nodes: list[dict[str, Any]] = []
    for key in _sorted_keys(reachable):
        record = graph.records.get(key)
        if record is None:
            continue
        nodes.append(
            {
                **_record_label(key, record),
                "references": [
                    _key_dict(child, graph.records)
                    for child in graph.references.get(key, [])
                ],
                "referenced_by": [
                    _key_dict(parent, graph.records)
                    for parent in graph.referenced_by.get(key, [])
                ],
            }
        )
    reachable_keys = {key for key in reachable if key in graph.records}
    missing = [
        item
        for item in graph.missing
        if _key(RegistryKind(item["from"]["kind"]), item["from"]["id"]) in reachable_keys
    ]
    external = [
        item
        for item in graph.external
        if _key(RegistryKind(item["from"]["kind"]), item["from"]["id"]) in reachable_keys
    ]
    return {
        "workflow_id": workflow_id,
        "nodes": nodes,
        "missing": missing,
        "external": external,
    }


def _canonical_digest(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_teardown_plan(
    graph: DependencyGraph,
    workflow_id: str,
    mode: str,
) -> dict[str, Any]:
    if mode not in {"disable", "delete"}:
        raise DependencyPlanError("mode must be 'disable' or 'delete'")
    target = _key(RegistryKind.WORKFLOW, workflow_id)
    target_record = graph.records.get(target)
    if target_record is None:
        raise DependencyTargetNotFound(workflow_id)

    reachable = _reachable_keys(graph, target)
    removable: set[NodeKey] = {target}
    changed = True
    while changed:
        changed = False
        for parent in list(removable):
            for child in graph.references.get(parent, []):
                if child in removable or child not in graph.records:
                    continue
                if child[0] not in CASCADE_KINDS:
                    continue
                referrers = graph.referenced_by.get(child, [])
                if all(referrer in removable for referrer in referrers):
                    removable.add(child)
                    changed = True

    protected_keys = sorted(
        [
            key
            for key in reachable
            if key in graph.records and key[0] in PROTECTED_KINDS
        ],
        key=lambda item: (item[0].value, item[1]),
    )
    exclusive_keys = sorted(
        [key for key in removable if key != target],
        key=lambda item: (item[0].value, item[1]),
    )
    shared_keys = sorted(
        [
            key
            for key in reachable
            if key in graph.records
            and key != target
            and key not in removable
            and key[0] not in PROTECTED_KINDS
        ],
        key=lambda item: (item[0].value, item[1]),
    )

    def _entries(keys: list[NodeKey]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for key in keys:
            record = graph.records[key]
            result.append(
                {
                    "kind": key[0].value,
                    "id": key[1],
                    "enabled": record.enabled,
                    "version": record.version,
                    "referenced_by": [
                        _key_dict(parent, graph.records)
                        for parent in graph.referenced_by.get(key, [])
                    ],
                }
            )
        return result

    exclusive_entries: list[dict[str, Any]] = []
    for key in exclusive_keys:
        record = graph.records[key]
        action = "delete" if mode == "delete" else (
            "disable" if record.enabled else "noop"
        )
        exclusive_entries.append(
            {
                "kind": key[0].value,
                "id": key[1],
                "enabled": record.enabled,
                "version": record.version,
                "action": action,
                "referenced_by": [
                    _key_dict(parent, graph.records)
                    for parent in graph.referenced_by.get(key, [])
                ],
            }
        )

    target_action = "delete" if mode == "delete" else (
        "disable" if target_record.enabled else "noop"
    )
    actions: list[dict[str, Any]] = [
        {
            "kind": "workflow",
            "id": workflow_id,
            "action": target_action,
            "enabled": target_record.enabled,
            "version": target_record.version,
        }
    ]
    for entry in exclusive_entries:
        if entry["action"] != "noop":
            actions.append(
                {
                    "kind": entry["kind"],
                    "id": entry["id"],
                    "action": entry["action"],
                    "enabled": entry["enabled"],
                    "version": entry["version"],
                }
            )

    reachable_keys = {key for key in reachable if key in graph.records}
    missing = [
        item
        for item in graph.missing
        if _key(RegistryKind(item["from"]["kind"]), item["from"]["id"]) in reachable_keys
    ]
    external = [
        item
        for item in graph.external
        if _key(RegistryKind(item["from"]["kind"]), item["from"]["id"]) in reachable_keys
    ]

    plan: dict[str, Any] = {
        "workflow_id": workflow_id,
        "mode": mode,
        "target": {
            "kind": "workflow",
            "id": workflow_id,
            "enabled": target_record.enabled,
            "version": target_record.version,
        },
        "exclusive": exclusive_entries,
        "shared": _entries(shared_keys),
        "protected": _entries(protected_keys),
        "missing": missing,
        "external": external,
        "actions": actions,
    }
    plan["plan_digest"] = _canonical_digest(plan)
    return plan


def plan_changes(plan: dict[str, Any]) -> list[tuple[RegistryKind, str, str]]:
    return [
        (RegistryKind(action["kind"]), str(action["id"]), str(action["action"]))
        for action in plan.get("actions", [])
        if action.get("action") != "noop"
    ]


def deepcopy_records(records: Sequence[RegistryRecord]) -> list[RegistryRecord]:
    return [copy.deepcopy(record) for record in records]
