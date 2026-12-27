import asyncio

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.api.admin import create_admin_router
from app.api.admin_approvals import register_admin_approval_routes
from app.api.admin_models import AdminApiError, admin_error_response_from_exc
from app.api.admin_read import register_read_routes
from app.api.admin_runs import register_run_routes
from app.config import Settings, get_settings
from app.security.admin import AdminAuthenticator, AdminAuthorizationError
from app.security.auth import AuthenticationError
from app.services.audit import (
    audit_admin_action,
    audit_security_event,
    clear_recent_audit_events,
)
from app.services.runs import RunManager
from tests.test_admin_runs import ADMIN_TOKENS, _auth
from tests.test_approvals import FakeApprovalStore, _record


def _app_with_admin(*, approval_store=None, run_manager=None) -> FastAPI:
    app = FastAPI()
    app.state.admin_authenticator = AdminAuthenticator.from_settings(
        Settings(_env_file=None, brass_admin_tokens=ADMIN_TOKENS)
    )
    if approval_store is not None:
        app.state.approval_store = approval_store
    if run_manager is not None:
        app.state.run_manager = run_manager

    @app.exception_handler(AuthenticationError)
    async def _authentication_error(_: Request, exc: AuthenticationError):
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": exc.message},
            headers=exc.headers,
        )

    @app.exception_handler(AdminAuthorizationError)
    async def _admin_authorization_error(_: Request, exc: AdminAuthorizationError):
        return JSONResponse(status_code=exc.status_code, content={"error": exc.message})

    @app.exception_handler(AdminApiError)
    async def _admin_api_error(_: Request, exc: AdminApiError):
        return admin_error_response_from_exc(exc)

    router = create_admin_router()
    register_read_routes(router)
    register_run_routes(router)
    register_admin_approval_routes(router)
    app.include_router(router)
    return app


def test_audit_feed_returns_recent_events_with_role_gating():
    clear_recent_audit_events()
    audit_admin_action(
        outcome="allowed",
        actor="admin:carol",
        role="admin",
        resource="runs",
        method="POST",
        path="/api/runs/cancel-all",
    )
    audit_security_event(
        event="authorization_denial",
        outcome="denied",
        actor="user:alice",
        resource="approval",
        reason="approval_actor_mismatch",
    )
    client = TestClient(_app_with_admin())
    assert client.get("/api/audit").status_code == 401
    viewer = client.get("/api/audit", headers=_auth("viewer-token"))
    assert viewer.status_code == 200, viewer.text
    payload = viewer.json()
    events = [item["event"] for item in payload["items"]]
    assert "authorization_denial" in events
    assert "admin_action" in events
    denial = next(item for item in payload["items"] if item["event"] == "authorization_denial")
    assert denial["actor"] == "user:alice"
    assert "timestamp" in denial
    filtered = client.get(
        "/api/audit?event=admin_action&limit=1", headers=_auth("viewer-token")
    )
    assert filtered.status_code == 200
    assert [item["event"] for item in filtered.json()["items"]] == ["admin_action"]
    assert filtered.json()["items"][0]["resource"] == "runs"


def test_admin_approvals_list_and_decision_work_with_admin_token():
    store = FakeApprovalStore()
    record = _record()
    asyncio.run(store.create(record))
    client = TestClient(_app_with_admin(approval_store=store))

    assert client.get("/api/admin/approvals").status_code == 401
    listed = client.get("/api/admin/approvals", headers=_auth("viewer-token"))
    assert listed.status_code == 200, listed.text
    payload = listed.json()
    assert payload["total"] == 1
    assert payload["approvals"][0]["id"] == record.id
    assert payload["approvals"][0]["preview"]["cmd"] == "echo hi"

    viewer_decision = client.post(
        f"/api/admin/approvals/{record.id}/decision",
        json={"decision": "approve"},
        headers=_auth("viewer-token"),
    )
    assert viewer_decision.status_code == 403

    approved = client.post(
        f"/api/admin/approvals/{record.id}/decision",
        json={"decision": "approve", "reason": "looks safe"},
        headers=_auth("admin-token"),
    )
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["decision"] == "approve"
    assert body["approval"]["status"] == "approved"
    assert body["approval"]["decided_by"] == "admin:carol"
    assert body["approval"]["reason"] == "looks safe"

    decided = client.get(
        f"/api/admin/approvals/{record.id}", headers=_auth("viewer-token")
    )
    assert decided.status_code == 200
    assert decided.json()["status"] == "approved"
    assert (
        client.post(
            "/api/admin/approvals/missing/decision",
            json={"decision": "deny"},
            headers=_auth("admin-token"),
        ).status_code
        == 404
    )


def test_run_exposes_langfuse_trace_metadata(monkeypatch):
    manager = RunManager()
    manager.start("req-trace", agent_id="general_assistant")
    manager.update_trace("req-trace", "trace-abc")
    monkeypatch.setattr(
        "app.api.admin_runs.get_settings",
        lambda: Settings(
            _env_file=None,
            langfuse_base_url="https://langfuse.test/",
            langfuse_public_key="pk",
            langfuse_secret_key="sk",
        ),
    )
    client = TestClient(_app_with_admin(run_manager=manager))
    detail = client.get("/api/runs/req-trace", headers=_auth("viewer-token"))
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["trace_id"] == "trace-abc"
    assert body["trace_url"] == "https://langfuse.test/trace/trace-abc"
    listed = client.get("/api/runs?status=all", headers=_auth("viewer-token"))
    assert listed.json()["items"][0]["trace_url"] == (
        "https://langfuse.test/trace/trace-abc"
    )
    assert get_settings() is not None
