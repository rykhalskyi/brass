import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.api.admin import create_admin_router
from app.api.admin_approvals import register_admin_approval_routes
from app.api.admin_models import AdminApiError, admin_error_response_from_exc
from app.api.admin_read import register_read_routes
from app.api.admin_runs import register_run_routes
from app.api.approvals import resume_record
from app.config import Settings, get_settings
from app.persistence.approvals import ApprovalRecord, new_approval_id, utcnow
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
    assert filtered.json()["total"] == 1
    limited = client.get("/api/audit?limit=1", headers=_auth("viewer-token"))
    assert limited.status_code == 200
    assert len(limited.json()["items"]) == 1
    assert limited.json()["total"] == payload["total"]


def test_admin_approvals_list_and_decision_work_with_admin_token():
    clear_recent_audit_events()
    store = FakeApprovalStore()
    record = _record()
    second = _record(actor="user:bob")
    asyncio.run(store.create(record))
    asyncio.run(store.create(second))
    client = TestClient(_app_with_admin(approval_store=store))

    assert client.get("/api/admin/approvals").status_code == 401
    listed = client.get(
        "/api/admin/approvals?status=pending&limit=1", headers=_auth("viewer-token")
    )
    assert listed.status_code == 200, listed.text
    payload = listed.json()
    assert payload["total"] == 2
    assert len(payload["approvals"]) == 1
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
    audit = client.get(
        "/api/audit?event=approval_decided", headers=_auth("viewer-token")
    )
    assert audit.status_code == 200
    assert audit.json()["items"][0]["auth_method"] == "admin_bearer"
    assert audit.json()["items"][0]["actor"] == "admin:carol"
    assert (
        client.post(
            "/api/admin/approvals/missing/decision",
            json={"decision": "deny"},
            headers=_auth("admin-token"),
        ).status_code
        == 404
    )


def test_admin_approval_retry_emits_resume_retried_audit_event():
    clear_recent_audit_events()
    store = FakeApprovalStore()
    record = _record(
        status="approved",
        continuation={"messages": [{"role": "user", "content": "hi"}]},
    )
    record.resume_status = "failed"
    asyncio.run(store.create(record))
    client = TestClient(_app_with_admin(approval_store=store))
    retry = client.post(
        f"/api/admin/approvals/{record.id}/decision",
        json={"decision": "approve"},
        headers=_auth("admin-token"),
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["approval"]["resume_status"] == "skipped"
    audit = client.get(
        "/api/audit?event=approval_resume_retried", headers=_auth("viewer-token")
    )
    assert audit.status_code == 200
    items = audit.json()["items"]
    assert len(items) == 1
    assert items[0]["actor"] == "admin:carol"
    assert items[0]["auth_method"] == "admin_bearer"
    assert items[0]["outcome"] == "skipped"


def test_resume_record_records_trace_on_resumed_run(monkeypatch):
    seen: dict[str, object] = {}

    @contextmanager
    def fake_trace(name, **kwargs):
        seen["name"] = name
        seen["kwargs"] = kwargs
        yield SimpleNamespace(trace_id="trace-resume", update=lambda **_: None)

    monkeypatch.setattr("app.api.approvals.request_trace", fake_trace)

    class _Graph:
        async def ainvoke(self, state, config=None):
            return {
                "status": "ok",
                "final": "done",
                "agent_id": "general_assistant",
            }

    now = utcnow()
    record = ApprovalRecord(
        id=new_approval_id(),
        request_id="req-resume",
        conversation_id="conv-1",
        actor="user:alice",
        agent_id="general_assistant",
        server="sandbox",
        tool="exec",
        args_preview={},
        args_digest="digest",
        status="approved",
        created_at=now,
        expires_at=now + timedelta(seconds=600),
        continuation={
            "messages": [{"role": "user", "content": "hi"}],
            "user": {"user_id": "alice", "auth_method": "forwarded"},
        },
    )
    manager = RunManager()
    result = asyncio.run(
        resume_record(_Graph(), record, run_manager=manager)
    )
    assert result is not None
    assert result["status"] == "ok"
    run = manager.get("req-resume")
    assert run is not None
    assert run.trace_id == "trace-resume"
    assert seen["name"] == "approval.resume"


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


def test_run_uses_public_langfuse_url_for_trace_links(monkeypatch):
    manager = RunManager()
    manager.start("req-trace-public", agent_id="general_assistant")
    manager.update_trace("req-trace-public", "trace-public")
    monkeypatch.setattr(
        "app.api.admin_runs.get_settings",
        lambda: Settings(
            _env_file=None,
            langfuse_base_url="http://langfuse-web.langfuse.svc.cluster.local:3000",
            langfuse_public_url="https://langfuse.lan.test/",
            langfuse_public_key="pk",
            langfuse_secret_key="sk",
        ),
    )
    client = TestClient(_app_with_admin(run_manager=manager))
    detail = client.get(
        "/api/runs/req-trace-public", headers=_auth("viewer-token")
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["trace_url"] == "https://langfuse.lan.test/trace/trace-public"


def test_update_trace_bumps_updated_at():
    manager = RunManager()
    record = manager.start("req-trace-time")
    old = datetime(2020, 1, 1, tzinfo=UTC)
    record.updated_at = old
    manager.update_trace("req-trace-time", "trace-1")
    assert record.trace_id == "trace-1"
    assert record.updated_at > old
