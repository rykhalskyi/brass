"""Target execution adapters for evaluations."""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from pathlib import Path
from typing import Any, Literal, Protocol, cast

from ..agents.factory import AgentFactory
from ..agents.registry import AgentRegistry
from ..agents.resolver import resolve_dependencies
from ..agents.runtime import run_agent
from ..capsules.artifacts import parse_capsule
from ..capsules.renderer import render_capsule
from ..config import get_settings
from ..orchestration.graph import build_graph
from ..orchestration.workflows import WorkflowRegistry
from ..registries.mcp_registry import McpRegistry
from ..registries.script_registry import ScriptRegistry
from ..registries.skill_registry import SkillRegistry
from ..services.litellm import make_client
from ..services.prompts import PromptRegistry
from ..services.sandbox import SandboxConfig, SandboxManager, SandboxSession
from ..services.tracing import request_trace, trace_url_for
from .config import resolve_asset_path
from .models import EvalConfigError, EvalTargetError, TargetRequest, TargetResult
from .workspace import ensure_git_baseline, workspace_diff


class TargetExecutor(Protocol):
    async def execute(self, request: TargetRequest) -> TargetResult: ...


def build_target_messages(request: TargetRequest) -> list[dict[str, Any]]:
    """Build target messages and append rendered context when configured."""

    messages = [dict(message) for message in request.messages]
    context = request.context
    if context is None or context == {} or context == "":
        return messages
    if isinstance(context, str):
        text: str | None = None
        path: Path | None = None
        if Path(context).is_absolute():
            candidate = Path(context).resolve()
            try:
                candidate.relative_to(request.project_root.resolve())
            except ValueError:
                path = None
            else:
                path = candidate
        else:
            try:
                path = resolve_asset_path(
                    context,
                    project_dir=request.project_dir,
                    project_root=request.project_root,
                )
            except EvalConfigError:
                path = None
        if path is not None and path.is_file():
            raw = path.read_text(encoding="utf-8")
            try:
                capsule = parse_capsule(raw)
            except ValueError:
                text = raw
            else:
                text = render_capsule(capsule)
        else:
            text = context
    elif isinstance(context, Path):
        text = context.read_text(encoding="utf-8")
    else:
        text = json.dumps(context, indent=2, sort_keys=True, default=str)
    if text:
        messages.append({"role": "user", "content": text})
    return messages


def _sum_usage(results: list[dict[str, Any]]) -> dict[str, Any]:
    totals: dict[str, float] = {}
    for result in results:
        usage = result.get("usage") if isinstance(result, dict) else None
        if not isinstance(usage, dict):
            continue
        for key, value in usage.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                totals[key] = totals.get(key, 0.0) + float(value)
    if "total_tokens" not in totals and (
        "prompt_tokens" in totals or "completion_tokens" in totals
    ):
        totals["total_tokens"] = totals.get("prompt_tokens", 0.0) + totals.get(
            "completion_tokens", 0.0
        )
    return {key: int(value) if value.is_integer() else value for key, value in totals.items()}


