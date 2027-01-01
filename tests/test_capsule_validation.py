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
    validate_capsule_output_with_meta,
)
from app.capsules.json_repair import repair_candidates
from app.capsules.validation import capsule_retry_prompt
from app.orchestration.expressions import render_value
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


def test_root_cause_plan_v1_fills_deterministic_fields_and_repairs_snippets():
    capsule, expected = _capsule_for_fixture("python_seeded_bug")
    payload = {
        "root_cause": expected["expected_root_cause"],
        "evidence_ids": ["E1"],
        "edits": [
            {
                "find": r'"if not username:\n            return True"',
                "replace": "4:         if not username:\n5:             return False",
                "description": "Reject empty usernames.",
            }
        ],
    }
    validation = validate_capsule_output_with_meta(
        "root_cause_plan_v1", json.dumps(payload), capsule
    )
    structured = validation.structured
    assert structured["contract"] == "root_cause_plan_v1"
    assert structured["constraints"] == ["do not modify public interfaces"]
    edit = structured["proposed_edits"][0]
    assert edit["file"] == "app/users.py"
    assert edit["lines"] == "4-5"
    assert edit["symbol"] == "py:app/users.py#UserService.validate"
    assert edit["find"] == expected["planner_edit"]["find"]
    assert edit["replace"] == (
        "        if not username:\n            return False"
    )
    assert {repair.kind for repair in validation.repairs} == {
        "quoted_snippet",
        "line_prefix",
    }
    handoff = validation.handoff
    assert "NOTE: Suggested edit" in handoff
    assert "SYMBOL: py:app/users.py#UserService.validate" in handoff
    assert "4: " not in handoff.split("REPLACE_START\n", 1)[1]


def test_root_cause_plan_v1_rejects_planner_filled_deterministic_fields():
    capsule, expected = _capsule_for_fixture("python_seeded_bug")
    payload = {
        "root_cause": expected["expected_root_cause"],
        "evidence_ids": ["E1"],
        "edits": [
            {
                "file": "app/users.py",
                "find": "        if not username:\n            return True",
                "replace": "        if not username:\n            return False",
            }
        ],
    }
    with pytest.raises(CapsuleOutputError, match="unknown field"):
        validate_capsule_output("root_cause_plan_v1", json.dumps(payload), capsule)


@pytest.mark.parametrize("trailing", [")", r"\n"])
def test_root_cause_plan_v1_trims_trailing_text_after_json(trailing: str):
    capsule, expected = _capsule_for_fixture("python_seeded_bug")
    payload = {
        "root_cause": expected["expected_root_cause"],
        "evidence_ids": ["E1"],
        "edits": [
            {
                "find": "        if not username:\n            return True",
                "replace": "        if not username:\n            return False",
            }
        ],
    }
    validation = validate_capsule_output_with_meta(
        "root_cause_plan_v1", json.dumps(payload) + trailing, capsule
    )
    assert validation.structured["root_cause"] == expected["expected_root_cause"]
    assert any(repair.kind == "trailing_text" for repair in validation.repairs)


@pytest.mark.parametrize(
    "replace",
    [
        "4:         value,",
        "10:         x := 1;",
    ],
)
def test_root_cause_plan_v1_does_not_strip_code_like_line_prefixes(replace: str):
    capsule, expected = _capsule_for_fixture("python_seeded_bug")
    payload = {
        "root_cause": expected["expected_root_cause"],
        "evidence_ids": ["E1"],
        "edits": [
            {
                "find": "        if not username:\n            return True",
                "replace": replace,
            }
        ],
    }
    validation = validate_capsule_output_with_meta(
        "root_cause_plan_v1", json.dumps(payload), capsule
    )
    assert validation.structured["proposed_edits"][0]["replace"] == replace
    assert "line_prefix" not in {repair.kind for repair in validation.repairs}


