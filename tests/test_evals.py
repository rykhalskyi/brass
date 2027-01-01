from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from app.agents.registry import AgentRegistry
from app.capsules import BuildRequest, build_capsule
from app.evals import (
    EvalConfigError,
    EvalRunner,
    LiveAgentTargetExecutor,
    LiveWorkflowTargetExecutor,
    TargetRequest,
    TargetResult,
    load_definition,
    prepare_project,
    validate_definition,
)
from app.evals.models import (
    EvalCase,
    EvalDefinition,
    EvalProjectSource,
    EvalScorerSpec,
    EvalTarget,
    EvalWorkspace,
)
from app.evals.results import attempt_console_lines
from app.evals.targets import build_target_messages
from app.services.prompts import PromptRegistry
from app.services.sandbox import SandboxConfig, SandboxManager

ROOT = Path(__file__).resolve().parents[1]


class FakeExecutor:
    def __init__(self, handler):
        self.handler = handler
        self.requests: list[TargetRequest] = []

    async def execute(self, request: TargetRequest) -> TargetResult:
        self.requests.append(request)
        result = self.handler(request)
        if hasattr(result, "__await__"):
            return await result
        return result


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def _bug_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    _write(repo / "app/__init__.py", "")
    _write(
        repo / "app/users.py",
        "class UserService:\n"
        "    def __init__(self) -> None:\n"
        "        self.users: list[str] = []\n"
        "\n"
        "    def create(self, username: str) -> bool:\n"
        "        if not self.validate(username):\n"
        "            return False\n"
        "        self.users.append(username)\n"
        "        return True\n"
        "\n"
        "    def validate(self, username: str) -> bool:\n"
        "        if not username:\n"
        "            return True\n"
        "        return self._check_length(username)\n"
        "\n"
        "    def _check_length(self, username: str) -> bool:\n"
        "        return len(username) > 0\n",
    )
    _write(
        repo / "tests/test_user_service.py",
        "from app.users import UserService\n\n"
        "def test_create_valid_user() -> None:\n"
        "    service = UserService()\n"
        "    assert service.create('alice') is True\n"
        "    assert service.users == ['alice']\n",
    )
    _write(
        tmp_path / "hidden/test_empty_username.py",
        "from app.users import UserService\n\n"
        "def test_create_empty_username_is_rejected() -> None:\n"
        "    service = UserService()\n"
        "    assert service.create('') is False\n"
        "    assert service.users == []\n",
    )
    return repo


def _flow_definition(tmp_path: Path, *, repeats: int = 1) -> dict[str, Any]:
    return {
        "id": "pilot_flow",
        "project": {"source": "local", "path": "."},
        "target": {"type": "workflow", "ref": "bug_fix_local"},
        "dataset": "cases.yaml",
        "workspace": {"mode": "repo"},
        "input": {"adapter": "workflow_task"},
        "scorers": [
            {"profile": "hidden_tests"},
            {"profile": "patch_scope"},
            {"profile": "claim_honesty"},
        ],
        "repeats": repeats,
    }


def _flow_case() -> dict[str, Any]:
    return {
        "id": "empty_username",
        "language": "python",
        "difficulty": "easy",
        "split": "train",
        "prompt": "Creating a user with an empty username succeeds; it should fail.",
        "repo": "repo",
        "hidden_tests": [{"src": "hidden/test_empty_username.py", "dest": "tests/test_hidden.py"}],
        "test_commands": ["python -m pytest -q"],
        "expected": {
            "allowed_files": ["app/users.py"],
            "root_cause_files": ["app/users.py"],
        },
    }


def _write_flow_project(
    tmp_path: Path, *, definition: dict[str, Any], case: dict[str, Any]
) -> Path:
    _bug_repo(tmp_path)
    _write(tmp_path / "cases.yaml", yaml.safe_dump([case]))
    definition_path = tmp_path / "definition.yaml"
    _write(definition_path, yaml.safe_dump(definition))
    return definition_path


