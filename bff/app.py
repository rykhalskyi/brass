"""Thin local BFF: static SPA, local cookie sessions, Brass token injection, SSE proxy."""

from __future__ import annotations

import logging
import math
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from .config import Account, WebSettings, load_accounts
from .passwords import verify_password

logger = logging.getLogger(__name__)

_HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
_DROP_REQUEST_HEADERS = _HOP_BY_HOP_HEADERS | {
    "host",
    "content-length",
    "cookie",
    "authorization",
    "x-brass-csrf",
    "x-openwebui-user-id",
    "x-openwebui-user-name",
    "x-openwebui-user-role",
    "x-openwebui-user-email",
}
_DROP_RESPONSE_HEADERS = _HOP_BY_HOP_HEADERS | {"content-length"}
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


class LoginPayload(BaseModel):
    username: str
    password: str


@dataclass
class Session:
    session_id: str
    account: Account
    csrf_token: str
    expires_at: float


class SessionStore:
    """Process-local session store for the single-replica brass-web pod (D-56).

    Scaling brass-web to multiple workers or replicas requires moving sessions
    to shared storage; a restart invalidates active sessions.
    """

    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}

    def create(self, account: Account, ttl_seconds: int) -> Session:
        now = time.time()
        self._prune(now)
        session = Session(
            session_id=secrets.token_urlsafe(32),
            account=account,
            csrf_token=secrets.token_urlsafe(32),
            expires_at=now + ttl_seconds,
        )
        self._sessions[session.session_id] = session
        return session

    def get(self, session_id: str | None) -> Session | None:
        if not session_id:
            return None
        session = self._sessions.get(session_id)
        if session is None:
            return None
        if session.expires_at <= time.time():
            self._sessions.pop(session_id, None)
            return None
        return session

    def delete(self, session_id: str | None) -> None:
        if session_id:
            self._sessions.pop(session_id, None)

    def _prune(self, now: float) -> None:
        expired = [key for key, value in self._sessions.items() if value.expires_at <= now]
        for key in expired:
            self._sessions.pop(key, None)


class LoginThrottle:
    """Small in-memory fixed-window failure limiter for local login attempts."""

    def __init__(self, *, max_failures: int = 5, window_seconds: float = 60.0) -> None:
        self._max_failures = max_failures
        self._window_seconds = window_seconds
        self._failures: dict[str, list[float]] = {}

    def _recent(self, key: str, now: float) -> list[float]:
        cutoff = now - self._window_seconds
        recent = [stamp for stamp in self._failures.get(key, []) if stamp > cutoff]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return recent

    def retry_after(self, key: str) -> int:
        now = time.monotonic()
        recent = self._recent(key, now)
        if len(recent) < self._max_failures:
            return 0
        return max(1, math.ceil(self._window_seconds - (now - recent[0])))

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        recent = self._recent(key, now)
        recent.append(now)
        self._failures[key] = recent

    def clear(self, key: str) -> None:
        self._failures.pop(key, None)


