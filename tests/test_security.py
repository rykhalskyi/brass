import json
import logging
from pathlib import Path

import pytest

from app.config import Settings, get_settings
from app.security.auth import AuthenticationError, Authenticator
from app.security.context import UserContext
from app.security.policy import AccessRule, Authorizer, SecurityPolicy
from app.services.audit import arguments_digest, audit_tool_call


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_disabled_authenticator_is_anonymous():
    user = Authenticator.disabled().authenticate({})

    assert user.auth_method == "disabled"
    assert not user.is_authenticated
    assert user.actor == "anonymous"


def test_authenticator_requires_valid_bearer():
    auth = Authenticator.from_settings(
        _settings(brass_auth_enabled=True, brass_api_token="secret-token")
    )

    with pytest.raises(AuthenticationError):
        auth.authenticate({})
    with pytest.raises(AuthenticationError):
        auth.authenticate({"Authorization": "Bearer wrong"})
    with pytest.raises(AuthenticationError):
        auth.authenticate({"Authorization": "Basic secret-token"})

    user = auth.authenticate({"authorization": "Bearer secret-token"})

    assert user.service_id == "default"
    assert user.auth_method == "bearer"
    assert user.actor == "service:default"


def test_authenticator_supports_per_client_tokens():
    auth = Authenticator.from_settings(
        _settings(brass_auth_enabled=True, brass_api_tokens="ci:tok-1, cli:tok-2")
    )

    assert auth.authenticate({"Authorization": "Bearer tok-1"}).service_id == "ci"
    assert auth.authenticate({"Authorization": "Bearer tok-2"}).service_id == "cli"


def test_authenticator_parses_trusted_forwarded_identity():
    auth = Authenticator.from_settings(
        _settings(
            brass_auth_enabled=True,
            brass_api_tokens="openwebui:secret",
            brass_forwarded_identity_clients="openwebui",
        )
    )

    user = auth.authenticate(
        {
            "Authorization": "Bearer secret",
            "X-OpenWebUI-User-Id": "u-1",
            "X-OpenWebUI-User-Email": "u1@example.com",
            "X-OpenWebUI-User-Name": "Alice",
            "X-OpenWebUI-User-Role": "admin",
        }
    )

    assert user.user_id == "u-1"
    assert user.email == "u1@example.com"
    assert user.name == "Alice"
    assert user.role == "admin"
    assert user.service_id == "openwebui"
    assert user.auth_method == "forwarded"
    assert user.actor == "user:u-1"


def test_forwarded_identity_ignored_when_not_trusted_or_missing_id():
    untrusted = Authenticator.from_settings(
        _settings(brass_auth_enabled=True, brass_api_token="secret")
    )
    trusted = Authenticator.from_settings(
        _settings(
            brass_auth_enabled=True,
            brass_api_tokens="openwebui:secret",
            brass_forwarded_identity_clients="openwebui",
        )
    )

    user = untrusted.authenticate(
        {"Authorization": "Bearer secret", "X-OpenWebUI-User-Id": "u-1"}
    )
    assert user.user_id is None
    assert user.auth_method == "bearer"

    service_user = trusted.authenticate({"Authorization": "Bearer secret"})
    assert service_user.user_id is None
    assert service_user.auth_method == "bearer"


def test_untrusted_service_token_cannot_spoof_forwarded_identity():
    auth = Authenticator.from_settings(
        _settings(
            brass_auth_enabled=True,
            brass_api_tokens="openwebui:owui-token,ci:ci-token",
            brass_forwarded_identity_clients="openwebui",
        )
    )

    ci = auth.authenticate(
        {
            "Authorization": "Bearer ci-token",
            "X-OpenWebUI-User-Id": "victim",
            "X-OpenWebUI-User-Role": "admin",
        }
    )
    assert ci.user_id is None
    assert ci.role is None
    assert ci.service_id == "ci"
    assert ci.auth_method == "bearer"


def test_auth_enabled_without_tokens_is_rejected():
    with pytest.raises(ValueError):
        Authenticator.from_settings(_settings(brass_auth_enabled=True))


def test_auth_settings_while_disabled_are_rejected():
    with pytest.raises(ValueError):
        Authenticator.from_settings(
            _settings(brass_auth_enabled=False, brass_api_token="secret")
        )


def test_unknown_forwarded_identity_client_is_rejected():
    with pytest.raises(ValueError):
        Authenticator.from_settings(
            _settings(
                brass_auth_enabled=True,
                brass_api_tokens="openwebui:secret",
                brass_forwarded_identity_clients="openwebui,other",
            )
        )