class LiveAgentTargetExecutor:
    """Execute an agent target through the normal GenericAgent/run_agent path."""

    def __init__(
        self,
        *,
        agents_dir: Path,
        prompts_dir: Path | None = None,
        mcp_registry: McpRegistry | None = None,
        skill_registry: SkillRegistry | None = None,
        client: Any | None = None,
    ) -> None:
        self._agents_dir = Path(agents_dir)
        self._prompts_dir = Path(prompts_dir) if prompts_dir is not None else None
        self._mcp_registry = mcp_registry or McpRegistry([])
        self._skill_registry = skill_registry or SkillRegistry([])
        self._client = client
        self._owns_client = client is None
        self._registry: AgentRegistry | None = None

    def _driver(self) -> Any:
        if self._client is None:
            self._client = make_client()
        return self._client

    def _load_registry(self) -> AgentRegistry:
        if self._registry is None:
            self._registry = AgentRegistry.load(
                self._agents_dir,
                mcp_registry=self._mcp_registry,
                skill_registry=self._skill_registry,
            )
        return self._registry

    def _prompt_registry(self) -> PromptRegistry | None:
        if self._prompts_dir is None:
            return None
        return PromptRegistry.load_directory(self._prompts_dir)

    def _card(self, request: TargetRequest) -> Any:
        card = self._load_registry().get(request.target.ref)
        if card is None:
            raise EvalTargetError(
                f"agent target {request.target.ref!r} is not registered in {self._agents_dir}"
            )
        card = card.model_copy(deep=True)
        if request.overrides.model:
            card.model.name = request.overrides.model
        if request.overrides.prompt_label:
            card.prompt.label = request.overrides.prompt_label
        return card

    async def execute(self, request: TargetRequest) -> TargetResult:
        if request.workspace is not None:
            raise EvalTargetError(
                "agent eval target with a repo workspace needs sandbox support; "
                "use workflow target for workspace cases"
            )
        card = self._card(request)
        bundle = resolve_dependencies(
            card,
            self._mcp_registry,
            self._skill_registry,
            self._prompt_registry(),
        )
        factory = AgentFactory(self._driver())
        messages = build_target_messages(request)
        with request_trace(
            "eval.agent",
            session_id=f"eval:{request.definition.id}:{request.case.id}",
            input=messages,
            tags=["eval", "target:agent", card.id],
        ) as trace:
            agent = factory.build(
                card,
                bundle,
                workflow_id=request.definition.id,
                node_id="eval-target",
            )
            try:
                result = await run_agent(card, agent, messages)
            except Exception as exc:  # noqa: BLE001 - eval must record failures
                trace.update(output={"error": str(exc)})
                return TargetResult(
                    status="error",
                    error=str(exc),
                    failure_stage="target_exception",
                    trace_id=trace.trace_id,
                    trace_url=trace_url_for(trace.trace_id),
                )
            trace.update(output=result.get("output"))
            status = result.get("status") or "ok"
            mapped_status: Literal["ok", "failed", "timeout", "error"] = (
                "ok"
                if status == "ok"
                else ("timeout" if status == "timeout" else "failed")
            )
            return TargetResult(
                status=mapped_status,
                output=str(result.get("output") or ""),
                usage=dict(result.get("usage") or {}),
                trace_id=trace.trace_id,
                trace_url=trace_url_for(trace.trace_id),
                error=None if mapped_status == "ok" else f"agent status={status}",
            )

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            close = getattr(self._client, "close", None)
            if callable(close):
                result = close()
                if hasattr(result, "__await__"):
                    await result
            self._client = None


class _SeededSandboxManager:
    """SandboxManager proxy that seeds a prepared repo and captures its diff."""

    def __init__(
        self,
        inner: SandboxManager,
        source_workspace: Path | None,
    ) -> None:
        self._inner = inner
        self._source = source_workspace
        self.diff = ""
        self.seeded = False

    @property
    def config(self) -> SandboxConfig:
        return self._inner.config

    async def open(self, profile_name: str | None = None) -> SandboxSession:
        session = await self._inner.open(profile_name)
        if self._source is None:
            return session
        if session.root is None:
            await self._inner.close(session)
            raise EvalTargetError(
                "workflow eval workspace seeding requires a root-backed sandbox "
                "(local/docker backend)"
            )
        destination = session.root / "repo"
        if destination.exists():
            shutil.rmtree(destination)
        shutil.copytree(
            self._source,
            destination,
            symlinks=True,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
        )
        ensure_git_baseline(destination)
        self.seeded = True
        return session

    async def close(self, session: SandboxSession) -> None:
        if self._source is not None and session.root is not None:
            repo = session.root / "repo"
            if repo.exists():
                self.diff = workspace_diff(repo)
        await self._inner.close(session)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


_WORKFLOW_STAGE_ALIASES = {
    "bug_context": "capsule_build",
    "capsule_build": "capsule_build",
    "plan": "planner",
    "planner_local": "planner",
    "develop": "developer",
    "developer_local": "developer",
}


def _workflow_node_stage(node_id: str, entry: dict[str, Any]) -> str:
    for candidate in (entry.get("ref"), node_id):
        if not candidate:
            continue
        value = str(candidate)
        if value in _WORKFLOW_STAGE_ALIASES:
            return _WORKFLOW_STAGE_ALIASES[value]
        slug = "".join(ch if ch.isalnum() else "_" for ch in value).strip("_")
        if slug:
            return slug
    return "workflow"