def _error(
    status_code: int,
    error: str,
    detail: str | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    payload: dict[str, Any] = {"error": error}
    if detail is not None:
        payload["detail"] = detail
    response_headers = {"Cache-Control": "no-store"}
    if headers:
        response_headers.update(headers)
    return JSONResponse(status_code=status_code, content=payload, headers=response_headers)


def _session_payload(session: Session) -> dict[str, Any]:
    account = session.account
    return {
        "authenticated": True,
        "user": {
            "username": account.username,
            "display_name": account.display_name,
            "role": account.role,
            "actor": account.actor,
        },
        "csrf_token": session.csrf_token,
        "expires_at": session.expires_at,
    }


def create_app(settings: WebSettings | None = None) -> FastAPI:
    resolved = settings or WebSettings.from_env()
    accounts = load_accounts(
        accounts_file=resolved.accounts_file,
        raw_accounts=resolved.accounts_raw,
        admin_tokens_raw=resolved.admin_tokens,
    )
    accounts_by_name = {account.username: account for account in accounts}
    sessions = SessionStore()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        kwargs: dict[str, Any] = {
            "base_url": resolved.backend_url,
            "timeout": httpx.Timeout(connect=5.0, read=None, write=30.0, pool=5.0),
            "follow_redirects": False,
        }
        if resolved.http_transport is not None:
            kwargs["transport"] = resolved.http_transport
        app.state.http_client = httpx.AsyncClient(**kwargs)
        try:
            yield
        finally:
            await app.state.http_client.aclose()

    app = FastAPI(
        title="Brass Section Web BFF",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    throttle = LoginThrottle()
    app.state.settings = resolved
    app.state.sessions = sessions
    app.state.accounts = accounts_by_name
    app.state.login_throttle = throttle

    def current_session(request: Request) -> Session | None:
        return sessions.get(request.cookies.get(resolved.cookie_name))

    def check_csrf(request: Request, session: Session) -> bool:
        provided = request.headers.get(resolved.csrf_header, "")
        return bool(provided) and secrets.compare_digest(provided, session.csrf_token)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/bff/session")
    async def get_session(request: Request) -> JSONResponse:
        session = current_session(request)
        headers = {"Cache-Control": "no-store"}
        if session is None:
            return JSONResponse(content={"authenticated": False}, headers=headers)
        return JSONResponse(content=_session_payload(session), headers=headers)

    @app.post("/bff/login")
    async def login(payload: LoginPayload, request: Request) -> JSONResponse:
        username = payload.username.strip()
        client_host = request.client.host if request.client else "unknown"
        throttle_key = f"{client_host}:{username.lower()}"
        retry_after = throttle.retry_after(throttle_key)
        if retry_after > 0:
            return _error(
                429,
                "too_many_attempts",
                "too many failed login attempts",
                headers={"Retry-After": str(retry_after)},
            )
        account = accounts_by_name.get(username)
        valid = False
        if account is not None:
            valid = await run_in_threadpool(
                verify_password, payload.password, account.password_hash
            )
        if account is None or not valid:
            throttle.record_failure(throttle_key)
            return _error(401, "invalid_credentials", "invalid username or password")
        throttle.clear(throttle_key)
        existing = current_session(request)
        if existing is not None:
            sessions.delete(existing.session_id)
        session = sessions.create(account, resolved.session_ttl_seconds)
        response = JSONResponse(
            content=_session_payload(session),
            headers={"Cache-Control": "no-store"},
        )
        response.set_cookie(
            key=resolved.cookie_name,
            value=session.session_id,
            httponly=True,
            secure=resolved.cookie_secure,
            samesite="lax",
            max_age=resolved.session_ttl_seconds,
            path="/",
        )
        return response

    @app.post("/bff/logout")
    async def logout(request: Request) -> JSONResponse:
        session = current_session(request)
        if session is None:
            response = JSONResponse(
                content={"authenticated": False},
                headers={"Cache-Control": "no-store"},
            )
            response.delete_cookie(key=resolved.cookie_name, path="/")
            return response
        if not check_csrf(request, session):
            return _error(403, "csrf_failed", "missing or invalid CSRF token")
        sessions.delete(session.session_id)
        response = JSONResponse(
            content={"authenticated": False},
            headers={"Cache-Control": "no-store"},
        )
        response.delete_cookie(
            key=resolved.cookie_name,
            path="/",
            httponly=True,
            secure=resolved.cookie_secure,
            samesite="lax",
        )
        return response

    def is_user_context_path(path: str) -> bool:
        return (
            path == "/api/approvals"
            or path.startswith("/api/approvals/")
            or path == "/api/conversations"
            or path.startswith("/api/conversations/")
            or path == "/api/chat"
            or path.startswith("/api/chat/")
        )

    async def _proxy(request: Request, *, chat: bool) -> Response:
        session = current_session(request)
        if session is None:
            return _error(401, "unauthenticated", "login required")
        if request.method not in _SAFE_METHODS and not check_csrf(request, session):
            return _error(403, "csrf_failed", "missing or invalid CSRF token")

        headers = {
            key: value
            for key, value in request.headers.items()
            if key.lower() not in _DROP_REQUEST_HEADERS
        }
        # Two approval paths exist in Brass: the admin queue under
        # /api/admin/approvals (used by Monitor with the account's admin token)
        # and the end-user approval routes under /api/approvals used by chat
        # clients. Conversation history and picker metadata use the same
        # UserContext flow, so forward the BFF session as a trusted identity
        # for those paths while keeping /v1/chat on the chat-token flow.
        if chat or is_user_context_path(request.url.path):
            if not resolved.chat_token:
                return _error(503, "chat_not_configured", "chat backend token is not set")
            headers["authorization"] = f"Bearer {resolved.chat_token}"
            if resolved.forward_identity:
                headers["x-openwebui-user-id"] = session.account.username
                headers["x-openwebui-user-name"] = session.account.display_name
                headers["x-openwebui-user-role"] = session.account.role
        else:
            if not session.account.is_admin_role or not session.account.admin_token:
                return _error(403, "admin_required", "admin access required for this account")
            headers["authorization"] = f"Bearer {session.account.admin_token}"

        query = request.url.query
        url = f"{resolved.backend_url}{request.url.path}"
        if query:
            url = f"{url}?{query}"
        body = await request.body()
        client: httpx.AsyncClient = app.state.http_client
        upstream_request = client.build_request(
            request.method,
            url,
            headers=headers,
            content=body if body else None,
        )
        try:
            upstream = await client.send(upstream_request, stream=True)
        except httpx.HTTPError:
            logger.warning("backend request failed path=%s", request.url.path)
            return _error(502, "backend_unavailable", "Brass backend is not reachable")

        response_headers = {
            key: value
            for key, value in upstream.headers.items()
            if key.lower() not in _DROP_RESPONSE_HEADERS
        }
        is_sse = "text/event-stream" in upstream.headers.get("content-type", "")
        if is_sse:
            response_headers["x-accel-buffering"] = "no"

        async def stream() -> AsyncIterator[bytes]:
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()

        return StreamingResponse(
            stream(),
            status_code=upstream.status_code,
            headers=response_headers,
        )

    @app.api_route(
        "/api/{path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
    )
    async def proxy_api(path: str, request: Request) -> Response:
        return await _proxy(request, chat=False)

    @app.api_route(
        "/v1/{path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
    )
    async def proxy_chat(path: str, request: Request) -> Response:
        return await _proxy(request, chat=True)

    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str) -> Response:
        static_dir = resolved.static_dir
        if static_dir is None:
            return _error(404, "not_found", "static assets are not configured")
        root = static_dir.resolve()
        relative = full_path.lstrip("/")
        candidate = (root / relative).resolve()
        if root not in candidate.parents and candidate != root:
            return _error(404, "not_found")
        if relative and candidate.is_file():
            return FileResponse(candidate)
        index = root / "index.html"
        if index.is_file():
            return FileResponse(index)
        return _error(404, "not_found", "index.html not found")

    return app
