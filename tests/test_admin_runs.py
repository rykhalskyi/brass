import json
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.api.admin import create_admin_router
from app.api.admin_models import AdminApiError, admin_error_response_from_exc
from app.api.admin_runs import register_run_routes
from app.config import Settings
from app.security.admin import (
    AdminAuthenticator,
    AdminAuthorizationError,
)
from app.security.auth import AuthenticationError
from app.services.runs import RunManager

ADMIN_TOKENS = (
    "alice:viewer:viewer-token,"
    "bob:operator:operator-token,"
    "carol:admin:admin-token"
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class _FakeSession:
    def __init__(self, session_id: str) -> None:
        self.id = session_id


class _FakeSandboxManager:
    def __init__(self, *session_ids: str) -> None:
        self.sessions = {session_id: _FakeSession(session_id) for session_id in session_ids}
        self.closed: list[str] = []
        self.close_all_calls = 0

    def get(self, session_id: str | None):
        if not session_id:
            return None
        return self.sessions.get(session_id)

    async def close(self, session) -> None:
        self.closed.append(session.id)
        self.sessions.pop(session.id, None)

    async def close_all(self) -> None:
        self.close_all_calls += 1
        self.closed.extend(sorted(self.sessions))
        self.sessions.clear()


def _test_app(manager: RunManager) -> FastAPI:
    test_app = FastAPI()
    test_app.state.admin_authenticator = AdminAuthenticator.from_settings(
        Settings(_env_file=None, brass_admin_tokens=ADMIN_TOKENS)
    )
    test_app.state.run_manager = manager

    @test_app.exception_handler(AuthenticationError)
    async def _authentication_error(
        _: Request, exc: AuthenticationError
    ) -> JSONResponse:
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

    @test_app.exception_handler(AdminApiError)
    async def _admin_api_error(_: Request, exc: AdminApiError) -> JSONResponse:
        return admin_error_response_from_exc(exc)

    router = create_admin_router()
    register_run_routes(router)
    test_app.include_router(router)
    return test_app


def test_runs_list_get_filters_and_roles():
    manager = RunManager()
    manager.start(
        "req-1",
        conversation_id="conv-1",
        workflow_id="bug_fix",
        agent_id="developer",
        actor="user:alice",
    )
    manager.update_sandbox("req-1", "sbx-1")
    manager.start("req-2", conversation_id="conv-2", agent_id="general_assistant")
    manager.finish("req-2", "ok")

    client = TestClient(_test_app(manager))
    assert client.get("/api/runs").status_code == 401
    assert (
        client.get("/api/runs", headers=_auth("viewer-token")).status_code == 200
    )
    viewer = _auth("viewer-token")

    active = client.get("/api/runs", headers=viewer)
    assert active.status_code == 200
    payload = active.json()
    assert payload["total"] == 1
    assert payload["items"][0]["request_id"] == "req-1"
    assert payload["items"][0]["status"] == "running"
    assert payload["items"][0]["sandbox_id"] == "sbx-1"

    completed = client.get("/api/runs?status=completed", headers=viewer)
    assert [item["request_id"] for item in completed.json()["items"]] == ["req-2"]

    all_runs = client.get(
        "/api/runs?status=all&workflow_id=bug_fix&conversation_id=conv-1",
        headers=viewer,
    )
    assert [item["request_id"] for item in all_runs.json()["items"]] == ["req-1"]

    invalid = client.get("/api/runs?status=bogus", headers=viewer)
    assert invalid.status_code == 422
    assert invalid.json()["error"] == "validation_failed"

    detail = client.get("/api/runs/req-1", headers=viewer)
    assert detail.status_code == 200
    assert detail.json()["workflow_id"] == "bug_fix"

    missing = client.get("/api/runs/missing", headers=viewer)
    assert missing.status_code == 404
    assert missing.json()["error"] == "not_found"


def test_cancel_run_role_matrix_sandbox_cleanup_and_idempotency():
    sandboxes = _FakeSandboxManager("sbx-1")
    manager = RunManager(sandboxes)
    manager.start("req-1", workflow_id="bug_fix")
    manager.update_sandbox("req-1", "sbx-1")
    manager.finish("req-1", "approval_required", approval_id="apr-1")

    client = TestClient(_test_app(manager))
    assert (
        client.post("/api/runs/req-1/cancel", headers=_auth("viewer-token")).status_code
        == 403
    )

    cancelled = client.post("/api/runs/req-1/cancel", headers=_auth("operator-token"))
    assert cancelled.status_code == 200
    assert cancelled.json() == {
        "cancelled": 1,
        "request_ids": ["req-1"],
        "skipped": [],
    }
    assert sandboxes.closed == ["sbx-1"]
    assert manager.get("req-1").status == "cancelled"

    again = client.post("/api/runs/req-1/cancel", headers=_auth("operator-token"))
    assert again.status_code == 200
    assert again.json() == {
        "cancelled": 0,
        "request_ids": [],
        "skipped": [{"request_id": "req-1", "reason": "cancelled"}],
    }

    missing = client.post("/api/runs/missing/cancel", headers=_auth("operator-token"))
    assert missing.status_code == 404
    assert missing.json()["error"] == "not_found"


def test_cancel_all_stops_active_runs_and_all_sandboxes(caplog):
    sandboxes = _FakeSandboxManager("sbx-1", "sbx-2", "sbx-other")
    manager = RunManager(sandboxes)
    manager.start("req-1", workflow_id="bug_fix")
    manager.update_sandbox("req-1", "sbx-1")
    manager.start("req-2", workflow_id="bug_fix")
    manager.update_sandbox("req-2", "sbx-2")
    manager.start("req-done")
    manager.finish("req-done", "ok")

    client = TestClient(_test_app(manager))
    assert (
        client.post("/api/runs/cancel-all", headers=_auth("viewer-token")).status_code
        == 403
    )
    with caplog.at_level(logging.INFO, logger="brass.audit"):
        response = client.post("/api/runs/cancel-all", headers=_auth("operator-token"))

    assert response.status_code == 200
    assert response.json() == {
        "cancelled": 2,
        "request_ids": ["req-1", "req-2"],
        "skipped": [],
    }
    assert sandboxes.close_all_calls == 0
    assert sorted(sandboxes.closed) == ["sbx-1", "sbx-2"]
    assert "sbx-other" in sandboxes.sessions
    assert manager.get("req-1").status == "cancelled"
    assert manager.get("req-2").status == "cancelled"
    assert manager.get("req-done").status == "completed"

    audits = [
        json.loads(record.getMessage().removeprefix("audit "))
        for record in caplog.records
        if record.name == "brass.audit"
    ]
    action = next(item for item in audits if item["event"] == "admin_action")
    assert action["actor"] == "admin:bob"
    assert action["outcome"] == "allowed"
    assert action["resource"] == "runs"
    assert action["cancelled"] == 2
    assert action["skipped"] == 0
    assert sorted(action["request_ids"]) == ["req-1", "req-2"]
    run_events = [item for item in audits if item["event"] == "run_cancelled"]
    assert {item["request_id"] for item in run_events} == {"req-1", "req-2"}


def test_cancel_skipped_and_missing_are_audited_as_denied(caplog):
    manager = RunManager()
    manager.start("req-done")
    manager.finish("req-done", "ok")
    client = TestClient(_test_app(manager))
    with caplog.at_level(logging.INFO, logger="brass.audit"):
        skipped = client.post(
            "/api/runs/req-done/cancel", headers=_auth("operator-token")
        )
        missing = client.post(
            "/api/runs/missing/cancel", headers=_auth("operator-token")
        )
    assert skipped.status_code == 200
    assert skipped.json()["cancelled"] == 0
    assert missing.status_code == 404
    audits = [
        json.loads(record.getMessage().removeprefix("audit "))
        for record in caplog.records
        if record.name == "brass.audit"
    ]
    actions = [item for item in audits if item["event"] == "admin_action"]
    assert [item["outcome"] for item in actions] == ["denied", "denied"]
    assert actions[0]["reason"] == "completed"
    assert actions[0]["request_id"] == "req-done"
    assert actions[1]["reason"] == "not_found"


def test_runs_route_requires_configured_run_manager():
    test_app = _test_app(RunManager())
    del test_app.state.run_manager
    response = TestClient(test_app).get("/api/runs", headers=_auth("viewer-token"))
    assert response.status_code == 503
    assert response.json()["error"] == "run_manager_unavailable"