class _WorkflowProgressObserver:
    """Collect partial node progress from workflow execution for diagnostics."""

    def __init__(self) -> None:
        self._nodes: dict[str, dict[str, Any]] = {}
        self.order: list[str] = []
        self.active_node_id: str | None = None

    def __call__(self, event: dict[str, Any]) -> None:
        node_id = str(event.get("node_id") or "")
        if not node_id:
            return
        entry = self._nodes.get(node_id)
        if entry is None:
            entry = {"node_id": node_id}
            self._nodes[node_id] = entry
            self.order.append(node_id)
        if "kind" in event:
            entry["kind"] = event.get("kind")
        if "ref" in event:
            entry["ref"] = event.get("ref")
        if event.get("event") == "node_started":
            self.active_node_id = node_id
            entry["status"] = "running"
            entry.pop("error", None)
            return
        if self.active_node_id == node_id:
            self.active_node_id = None
        entry["status"] = str(event.get("status") or "ok")
        error = event.get("error")
        if error:
            entry["error"] = str(error)
        else:
            entry.pop("error", None)
        usage = event.get("usage")
        if isinstance(usage, dict):
            entry["usage"] = dict(usage)
        preview = event.get("output_preview")
        if preview:
            entry["output_preview"] = str(preview)
        output_chars = event.get("output_chars")
        if isinstance(output_chars, int):
            entry["output_chars"] = output_chars

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {node_id: dict(self._nodes[node_id]) for node_id in self.order}

    def node_statuses(self) -> dict[str, str]:
        return {
            node_id: str(self._nodes[node_id].get("status") or "unknown")
            for node_id in self.order
        }

    def counts(self) -> tuple[int, int]:
        agents = sum(1 for entry in self._nodes.values() if entry.get("kind") == "agent")
        scripts = sum(1 for entry in self._nodes.values() if entry.get("kind") == "script")
        return agents, scripts

    def failure_stage(self, *, timed_out: bool) -> str | None:
        candidate: str | None = None
        if timed_out and self.active_node_id:
            candidate = self.active_node_id
        if candidate is None:
            for node_id in reversed(self.order):
                status = self._nodes[node_id].get("status")
                if status in {
                    "timeout",
                    "failed",
                    "forbidden",
                    "error",
                    "cancelled",
                    "running",
                    "denied",
                    "approval_required",
                }:
                    candidate = node_id
                    break
        if candidate is None:
            return None
        entry = self._nodes[candidate]
        stage = _workflow_node_stage(candidate, entry)
        status = str(entry.get("status") or "")
        if timed_out or status == "timeout":
            return f"{stage}_timeout"
        if status in {"cancelled", "running"}:
            return f"{stage}_failed"
        return f"{stage}_{status or 'failed'}"