def test_root_cause_report_v1_validates_advisory_report_without_patch():
    capsule, expected = _capsule_for_fixture("python_seeded_bug")
    payload = {
        "root_cause": expected["expected_root_cause"],
        "evidence_ids": ["E1"],
        "suggested_change": "Return False for an empty username.",
    }
    validation = validate_capsule_output_with_meta(
        "root_cause_report_v1", json.dumps(payload), capsule
    )
    assert validation.structured == {
        "contract": "root_cause_report_v1",
        "root_cause": expected["expected_root_cause"],
        "evidence_ids": ["E1"],
        "suggested_change": "Return False for an empty username.",
    }
    assert validation.handoff.startswith("ROOT_CAUSE_READY\n")
    assert "SUMMARY:" in validation.handoff
    assert "SUGGESTED_CHANGE: Return False for an empty username." in validation.handoff

    payload["edits"] = []
    with pytest.raises(CapsuleOutputError, match="unknown field"):
        validate_capsule_output("root_cause_report_v1", json.dumps(payload), capsule)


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


def test_root_cause_v1_accepts_planner_find_without_boundary_whitespace(tmp_path):
    repo = tmp_path / "trailing"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "trail.py").write_text(
        "def f():\n"
        "    value = 1   \n"
        "    total = value + 2\n"
        "    return total\n"
    )
    capsule = build_capsule(
        BuildRequest(
            repo_root=repo,
            problem_text="value is wrong",
            hints="trail value",
            explicit_target="py:app/trail.py#f",
            max_tokens=2000,
        )
    )
    assert "2:     value = 1   " in capsule.evidence[0].text
    canonical = "    value = 1   \n    total = value + 2"
    payload = {
        "root_cause": "The value is wrong.",
        "evidence_ids": ["E1"],
        "proposed_edits": [
            {
                "file": "app/trail.py",
                "lines": "2-3",
                "find": "value = 1 total=value+2",
                "replace": "    value = 2\n    total = value + 2",
            }
        ],
        "constraints": [],
    }
    for find in (
        "value = 1 total=value+2",
        "2: value=1\n3: total=value+2",
    ):
        payload["proposed_edits"][0]["find"] = find
        structured, handoff = validate_capsule_output(
            "root_cause_v1", json.dumps(payload), capsule
        )
        assert structured["proposed_edits"][0]["find"] == canonical
        assert f"FIND_START\n{canonical}\nFIND_END" in handoff

    payload["proposed_edits"][0]["find"] = "value = 2 total=value+2"
    with pytest.raises(CapsuleOutputError, match="does not match capsule evidence"):
        validate_capsule_output("root_cause_v1", json.dumps(payload), capsule)


def test_root_cause_v1_resolves_off_by_one_find_span_from_unique_evidence():
    capsule, expected = _capsule_for_fixture("python_seeded_bug")
    payload = _valid_planner_payload(expected)
    payload["proposed_edits"][0]["lines"] = "5-6"
    validation = validate_capsule_output_with_meta(
        "root_cause_v1", json.dumps(payload), capsule
    )
    edit = validation.structured["proposed_edits"][0]
    assert edit["lines"] == "4-5"
    assert edit["find"] == expected["planner_edit"]["find"]
    assert [repair.kind for repair in validation.repairs] == ["line_span"]
    assert "4-5" in validation.repairs[0].describe()
    assert "5-6" in validation.repairs[0].describe()


