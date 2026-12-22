import copy
from types import SimpleNamespace

from app.agents.registry import AgentCard, AgentRegistry
from app.config import RoutingSettings, get_settings
from app.orchestration.router import Router
from app.orchestration.workflows import WorkflowRegistryManager
from app.persistence.registry import RegistryKind, RegistryRecord
from app.security.context import UserContext
from app.security.policy import Authorizer, SecurityPolicy
from app.services.langfuse import resolve_prompt
from app.services.model_aliases import ModelAlias, ModelAliasRegistry
from app.services.prompts import PromptDefinition, PromptRegistry
from app.services.registry_runtime import (
    YAML_INITIAL_SEED_KEY,
    RegistryManager,
    build_core_snapshot,
    collect_yaml_records,
    seed_registry_store_from_yaml,
)
from app.services.sandbox import SandboxConfig, SandboxManager
from tests.test_registry_store import FakeRegistryStore, _core_records


def _extended_records() -> list[RegistryRecord]:
    sandbox_globals = SandboxConfig().model_dump(mode="json")
    sandbox_globals.pop("profiles", None)
    sandbox_globals["namespace"] = "db-sandbox"
    return [
        RegistryRecord(
            kind=RegistryKind.SECURITY_POLICY,
            id="default",
            spec=SecurityPolicy(
                default="allow",
                approval_required=["db:tool"],
            ).model_dump(mode="json"),
            source="test",
            updated_by="test",
        ),
        RegistryRecord(
            kind=RegistryKind.PROMPT,
            id="a",
            spec=PromptDefinition(id="a", body="DB prompt").model_dump(mode="json"),
            source="test",
            updated_by="test",
        ),
        RegistryRecord(
            kind=RegistryKind.MODEL_ALIAS,
            id="alias-a",
            spec=ModelAlias(id="alias-a", description="v1").model_dump(mode="json"),
            source="test",
            updated_by="test",
        ),
        RegistryRecord(
            kind=RegistryKind.ROUTING_SETTINGS,
            id="default",
            spec=RoutingSettings(
                _env_file=None,
                enabled=True,
                k=7,
                sim_threshold=0.42,
            ).model_dump(mode="json"),
            source="test",
            updated_by="test",
        ),
        RegistryRecord(
            kind=RegistryKind.SANDBOX_SETTINGS,
            id="default",
            spec=sandbox_globals,
            source="test",
            updated_by="test",
        ),
    ]


def test_collect_yaml_records_includes_extended_configs():
    settings = get_settings()
    records = collect_yaml_records(settings)

    assert {record.kind for record in records} == set(RegistryKind)
    by_key = {(record.kind, record.id): record for record in records}

    policy = by_key[(RegistryKind.SECURITY_POLICY, "default")]
    assert policy.spec["default"] == "deny"
    assert "sandbox:exec" in policy.spec["approval_required"]

    prompt = by_key[(RegistryKind.PROMPT, "general_assistant")]
    assert "General Assistant" in prompt.spec["body"]

    assert (RegistryKind.MODEL_ALIAS, settings.default_model) in by_key
    routing = by_key[(RegistryKind.ROUTING_SETTINGS, "default")]
    assert routing.spec["embedding_model"] == settings.routing.embedding_model
    sandbox = by_key[(RegistryKind.SANDBOX_SETTINGS, "default")]
    assert sandbox.spec["namespace"] == "brass-sandboxes"
    assert "brass-sandbox-github" in sandbox.spec["allowed_secrets"]


def test_build_snapshot_extended_fallbacks():
    base_policy = SecurityPolicy(approval_required=["fallback:tool"])
    base_prompts = PromptRegistry.from_definitions(
        [PromptDefinition(id="a", body="fallback prompt")]
    )
    base_routing = RoutingSettings(_env_file=None, enabled=True, k=4)
    base_sandbox = SandboxConfig(namespace="base-ns", allowed_secrets=[])

    snapshot = build_core_snapshot(
        [],
        base_sandbox_config=base_sandbox,
        base_security_policy=base_policy,
        base_prompts=base_prompts,
        base_routing_settings=base_routing,
        sandbox_overrides={"namespace": "override-ns"},
        default_model="fallback-model",
    )

    assert snapshot.security_policy.approval_required == ["fallback:tool"]
    assert snapshot.prompts.get("a").body == "fallback prompt"
    assert snapshot.routing_settings.enabled is True
    assert snapshot.routing_settings.k == 4
    assert snapshot.sandbox_config.namespace == "override-ns"
    assert snapshot.model_aliases.get("fallback-model") is not None


