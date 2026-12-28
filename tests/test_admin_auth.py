import json
import logging

import pytest
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.api import admin as admin_api
from app.api.admin import admin_route, create_admin_router
from app.config import Settings, get_settings
from app.main import app as brass_app
from app.security.admin import (
    ADMIN_REQUIRED_ROLE_ATTR,
    AdminAuthenticationError,
    AdminAuthenticator,
    AdminAuthorizationError,
    AdminAuthorizer,
    AdminPrincipal,
    AdminRole,
    require_admin,
    require_admin_identity,
)
from app.security.auth import AuthenticationError
from app.services.audit import audit_admin_action


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def _auth(tokens: str, **overrides) -> AdminAuthenticator:
    return AdminAuthenticator.from_settings(
        _settings(brass_admin_tokens=tokens, **overrides)
    )


def _admin_test_app(auth: AdminAuthenticator) -> FastAPI:
    test_app = FastAPI()
    test_app.state.admin_authenticator = auth

    @test_app.exception_handler(AuthenticationError)
    async def _authentication_error(_: Request, exc: AuthenticationError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": exc.message},
            headers=exc.headers,
        )

    @test_app.exception_handler(AdminAuthorizationError)
    async def _admin_authorization_error(
        _: Request, exc: AdminAuthorizationError
    ) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"error": exc.message})

    router = create_admin_router()

    @admin_route(router, "/viewer", methods=["GET"], role=AdminRole.VIEWER)
    async def viewer_endpoint() -> dict[str, bool]:
        return {"ok": True}

    @admin_route(router, "/operator", methods=["GET"], role=AdminRole.OPERATOR)
    async def operator_endpoint() -> dict[str, bool]:
        return {"ok": True}

    @admin_route(router, "/admin", methods=["GET"], role=AdminRole.ADMIN)
    async def admin_endpoint() -> dict[str, bool]:
        return {"ok": True}

    test_app.include_router(router)
    return test_app


def _admin_roles_in_route(route) -> list[AdminRole]:
    roles: list[AdminRole] = []
    for dependency in route.dependant.dependencies:
        role = getattr(dependency.call, ADMIN_REQUIRED_ROLE_ATTR, None)
        if isinstance(role, AdminRole):
            roles.append(role)
    return roles


def _iter_app_routes(routes):
    for route in routes:
        original = getattr(route, "original_router", None)
        if original is not None:
            yield from _iter_app_routes(original.routes)
        elif hasattr(route, "dependant"):
            yield route


_USER_CONTEXT_PATHS = ("/api/approvals", "/api/conversations", "/api/chat")


def _assert_app_admin_routes_guarded(app: FastAPI) -> None:
    for route in _iter_app_routes(app.routes):
        path = getattr(route, "path", "")
        if not path.startswith("/api/") or path.startswith(_USER_CONTEXT_PATHS):
            continue
        assert _admin_roles_in_route(route), f"admin route {path} missing role dependency"


def test_admin_tokens_are_secret_and_not_in_repr_or_errors():
    settings = _settings(brass_admin_tokens="alice:admin:top-secret-token")

    assert "top-secret-token" not in repr(settings)
    assert "top-secret-token" not in str(settings)

    with pytest.raises(ValueError) as excinfo:
        AdminAuthenticator.from_settings(
            _settings(brass_admin_tokens="alice:superadmin:top-secret-token")
        )
    assert "top-secret-token" not in str(excinfo.value)


def test_parses_roles_and_authenticates_without_leaking_tokens():
    auth = _auth("alice:viewer:tok-a,bob:operator:tok-b,carol:admin:tok-c")

    assert auth.enabled
    assert auth.authenticate({"Authorization": "Bearer tok-a"}) == AdminPrincipal(
        "alice", AdminRole.VIEWER
    )
    assert auth.authenticate({"authorization": "Bearer tok-b"}) == AdminPrincipal(
        "bob", AdminRole.OPERATOR
    )
    assert auth.authenticate({"Authorization": "Bearer tok-c"}) == AdminPrincipal(
        "carol", AdminRole.ADMIN
    )
    assert "tok-a" not in repr(auth)


