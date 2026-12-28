import json

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from bff.app import create_app
from bff.config import AccountConfigError, WebSettings, load_accounts
from bff.passwords import hash_password, verify_password

_ITERATIONS = 100_000


def _accounts_raw() -> str:
    return json.dumps(
        {
            "accounts": [
                {
                    "username": "admin",
                    "password_hash": hash_password("admin-pass", iterations=_ITERATIONS),
                    "role": "admin",
                    "display_name": "Local Admin",
                },
                {
                    "username": "operator",
                    "password_hash": hash_password("operator-pass", iterations=_ITERATIONS),
                    "role": "operator",
                    "display_name": "Local Operator",
                },
            ]
        }
    )


def _backend_app(seen: list[dict]) -> FastAPI:
    backend = FastAPI()

    @backend.get("/api/sse")
    async def sse():
        async def stream():
            yield b"data: one\n\n"
            yield b"data: two\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")

    @backend.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
    async def api(path: str, request: Request):
        seen.append(
            {
                "path": request.url.path,
                "method": request.method,
                "authorization": request.headers.get("authorization"),
                "cookie": request.headers.get("cookie"),
                "csrf": request.headers.get("x-brass-csrf"),
                "user": request.headers.get("x-openwebui-user-id"),
                "name": request.headers.get("x-openwebui-user-name"),
                "role": request.headers.get("x-openwebui-user-role"),
                "email": request.headers.get("x-openwebui-user-email"),
            }
        )
        return {"path": path}

    @backend.api_route("/v1/{path:path}", methods=["GET", "POST"])
    async def chat(path: str, request: Request):
        seen.append(
            {
                "path": request.url.path,
                "authorization": request.headers.get("authorization"),
                "user": request.headers.get("x-openwebui-user-id"),
                "name": request.headers.get("x-openwebui-user-name"),
                "role": request.headers.get("x-openwebui-user-role"),
                "email": request.headers.get("x-openwebui-user-email"),
            }
        )
        return {"ok": True}

    return backend


def _settings(seen: list[dict], **overrides) -> WebSettings:
    values = {
        "backend_url": "http://brass.test",
        "accounts_raw": _accounts_raw(),
        "admin_tokens": "admin:admin:admin-token,operator:operator:operator-token",
        "chat_token": "chat-token",
        "forward_identity": True,
        "cookie_secure": False,
        "http_transport": httpx.ASGITransport(app=_backend_app(seen)),
    }
    values.update(overrides)
    return WebSettings(**values)


def test_password_hash_round_trip_and_rejection():
    encoded = hash_password("secret", iterations=_ITERATIONS)
    assert verify_password("secret", encoded)
    assert not verify_password("wrong", encoded)
    assert not verify_password("secret", "not-a-hash")


def test_account_config_requires_matching_admin_token():
    accounts = load_accounts(
        accounts_file=None,
        raw_accounts=_accounts_raw(),
        admin_tokens_raw="admin:admin:tok-a,operator:operator:tok-b",
    )
    assert {account.username: account.role for account in accounts} == {
        "admin": "admin",
        "operator": "operator",
    }
    try:
        load_accounts(
            accounts_file=None,
            raw_accounts=_accounts_raw(),
            admin_tokens_raw="admin:admin:tok-a",
        )
    except AccountConfigError as exc:
        assert "operator" in str(exc)
    else:
        raise AssertionError("missing operator token should fail closed")


def _accounts_raw_with_chat_user() -> str:
    payload = json.loads(_accounts_raw())
    payload["accounts"].append(
        {
            "username": "alice",
            "password_hash": hash_password("alice-pass", iterations=_ITERATIONS),
            "role": "user",
            "display_name": "Chat User",
        }
    )
    return json.dumps(payload)