def test_extended_records_override_fallbacks_and_prompt_resolution(monkeypatch, tmp_path):
    (tmp_path / "a.md").write_text("file prompt")
    monkeypatch.setattr(
        "app.services.langfuse.get_settings",
        lambda: type("S", (), {"prompts_dir": tmp_path})(),
    )
    monkeypatch.setattr("app.services.langfuse.get_tracing_client", lambda: None)

    records = _core_records() + _extended_records()
    snapshot = build_core_snapshot(
        records,
        base_sandbox_config=SandboxConfig(namespace="fallback-ns"),
        base_security_policy=SecurityPolicy(approval_required=["fallback:tool"]),
        base_prompts=PromptRegistry.from_definitions(
            [PromptDefinition(id="a", body="fallback prompt")]
        ),
        base_routing_settings=RoutingSettings(_env_file=None, k=1),
    )

    assert snapshot.security_policy.approval_required == ["db:tool"]
    assert snapshot.prompts.get("a").body == "DB prompt"
    assert snapshot.model_aliases.get("alias-a").description == "v1"
    assert snapshot.routing_settings.k == 7
    assert snapshot.sandbox_config.namespace == "db-sandbox"

    card = AgentCard(id="a", name="A", prompt={"provider": "local"})
    assert resolve_prompt(card, snapshot.prompts) == "DB prompt"
    assert resolve_prompt(card) == "file prompt"


async def test_versioned_seed_marker_populates_extended_kinds_over_a21_seed():
    store = FakeRegistryStore()
    settings = get_settings()
    records = collect_yaml_records(settings)
    agent_record = next(
        record
        for record in records
        if record.kind == RegistryKind.AGENT and record.id == "general_assistant"
    )
    edited_spec = copy.deepcopy(agent_record.spec)
    edited_spec["description"] = "a2.1 edit"
    await store.seed_once(
        "yaml_initial",
        [
            RegistryRecord(
                kind=RegistryKind.AGENT,
                id="general_assistant",
                spec=edited_spec,
                source="api",
                updated_by="admin:alice",
            )
        ],
    )
    assert await store.has_seed("yaml_initial")

    result = await seed_registry_store_from_yaml(store, settings)

    assert result.ran is True
    assert result.inserted > 0
    assert await store.has_seed(YAML_INITIAL_SEED_KEY)
    for kind in (
        RegistryKind.SECURITY_POLICY,
        RegistryKind.PROMPT,
        RegistryKind.MODEL_ALIAS,
        RegistryKind.ROUTING_SETTINGS,
        RegistryKind.SANDBOX_SETTINGS,
    ):
        assert await store.list_records(kind) != []
    agent = await store.get(RegistryKind.AGENT, "general_assistant")
    assert agent is not None
    assert agent.spec["description"] == "a2.1 edit"

    second = await seed_registry_store_from_yaml(store, settings)
    assert second.ran is False


def test_prompt_empty_sources_fall_through(monkeypatch, tmp_path):
    card = AgentCard(id="a", name="A", prompt={"provider": "langfuse"})
    client = SimpleNamespace(
        get_prompt=lambda *_args, **_kwargs: SimpleNamespace(prompt="")
    )
    monkeypatch.setattr("app.services.langfuse.get_tracing_client", lambda: client)
    monkeypatch.setattr(
        "app.services.langfuse.get_settings",
        lambda: SimpleNamespace(prompts_dir=tmp_path),
    )
    stored = PromptRegistry.from_definitions(
        [PromptDefinition(id="a", body="stored prompt")]
    )

    assert resolve_prompt(card, stored) == "stored prompt"

    (tmp_path / "a.md").write_text("")
    assert resolve_prompt(card, None) == "You are A."


def test_prompt_and_alias_registries_honor_include_disabled():
    prompts = [
        PromptDefinition(id="on", body="on"),
        PromptDefinition(id="off", body="off", enabled=False),
    ]
    assert PromptRegistry.from_definitions(prompts).get("off") is None
    assert PromptRegistry.from_definitions(prompts, include_disabled=True).get("off")

    aliases = [
        ModelAlias(id="on"),
        ModelAlias(id="off", enabled=False),
    ]
    assert ModelAliasRegistry.from_aliases(aliases).get("off") is None
    assert ModelAliasRegistry.from_aliases(aliases, include_disabled=True).get("off")