def test_admin_role_hierarchy_and_authorizer():
    assert AdminRole.ADMIN.allows(AdminRole.OPERATOR)
    assert AdminRole.OPERATOR.allows(AdminRole.VIEWER)
    assert not AdminRole.VIEWER.allows(AdminRole.OPERATOR)

    authorizer = AdminAuthorizer()
    viewer = AdminPrincipal("alice", AdminRole.VIEWER)
    assert authorizer.can(viewer, AdminRole.VIEWER)
    assert not authorizer.can(viewer, AdminRole.OPERATOR)


def test_colon_token_and_rotation_entries_work():
    auth = _auth("alice:admin:old:secret,alice:admin:new:secret")

    assert auth.authenticate({"Authorization": "Bearer old:secret"}).id == "alice"
    assert auth.authenticate({"Authorization": "Bearer new:secret"}).role == AdminRole.ADMIN


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("alice:owner:tok", "unknown role"),
        ("alice:admin", "must be principal_id:role:token"),
        (":admin:tok", "must be principal_id:role:token"),
        ("alice:admin:", "must be principal_id:role:token"),
        ("bad/id:admin:tok", "invalid principal id"),
        ("a" * 65 + ":admin:tok", "invalid principal id"),
        ("alice:admin:tok,alice:viewer:tok2", "conflicting roles"),
        ("alice:admin:tok,bob:admin:tok", "duplicates an admin token"),
    ],
)
def test_invalid_admin_token_config_is_rejected(raw, message):
    with pytest.raises(ValueError, match=message):
        _auth(raw)


def test_admin_token_collision_with_request_tokens_is_rejected():
    with pytest.raises(ValueError, match="collides"):
        AdminAuthenticator.from_settings(
            _settings(
                brass_admin_tokens="alice:admin:shared-secret",
                brass_api_token="shared-secret",
            )
        )
    with pytest.raises(ValueError, match="collides"):
        AdminAuthenticator.from_settings(
            _settings(
                brass_admin_tokens="alice:admin:shared-secret",
                brass_api_tokens="openwebui:shared-secret",
            )
        )


@pytest.mark.parametrize("value", [None, ""])
def test_unset_admin_tokens_fail_closed(value):
    auth = AdminAuthenticator.from_settings(
        _settings(brass_admin_tokens=value)
    )

    assert not auth.enabled
    with pytest.raises(AdminAuthenticationError) as excinfo:
        auth.authenticate({})
    assert excinfo.value.reason == "admin_auth_disabled"
    assert excinfo.value.status_code == 401


def test_admin_auth_is_independent_of_request_auth_setting():
    auth = AdminAuthenticator.from_settings(
        _settings(
            brass_auth_enabled=False,
            brass_admin_tokens="alice:admin:tok",
        )
    )

    assert auth.enabled
    assert auth.authenticate({"Authorization": "Bearer tok"}).id == "alice"


def test_forwarded_identity_headers_are_ignored_by_admin_auth():
    auth = _auth("alice:viewer:tok")

    principal = auth.authenticate(
        {
            "Authorization": "Bearer tok",
            "X-OpenWebUI-User-Id": "root",
            "X-OpenWebUI-User-Role": "admin",
            "X-OpenWebUI-User-Email": "root@example.com",
        }
    )

    assert principal == AdminPrincipal("alice", AdminRole.VIEWER)


def test_missing_and_invalid_admin_bearer_reasons():
    auth = _auth("alice:admin:tok")

    with pytest.raises(AdminAuthenticationError) as missing:
        auth.authenticate({"Authorization": "Basic tok"})
    assert missing.value.reason == "missing_token"

    with pytest.raises(AdminAuthenticationError) as invalid:
        auth.authenticate({"Authorization": "Bearer wrong"})
    assert invalid.value.reason == "invalid_token"