def test_root_cause_v1_span_repair_ignores_adjacent_blank_lines(tmp_path):
    repo = tmp_path / "blank_lines"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "trail.py").write_text(
        "def f():\n"
        "    x = 1\n"
        "\n"
        "    if x:\n"
        "        return 1\n"
        "\n"
        "    return 0\n"
    )
    capsule = build_capsule(
        BuildRequest(
            repo_root=repo,
            problem_text="if condition returns wrong value",
            hints="trail if return",
            explicit_target="py:app/trail.py#f",
            max_tokens=2000,
        )
    )
    payload = {
        "root_cause": "The branch returns the wrong value.",
        "evidence_ids": ["E1"],
        "proposed_edits": [
            {
                "file": "app/trail.py",
                "lines": "5-6",
                "find": "    if x:\n        return 1",
                "replace": "    if x:\n        return 2",
            }
        ],
        "constraints": [],
    }
    validation = validate_capsule_output_with_meta(
        "root_cause_v1", json.dumps(payload), capsule
    )
    edit = validation.structured["proposed_edits"][0]
    assert edit["lines"] == "4-5"
    assert edit["find"] == "    if x:\n        return 1"
    assert [repair.kind for repair in validation.repairs] == ["line_span"]


def test_capsule_retry_prompt_includes_evidence_for_span_and_missing_line_errors():
    capsule, _ = _capsule_for_fixture("python_seeded_bug")
    start = capsule.target.span.start
    end = capsule.target.span.end
    outside = capsule_retry_prompt(
        capsule,
        CapsuleOutputError(
            f"proposed_edits[0].lines 1-2 is outside capsule target span {start}-{end}"
        ),
    )
    assert f"Expected capsule evidence for lines {start}-{end}" in outside
    assert "4:         if not username:" in outside
    missing = capsule_retry_prompt(
        capsule,
        CapsuleOutputError(
            "proposed_edits[0].lines line 99 is not present in capsule evidence"
        ),
    )
    assert f"Expected capsule evidence for lines {start}-{end}" in missing
    assert "5:             return True" in missing
    symbol = capsule_retry_prompt(
        capsule,
        CapsuleOutputError(
            "proposed_edits[0].symbol 'UserService.validate' does not exist in the capsule"
        ),
    )
    assert "Capsule target file: app/users.py" in symbol
    assert "py:app/users.py#UserService.validate" in symbol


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
        ("replace_reserved_find_end", "reserved markers"),
        ("replace_reserved_replace_start", "reserved markers"),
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
    elif case == "replace_reserved_find_end":
        payload["proposed_edits"][0]["replace"] = "FIND_END"
        output = json.dumps(payload)
    elif case == "replace_reserved_replace_start":
        payload["proposed_edits"][0]["replace"] = "REPLACE_START"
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


def test_validator_exact_find_works_with_normal_code_preserved(tmp_path):
    repo = tmp_path / "normalcode"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "login.py").write_text(
        "class Login:\n"
        "    def login(self, password: SecretStr) -> str:\n"
        "        token = os.environ['X']\n"
        "        self.password = get_password()\n"
        "        if secret: do()\n"
        "        return token\n"
    )
    capsule = build_capsule(
        BuildRequest(
            repo_root=repo,
            problem_text="login fails",
            hints="login token password",
            explicit_target="py:app/login.py#Login.login",
            max_tokens=2000,
        )
    )
    evidence_text = capsule.evidence[0].text
    for expected in (
        "        token = os.environ['X']",
        "        self.password = get_password()",
        "        if secret: do()",
        "    def login(self, password: SecretStr) -> str:",
    ):
        assert expected in evidence_text
    payload = {
        "root_cause": "The login helper throws when the token is missing.",
        "evidence_ids": ["E1"],
        "proposed_edits": [
            {
                "file": "app/login.py",
                "lines": "3-5",
                "symbol": "py:app/login.py#Login.login",
                "find": (
                    "        token = os.environ['X']\n"
                    "        self.password = get_password()\n"
                    "        if secret: do()"
                ),
                "replace": (
                    "        token = os.environ.get('X', '')\n"
                    "        self.password = get_password() or ''\n"
                    "        if secret: do()"
                ),
            }
        ],
        "constraints": [],
    }
    structured, handoff = validate_capsule_output(
        "root_cause_v1", json.dumps(payload), capsule
    )
    assert structured["proposed_edits"][0]["file"] == "app/login.py"
    assert "token = os.environ['X']" in handoff