def test_policy_layers_overrides_and_deny_precedence():
    policy = SecurityPolicy(
        default="deny",
        authenticated=AccessRule(agents=["*"], tools=["ragatool:*", "pullini:*"]),
        users={
            "alice": AccessRule(
                tools=["pullini:get_page"],
                deny_agents=["infrastructure_expert"],
            )
        },
        roles={"admin": AccessRule(agents=["*"], tools=["*"])},
        services={
            "ci": AccessRule(
                tools=["pullini:*"], deny_tools=["pullini:delete_artifact"]
            )
        },
        approval_required=["pullini:delete_*"],
    )
    authz = Authorizer(policy)

    alice = UserContext(user_id="alice", role="user", service_id="default")
    assert authz.can_use_agent(alice, "general_assistant")
    assert not authz.can_use_agent(alice, "infrastructure_expert")
    # The user override replaces the authenticated tool allow-list.
    assert not authz.can_use_tool(alice, "ragatool", "query_collection")
    assert authz.can_use_tool(alice, "pullini", "get_page")
    assert not authz.can_use_tool(alice, "pullini", "list_pages")

    admin = UserContext(user_id="root", role="admin", service_id="default")
    assert authz.can_use_agent(admin, "infrastructure_expert")
    assert authz.can_use_tool(admin, "pullini", "list_pages")

    ci = UserContext(service_id="ci")
    assert authz.can_use_tool(ci, "pullini", "list_pages")
    assert not authz.can_use_tool(ci, "pullini", "delete_artifact")
    assert not authz.can_use_tool(ci, "ragatool", "query_collection")

    assert authz.requires_approval("pullini", "delete_artifact")
    assert not authz.requires_approval("pullini", "get_page")


def test_explicit_empty_allow_list_restricts_access():
    policy = SecurityPolicy(
        default="deny",
        authenticated=AccessRule(agents=["*"], tools=["*"]),
        services={"ci": AccessRule(tools=[])},
    )
    authz = Authorizer(policy)

    ci = UserContext(service_id="ci")
    assert not authz.can_use_tool(ci, "ragatool", "query_collection")
    assert not authz.can_use_tool(ci, "pullini", "get_page")


def test_authorizer_enforce_false_bypasses_access_but_not_approval():
    policy = SecurityPolicy(
        default="deny",
        approval_required=["pullini:*delete*"],
    )
    authz = Authorizer(policy, enforce=False)
    anonymous = UserContext()

    assert authz.can_use_agent(anonymous, "general_assistant")
    assert authz.can_use_tool(anonymous, "ragatool", "query_collection")
    assert authz.requires_approval("pullini", "delete_artifact")


def test_policy_load_missing_file_defaults_to_deny(tmp_path: Path):
    policy = SecurityPolicy.load(tmp_path / "missing.yaml")
    authz = Authorizer(policy)

    assert policy.default == "deny"
    assert not authz.can_use_agent(
        UserContext(user_id="u", auth_method="forwarded"), "general_assistant"
    )


def test_shipped_security_policy_allows_current_read_write_tools_only():
    policy = SecurityPolicy.load(get_settings().security_policy_file)
    authz = Authorizer(policy)
    user = UserContext(user_id="u", auth_method="forwarded")

    assert authz.can_use_agent(user, "general_assistant")
    assert authz.can_use_tool(user, "ragatool", "query_collection")
    assert authz.can_use_tool(user, "pullini", "get_page")
    assert authz.can_use_tool(user, "pullini", "store_artifact")
    assert not authz.can_use_tool(user, "pullini", "delete_artifact")
    assert authz.requires_approval("pullini", "delete_artifact")


def test_arguments_digest_is_stable_and_not_reversible():
    first = arguments_digest({"b": 2, "a": 1, "token": "TOP_SECRET"})
    second = arguments_digest({"token": "TOP_SECRET", "a": 1, "b": 2})

    assert first == second
    assert len(first) == 64
    assert "TOP_SECRET" not in first


def test_audit_tool_call_emits_fields_without_secret_arguments(caplog):
    user = UserContext(user_id="alice", auth_method="forwarded")

    with caplog.at_level(logging.INFO, logger="brass.audit"):
        record = audit_tool_call(
            request_id="req-1",
            conversation_id="conv-1",
            agent_id="general_assistant",
            user=user,
            server="ragatool",
            tool="query_collection",
            arguments={"query_text": "TOP_SECRET", "api_key": "secret-key"},
            outcome="ok",
            latency_ms=12.3456,
        )

    assert record["actor"] == "user:alice"
    assert record["server"] == "ragatool"
    assert record["tool"] == "query_collection"
    assert record["outcome"] == "ok"
    assert record["latency_ms"] == 12.346
    assert record["args_digest"] == arguments_digest(
        {"query_text": "TOP_SECRET", "api_key": "secret-key"}
    )

    [log_record] = [r for r in caplog.records if r.name == "brass.audit"]
    message = log_record.getMessage()
    assert "TOP_SECRET" not in message
    assert "secret-key" not in message
    assert "api_key" not in message
    payload = json.loads(message.removeprefix("audit "))
    assert payload["request_id"] == "req-1"
    assert payload["conversation_id"] == "conv-1"
    assert payload["agent_id"] == "general_assistant"


def test_audit_sanitizes_tool_name_and_reason():
    record = audit_tool_call(
        request_id="r",
        conversation_id="c",
        agent_id="a",
        user=UserContext(),
        server="srv",
        tool="x" * 500 + "\n",
        arguments={},
        outcome="approval_required",
        latency_ms=1,
        reason="line1\nline2" + "y" * 500,
    )

    assert len(record["tool"]) == 128
    assert "\n" not in record["reason"]
    assert len(record["reason"]) == 200
