from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from app.agents.registry import AgentCard, AgentRegistry
from app.capsules import (
    BuildRequest,
    CapsuleOutputError,
    PascalAdapter,
    build_capsule,
    validate_capsule_output,
)
from app.orchestration.workflows import WorkflowCard, WorkflowRegistry
from app.registries.script_registry import ScriptRegistry
from app.services.sandbox import SandboxConfig

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "capsules"
SAMPLES = ROOT / "samples" / "bug_fix_local"


def _fixture(name: str) -> tuple[Path, dict[str, Any]]:
    path = FIXTURES / name
    expected = json.loads((path / "expected.json").read_text())
    return path, expected


def _capsule_for_fixture(name: str) -> tuple[Any, dict[str, Any]]:
    repo, expected = _fixture(name)
    capsule = build_capsule(
        BuildRequest(
            repo_root=repo,
            task_kind="investigate_bug",
            question="Why does an empty username succeed?",
            problem_text=expected["problem"],
            hints=expected["hints"],
            output_contract="root_cause_v1",
            explicit_target=expected["explicit_target"],
            max_tokens=2000,
            constraints=["do not modify public interfaces"],
            node_id="bug_context",
        )
    )
    return capsule, expected


def _valid_planner_payload(expected: dict[str, Any], **changes: Any) -> dict[str, Any]:
    payload = {
        "root_cause": expected["expected_root_cause"],
        "evidence_ids": ["E1"],
        "proposed_edits": [dict(expected["planner_edit"])],
        "constraints": ["do not modify public interfaces"],
    }
    payload.update(changes)
    return payload


def test_python_seeded_bug_capsule_and_valid_planner_contract():
    capsule, expected = _capsule_for_fixture("python_seeded_bug")
    assert capsule.target.id == expected["expected_target_id"]
    assert capsule.target.file == expected["expected_file"]
    assert capsule.evidence[0].kind == expected["expected_evidence_kind"]
    assert expected["expected_contract"] in capsule.contracts
    assert any(test["id"] == expected["expected_test"] for test in capsule.tests)
    assert any(
        relation["relation"] == "calls"
        and relation["target"] == "py:app/users.py#UserService._check_length"
        for relation in capsule.relations
    )

    payload = _valid_planner_payload(expected)
    structured, handoff = validate_capsule_output(
        "root_cause_v1", json.dumps(payload), capsule
    )
    assert structured["contract"] == "root_cause_v1"
    assert structured["root_cause"] == expected["expected_root_cause"]
    assert structured["evidence_ids"] == ["E1"]
    assert structured["proposed_edits"][0]["file"] == "app/users.py"
    assert structured["proposed_edits"][0]["lines"] == "4-5"
    assert handoff.startswith("PLAN_READY\n")
    assert "EVIDENCE: E1" in handoff
    assert "STEP 1" in handoff
    assert "FILE: /workspace/repo/app/users.py" in handoff
    assert "LINES: 4-5" in handoff
    assert "FIND_START\n        if not username:\n            return True\nFIND_END" in handoff
    assert (
        "REPLACE_START\n        if not username:\n            return False\nREPLACE_END"
        in handoff
    )
    assert "CONSTRAINTS: do not modify public interfaces" in handoff
    assert len(handoff) <= 1900


def test_pascal_seeded_bug_fixture_adapter_end_to_end():
    if not PascalAdapter().available():
        pytest.skip("tree-sitter Pascal grammar is not installed")
    capsule, expected = _capsule_for_fixture("pascal_seeded_bug")
    assert capsule.target.id == expected["expected_target_id"]
    assert capsule.target.file == expected["expected_file"]
    assert capsule.target.language == "pascal"
    assert capsule.target.kind == "method"
    assert capsule.target.confidence == "syntactic"
    assert capsule.evidence[0].kind == expected["expected_evidence_kind"]
    assert any(
        contract.startswith(expected["expected_contract_prefix"])
        for contract in capsule.contracts
    )
    relation = expected["expected_relation"]
    assert any(
        item["relation"] == relation["relation"] and item["target"] == relation["target"]
        for item in capsule.relations
    )
    assert expected["expected_field"] in capsule.scope["fields"]
    assert any(test["id"] == expected["expected_test"] for test in capsule.tests)
    assert capsule.provenance.parser_versions == {
        "tree-sitter": "0.25.2",
        "tree-sitter-pascal": "0.11.0",
    }