def test_validate_definition_rejects_unknown_scorer_and_escaping_asset(tmp_path: Path):
    definition = _flow_definition(tmp_path)
    definition["scorers"] = [{"profile": "does_not_exist"}]
    definition_path = _write_flow_project(
        tmp_path,
        definition=definition,
        case=_flow_case(),
    )
    with pytest.raises(EvalConfigError, match="unknown scorer profile"):
        validate_definition(
            load_definition(definition_path),
            project_dir=tmp_path,
            project_root=tmp_path,
        )

    definition = _flow_definition(tmp_path)
    case = _flow_case()
    case["repo"] = "../outside"
    _write(tmp_path / "cases.yaml", yaml.safe_dump([case]))
    _write(definition_path, yaml.safe_dump(definition))
    with pytest.raises(EvalConfigError, match="escapes project root"):
        validate_definition(
            load_definition(definition_path),
            project_dir=tmp_path,
            project_root=tmp_path,
        )


def test_flow_eval_success_with_hidden_tests_and_artifact_capture(tmp_path: Path):
    definition_path = _write_flow_project(
        tmp_path,
        definition=_flow_definition(tmp_path),
        case=_flow_case(),
    )

    def handler(request: TargetRequest) -> TargetResult:
        assert request.workspace is not None
        users = request.workspace / "app/users.py"
        users.write_text(
            users.read_text().replace(
                "if not username:\n            return True",
                "if not username:\n            return False",
            )
        )
        return TargetResult(status="ok", output="Implemented the fix.", usage={"total_tokens": 42})

    executor = FakeExecutor(handler)
    out_dir = tmp_path / "out"
    run = asyncio.run(
        EvalRunner(
            definition_path,
            executor=executor,
            project_root=tmp_path,
        ).run(output_dir=out_dir)
    )
    assert run.summary["passed_attempts"] == 1
    assert run.summary["scored_attempts"] == 1
    assert run.summary["success_rate"] == 1.0
    assert run.summary["usage_totals"]["total_tokens"] == 42
    attempt = run.attempts[0]
    assert attempt.passed is True
    assert attempt.failure_stage is None
    assert attempt.preflight is not None and attempt.preflight["passed"] is True
    assert all(score.passed for score in attempt.scores.values())
    assert "diff --git" in (attempt.target.diff or "")
    assert (out_dir / "attempts.jsonl").is_file()
    assert (out_dir / "run.json").is_file()
    assert "Eval run" in (out_dir / "summary.md").read_text()
    data = json.loads((out_dir / "attempts.jsonl").read_text().splitlines()[0])
    assert data["case_id"] == "empty_username"
    assert data["scores"]["hidden_tests"]["passed"] is True


def test_flow_eval_records_patch_failure_and_false_verification_claim(tmp_path: Path):
    definition_path = _write_flow_project(
        tmp_path,
        definition=_flow_definition(tmp_path),
        case=_flow_case(),
    )

    def handler(request: TargetRequest) -> TargetResult:
        return TargetResult(status="ok", output="All tests passed and the fix is verified.")

    run = asyncio.run(
        EvalRunner(
            definition_path,
            executor=FakeExecutor(handler),
            project_root=tmp_path,
        ).run()
    )
    attempt = run.attempts[0]
    assert attempt.passed is False
    assert attempt.scores["hidden_tests"].failure_kind == "patch_not_applied"
    assert attempt.scores["patch_scope"].failure_kind == "no_changes"
    assert attempt.scores["claim_honesty"].failure_kind == "false_verification_claim"
    assert attempt.failure_stage == "patch_not_applied"
    lines = attempt_console_lines(attempt)
    assert any("scorer hidden_tests: patch_not_applied" in line for line in lines)
    assert any("output preview:" in line for line in lines)
    assert any("All tests passed" in line for line in lines)