def test_role_matrix_and_401_403_responses():
    auth = _auth(
        "alice:viewer:viewer-token,bob:operator:operator-token,carol:admin:admin-token"
    )
    client = TestClient(_admin_test_app(auth))

    assert client.get("/api/viewer").status_code == 401
    assert client.get(
        "/api/viewer", headers={"Authorization": "Bearer wrong"}
    ).status_code == 401

    viewer = {"Authorization": "Bearer viewer-token"}
    assert client.get("/api/viewer", headers=viewer).status_code == 200
    assert client.get("/api/operator", headers=viewer).status_code == 403
    assert client.get("/api/admin", headers=viewer).status_code == 403

    operator = {"Authorization": "Bearer operator-token"}
    assert client.get("/api/viewer", headers=operator).status_code == 200
    assert client.get("/api/operator", headers=operator).status_code == 200
    assert client.get("/api/admin", headers=operator).status_code == 403

    admin = {"Authorization": "Bearer admin-token"}
    assert client.get("/api/viewer", headers=admin).status_code == 200
    assert client.get("/api/operator", headers=admin).status_code == 200
    assert client.get("/api/admin", headers=admin).status_code == 200


def test_forwarded_headers_cannot_escalate_admin_role():
    auth = _auth("alice:viewer:viewer-token")
    client = TestClient(_admin_test_app(auth))

    response = client.get(
        "/api/admin",
        headers={
            "Authorization": "Bearer viewer-token",
            "X-OpenWebUI-User-Id": "root",
            "X-OpenWebUI-User-Role": "admin",
        },
    )

    assert response.status_code == 403


def test_admin_auth_failures_and_role_denials_are_audited_without_tokens(caplog):
    auth = _auth("alice:viewer:viewer-token")
    client = TestClient(_admin_test_app(auth))

    with caplog.at_level(logging.INFO, logger="brass.audit"):
        client.get("/api/viewer")
        client.get(
            "/api/viewer", headers={"Authorization": "Bearer wrong-secret-token"}
        )
        client.get("/api/admin", headers={"Authorization": "Bearer viewer-token"})

    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "brass.audit"
    ]
    payloads = [json.loads(message.removeprefix("audit ")) for message in messages]
    events = {(payload["event"], payload["outcome"], payload["reason"]) for payload in payloads}

    assert ("admin_auth", "denied", "missing_token") in events
    assert ("admin_auth", "denied", "invalid_token") in events
    assert ("admin_authorization", "denied", "insufficient_role") in events
    denial = next(
        payload for payload in payloads if payload["event"] == "admin_authorization"
    )
    assert denial["actor"] == "admin:alice"
    assert denial["role"] == "viewer"
    assert all("wrong-secret-token" not in message for message in messages)
    assert all("viewer-token" not in message for message in messages)


def test_disabled_admin_auth_fails_closed_without_per_request_audit(caplog):
    client = TestClient(_admin_test_app(AdminAuthenticator.disabled()))

    with caplog.at_level(logging.INFO, logger="brass.audit"):
        response = client.get(
            "/api/viewer", headers={"Authorization": "Bearer anything"}
        )

    assert response.status_code == 401
    assert response.json() == {"error": "unauthorized"}
    assert [r for r in caplog.records if r.name == "brass.audit"] == []


class _PlainErrorAuthenticator:
    enabled = True

    def authenticate(self, headers):
        raise AuthenticationError("invalid bearer token")


def test_plain_authentication_error_is_audited(caplog):
    client = TestClient(_admin_test_app(_PlainErrorAuthenticator()))  # type: ignore[arg-type]

    with caplog.at_level(logging.INFO, logger="brass.audit"):
        response = client.get(
            "/api/viewer", headers={"Authorization": "Bearer bad-admin-token"}
        )

    assert response.status_code == 401
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "brass.audit"
    ]
    payloads = [json.loads(message.removeprefix("audit ")) for message in messages]
    assert any(
        payload["event"] == "admin_auth"
        and payload["outcome"] == "denied"
        and payload["reason"] == "authentication_failed"
        for payload in payloads
    )
    assert all("bad-admin-token" not in message for message in messages)