def _mutate_valid(payload: dict[str, Any], **changes: Any) -> dict[str, Any]:
    updated = json.loads(json.dumps(payload))
    updated.update(changes)
    return updated


def test_root_cause_v1_accepts_fenced_json_and_normalizes_paths():
    capsule, expected = _capsule_for_fixture("python_seeded_bug")
    payload = _valid_planner_payload(expected)
    payload["proposed_edits"][0]["file"] = "/workspace/repo/app/users.py"
    payload["proposed_edits"][0]["find"] = payload["proposed_edits"][0]["find"].replace(
        "\n", "\r\n"
    )
    output = "```json\n" + json.dumps(payload) + "\n```"
    structured, handoff = validate_capsule_output("root_cause_v1", output, capsule)
    assert structured["proposed_edits"][0]["file"] == "app/users.py"
    assert "FIND_START\n        if not username:\n            return True\nFIND_END" in handoff


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("malformed", "malformed structured output JSON"),
        ("not_object", "must be a JSON object"),
        ("missing_root_cause", "missing required field 'root_cause'"),
        ("unknown_top", "unknown field"),
        ("empty_root_cause", "root_cause must be a non-empty string"),
        ("empty_evidence", "evidence_ids must be a non-empty list"),
        ("unknown_evidence", "does not exist in the capsule"),
        ("empty_edits", "proposed_edits must be a non-empty list"),
        ("too_many_edits", "proposed_edits exceeds 5 items"),
        ("bad_file", "outside capsule target file"),
        ("bad_lines_format", "start-end"),
        ("lines_outside_span", "outside capsule target span"),
        ("find_mismatch", "does not match capsule evidence"),
        ("unknown_symbol", "does not exist in the capsule"),
        ("unknown_edit_field", "unknown field"),
        ("find_reserved", "reserved markers"),
        ("bad_constraints", "constraints entries must be non-empty strings"),
    ],
)
def test_root_cause_v1_validator_rejects_invalid_output(case: str, message: str):
    capsule, expected = _capsule_for_fixture("python_seeded_bug")
    payload = _valid_planner_payload(expected)
    output = json.dumps(payload)
    if case == "malformed":
        output = "{not json"
    elif case == "not_object":
        output = "[]"
    elif case == "missing_root_cause":
        payload = _mutate_valid(payload)
        payload.pop("root_cause")
        output = json.dumps(payload)
    elif case == "unknown_top":
        payload = _mutate_valid(payload, unexpected="x")
        output = json.dumps(payload)
    elif case == "empty_root_cause":
        payload = _mutate_valid(payload, root_cause="")
        output = json.dumps(payload)
    elif case == "empty_evidence":
        payload = _mutate_valid(payload, evidence_ids=[])
        output = json.dumps(payload)
    elif case == "unknown_evidence":
        payload = _mutate_valid(payload, evidence_ids=["E99"])
        output = json.dumps(payload)
    elif case == "empty_edits":
        payload = _mutate_valid(payload, proposed_edits=[])
        output = json.dumps(payload)
    elif case == "too_many_edits":
        edit = dict(payload["proposed_edits"][0])
        payload = _mutate_valid(payload, proposed_edits=[edit for _ in range(6)])
        output = json.dumps(payload)
    elif case == "bad_file":
        payload["proposed_edits"][0]["file"] = "app/other.py"
        output = json.dumps(payload)
    elif case == "bad_lines_format":
        payload["proposed_edits"][0]["lines"] = "all"
        output = json.dumps(payload)
    elif case == "lines_outside_span":
        payload["proposed_edits"][0]["lines"] = "1-2"
        output = json.dumps(payload)
    elif case == "find_mismatch":
        payload["proposed_edits"][0]["find"] = "        if not username:\n            return False"
        output = json.dumps(payload)
    elif case == "unknown_symbol":
        payload["proposed_edits"][0]["symbol"] = "py:app/users.py#Ghost"
        output = json.dumps(payload)
    elif case == "unknown_edit_field":
        payload["proposed_edits"][0]["extra"] = True
        output = json.dumps(payload)
    elif case == "find_reserved":
        payload["proposed_edits"][0]["find"] = "FIND_END"
        output = json.dumps(payload)
    elif case == "bad_constraints":
        payload = _mutate_valid(payload, constraints=[""])
        output = json.dumps(payload)
    with pytest.raises(CapsuleOutputError, match=message):
        validate_capsule_output("root_cause_v1", output, capsule)