class LiveWorkflowTargetExecutor:
    """Execute a workflow target through the compiled workflow graph."""

    def __init__(
        self,
        *,
        agents_dir: Path,
        workflows_dir: Path,
        prompts_dir: Path | None = None,
        scripts_dir: Path | None = None,
        mcp_registry: McpRegistry | None = None,
        skill_registry: SkillRegistry | None = None,
        sandbox_manager: SandboxManager | None = None,
        client: Any | None = None,
    ) -> None:
        self._agents_dir = Path(agents_dir)
        self._workflows_dir = Path(workflows_dir)
        self._prompts_dir = Path(prompts_dir) if prompts_dir is not None else None
        self._scripts_dir = (
            Path(scripts_dir)
            if scripts_dir is not None
            else Path(get_settings().scripts_dir)
        )
        self._mcp_registry = mcp_registry or McpRegistry([])
        self._skill_registry = skill_registry or SkillRegistry([])
        self._client = client
        self._owns_client = client is None
        self._owns_sandbox_manager = sandbox_manager is None
        self._sandbox_manager = sandbox_manager or self._default_sandbox_manager()
        self._prompts = (
            PromptRegistry.load_directory(self._prompts_dir)
            if self._prompts_dir is not None
            else None
        )
        self._scripts = (
            ScriptRegistry.load_directory(self._scripts_dir)
            if self._scripts_dir.exists()
            else ScriptRegistry([])
        )

    @staticmethod
    def _default_sandbox_manager() -> SandboxManager:
        settings = get_settings()
        base = SandboxConfig.load(settings.sandbox_config_file)
        config = base.with_overrides(
            backend=settings.sandbox_backend,
            allow_local_backend=settings.sandbox_allow_local_backend,
            namespace=settings.sandbox_namespace,
            image=settings.sandbox_image,
            runner_port=settings.sandbox_runner_port,
            startup_timeout_seconds=settings.sandbox_startup_timeout_seconds,
        )
        return SandboxManager(config)

    def _driver(self) -> Any:
        if self._client is None:
            self._client = make_client()
        return self._client

    def _load_agents(self, request: TargetRequest) -> AgentRegistry:
        base = AgentRegistry.load(
            self._agents_dir,
            mcp_registry=self._mcp_registry,
            skill_registry=self._skill_registry,
        )
        if not request.overrides.model and not request.overrides.prompt_label:
            return base
        cards = []
        for card in base.all():
            updated = card.model_copy(deep=True)
            if request.overrides.model:
                updated.model.name = request.overrides.model
            if request.overrides.prompt_label:
                updated.prompt.label = request.overrides.prompt_label
            cards.append(updated)
        return AgentRegistry.from_cards(
            cards,
            mcp_registry=self._mcp_registry,
            skill_registry=self._skill_registry,
        )

    async def execute(self, request: TargetRequest) -> TargetResult:
        agents = self._load_agents(request)
        factory = AgentFactory(self._driver())
        workflows = WorkflowRegistry.load(
            self._workflows_dir,
            agents=agents,
            factory=factory,
            mcp_registry=self._mcp_registry,
            skill_registry=self._skill_registry,
            sandbox_config=self._sandbox_manager.config,
            prompt_registry=self._prompts,
            script_registry=self._scripts,
        )
        if workflows.get(request.target.ref) is None:
            raise EvalTargetError(
                f"workflow target {request.target.ref!r} is not registered in "
                f"{self._workflows_dir}"
            )
        seeded_manager = _SeededSandboxManager(
            self._sandbox_manager, request.workspace
        )
        graph = build_graph(
            agents,
            factory,
            workflow_registry=workflows,
            mcp_registry=self._mcp_registry,
            skill_registry=self._skill_registry,
            sandbox_manager=cast(SandboxManager, seeded_manager),
            prompt_registry=self._prompts,
        )
        request_id = f"eval-{uuid.uuid4().hex[:12]}"
        conversation_id = f"eval:{request.definition.id}:{request.case.id}:{request.repeat_index}"
        observer = _WorkflowProgressObserver()
        failure_stage: str | None = None
        state = {
            "request_id": request_id,
            "conversation_id": conversation_id,
            "messages": request.messages,
            "explicit_workflow_id": request.target.ref,
        }
        config = {
            "configurable": {
                "thread_id": conversation_id,
                "user": {"service_id": "brass-eval"},
                "workflow_progress_observer": observer,
            }
        }

        def build_result(
            *,
            mapped_status: Literal["ok", "failed", "timeout", "error"],
            trace_id: str | None,
            result: dict[str, Any] | None = None,
            output: str = "",
            error: str | None = None,
            failure_stage: str | None = None,
        ) -> TargetResult:
            agent_results = [
                item
                for item in ((result or {}).get("agent_results") or [])
                if isinstance(item, dict)
            ]
            script_results = [
                item
                for item in ((result or {}).get("script_results") or [])
                if isinstance(item, dict)
            ]
            if observer.order:
                node_statuses = observer.node_statuses()
                workflow_nodes = observer.snapshot()
                agent_count, script_count = observer.counts()
            else:
                node_statuses = {
                    str(item.get("node_id") or item.get("agent_id") or index): str(
                        item.get("status") or "unknown"
                    )
                    for index, item in enumerate(script_results)
                }
                workflow_nodes = {}
                agent_count, script_count = len(agent_results), len(script_results)
            artifacts = {
                "workflow_id": request.target.ref,
                "agent_results": agent_count,
                "script_results": script_count,
                "node_statuses": node_statuses,
                "workflow_nodes": workflow_nodes,
                "active_node_id": observer.active_node_id,
                "seeded_workspace": seeded_manager.seeded,
            }
            if agent_results:
                usage = _sum_usage(agent_results)
            else:
                usage = _sum_usage(
                    [
                        {"usage": entry["usage"]}
                        for entry in workflow_nodes.values()
                        if isinstance(entry.get("usage"), dict)
                    ]
                )
            return TargetResult(
                status=mapped_status,
                output=output,
                diff=seeded_manager.diff or None,
                usage=usage,
                artifacts=artifacts,
                trace_id=trace_id,
                trace_url=trace_url_for(trace_id),
                error=error,
                failure_stage=failure_stage,
            )

        with request_trace(
            "eval.workflow",
            session_id=conversation_id,
            input=request.messages,
            tags=["eval", "target:workflow", request.target.ref],
        ) as trace:
            try:
                result = await asyncio.wait_for(
                    graph.ainvoke(state, config=config),
                    timeout=request.timeout_seconds,
                )
            except TimeoutError:
                error = f"workflow timed out after {request.timeout_seconds}s"
                failure_stage = (
                    observer.failure_stage(timed_out=True) or "workflow_timeout"
                )
                trace.update(
                    output={
                        "error": error,
                        "node_statuses": observer.node_statuses(),
                        "active_node_id": observer.active_node_id,
                    }
                )
                partial = build_result(
                    mapped_status="timeout",
                    trace_id=trace.trace_id,
                    error=error,
                    failure_stage=failure_stage,
                )
                request.partial_result = partial
                return partial
            except asyncio.CancelledError:
                error = f"workflow cancelled after {request.timeout_seconds}s"
                failure_stage = (
                    observer.failure_stage(timed_out=True) or "target_timeout"
                )
                trace.update(
                    output={
                        "error": error,
                        "node_statuses": observer.node_statuses(),
                        "active_node_id": observer.active_node_id,
                    }
                )
                request.partial_result = build_result(
                    mapped_status="timeout",
                    trace_id=trace.trace_id,
                    error=error,
                    failure_stage=failure_stage,
                )
                raise
            except Exception as exc:  # noqa: BLE001 - eval records failures
                error = f"{type(exc).__name__}: {exc}"
                trace.update(
                    output={
                        "error": error,
                        "node_statuses": observer.node_statuses(),
                        "active_node_id": observer.active_node_id,
                    }
                )
                return build_result(
                    mapped_status="error",
                    trace_id=trace.trace_id,
                    error=error,
                    failure_stage="workflow_exception",
                )
            trace.update(output=result.get("final"))
        raw_status = str(result.get("status") or "failed")
        mapped_status: Literal["ok", "failed", "timeout", "error"] = (
            "ok"
            if raw_status == "ok"
            else ("timeout" if raw_status == "timeout" else "failed")
        )
        output = str(result.get("final") or "")
        if mapped_status == "ok":
            failure_stage = None
        elif mapped_status == "timeout":
            failure_stage = observer.failure_stage(timed_out=True) or "workflow_timeout"
        else:
            failure_stage = (
                observer.failure_stage(timed_out=False) or "workflow_failed"
            )
        return build_result(
            mapped_status=mapped_status,
            trace_id=trace.trace_id,
            result=result,
            output=output,
            error=(
                None
                if mapped_status == "ok"
                else (output or f"workflow status={raw_status}")
            ),
            failure_stage=failure_stage,
        )

    async def aclose(self) -> None:
        if self._owns_sandbox_manager and self._sandbox_manager is not None:
            await self._sandbox_manager.close_all()
        if self._owns_client and self._client is not None:
            close = getattr(self._client, "close", None)
            if callable(close):
                result = close()
                if hasattr(result, "__await__"):
                    await result
            self._client = None


def build_target_executor(
    *,
    target_type: str,
    agents_dir: Path,
    prompts_dir: Path | None = None,
    workflows_dir: Path | None = None,
    scripts_dir: Path | None = None,
    mcp_registry: McpRegistry | None = None,
    skill_registry: SkillRegistry | None = None,
    sandbox_manager: SandboxManager | None = None,
    client: Any | None = None,
) -> TargetExecutor:
    if target_type == "agent":
        return LiveAgentTargetExecutor(
            agents_dir=agents_dir,
            prompts_dir=prompts_dir,
            mcp_registry=mcp_registry,
            skill_registry=skill_registry,
            client=client,
        )
    if target_type == "workflow":
        if workflows_dir is None:
            raise EvalTargetError("workflow target requires workflows_dir")
        return LiveWorkflowTargetExecutor(
            agents_dir=agents_dir,
            workflows_dir=workflows_dir,
            prompts_dir=prompts_dir,
            scripts_dir=scripts_dir,
            mcp_registry=mcp_registry,
            skill_registry=skill_registry,
            sandbox_manager=sandbox_manager,
            client=client,
        )
    raise EvalTargetError(f"unsupported eval target type: {target_type!r}")
