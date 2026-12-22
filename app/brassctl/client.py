"""HTTP client for the Brass Admin API."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx

from ..services.registry_validation import valid_id


def _path_id(record_id: str) -> str:
    if not valid_id(record_id):
        raise ValueError("invalid record id")
    return quote(record_id, safe="")


class TransportError(Exception):
    """Network/timeout/server transport failure."""


class ApiError(Exception):
    """Admin API domain/HTTP error using the shared JSON error envelope."""

    def __init__(
        self,
        status_code: int,
        *,
        error: str,
        detail: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail or error)
        self.status_code = status_code
        self.error = error
        self.detail = detail
        self.payload = payload or {
            key: value
            for key, value in (
                ("error", error),
                ("detail", detail),
            )
            if value is not None
        }

    def envelope(self) -> dict[str, Any]:
        return dict(self.payload)


class BrassClient:
    def __init__(
        self,
        endpoint: str,
        token: str | None,
        *,
        timeout: float = 30.0,
        verify: bool = True,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.Client(
            base_url=endpoint.rstrip("/"),
            headers=headers,
            timeout=timeout,
            verify=verify,
            transport=transport,
        )

    def __enter__(self) -> BrassClient:
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: Any = None,
    ) -> Any:
        try:
            response = self._client.request(method, path, json=json, params=params)
        except httpx.HTTPError as exc:
            raise TransportError(f"{type(exc).__name__}: {exc}") from exc
        if response.status_code >= 400:
            payload: dict[str, Any] = {}
            error = f"http_{response.status_code}"
            detail: str | None = None
            try:
                decoded = response.json()
            except ValueError:
                decoded = None
            if isinstance(decoded, dict):
                payload = decoded
                raw_error = decoded.get("error")
                if isinstance(raw_error, str) and raw_error:
                    error = raw_error
                raw_detail = decoded.get("detail")
                if isinstance(raw_detail, str):
                    detail = raw_detail
            else:
                text = response.text.strip()
                if text:
                    detail = text[:300]
            if response.status_code >= 500 and response.status_code != 503:
                raise TransportError(
                    detail or f"server returned HTTP {response.status_code}"
                )
            raise ApiError(
                response.status_code,
                error=error,
                detail=detail,
                payload=payload or None,
            )
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise TransportError("server returned a malformed JSON response") from exc

    def list_records(
        self,
        resource_path: str,
        *,
        enabled: bool | None = None,
        labels: list[str] | None = None,
    ) -> dict[str, Any]:
        params: list[tuple[str, str]] = []
        if enabled is not None:
            params.append(("enabled", "true" if enabled else "false"))
        for label in labels or []:
            params.append(("label", label))
        result = self._request("GET", resource_path, params=params or None)
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected list response")
        return result

    def get_record(self, resource_path: str, record_id: str) -> dict[str, Any]:
        result = self._request("GET", f"{resource_path}/{_path_id(record_id)}")
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected record response")
        return result

    def create_record(
        self, resource_path: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        result = self._request("POST", resource_path, json=payload)
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected record response")
        return result

    def update_record(
        self,
        resource_path: str,
        record_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        result = self._request(
            "PUT", f"{resource_path}/{_path_id(record_id)}", json=payload
        )
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected record response")
        return result

    def delete_record(self, resource_path: str, record_id: str) -> dict[str, Any]:
        result = self._request("DELETE", f"{resource_path}/{_path_id(record_id)}")
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected delete response")
        return result

    def set_enabled(
        self,
        resource_path: str,
        record_id: str,
        *,
        enabled: bool,
    ) -> dict[str, Any]:
        action = "enable" if enabled else "disable"
        result = self._request("POST", f"{resource_path}/{_path_id(record_id)}/{action}")
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected record response")
        return result

    def get_registries(self) -> dict[str, Any]:
        result = self._request("GET", "/api/registries")
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected registry response")
        return result

    def get_registry_records(self, kind: str) -> dict[str, Any]:
        result = self._request("GET", f"/api/registries/{kind}")
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected registry response")
        return result

    def get_workflow_dependencies(self, workflow_id: str) -> dict[str, Any]:
        result = self._request(
            "GET", f"/api/workflows/{_path_id(workflow_id)}/dependencies"
        )
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected dependency response")
        return result

    def get_teardown_plan(self, workflow_id: str, mode: str = "disable") -> dict[str, Any]:
        result = self._request(
            "GET",
            f"/api/workflows/{_path_id(workflow_id)}/teardown-plan",
            params={"mode": mode},
        )
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected teardown plan response")
        return result

    def execute_teardown(
        self,
        workflow_id: str,
        mode: str,
        plan_digest: str,
    ) -> dict[str, Any]:
        result = self._request(
            "POST",
            f"/api/workflows/{_path_id(workflow_id)}/{mode}-cascade",
            json={"plan_digest": plan_digest},
        )
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected teardown response")
        return result

    def patch_labels(
        self,
        resource_path: str,
        record_id: str,
        *,
        set_labels: dict[str, str] | None = None,
        remove_labels: list[str] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"remove": list(remove_labels or [])}
        if set_labels is not None:
            payload["set"] = set_labels
        result = self._request(
            "PATCH",
            f"{resource_path}/{_path_id(record_id)}/labels",
            json=payload,
        )
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected label response")
        return result

    def bulk_action(
        self,
        resource_path: str,
        action: str,
        *,
        selector: list[str],
        dry_run: bool,
        plan_digest: str | None = None,
        set_labels: dict[str, str] | None = None,
        remove_labels: list[str] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "selector": selector,
            "dry_run": dry_run,
        }
        if plan_digest is not None:
            payload["plan_digest"] = plan_digest
        if action == "labels":
            if set_labels is not None:
                payload["set"] = set_labels
            payload["remove"] = list(remove_labels or [])
        result = self._request(
            "POST",
            f"{resource_path}/bulk/{action}",
            json=payload,
        )
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected bulk action response")
        return result

    def get_status(self) -> dict[str, Any]:
        result = self._request("GET", "/api/status")
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected status response")
        return result

    def update_config(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        result = self._request("PUT", path, json=payload)
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected config response")
        return result

    def reload(self) -> dict[str, Any]:
        result = self._request("POST", "/api/registry/reload")
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected reload response")
        return result

    def list_runs(
        self,
        *,
        status: str | None = None,
        workflow_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, str] = {}
        if status:
            params["status"] = status
        if workflow_id:
            params["workflow_id"] = workflow_id
        if conversation_id:
            params["conversation_id"] = conversation_id
        result = self._request("GET", "/api/runs", params=params or None)
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected run list response")
        return result

    def cancel_run(self, request_id: str) -> dict[str, Any]:
        result = self._request(
            "POST", f"/api/runs/{quote(request_id, safe='')}/cancel"
        )
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected cancel response")
        return result

    def cancel_all_runs(self) -> dict[str, Any]:
        result = self._request("POST", "/api/runs/cancel-all")
        if not isinstance(result, dict):
            raise TransportError("server returned an unexpected cancel response")
        return result