def test_validator_rejects_unsupported_contract_and_oversized_handoff():
    capsule, expected = _capsule_for_fixture("python_seeded_bug")
    payload = _valid_planner_payload(expected)
    with pytest.raises(CapsuleOutputError, match="unsupported capsule output contract"):
        validate_capsule_output("other_v1", json.dumps(payload), capsule)
    payload["root_cause"] = "x" * 1000
    payload["proposed_edits"][0]["replace"] = "y" * 1900
    with pytest.raises(CapsuleOutputError, match="handoff exceeds"):
        validate_capsule_output("root_cause_v1", json.dumps(payload), capsule)


def test_bug_fix_local_sample_wires_capsule_and_hardened_planner_card():
    agents: list[AgentCard] = []
    prompt_bodies: dict[str, str] = {}
    for path in sorted(SAMPLES.glob("*.yaml")):
        data = yaml.safe_load(path.read_text())
        data.pop("labels", None)
        if isinstance(data.get("kind"), str) and "nodes" not in data:
            agents.append(AgentCard.model_validate(data))
        elif "body" in data and "kind" not in data:
            prompt_bodies[data["id"]] = data["body"]
    workflow_data = yaml.safe_load((SAMPLES / "bug_fix_local.yaml").read_text())
    workflow_data.pop("labels", None)
    card = WorkflowCard.model_validate(workflow_data)
    registry = AgentRegistry(agents)
    planner = registry.get("planner_local")
    assert planner is not None
    assert planner.resources.tools == []
    assert planner.resources.mcp == []
    assert planner.resources.skills == []
    prompt = prompt_bodies["planner_local"]
    assert "root_cause_v1" in prompt
    for forbidden in ("sandbox__read_file", "sandbox__list_dir", "sandbox__grep", "PLAN_READY"):
        assert forbidden not in prompt

    nodes = {node.id: node for node in card.nodes}
    assert nodes["bug_context"].kind == "script"
    assert nodes["bug_context"].ref == "capsule_build"
    assert nodes["plan"].context is not None
    assert nodes["plan"].context.mode == "required"
    assert nodes["plan"].context.capsule == "bug_context"
    assert any(
        edge.from_ == "git_prep" and edge.to == "bug_context"
        for edge in card.edges
    )
    assert any(
        edge.from_ == "bug_context" and edge.to == "plan"
        for edge in card.edges
    )

    scripts = ScriptRegistry.load_directory(ROOT / "config" / "scripts")
    sandbox_config = SandboxConfig.load(ROOT / "config" / "sandbox.yaml")
    compiled = WorkflowRegistry.from_cards(
        [card],
        agents=registry,
        script_registry=scripts,
        sandbox_config=sandbox_config,
    )
    assert compiled.get("bug_fix_local") is not None