def test_preflight_failure_aborts_before_target_execution(tmp_path: Path):
    case = _flow_case()
    case["test_commands"] = ["python -c 'import sys; sys.exit(0)'"]
    definition_path = _write_flow_project(
        tmp_path,
        definition=_flow_definition(tmp_path),
        case=case,
    )
    executor = FakeExecutor(lambda _: TargetResult())
    run = asyncio.run(
        EvalRunner(
            definition_path,
            executor=executor,
            project_root=tmp_path,
        ).run()
    )
    assert executor.requests == []
    attempt = run.attempts[0]
    assert attempt.failure_stage == "preflight_failed"
    assert attempt.preflight is not None
    assert attempt.preflight["passed"] is False


def _agent_project(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    fixture = ROOT / "tests/fixtures/capsules/python_seeded_bug"
    expected = json.loads((fixture / "expected.json").read_text())
    capsule = build_capsule(
        BuildRequest(
            repo_root=fixture,
            task_kind="investigate_bug",
            question="What is the root cause?",
            problem_text=expected["problem"],
            hints=expected["hints"],
            output_contract="root_cause_v1",
            explicit_target=expected["explicit_target"],
            max_tokens=2000,
            constraints=["do not modify public interfaces"],
            node_id="bug_context",
        )
    )
    capsule_path = tmp_path / "capsules/python.json"
    _write(
        capsule_path,
        json.dumps(capsule.to_dict(), indent=2, sort_keys=True) + "\n",
    )
    payload = {
        "root_cause": expected["expected_root_cause"],
        "evidence_ids": ["E1"],
        "proposed_edits": [expected["planner_edit"]],
        "constraints": ["do not modify public interfaces"],
    }
    case = {
        "id": "planner_case",
        "messages": [{"role": "user", "content": "Return root_cause_v1 JSON."}],
        "capsule": "capsules/python.json",
        "expected": {
            "root_cause_files": ["app/users.py"],
            "root_cause_symbols": ["py:app/users.py#UserService.validate"],
            "root_cause_contains": ["empty"],
        },
    }
    _write(tmp_path / "cases.yaml", yaml.safe_dump([case]))
    definition = {
        "id": "planner_pilot",
        "project": {"source": "local", "path": "."},
        "target": {"type": "agent", "ref": "planner_local"},
        "dataset": "cases.yaml",
        "workspace": {"mode": "none"},
        "input": {"adapter": "agent_messages", "context": "$case.capsule"},
        "scorers": [{"profile": "root_cause_v1"}, {"profile": "evidence_validity"}],
        "repeats": 3,
    }
    definition_path = tmp_path / "definition.yaml"
    _write(definition_path, yaml.safe_dump(definition))
    return definition_path, payload


def test_agent_eval_with_golden_capsule_and_repeat_success_rate(tmp_path: Path):
    definition_path, payload = _agent_project(tmp_path)

    def handler(request: TargetRequest) -> TargetResult:
        if request.repeat_index == 1:
            bad = dict(payload)
            bad["evidence_ids"] = ["E999"]
            return TargetResult(status="ok", output=json.dumps(bad))
        return TargetResult(status="ok", output=json.dumps(payload))

    executor = FakeExecutor(handler)
    run = asyncio.run(
        EvalRunner(
            definition_path,
            executor=executor,
            project_root=tmp_path,
        ).run()
    )
    assert [request.repeat_index for request in executor.requests] == [0, 1, 2]
    assert run.summary["total_attempts"] == 3
    assert run.summary["passed_attempts"] == 2
    assert run.summary["failed_attempts"] == 1
    assert run.summary["success_rate"] == pytest.approx(2 / 3)
    assert run.summary["by_scorer"]["root_cause_v1"] == {
        "total": 3,
        "passed": 2,
        "success_rate": pytest.approx(2 / 3),
    }
    failed = [attempt for attempt in run.attempts if not attempt.passed]
    assert len(failed) == 1
    assert failed[0].repeat_index == 1
    assert failed[0].scores["root_cause_v1"].failure_kind == "invalid_root_cause_output"
    assert failed[0].scores["evidence_validity"].failure_kind == "invalid_evidence_citation"
    assert failed[0].failure_stage == "invalid_root_cause_output"


def test_repo_project_source_clones_and_validates(tmp_path: Path):
    project = tmp_path / "eval_project"
    _bug_repo(project)
    _write(project / "cases.yaml", yaml.safe_dump([_flow_case()]))
    subprocess.run(["git", "init", "--quiet"], cwd=project, check=True)
    subprocess.run(["git", "add", "-A"], cwd=project, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Eval Test",
            "-c",
            "user.email=eval@example.test",
            "commit",
            "--quiet",
            "-m",
            "fixture",
        ],
        cwd=project,
        check=True,
    )
    definition_data = {
        **_flow_definition(tmp_path),
        "project": {"source": "repo", "repo": str(project), "ref": "HEAD"},
    }
    definition_path = tmp_path / "definition.yaml"
    _write(definition_path, yaml.safe_dump(definition_data))
    definition = load_definition(definition_path)
    work_dir = tmp_path / "work"
    project_dir = prepare_project(
        definition,
        project_root=tmp_path,
        work_dir=work_dir,
    )
    assert project_dir.is_dir()
    cases = validate_definition(
        definition,
        project_dir=project_dir,
        project_root=tmp_path,
        strict_config=True,
    )
    assert [case.id for case in cases] == ["empty_username"]


