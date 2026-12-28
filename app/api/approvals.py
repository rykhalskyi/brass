"""Approval lifecycle API and minimal hosted fallback page."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import secrets
from typing import Annotated, Any, Literal
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from ..agents.runtime import emit_event
from ..config import get_settings
from ..persistence.approvals import (
    ApprovalConflict,
    ApprovalExpired,
    ApprovalNotFound,
    ApprovalRecord,
)
from ..security.auth import require_user
from ..security.context import UserContext, thread_id_for
from ..services.audit import audit_security_event
from ..services.chat_history import record_approval_resume
from ..services.tracing import request_trace

router = APIRouter()
logger = logging.getLogger(__name__)


class DecisionBody(BaseModel):
    decision: Literal["approve", "deny"]
    reason: str | None = Field(default=None, max_length=500)


def _is_admin(user: UserContext) -> bool:
    return (user.role or "").lower() == "admin"


def _may_decide(user: UserContext, record: ApprovalRecord) -> bool:
    return user.actor == record.actor or _is_admin(user)


async def _store(request: Request):
    store = getattr(request.app.state, "approval_store", None)
    if store is None:
        raise RuntimeError("approval store is not configured")
    return store


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": message})


def _result_summary(
    result: dict[str, Any] | None, *, trace_id: str | None = None
) -> dict[str, Any] | None:
    if result is None:
        return None
    summary = {
        "status": result.get("status"),
        "final": result.get("final"),
        "agent_id": result.get("agent_id"),
        "workflow_id": result.get("workflow_id"),
        "approval": result.get("approval"),
        "approval_id": result.get("approval_id"),
        "citations": result.get("citations", []),
    }
    if trace_id:
        summary["trace_id"] = trace_id
    return summary


def _failed_resume(record: ApprovalRecord) -> dict[str, Any]:
    return {
        "status": "failed",
        "final": "The approved action could not be resumed.",
        "agent_id": record.agent_id,
        "workflow_id": record.workflow_id,
        "approval": None,
        "approval_id": None,
        "citations": [],
    }


def _cancelled_resume(record: ApprovalRecord) -> dict[str, Any]:
    return {
        "status": "cancelled",
        "final": "Run cancelled.",
        "agent_id": record.agent_id,
        "workflow_id": record.workflow_id,
        "approval": None,
        "approval_id": None,
        "citations": [],
    }


def _run_manager(request: Request) -> Any:
    return getattr(request.app.state, "run_manager", None)


def _run_is_cancelled(request: Request, record: ApprovalRecord) -> bool:
    manager = _run_manager(request)
    if manager is None or not record.request_id:
        return False
    return bool(manager.is_cancelled(record.request_id))


def _resume_cancel_requested(
    manager: Any, request_id: str, token: object | None
) -> bool:
    if manager is None:
        return False
    record = manager.get(request_id)
    return bool(
        record is not None and record.cancel_requested and record.token is token
    )


async def resume_record(
    graph: Any,
    record: ApprovalRecord,
    *,
    run_manager: Any = None,
) -> dict[str, Any] | None:
    continuation = record.continuation or {}
    if record.continuation_error:
        raise RuntimeError(record.continuation_error)
    request_id = (
        continuation.get("request_id")
        or record.request_id
        or f"resume-{record.id}"
    )
    if run_manager is not None and run_manager.is_cancelled(request_id):
        return _result_summary(_cancelled_resume(record))
    if graph is None or not continuation:
        return None
    stored_user = UserContext.from_dict(continuation.get("user"))
    conversation_id = (
        record.conversation_id
        or continuation.get("conversation_id")
        or record.id
    )
    state: dict[str, Any] = {
        "request_id": request_id,
        "conversation_id": conversation_id,
        "stream": False,
        "messages": continuation.get("messages")
        or [{"role": "user", "content": ""}],
        "explicit_agent_id": continuation.get("explicit_agent_id"),
        "explicit_workflow_id": continuation.get("explicit_workflow_id"),
        "approval_resume": continuation,
    }
    config: dict[str, Any] = {
        "configurable": {
            "thread_id": thread_id_for(stored_user, conversation_id),
            "user": stored_user.to_dict(),
        }
    }
    run_token: object | None = None
    result: dict[str, Any] = {}
    status = "failed"
    graph_task: asyncio.Task[Any] | None = None
    trace_id: str | None = None
    trace_thread_id = thread_id_for(stored_user, conversation_id)
    trace_user_id = stored_user.user_id or (
        f"service:{stored_user.service_id}" if stored_user.service_id else None
    )
    with request_trace(
        "approval.resume",
        session_id=trace_thread_id,
        input=state["messages"],
        tags=["brass", "approval_resume"],
        user_id=trace_user_id,
    ) as trace:
        trace_id = trace.trace_id
        try:
            graph_task = asyncio.create_task(graph.ainvoke(state, config=config))
            if run_manager is not None:
                run_record = run_manager.start(
                    request_id,
                    conversation_id=conversation_id,
                    workflow_id=record.workflow_id or state.get("explicit_workflow_id"),
                    agent_id=record.agent_id or state.get("explicit_agent_id"),
                    actor=record.actor,
                    task=graph_task,
                )
                run_token = run_record.token
                update_trace = getattr(run_manager, "update_trace", None)
                if callable(update_trace):
                    update_trace(request_id, trace.trace_id, token=run_token)
                config["configurable"]["sandbox_callback"] = (
                    lambda sandbox_id: run_manager.update_sandbox(
                        request_id, sandbox_id, token=run_token
                    )
                )
            try:
                result = await graph_task
            except asyncio.CancelledError:
                if _resume_cancel_requested(run_manager, request_id, run_token):
                    status = "cancelled"
                    result = _cancelled_resume(record)
                else:
                    graph_task.cancel()
                    raise
            else:
                status = result.get("status") or "ok"
                if run_manager is not None:
                    run_manager.update_route(
                        request_id,
                        workflow_id=result.get("workflow_id"),
                        agent_id=result.get("agent_id"),
                        token=run_token,
                    )
        except asyncio.CancelledError:
            status = "cancelled"
            if graph_task is not None and not graph_task.done():
                graph_task.cancel()
            raise
        finally:
            if run_manager is not None:
                run_manager.finish(
                    request_id,
                    status,
                    approval_id=result.get("approval_id"),
                    token=run_token,
                )
    return _result_summary(result, trace_id=trace_id)


async def _sync_conversation_history(
    request: Request,
    record: ApprovalRecord,
    resumed: dict[str, Any] | None,
) -> None:
    store = getattr(request.app.state, "conversation_store", None)
    if store is None:
        return
    try:
        await record_approval_resume(store, record, resumed)
    except Exception:
        logger.exception(
            "failed to sync conversation history for approval %s", record.id
        )


async def _resume(
    request: Request, record: ApprovalRecord
) -> tuple[dict[str, Any] | None, str, str]:
    store = await _store(request)
    try:
        await store.update_resume(record.id, status="running")
    except Exception:
        logger.exception("failed to mark approval %s running", record.id)
    try:
        resumed = await resume_record(
            getattr(request.app.state, "graph", None),
            record,
            run_manager=_run_manager(request),
        )
    except asyncio.CancelledError:
        try:
            await store.update_resume(
                record.id, status="cancelled", error="run cancelled"
            )
        except Exception:
            logger.exception("failed to mark approval %s cancelled", record.id)
        raise
    except Exception:
        logger.exception("approval resume failed for %s", record.id)
        try:
            await store.update_resume(
                record.id, status="failed", error="approval resume failed"
            )
        except Exception:
            logger.exception("failed to mark approval %s failed", record.id)
        await _sync_conversation_history(request, record, None)
        return _failed_resume(record), "failed", "approval resume failed"
    await _sync_conversation_history(request, record, resumed)
    if resumed is None:
        try:
            await store.update_resume(record.id, status="skipped")
        except Exception:
            logger.exception("failed to mark approval %s skipped", record.id)
        return None, "skipped", ""
    if resumed.get("status") == "cancelled":
        try:
            await store.update_resume(
                record.id, status="cancelled", error="run cancelled"
            )
        except Exception:
            logger.exception("failed to mark approval %s cancelled", record.id)
        return resumed, "cancelled", "run cancelled"
    if resumed.get("status") == "approval_conflict":
        try:
            await store.update_resume(
                record.id, status="failed", error="approval conflict"
            )
        except Exception:
            logger.exception("failed to mark approval %s failed", record.id)
        return resumed, "failed", "approval conflict"
    try:
        await store.update_resume(record.id, status="succeeded")
    except Exception:
        logger.exception("failed to mark approval %s succeeded", record.id)
    return resumed, "succeeded", ""


def _emit_decided(record: ApprovalRecord) -> None:
    try:
        emit_event(
            "approval_decided",
            approval_id=record.id,
            allowed=record.status == "approved",
            agent_id=record.agent_id,
            workflow_id=record.workflow_id,
            node_id=record.node_id,
        )
    except Exception:  # noqa: BLE001 - lifecycle telemetry must not break decisions
        logger.exception("failed to emit approval_decided for %s", record.id)


async def _decide(
    request: Request,
    record: ApprovalRecord,
    *,
    decision: str,
    reason: str,
    actor: str,
    user: UserContext | None = None,
    auth_method: str | None = None,
) -> tuple[ApprovalRecord | None, dict[str, Any] | None, tuple[int, str] | None]:
    store = await _store(request)
    status = "approved" if decision == "approve" else "denied"
    try:
        updated = await store.decide(
            record.id,
            status=status,
            decided_by=actor,
            reason=reason[:500],
        )
    except ApprovalNotFound:
        return None, None, (404, "approval not found")
    except ApprovalExpired:
        if _run_is_cancelled(request, record):
            return None, None, (409, "run cancelled")
        return None, None, (409, "approval expired")
    except ApprovalConflict:
        return None, None, (409, "approval already decided")
    except Exception:
        logger.exception("failed to decide approval %s", record.id)
        return None, None, (503, "approval store unavailable")
    audit_security_event(
        event="approval_decided",
        outcome=status,
        user=user,
        actor=actor,
        auth_method=auth_method,
        reason=reason[:200] or status,
        agent_id=updated.agent_id,
        resource="approval",
        request_id=updated.request_id,
        conversation_id=updated.conversation_id,
        sandbox_id=updated.sandbox_id,
        workflow_id=updated.workflow_id,
        node_id=updated.node_id,
        approval_id=updated.id,
    )
    _emit_decided(updated)
    resumed, resume_status, resume_error = await _resume(request, updated)
    updated.resume_status = resume_status
    updated.resume_error = resume_error
    return updated, resumed, None


def _decision_response(
    updated: ApprovalRecord, decision: str, resumed: dict[str, Any] | None
) -> dict[str, Any]:
    return {
        "approval": updated.public_dict(),
        "decision": decision,
        "status": resumed.get("status") if resumed else updated.status,
        "final": resumed.get("final") if resumed else None,
        "result": resumed,
    }


async def retry_failed_resume(
    request: Request,
    record: ApprovalRecord,
    *,
    decision: str,
    user: UserContext | None = None,
    actor: str | None = None,
    auth_method: str | None = None,
) -> dict[str, Any]:
    """Retry a failed approval resume and emit the shared audit event."""
    resumed, resume_status, resume_error = await _resume(request, record)
    record.resume_status = resume_status
    record.resume_error = resume_error
    audit_security_event(
        event="approval_resume_retried",
        outcome=resume_status,
        user=user,
        actor=actor or (user.actor if user else None),
        auth_method=auth_method,
        reason=resume_error or "resume retry",
        agent_id=record.agent_id,
        resource="approval",
        request_id=record.request_id,
        conversation_id=record.conversation_id,
        approval_id=record.id,
    )
    return _decision_response(record, decision, resumed)


@router.get("/api/approvals")
async def list_approvals(
    request: Request,
    user: Annotated[UserContext, Depends(require_user)],
    status: str | None = Query(default="pending"),
    scope: Literal["mine", "all"] = Query(default="mine"),
    conversation_id: str | None = Query(default=None, max_length=128),
):
    store = await _store(request)
    actor = None if scope == "all" and _is_admin(user) else user.actor
    status_filter = None if status in (None, "", "all") else status
    try:
        records = await store.list(status=status_filter, actor=actor)
    except Exception:
        logger.exception("failed to list approvals")
        return _error(503, "approval store unavailable")
    if conversation_id:
        records = [
            record for record in records if record.conversation_id == conversation_id
        ]
    return {"approvals": [record.public_dict() for record in records]}


@router.get("/api/approvals/{approval_id}")
async def get_approval(
    approval_id: str,
    request: Request,
    user: Annotated[UserContext, Depends(require_user)],
):
    store = await _store(request)
    try:
        record = await store.get(approval_id)
    except Exception:
        logger.exception("failed to read approval %s", approval_id)
        return _error(503, "approval store unavailable")
    if record is None:
        return _error(404, "approval not found")
    if not _may_decide(user, record):
        return _error(403, "forbidden")
    return record.public_dict()


@router.post("/api/approvals/{approval_id}/decision")
async def decide_approval(
    approval_id: str,
    body: DecisionBody,
    request: Request,
    user: Annotated[UserContext, Depends(require_user)],
):
    store = await _store(request)
    try:
        record = await store.get(approval_id)
    except Exception:
        logger.exception("failed to read approval %s", approval_id)
        return _error(503, "approval store unavailable")
    if record is None:
        return _error(404, "approval not found")
    if not _may_decide(user, record):
        audit_security_event(
            event="authorization_denial",
            outcome="denied",
            user=user,
            agent_id=record.agent_id,
            resource="approval",
            reason="approval_actor_mismatch",
            request_id=record.request_id,
            conversation_id=record.conversation_id,
            approval_id=record.id,
        )
        return _error(403, "forbidden")
    if record.status == "cancelled":
        return _error(409, "approval cancelled")
    if _run_is_cancelled(request, record):
        return _error(409, "run cancelled")
    if record.status in ("approved", "denied"):
        expected = "approve" if record.status == "approved" else "deny"
        if body.decision != expected:
            return _error(409, "approval already decided")
        if (
            record.resume_status == "failed"
            and record.consumed_at is None
            and record.continuation
        ):
            return await retry_failed_resume(
                request, record, decision=body.decision, user=user
            )
        if record.consumed_at is not None:
            return _error(409, "approval decision already used")
        return _error(409, "approval already decided")
    if record.status == "expired":
        return _error(409, "approval expired")
    updated, resumed, error = await _decide(
        request,
        record,
        decision=body.decision,
        reason=(body.reason or "").strip(),
        actor=user.actor,
        user=user,
    )
    if error is not None:
        return _error(error[0], error[1])
    assert updated is not None
    return _decision_response(updated, body.decision, resumed)


def _page(title: str, body: str, *, status_code: int = 200) -> HTMLResponse:
    document = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
body {{ font-family: system-ui, sans-serif; max-width: 760px; margin: 40px auto; padding: 0 16px; }}
pre {{ background: #f4f4f4; padding: 12px; overflow: auto; white-space: pre-wrap; }}
button {{ padding: 8px 16px; margin-right: 8px; }}
.deny {{ background: #fee; }}
</style>
</head>
<body>
{body}
</body>
</html>"""
    return HTMLResponse(
        document,
        status_code=status_code,
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _approval_page(record: ApprovalRecord) -> HTMLResponse:
    settings = get_settings()
    if not settings.approval_html_enabled:
        return _page("Not found", "<h1>Not found</h1>", status_code=404)
    if not record.link_token or not record.csrf_token:
        return _page(
            "Brass approval",
            "<h1>Approval configuration error</h1>",
            status_code=409,
        )
    preview = html.escape(
        json.dumps(record.args_preview, indent=2, sort_keys=True, default=str)
    )
    if record.status != "pending":
        body = (
            f"<h1>Approval {html.escape(record.status)}</h1>"
            f"<p>Tool: <code>{html.escape(record.server)}__{html.escape(record.tool)}</code></p>"
        )
        return _page("Brass approval", body, status_code=409 if record.status == "expired" else 200)
    body = f"""<h1>Approval required</h1>
<p><strong>Tool:</strong> <code>{html.escape(record.server)}__{html.escape(record.tool)}</code></p>
<p><strong>Agent:</strong> {html.escape(record.agent_id)}</p>
<p><strong>Requested by:</strong> {html.escape(record.actor)}</p>
<p><strong>Expires:</strong> {html.escape(record.expires_at.isoformat())}</p>
<h2>Arguments preview</h2>
<pre>{preview}</pre>
<form method="post" action="/approvals/{html.escape(record.id)}/decision">
  <input type="hidden" name="token" id="brass-approval-token" value="">
  <input type="hidden" name="csrf" id="brass-approval-csrf" value="">
  <label>Reason (optional):<br>
    <input type="text" name="reason" maxlength="500" size="60">
  </label>
  <p>
    <button type="submit" name="decision" value="approve">Approve</button>
    <button type="submit" name="decision" value="deny" class="deny">Deny</button>
  </p>
</form>
<script>
(function () {{
  var params = new URLSearchParams(window.location.hash.replace(/^#/, ""));
  var token = document.getElementById("brass-approval-token");
  var csrf = document.getElementById("brass-approval-csrf");
  if (token) token.value = params.get("token") || params.get("amp;token") || "";
  if (csrf) csrf.value = params.get("csrf") || params.get("amp;csrf") || "";
}})();
</script>"""
    return _page("Brass approval", body)


def _result_page_body(
    updated: ApprovalRecord, resumed: dict[str, Any] | None
) -> list[str]:
    body = [
        f"<h1>Approval {html.escape(updated.status)}</h1>",
        f"<p>Tool: <code>{html.escape(updated.server)}__{html.escape(updated.tool)}</code></p>",
    ]
    if resumed:
        body.append(
            f"<p><strong>Status:</strong> {html.escape(str(resumed.get('status')))}</p>"
        )
        if resumed.get("final"):
            body.append(
                f"<h2>Result</h2><pre>{html.escape(str(resumed['final']))}</pre>"
            )
        next_approval = resumed.get("approval")
        if isinstance(next_approval, dict) and next_approval.get("id"):
            next_link = next_approval.get("fallback_url")
            if next_link:
                body.append(
                    f'<p><a href="{html.escape(next_link)}">Review next approval</a></p>'
                )
    return body


@router.get("/approvals/{approval_id}")
async def approval_page(
    approval_id: str,
    request: Request,
    token: str = Query(default=""),
):
    settings = get_settings()
    if not settings.approval_html_enabled:
        return _page("Not found", "<h1>Not found</h1>", status_code=404)
    store = await _store(request)
    try:
        record = await store.get(approval_id)
    except Exception:
        logger.exception("failed to read approval %s", approval_id)
        return _page("Unavailable", "<h1>Approval store unavailable</h1>", status_code=503)
    if record is None:
        return _page("Not found", "<h1>Not found</h1>", status_code=404)
    if token and (
        not record.link_token
        or not secrets.compare_digest(token, record.link_token)
    ):
        return _page("Not found", "<h1>Not found</h1>", status_code=404)
    return _approval_page(record)


@router.post("/approvals/{approval_id}/decision")
async def approval_form_decision(approval_id: str, request: Request):
    settings = get_settings()
    if not settings.approval_html_enabled:
        return _page("Not found", "<h1>Not found</h1>", status_code=404)
    store = await _store(request)
    try:
        record = await store.get(approval_id)
    except Exception:
        logger.exception("failed to read approval %s", approval_id)
        return _page("Unavailable", "<h1>Approval store unavailable</h1>", status_code=503)
    if record is None:
        return _page("Not found", "<h1>Approval not found</h1>", status_code=404)
    raw = (await request.body()).decode("utf-8", errors="replace")
    form = parse_qs(raw, keep_blank_values=True)
    token = (form.get("token") or [""])[0]
    csrf = (form.get("csrf") or [""])[0]
    if (
        not record.link_token
        or not record.csrf_token
        or not token
        or not csrf
        or not secrets.compare_digest(token, record.link_token)
        or not secrets.compare_digest(csrf, record.csrf_token)
    ):
        return _page("Forbidden", "<h1>Invalid approval token</h1>", status_code=403)
    decision = (form.get("decision") or [""])[0]
    if decision not in ("approve", "deny"):
        return _page("Bad request", "<h1>Invalid decision</h1>", status_code=400)
    reason = (form.get("reason") or [""])[0].strip()[:500]
    if record.status == "cancelled":
        return _page(
            "Brass approval", "<h1>Approval cancelled</h1>", status_code=409
        )
    if _run_is_cancelled(request, record):
        return _page("Brass approval", "<h1>Run cancelled</h1>", status_code=409)
    if record.status in ("approved", "denied"):
        expected = "approve" if record.status == "approved" else "deny"
        if decision != expected:
            return _page(
                "Brass approval",
                "<h1>Approval already decided</h1>",
                status_code=409,
            )
        if (
            record.resume_status == "failed"
            and record.consumed_at is None
            and record.continuation
        ):
            resumed, resume_status, resume_error = await _resume(request, record)
            record.resume_status = resume_status
            record.resume_error = resume_error
            audit_security_event(
                event="approval_resume_retried",
                outcome=resume_status,
                actor=record.actor,
                reason=resume_error or "resume retry",
                agent_id=record.agent_id,
                resource="approval",
                request_id=record.request_id,
                conversation_id=record.conversation_id,
                approval_id=record.id,
            )
            return _page(
                "Brass approval", "".join(_result_page_body(record, resumed))
            )
        return _page(
            "Brass approval",
            "<h1>Approval already decided</h1>",
            status_code=409,
        )
    if record.status == "expired":
        return _page("Brass approval", "<h1>Approval expired</h1>", status_code=409)
    updated, resumed, error = await _decide(
        request,
        record,
        decision=decision,
        reason=reason,
        actor=record.actor,
        user=None,
    )
    if error is not None:
        return _page(
            "Brass approval",
            f"<h1>Approval {html.escape(error[1])}</h1>",
            status_code=error[0],
        )
    assert updated is not None
    return _page("Brass approval", "".join(_result_page_body(updated, resumed)))