def _normal_code_capsule(tmp_path):
    repo = tmp_path / "normalcode"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "login.py").write_text(
        "class Login:\n"
        "    def login(self, password: SecretStr) -> str:\n"
        "        token = os.environ['X']\n"
        "        self.password = get_password()\n"
        "        if secret: do()\n"
        "        return token\n"
    )
    capsule = build_capsule(
        BuildRequest(
            repo_root=repo,
            problem_text="login fails",
            hints="login token password",
            explicit_target="py:app/login.py#Login.login",
            max_tokens=2000,
        )
    )
    payload = {
        "root_cause": "The login helper throws when the token is missing.",
        "evidence_ids": ["E1"],
        "proposed_edits": [
            {
                "file": "app/login.py",
                "lines": "3-5",
                "symbol": "py:app/login.py#Login.login",
                "find": (
                    "        token = os.environ['X']\n"
                    "        self.password = get_password()\n"
                    "        if secret: do()"
                ),
                "replace": (
                    "        token = os.environ.get('X', '')\n"
                    "        self.password = get_password() or ''\n"
                    "        if secret: do()"
                ),
            }
        ],
        "constraints": [],
    }
    return capsule, payload


def test_root_cause_v1_repairs_invalid_apostrophe_escape_in_find(tmp_path):
    capsule, payload = _normal_code_capsule(tmp_path)
    output = json.dumps(payload).replace(
        "os.environ['X']", "os.environ[\\'X\\']"
    )
    validation = validate_capsule_output_with_meta("root_cause_v1", output, capsule)
    assert validation.structured["proposed_edits"][0]["find"].startswith(
        "        token = os.environ['X']"
    )
    assert validation.repairs
    assert all(repair.kind == "apostrophe" for repair in validation.repairs)
    assert all(
        "removed backslash before apostrophe" in repair.describe()
        for repair in validation.repairs
    )


def test_root_cause_v1_uses_alternative_repair_when_first_mismatches(tmp_path):
    capsule, payload = _normal_code_capsule(tmp_path)
    payload["proposed_edits"][0]["find"] = "        if secret: do()"
    payload["proposed_edits"][0]["lines"] = "5-5"
    output = json.dumps(payload).replace("if secret: do()", "if secret: do\\(\\)")
    validation = validate_capsule_output_with_meta("root_cause_v1", output, capsule)
    assert validation.structured["proposed_edits"][0]["find"] == "        if secret: do()"
    assert validation.repairs
    assert all(repair.kind == "drop" for repair in validation.repairs)
    assert all(
        "removed invalid backslash" in repair.describe()
        for repair in validation.repairs
    )


def test_root_cause_v1_accepts_unescaped_control_char_as_repair(tmp_path):
    capsule, payload = _normal_code_capsule(tmp_path)
    payload["root_cause"] = "The login helper\nthrows when the token is missing."
    output = json.dumps(payload).replace("\\n", "\n")
    validation = validate_capsule_output_with_meta("root_cause_v1", output, capsule)
    assert validation.structured["root_cause"] == payload["root_cause"]
    assert validation.repairs
    assert validation.repairs[-1].kind == "control_char"
    assert validation.repairs[-1].describe() == "accepted unescaped control character(s)"


def test_root_cause_v1_repairs_apostrophe_preserving_literal_backslash(tmp_path):
    repo = tmp_path / "quotes"
    (repo / "app").mkdir(parents=True)
    source_line = "    s = 'it\\'s'"
    (repo / "app" / "quotes.py").write_text(
        "def f():\n" + source_line + "\n    return s\n"
    )
    capsule = build_capsule(
        BuildRequest(
            repo_root=repo,
            problem_text="quote string fails",
            hints="quotes",
            explicit_target="py:app/quotes.py#f",
            max_tokens=2000,
        )
    )
    payload = {
        "root_cause": "The quote string is malformed.",
        "evidence_ids": ["E1"],
        "proposed_edits": [
            {
                "file": "app/quotes.py",
                "lines": "2-2",
                "symbol": "py:app/quotes.py#f",
                "find": source_line,
                "replace": "    s = 'its'",
            }
        ],
        "constraints": [],
    }
    output = json.dumps(payload).replace("\\\\'", "\\'")
    validation = validate_capsule_output_with_meta("root_cause_v1", output, capsule)
    assert validation.structured["proposed_edits"][0]["find"] == source_line
    assert [repair.kind for repair in validation.repairs] == ["escape"]