async def test_router_disabled_gate_falls_back_to_tier0():
    class _FailingEmbeddings:
        async def embed_query(self, _text):
            raise AssertionError("vector routing should not run when disabled")

    class _Index:
        def __len__(self):
            return 1

    registry = AgentRegistry([AgentCard(id="a", name="A", routable=True)])
    router = Router(
        registry,
        _FailingEmbeddings(),
        _Index(),
        RoutingSettings(_env_file=None, enabled=False),
    )

    decision, extra = await router.route(
        [{"role": "user", "content": "unmatched request"}],
        explicit=None,
        sticky=None,
    )

    assert decision.reason == "priority_fallback"
    assert extra == {}


async def test_extended_reload_updates_live_runtime_and_keeps_last_good(tmp_path):
    store = FakeRegistryStore()
    await store.seed(_core_records() + _extended_records())
    base_sandbox = SandboxConfig()
    base_policy = SecurityPolicy()
    authorizer = Authorizer(base_policy)
    workflow_manager = WorkflowRegistryManager(
        directory=tmp_path,
        agents=AgentRegistry([]),
        authorizer=authorizer,
        sandbox_config=base_sandbox,
    )
    sandbox_manager = SandboxManager(base_sandbox)
    manager = RegistryManager(
        store=store,
        base_sandbox_config=base_sandbox,
        authorizer=authorizer,
        workflow_manager=workflow_manager,
        sandbox_manager=sandbox_manager,
        base_security_policy=base_policy,
        base_prompts=PromptRegistry([]),
        base_routing_settings=RoutingSettings(_env_file=None, enabled=True, k=1),
    )

    user = UserContext(service_id="svc")
    snapshot = await manager.load()
    assert authorizer.policy.approval_required == ["db:tool"]
    assert authorizer.can_use_tool(user, "srv", "tool") is True
    assert authorizer.requires_approval("db", "tool") is True
    assert manager.prompts.get("a").body == "DB prompt"
    assert manager.routing_settings.k == 7
    assert sandbox_manager.config.namespace == "db-sandbox"
    assert manager.current.model_aliases.get("alias-a") is not None

    policy_spec = copy.deepcopy(snapshot.security_policy.model_dump(mode="json"))
    policy_spec["default"] = "deny"
    policy_spec["approval_required"] = ["changed:tool"]
    await store.update(
        RegistryKind.SECURITY_POLICY,
        "default",
        spec=policy_spec,
        source="api",
        updated_by="admin:alice",
    )
    await store.update(
        RegistryKind.PROMPT,
        "a",
        spec=PromptDefinition(id="a", body="DB prompt v2").model_dump(mode="json"),
        source="api",
        updated_by="admin:alice",
    )
    routing_spec = dict(
        RoutingSettings(_env_file=None, enabled=True, k=11).model_dump(mode="json")
    )
    await store.update(
        RegistryKind.ROUTING_SETTINGS,
        "default",
        spec=routing_spec,
        source="api",
        updated_by="admin:alice",
    )
    sandbox_spec = dict(sandbox_manager.config.model_dump(mode="json"))
    sandbox_spec.pop("profiles", None)
    sandbox_spec["namespace"] = "db-sandbox-2"
    await store.update(
        RegistryKind.SANDBOX_SETTINGS,
        "default",
        spec=sandbox_spec,
        source="api",
        updated_by="admin:alice",
    )
    await store.update(
        RegistryKind.MODEL_ALIAS,
        "alias-a",
        spec=ModelAlias(id="alias-a", description="v2").model_dump(mode="json"),
        source="api",
        updated_by="admin:alice",
    )

    await manager.reload()
    assert manager.last_error is None
    assert authorizer.policy.approval_required == ["changed:tool"]
    assert authorizer.can_use_tool(user, "srv", "tool") is False
    assert authorizer.requires_approval("changed", "tool") is True
    assert not authorizer.requires_approval("db", "tool")
    assert manager.prompts.get("a").body == "DB prompt v2"
    assert (
        resolve_prompt(
            AgentCard(id="a", name="A", prompt={"provider": "local"}),
            manager.prompts,
        )
        == "DB prompt v2"
    )
    assert manager.routing_settings.k == 11
    assert sandbox_manager.config.namespace == "db-sandbox-2"
    assert manager.current.model_aliases.get("alias-a").description == "v2"

    await store.update(
        RegistryKind.SECURITY_POLICY,
        "default",
        spec={"default": "invalid"},
        source="api",
        updated_by="admin:alice",
    )
    kept = await manager.reload()
    assert manager.last_error is not None
    assert kept is manager.current
    assert authorizer.policy.approval_required == ["changed:tool"]
    assert authorizer.can_use_tool(user, "srv", "tool") is False
    assert manager.prompts.get("a").body == "DB prompt v2"
    assert manager.routing_settings.k == 11
    assert sandbox_manager.config.namespace == "db-sandbox-2"