def test_chat_user_account_does_not_need_admin_token_or_admin_access():
    accounts = load_accounts(
        accounts_file=None,
        raw_accounts=_accounts_raw_with_chat_user(),
        admin_tokens_raw="admin:admin:tok-a,operator:operator:tok-b",
    )
    by_name = {account.username: account for account in accounts}
    assert by_name["alice"].role == "user"
    assert by_name["alice"].admin_token == ""
    assert by_name["alice"].actor == "user:alice"
    assert by_name["admin"].actor == "admin:admin"

    seen: list[dict] = []
    app = create_app(
        _settings(
            seen,
            accounts_raw=_accounts_raw_with_chat_user(),
            admin_tokens="admin:admin:admin-token,operator:operator:operator-token",
        )
    )
    with TestClient(app) as client:
        login = client.post(
            "/bff/login", json={"username": "alice", "password": "alice-pass"}
        )
        assert login.status_code == 200, login.text
        body = login.json()
        assert body["user"]["role"] == "user"
        assert body["user"]["actor"] == "user:alice"
        csrf = body["csrf_token"]

        chat = client.post(
            "/v1/chat/completions",
            json={"model": "brass", "messages": []},
            headers={"X-Brass-CSRF": csrf},
        )
        assert chat.status_code == 200, chat.text
        assert seen[-1]["authorization"] == "Bearer chat-token"
        assert seen[-1]["user"] == "alice"
        assert seen[-1]["role"] == "user"

        conversations = client.get("/api/conversations")
        assert conversations.status_code == 200
        assert seen[-1]["path"] == "/api/conversations"
        assert seen[-1]["authorization"] == "Bearer chat-token"
        assert seen[-1]["user"] == "alice"

        picker = client.get("/api/chat/models")
        assert picker.status_code == 200
        assert seen[-1]["path"] == "/api/chat/models"
        assert seen[-1]["authorization"] == "Bearer chat-token"

        approvals = client.get("/api/approvals?status=pending&conversation_id=conv-1")
        assert approvals.status_code == 200
        assert seen[-1]["authorization"] == "Bearer chat-token"

        seen_before_denied = len(seen)
        denied_me = client.get("/api/me")
        assert denied_me.status_code == 403
        assert denied_me.json()["error"] == "admin_required"
        denied_runs = client.get("/api/runs")
        assert denied_runs.status_code == 403
        denied_post = client.post(
            "/api/agents", json={"id": "x"}, headers={"X-Brass-CSRF": csrf}
        )
        assert denied_post.status_code == 403
        assert len(seen) == seen_before_denied


def test_login_session_cookie_csrf_and_token_injection():
    seen: list[dict] = []
    app = create_app(_settings(seen))

    with TestClient(app) as client:
        assert client.get("/api/me").status_code == 401
        assert (
            client.post("/bff/login", json={"username": "admin", "password": "nope"}).status_code
            == 401
        )

        login = client.post("/bff/login", json={"username": "admin", "password": "admin-pass"})
        assert login.status_code == 200, login.text
        body = login.json()
        assert body["authenticated"] is True
        assert body["user"] == {
            "username": "admin",
            "display_name": "Local Admin",
            "role": "admin",
            "actor": "admin:admin",
        }
        csrf = body["csrf_token"]
        set_cookie = login.headers["set-cookie"]
        assert "brass_web_session=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=lax" in set_cookie
        assert "Path=/" in set_cookie
        assert "Secure" not in set_cookie

        session = client.get("/bff/session")
        assert session.status_code == 200
        assert session.json()["user"]["username"] == "admin"

        proxied = client.get(
            "/api/me",
            headers={"Authorization": "Bearer browser-supplied-token"},
        )
        assert proxied.status_code == 200
        assert proxied.json() == {"path": "me"}
        assert seen[-1]["authorization"] == "Bearer admin-token"
        assert seen[-1]["cookie"] is None
        assert "admin-token" not in proxied.text

        denied = client.post("/api/agents", json={"id": "x"})
        assert denied.status_code == 403
        assert denied.json()["error"] == "csrf_failed"
        allowed = client.post("/api/agents", json={"id": "x"}, headers={"X-Brass-CSRF": csrf})
        assert allowed.status_code == 200
        assert seen[-1]["method"] == "POST"

        sse = client.get("/api/sse")
        assert sse.status_code == 200
        assert sse.headers["content-type"].startswith("text/event-stream")
        assert sse.headers["x-accel-buffering"] == "no"
        assert sse.text == "data: one\n\ndata: two\n\n"

        chat = client.post(
            "/v1/chat/completions",
            json={"model": "brass"},
            headers={"X-Brass-CSRF": csrf},
        )
        assert chat.status_code == 200
        assert seen[-1]["authorization"] == "Bearer chat-token"
        assert seen[-1]["user"] == "admin"
        assert seen[-1]["name"] == "Local Admin"
        assert seen[-1]["role"] == "admin"

        approvals = client.get("/api/approvals?status=pending&scope=all")
        assert approvals.status_code == 200
        assert seen[-1]["path"] == "/api/approvals"
        assert seen[-1]["authorization"] == "Bearer chat-token"
        assert seen[-1]["user"] == "admin"
        assert seen[-1]["role"] == "admin"

        approval_decision = client.post(
            "/api/approvals/apr_1/decision",
            json={"decision": "approve"},
            headers={"X-Brass-CSRF": csrf},
        )
        assert approval_decision.status_code == 200
        assert seen[-1]["path"] == "/api/approvals/apr_1/decision"
        assert seen[-1]["authorization"] == "Bearer chat-token"
        assert seen[-1]["user"] == "admin"
        assert seen[-1]["role"] == "admin"

        assert client.post("/bff/logout").status_code == 403
        logged_out = client.post("/bff/logout", headers={"X-Brass-CSRF": csrf})
        assert logged_out.status_code == 200
        assert logged_out.json() == {"authenticated": False}
        assert client.get("/bff/session").json() == {"authenticated": False}
        assert client.get("/api/me").status_code == 401