def test_repair_candidates_are_bounded_and_keep_primary_and_drop_all():
    text = r'"\p \q \x \y"'
    candidates = repair_candidates(text, limit=8)
    assert len(candidates) == 8
    assert candidates[0].text == r'"\\p \\q \\x \\y"'
    assert any(candidate.text == r'"p q x y"' for candidate in candidates)
    assert len(repair_candidates(text, limit=1)) == 1


def test_bug_fix_local_sample_renders_readable_task_args():
    workflow_data = yaml.safe_load((SAMPLES / "bug_fix_local.yaml").read_text())
    workflow_data.pop("labels", None)
    card = WorkflowCard.model_validate(workflow_data)
    nodes = {node.id: node for node in card.nodes}
    user_content = "Fix validation: validate accepts an empty username."
    root = {
        "messages": [
            {"role": "user", "content": user_content},
            {"role": "assistant", "content": "old reply"},
        ]
    }
    task_set = render_value(nodes["task"].set, root)
    assert task_set["problem"] == user_content
    assert task_set["question"]
    assert task_set["hints"]
    root["task"] = task_set
    args = render_value(nodes["bug_context"].args, root)
    assert isinstance(args, list)
    values: dict[str, str] = {}
    for index, item in enumerate(args):
        if item.startswith("--") and index + 1 < len(args):
            values[item] = str(args[index + 1])
    assert values["--problem"] == user_content
    assert values["--question"] == task_set["question"]
    assert values["--hints"] == task_set["hints"]
    assert not values["--problem"].startswith("[")
    assert '"role"' not in values["--problem"]
    assert "$state.messages" not in nodes["bug_context"].args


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
    assert "do not count lines" in prompt
    for forbidden in ("sandbox__read_file", "sandbox__list_dir", "sandbox__grep", "PLAN_READY"):
        assert forbidden not in prompt

    nodes = {node.id: node for node in card.nodes}
    assert nodes["task"].kind == "transform"
    assert nodes["bug_context"].kind == "script"
    assert nodes["bug_context"].ref == "capsule_build"
    assert nodes["plan"].context is not None
    assert nodes["plan"].context.mode == "required"
    assert nodes["plan"].context.capsule == "bug_context"
    assert any(
        edge.from_ == "git_prep" and edge.to == "task" for edge in card.edges
    )
    assert any(
        edge.from_ == "task" and edge.to == "bug_context" for edge in card.edges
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


def test_bug_fix_local_developer_uses_positive_experimental_prompt_and_edit_file():
    developer_card = AgentCard.model_validate(
        {
            k: v
            for k, v in yaml.safe_load((SAMPLES / "developer.yaml").read_text()).items()
            if k != "labels"
        }
    )
    assert developer_card.resources.tools == [
        "sandbox:read_file",
        "sandbox:edit_file",
        "sandbox:exec",
        "sandbox:list_dir",
        "sandbox:grep",
        "sandbox:git_diff",
    ]
    prompt = yaml.safe_load((SAMPLES / "developer-prompt.yaml").read_text())["body"]
    lowered = prompt.lower()
    for negative in ("don't", "do not", "never"):
        assert negative not in lowered
    for tool_name in (
        "sandbox__read_file",
        "sandbox__edit_file",
        "sandbox__exec",
        "sandbox__list_dir",
        "sandbox__grep",
        "sandbox__git_diff",
    ):
        assert tool_name in prompt
    assert "sandbox__apply_patch" not in prompt