def test_admin_routes_must_declare_a_role():
    router = create_admin_router()

    @admin_route(router, "/guarded", methods=["GET"], role=AdminRole.OPERATOR)
    async def guarded() -> dict[str, bool]:
        return {"ok": True}

    assert any(
        dependency.dependency is require_admin_identity
        for dependency in router.dependencies
    )
    assert _admin_roles_in_route(router.routes[0]) == [AdminRole.OPERATOR]

    with pytest.raises(ValueError):
        router.add_api_route("/missing", lambda: {"ok": True}, methods=["GET"])

    with pytest.raises(TypeError):
        admin_route(router, "/missing", methods=["GET"])  # type: ignore[call-arg]


def test_admin_router_accepts_inherited_role_dependency():
    router = create_admin_router()

    router.add_api_route(
        "/inherited",
        lambda: {"ok": True},
        methods=["GET"],
        dependencies=[Depends(require_admin(AdminRole.OPERATOR))],
    )

    assert _admin_roles_in_route(router.routes[0]) == [AdminRole.OPERATOR]


def test_admin_router_can_include_another_admin_router():
    outer = create_admin_router()
    inner = create_admin_router()

    @admin_route(inner, "/nested", methods=["GET"], role=AdminRole.VIEWER)
    async def nested() -> dict[str, bool]:
        return {"ok": True}

    outer.include_router(inner)

    assert len(outer.routes) == 1


def test_app_admin_route_audit_catches_plain_router():
    unguarded = APIRouter()

    @unguarded.get("/api/agents")
    async def agents() -> dict[str, str]:
        return {"ok": "yes"}

    test_app = FastAPI()
    test_app.include_router(unguarded)

    with pytest.raises(AssertionError, match="admin route /api/agents"):
        _assert_app_admin_routes_guarded(test_app)


def test_guarded_admin_router_routes_pass_app_audit():
    _assert_app_admin_routes_guarded(
        _admin_test_app(_auth("alice:viewer:viewer-token"))
    )


def test_registered_admin_routes_declare_role():
    _assert_app_admin_routes_guarded(brass_app)
    for route in admin_api.router.routes:
        assert _admin_roles_in_route(route), f"admin route {route.path} missing role"


def test_audit_admin_action_emits_unified_schema(caplog):
    with caplog.at_level(logging.INFO, logger="brass.audit"):
        record = audit_admin_action(
            outcome="allowed",
            actor="admin:carol",
            role="admin",
            resource="agent:general_assistant",
            path="/api/agents/general_assistant",
            method="PUT",
        )

    assert record["event"] == "admin_action"
    assert record["outcome"] == "allowed"
    assert record["actor"] == "admin:carol"
    assert record["role"] == "admin"
    assert record["resource"] == "agent:general_assistant"
    [log_record] = [r for r in caplog.records if r.name == "brass.audit"]
    payload = json.loads(log_record.getMessage().removeprefix("audit "))
    assert payload == record
    assert payload["auth_method"] == "admin_bearer"


def test_lifespan_wires_admin_authenticator(monkeypatch):
    monkeypatch.setenv("BRASS_ADMIN_TOKENS", "alice:admin:startup-token")
    get_settings.cache_clear()

    with TestClient(brass_app):
        auth = brass_app.state.admin_authenticator
        assert auth.enabled
        assert (
            auth.authenticate({"Authorization": "Bearer startup-token"}).role
            == AdminRole.ADMIN
        )


def test_lifespan_rejects_malformed_admin_tokens(monkeypatch):
    secret = "startup-secret-token"
    monkeypatch.setenv("BRASS_ADMIN_TOKENS", f"alice:owner:{secret}")
    get_settings.cache_clear()

    with pytest.raises(ValueError) as excinfo:
        with TestClient(brass_app):
            pass
    assert secret not in str(excinfo.value)


def test_lifespan_unset_admin_tokens_fails_closed(monkeypatch, caplog):
    monkeypatch.setenv("BRASS_ADMIN_TOKENS", "")
    get_settings.cache_clear()

    with caplog.at_level(logging.WARNING, logger="app.main"):
        with TestClient(brass_app):
            assert not brass_app.state.admin_authenticator.enabled

    assert any(
        "admin authentication is not configured" in record.getMessage()
        for record in caplog.records
    )