def test_secure_cookie_flag_and_role_token_mapping():
    seen: list[dict] = []
    secure_app = create_app(_settings(seen, cookie_secure=True))
    with TestClient(secure_app) as client:
        login = client.post(
            "/bff/login", json={"username": "operator", "password": "operator-pass"}
        )
        assert login.status_code == 200
        assert "Secure" in login.headers["set-cookie"]

    app = create_app(_settings(seen, cookie_secure=False))
    with TestClient(app) as client:
        login = client.post(
            "/bff/login", json={"username": "operator", "password": "operator-pass"}
        )
        assert login.status_code == 200
        csrf = login.json()["csrf_token"]
        response = client.post("/api/agents", json={}, headers={"X-Brass-CSRF": csrf})
        assert response.status_code == 200
        assert seen[-1]["authorization"] == "Bearer operator-token"


def test_bff_never_forwards_client_supplied_identity_headers():
    seen: list[dict] = []
    spoofed = {
        "X-OpenWebUI-User-Id": "evil",
        "X-OpenWebUI-User-Name": "Evil",
        "X-OpenWebUI-User-Role": "admin",
        "X-OpenWebUI-User-Email": "evil@example.test",
    }
    app = create_app(_settings(seen, forward_identity=False))
    with TestClient(app) as client:
        login = client.post("/bff/login", json={"username": "admin", "password": "admin-pass"})
        assert login.status_code == 200
        csrf = login.json()["csrf_token"]
        response = client.post(
            "/v1/chat/completions",
            json={"model": "brass"},
            headers={**spoofed, "X-Brass-CSRF": csrf},
        )
        assert response.status_code == 200
        assert seen[-1]["authorization"] == "Bearer chat-token"
        assert seen[-1]["user"] is None
        assert seen[-1]["name"] is None
        assert seen[-1]["role"] is None
        assert seen[-1]["email"] is None

    forwarding_seen: list[dict] = []
    forwarding_app = create_app(_settings(forwarding_seen, forward_identity=True))
    with TestClient(forwarding_app) as client:
        login = client.post(
            "/bff/login", json={"username": "admin", "password": "admin-pass"}
        )
        assert login.status_code == 200
        csrf = login.json()["csrf_token"]
        response = client.post(
            "/v1/chat/completions",
            json={"model": "brass"},
            headers={**spoofed, "X-Brass-CSRF": csrf},
        )
        assert response.status_code == 200
        assert forwarding_seen[-1]["authorization"] == "Bearer chat-token"
        assert forwarding_seen[-1]["user"] == "admin"
        assert forwarding_seen[-1]["name"] == "Local Admin"
        assert forwarding_seen[-1]["role"] == "admin"
        assert forwarding_seen[-1]["email"] is None


def test_login_throttle_after_repeated_failures():
    seen: list[dict] = []
    app = create_app(_settings(seen))

    with TestClient(app) as client:
        for _ in range(5):
            response = client.post("/bff/login", json={"username": "admin", "password": "wrong"})
            assert response.status_code == 401
        blocked = client.post("/bff/login", json={"username": "admin", "password": "admin-pass"})
        assert blocked.status_code == 429
        assert blocked.json()["error"] == "too_many_attempts"
        assert int(blocked.headers["retry-after"]) > 0
        # A different username has its own bucket.
        assert (
            client.post(
                "/bff/login", json={"username": "operator", "password": "operator-pass"}
            ).status_code
            == 200
        )


def test_static_spa_fallback_and_traversal(tmp_path):
    static = tmp_path / "dist"
    static.mkdir()
    (static / "index.html").write_text("<html>brass</html>", encoding="utf-8")
    (static / "main.js").write_text("console.log('ok')", encoding="utf-8")
    seen: list[dict] = []
    app = create_app(_settings(seen, static_dir=static))

    with TestClient(app) as client:
        root = client.get("/")
        assert root.status_code == 200
        assert "brass" in root.text
        asset = client.get("/main.js")
        assert asset.status_code == 200
        assert "console.log" in asset.text
        deep = client.get("/config/overview")
        assert deep.status_code == 200
        assert "brass" in deep.text
        traversal = client.get("/..%2f..%2fetc%2fpasswd")
        assert traversal.status_code in {200, 404}
        assert "root:" not in traversal.text