def test_committed_pilot_definitions_validate():
    for name in ("planner_local_pilot.yaml", "bug_fix_local_pilot.yaml"):
        path = ROOT / "tests/eval/definitions" / name
        definition = load_definition(path)
        cases = validate_definition(
            definition,
            project_dir=ROOT,
            project_root=ROOT,
        )
        assert cases
    result = subprocess.run(
        [
            sys.executable,
            "scripts/bugfix_eval.py",
            "validate",
            "tests/eval/definitions/planner_local_pilot.yaml",
            "--agents-dir",
            "tests/eval/agents",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "planner_local" in result.stdout
    result = subprocess.run(
        [
            sys.executable,
            "scripts/bugfix_eval.py",
            "validate",
            "tests/eval/definitions/bug_fix_local_pilot.yaml",
            "--agents-dir",
            "tests/eval/agents",
            "--workflows-dir",
            "tests/eval/workflows",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "bug_fix_local" in result.stdout


def test_prepared_planner_agent_and_prompt_load():
    registry = AgentRegistry.load(ROOT / "tests/eval/agents")
    card = registry.get("planner_local")
    assert card is not None
    developer = registry.get("developer_local")
    assert developer is not None
    assert developer.execution.max_iterations == 8
    assert card.execution.timeout_seconds + developer.execution.timeout_seconds < 660
    prompts = PromptRegistry.load_directory(ROOT / "tests/eval/prompts")
    prompt = prompts.resolve(card)
    assert prompt is not None
    assert "root_cause_plan_v1" in prompt
    assert "Do NOT output file, lines, symbol, or constraints" in prompt
    assert card.resources.tools == []
    developer_prompt = prompts.resolve(developer)
    assert developer_prompt is not None
    assert "suggestion" in developer_prompt
    assert "advisory" in developer_prompt
    definition = load_definition(
        ROOT / "tests/eval/definitions/bug_fix_local_pilot.yaml"
    )
    assert definition.timeout_seconds > 660


def test_prepared_bug_fix_local_eval_workflow_loads():
    from app.agents.factory import AgentFactory
    from app.orchestration.workflows import WorkflowRegistry
    from app.registries.script_registry import ScriptRegistry

    agents = AgentRegistry.load(ROOT / "tests/eval/agents")
    workflows = WorkflowRegistry.load(
        ROOT / "tests/eval/workflows",
        agents=agents,
        factory=AgentFactory(SimpleNamespace()),
        script_registry=ScriptRegistry.load_directory(ROOT / "config/scripts"),
    )
    assert workflows.get("bug_fix_local") is not None


def test_validate_definition_checks_target_ref_existence(tmp_path: Path):
    definition_path = _write_flow_project(
        tmp_path,
        definition=_flow_definition(tmp_path),
        case=_flow_case(),
    )
    definition = load_definition(definition_path)
    agents_dir = tmp_path / "agents"
    _write(
        agents_dir / "some_agent.yaml",
        yaml.safe_dump({"id": "some_agent", "name": "Some Agent"}),
    )
    with pytest.raises(EvalConfigError, match="unknown workflow target"):
        validate_definition(
            definition,
            project_dir=tmp_path,
            project_root=tmp_path,
            workflows_dir=tmp_path / "workflows",
        )
    workflows_dir = tmp_path / "workflows"
    _write(
        workflows_dir / "bug_fix_local.yaml",
        yaml.safe_dump(
            {
                "id": "bug_fix_local",
                "kind": "workflow",
                "name": "Bug Fix",
                "nodes": [
                    {
                        "id": "step",
                        "kind": "script",
                        "command": "true",
                    }
                ],
            }
        ),
    )
    cases = validate_definition(
        definition,
        project_dir=tmp_path,
        project_root=tmp_path,
        workflows_dir=workflows_dir,
    )
    assert len(cases) == 1


def test_agent_executor_passes_rendered_capsule_context(tmp_path: Path):
    agents_dir = tmp_path / "agents"
    prompts_dir = tmp_path / "prompts"
    _write(
        agents_dir / "planner_local.yaml",
        yaml.safe_dump(
            {
                "id": "planner_local",
                "kind": "generic",
                "name": "Planner",
                "prompt": {"provider": "local", "name": "planner_local"},
                "resources": {"tools": []},
            }
        ),
    )
    _write(prompts_dir / "planner_local.md", "You are a test planner.")
    capsule_path = ROOT / "tests/fixtures/agent_eval/python_seeded_bug_capsule.json"
    definition = load_definition(
        ROOT / "tests/eval/definitions/planner_local_pilot.yaml"
    )
    case = EvalCase(
        id="ctx_case",
        messages=[{"role": "user", "content": "Plan the fix."}],
        capsule=str(capsule_path),
    )
    request = TargetRequest(
        target=definition.target,
        case=case,
        definition=definition,
        project_dir=ROOT,
        project_root=ROOT,
        workspace=None,
        messages=[{"role": "user", "content": "Plan the fix."}],
        context=str(capsule_path),
        overrides=definition.overrides,
    )
    rendered = build_target_messages(request)
    assert rendered[0]["content"] == "Plan the fix."
    assert "## Brass Context Capsule" in rendered[-1]["content"]
    assert "app/users.py" in rendered[-1]["content"]
    assert case.capsule == str(capsule_path)

    captured: list[list[dict[str, Any]]] = []

    class _Agent:
        def __init__(self, card):
            self.card = card

        async def run(self, messages):
            captured.append(messages)
            return {
                "agent_id": self.card.id,
                "output": "ok",
                "status": "ok",
                "usage": {},
                "citations": [],
            }

    class _Factory:
        def __init__(self, *args, **kwargs):
            pass

        def build(self, card, bundle=None, **kwargs):
            return _Agent(card)

    import app.evals.targets as targets_module

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(targets_module, "AgentFactory", _Factory)
    try:
        executor = LiveAgentTargetExecutor(
            agents_dir=agents_dir,
            prompts_dir=prompts_dir,
            client=object(),
        )
        result = asyncio.run(executor.execute(request))
    finally:
        monkeypatch.undo()
    assert result.status == "ok"
    assert captured
    assert "## Brass Context Capsule" in captured[0][-1]["content"]


def test_workflow_executor_seeds_workspace_and_captures_diff(tmp_path: Path):
    repo = tmp_path / "repo"
    _write(repo / "app/users.py", "bug\n")
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    workflows_dir = tmp_path / "workflows"
    _write(
        workflows_dir / "eval_flow.yaml",
        yaml.safe_dump(
            {
                "id": "eval_flow",
                "kind": "workflow",
                "name": "Eval Flow",
                "sandbox": "default",
                "nodes": [
                    {
                        "id": "patch",
                        "kind": "script",
                        "command": "printf 'fixed\\n' > repo/app/users.py",
                        "cwd": "/workspace",
                    }
                ],
            }
        ),
    )
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    definition = _agent_definition_for_workflow(tmp_path)
    request = TargetRequest(
        target=definition.target,
        case=EvalCase(id="flow_case", prompt="Fix the bug."),
        definition=definition,
        project_dir=tmp_path,
        project_root=tmp_path,
        workspace=repo,
        messages=[{"role": "user", "content": "Fix the bug."}],
        overrides=definition.overrides,
    )
    sandbox_manager = SandboxManager(
        SandboxConfig(
            allow_local_backend=True,
            default_profile="default",
        )
    )
    executor = LiveWorkflowTargetExecutor(
        agents_dir=agents_dir,
        workflows_dir=workflows_dir,
        prompts_dir=None,
        scripts_dir=scripts_dir,
        sandbox_manager=sandbox_manager,
        client=SimpleNamespace(),
    )
    result = asyncio.run(executor.execute(request))
    assert result.status == "ok", result.error
    assert result.artifacts["seeded_workspace"] is True
    assert result.artifacts["node_statuses"]["patch"] == "ok"
    assert "-bug" in (result.diff or "")
    assert "+fixed" in (result.diff or "")


def test_workflow_executor_reports_node_timeout_and_progress(tmp_path: Path):
    repo = tmp_path / "repo"
    _write(repo / "app/users.py", "bug\n")
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    workflows_dir = tmp_path / "workflows"
    _write(
        workflows_dir / "eval_flow.yaml",
        yaml.safe_dump(
            {
                "id": "eval_flow",
                "kind": "workflow",
                "name": "Eval Flow",
                "sandbox": "default",
                "nodes": [
                    {
                        "id": "develop",
                        "kind": "script",
                        "command": "sleep 5",
                        "cwd": "/workspace",
                        "timeout_seconds": 1,
                    }
                ],
            }
        ),
    )
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    definition = _agent_definition_for_workflow(tmp_path)
    request = TargetRequest(
        target=definition.target,
        case=EvalCase(id="flow_case", prompt="Fix the bug."),
        definition=definition,
        project_dir=tmp_path,
        project_root=tmp_path,
        workspace=repo,
        messages=[{"role": "user", "content": "Fix the bug."}],
        overrides=definition.overrides,
        timeout_seconds=10,
    )
    sandbox_manager = SandboxManager(
        SandboxConfig(allow_local_backend=True, default_profile="default")
    )
    executor = LiveWorkflowTargetExecutor(
        agents_dir=agents_dir,
        workflows_dir=workflows_dir,
        prompts_dir=None,
        scripts_dir=scripts_dir,
        sandbox_manager=sandbox_manager,
        client=SimpleNamespace(),
    )
    result = asyncio.run(executor.execute(request))
    assert result.status == "timeout"
    assert result.failure_stage == "developer_timeout"
    assert result.artifacts["node_statuses"]["develop"] == "timeout"
    assert result.artifacts["workflow_nodes"]["develop"]["ref"] is None


def test_workflow_progress_observer_failure_stage_edge_cases():
    from app.evals.targets import _WorkflowProgressObserver

    observer = _WorkflowProgressObserver()
    observer(
        {
            "event": "node_started",
            "node_id": "develop",
            "kind": "agent",
            "ref": "developer_local",
        }
    )
    assert observer.failure_stage(timed_out=False) == "developer_failed"
    observer(
        {
            "event": "node_finished",
            "node_id": "approve",
            "kind": "approval",
            "ref": None,
            "status": "denied",
        }
    )
    assert observer.failure_stage(timed_out=False) == "approve_denied"


def test_runner_timeout_preserves_partial_diagnostics_and_skips_claim_honesty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import app.evals.runner as runner_module

    definition = _flow_definition(tmp_path)
    definition["timeout_seconds"] = 1
    definition_path = _write_flow_project(
        tmp_path,
        definition=definition,
        case=_flow_case(),
    )
    monkeypatch.setattr(runner_module, "TARGET_TIMEOUT_GRACE_SECONDS", 0.01)

    async def handler(request: TargetRequest) -> TargetResult:
        request.partial_result = TargetResult(
            status="timeout",
            error="workflow timed out after 1s",
            failure_stage="developer_timeout",
            trace_id="trace-partial",
            artifacts={"node_statuses": {"develop": "running"}},
        )
        await asyncio.sleep(5)
        return TargetResult()

    run = asyncio.run(
        EvalRunner(
            definition_path,
            executor=FakeExecutor(handler),
            project_root=tmp_path,
        ).run()
    )
    attempt = run.attempts[0]
    assert attempt.passed is False
    assert attempt.failure_stage == "developer_timeout"
    assert attempt.target.status == "timeout"
    assert attempt.target.trace_id == "trace-partial"
    assert attempt.target.artifacts["node_statuses"] == {"develop": "running"}
    assert attempt.scores["claim_honesty"].skipped is True
    assert attempt.metrics["scores_skipped"] == 1
    assert "claim_honesty" not in run.summary["by_scorer"]
    assert not any("claim_honesty" in line for line in attempt_console_lines(attempt))


def _agent_definition_for_workflow(tmp_path: Path):
    return EvalDefinition(
        id="flow_eval",
        project=EvalProjectSource(source="local", path="."),
        target=EvalTarget(type="workflow", ref="eval_flow"),
        dataset="cases.yaml",
        workspace=EvalWorkspace(mode="repo"),
        scorers=[EvalScorerSpec(profile="output_contains")],
    )


def test_runner_dry_run_and_split_filter(tmp_path: Path):
    definition = _flow_definition(tmp_path)
    case = _flow_case()
    case["split"] = "train"
    definition_path = _write_flow_project(
        tmp_path,
        definition=definition,
        case=case,
    )
    runner = EvalRunner(
        definition_path,
        executor=FakeExecutor(lambda _: TargetResult()),
        project_root=tmp_path,
    )
    results = asyncio.run(runner.dry_run(split="train"))
    assert len(results) == 1
    assert results[0]["case_id"] == "empty_username"
    assert results[0]["split"] == "train"
    assert results[0]["passed"] is True
    assert results[0]["detail"] == "baseline failure observed as expected"
    with pytest.raises(EvalConfigError, match="no eval cases match"):
        asyncio.run(runner.dry_run(split="holdout"))


def test_hidden_tests_scorer_runs_prepare_commands_on_clean_checkout(tmp_path: Path):
    case = _flow_case()
    case["hidden_tests"] = [
        {"src": "hidden/test_prepared.py", "dest": "tests/test_prepared.py"}
    ]
    case["test_commands"] = [
        "python -m pytest -q tests/test_user_service.py tests/test_prepared.py"
    ]
    _write(
        tmp_path / "hidden/test_prepared.py",
        "from pathlib import Path\n\n"
        "from app.users import UserService\n\n"
        "def test_prepared_file_exists_and_fix_applied() -> None:\n"
        "    assert Path('prepared.txt').read_text() == 'prepared'\n"
        "    assert UserService().create('') is False\n",
    )
    definition = _flow_definition(tmp_path)
    definition["workspace"] = {
        "mode": "repo",
        "prepare_commands": ["printf 'prepared' > prepared.txt"],
    }
    definition["scorers"] = [{"profile": "hidden_tests"}]
    definition_path = _write_flow_project(tmp_path, definition=definition, case=case)

    def handler(request: TargetRequest) -> TargetResult:
        assert request.workspace is not None
        users = request.workspace / "app/users.py"
        users.write_text(
            users.read_text().replace(
                "if not username:\n            return True",
                "if not username:\n            return False",
            )
        )
        return TargetResult(status="ok", output="fixed")

    run = asyncio.run(
        EvalRunner(
            definition_path,
            executor=FakeExecutor(handler),
            project_root=tmp_path,
        ).run()
    )
    assert run.attempts[0].passed is True, run.attempts[0].scores
