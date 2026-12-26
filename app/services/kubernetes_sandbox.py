"""Kubernetes Pod sandbox backend with an HTTP runner (Phase 4.5 v1).

One Pod per workflow run in a dedicated namespace; Brass creates/deletes it via
the in-cluster ServiceAccount token and talks to the runner over HTTP using a
per-session bearer token.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
from pathlib import Path
from typing import Any

import httpx

from .sandbox import (
    SandboxConfig,
    SandboxError,
    SandboxExecResult,
    SandboxProfile,
    SandboxSession,
    _truncate,
)

logger = logging.getLogger(__name__)

_SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def _service_account_token() -> str:
    path = _SA_DIR / "token"
    try:
        token = path.read_text().strip()
    except OSError as exc:
        raise SandboxError("Kubernetes service account token is not available") from exc
    if not token:
        raise SandboxError("Kubernetes service account token is empty")
    return token


def _api_base_url() -> str:
    host = os.environ.get("KUBERNETES_SERVICE_HOST")
    port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
    if not host:
        raise SandboxError("KUBERNETES_SERVICE_HOST is not set")
    return f"https://{host}:{port}"


def build_pod_manifest(
    *,
    session_id: str,
    profile: SandboxProfile,
    token: str,
    config: SandboxConfig,
) -> dict[str, Any]:
    name = f"brass-sbx-{session_id}"
    env: list[dict[str, Any]] = [
        {"name": "BRASS_SANDBOX_TOKEN", "value": token},
        {"name": "SANDBOX_WORKDIR", "value": profile.workdir},
        {"name": "SANDBOX_PORT", "value": str(config.runner_port)},
        {"name": "SANDBOX_TIMEOUT_SECONDS", "value": str(profile.timeout_seconds)},
        {"name": "SANDBOX_MAX_OUTPUT_CHARS", "value": str(profile.max_output_chars)},
        {"name": "SANDBOX_MAX_FILE_CHARS", "value": str(profile.max_file_chars)},
        {"name": "SANDBOX_MAX_PATCH_CHARS", "value": str(profile.max_patch_chars)},
    ]
    env.extend({"name": key, "value": value} for key, value in profile.env.items())
    for var, ref in profile.secret_env.items():
        env.append(
            {
                "name": var,
                "valueFrom": {
                    "secretKeyRef": {
                        "name": ref.secret,
                        "key": ref.key,
                        "optional": False,
                    }
                },
            }
        )
    if profile.secret_env:
        env.append(
            {
                "name": "SANDBOX_REDACT_ENV",
                "value": ",".join(sorted(profile.secret_env)),
            }
        )
    labels = {
        "app": "brass-sandbox",
        "brass-session": session_id,
        "brass-network": "enabled" if profile.network else "disabled",
    }
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": config.namespace,
            "labels": labels,
        },
        "spec": {
            "restartPolicy": "Never",
            "activeDeadlineSeconds": profile.session_timeout_seconds,
            "automountServiceAccountToken": False,
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": 10001,
                "runAsGroup": 10001,
                "fsGroup": 10001,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [
                {
                    "name": "sandbox",
                    "image": profile.image,
                    "imagePullPolicy": "IfNotPresent",
                    "command": ["python", "/sandbox_runner.py"],
                    "ports": [
                        {"name": "sandbox", "containerPort": config.runner_port}
                    ],
                    "env": env,
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "readOnlyRootFilesystem": True,
                        "capabilities": {"drop": ["ALL"]},
                    },
                    "resources": {
                        "requests": {
                            "cpu": profile.cpu_request,
                            "memory": profile.memory_request,
                        },
                        "limits": {
                            "cpu": profile.cpu_limit,
                            "memory": profile.memory_limit,
                        },
                    },
                    "volumeMounts": [
                        {"name": "workspace", "mountPath": profile.workdir},
                        {"name": "tmp", "mountPath": "/tmp"},
                    ],
                    "startupProbe": {
                        "tcpSocket": {"port": "sandbox"},
                        "periodSeconds": 1,
                        "failureThreshold": 60,
                    },
                }
            ],
            "volumes": [
                {"name": "workspace", "emptyDir": {}},
                {"name": "tmp", "emptyDir": {}},
            ],
        },
    }


def build_network_policy_manifest(
    *,
    session_id: str,
    namespace: str,
    profile: SandboxProfile,
) -> dict[str, Any]:
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {
            "name": f"brass-sbx-{session_id}-netpol",
            "namespace": namespace,
            "labels": {
                "app": "brass-sandbox",
                "brass-session": session_id,
            },
        },
        "spec": {
            "podSelector": {
                "matchLabels": {
                    "app": "brass-sandbox",
                    "brass-session": session_id,
                }
            },
            # Sandbox commands need no network access when network=false.
            "policyTypes": ["Egress"],
            "egress": [] if not profile.network else [{}],
        },
    }


class KubernetesApi:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        token = _service_account_token()
        ca_path = _SA_DIR / "ca.crt"
        if not ca_path.exists():
            raise SandboxError("Kubernetes CA certificate is not available")
        self._client = httpx.AsyncClient(
            base_url=_api_base_url(),
            verify=str(ca_path),
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
            timeout=30.0,
            transport=transport,
        )

    async def create_pod(self, namespace: str, manifest: dict[str, Any]) -> None:
        response = await self._client.post(
            f"/api/v1/namespaces/{namespace}/pods", json=manifest
        )
        if response.status_code >= 400:
            raise SandboxError(
                f"failed to create sandbox pod: HTTP {response.status_code} "
                f"{_kube_message(response)}"
            )

    async def get_pod(self, namespace: str, name: str) -> dict[str, Any]:
        response = await self._client.get(
            f"/api/v1/namespaces/{namespace}/pods/{name}"
        )
        if response.status_code >= 400:
            raise SandboxError(
                f"failed to read sandbox pod: HTTP {response.status_code} "
                f"{_kube_message(response)}"
            )
        data = response.json()
        return data if isinstance(data, dict) else {}

    async def delete_pod(self, namespace: str, name: str) -> None:
        response = await self._client.request(
            "DELETE",
            f"/api/v1/namespaces/{namespace}/pods/{name}",
            json={"gracePeriodSeconds": 0, "propagationPolicy": "Background"},
        )
        if response.status_code not in (200, 202, 404):
            raise SandboxError(
                f"failed to delete sandbox pod: HTTP {response.status_code} "
                f"{_kube_message(response)}"
            )

    async def create_network_policy(
        self, namespace: str, name: str, manifest: dict[str, Any]
    ) -> None:
        response = await self._client.post(
            f"/apis/networking.k8s.io/v1/namespaces/{namespace}/networkpolicies",
            json=manifest,
        )
        if response.status_code >= 400:
            raise SandboxError(
                f"failed to create sandbox network policy: HTTP {response.status_code} "
                f"{_kube_message(response)}"
            )

    async def delete_network_policy(self, namespace: str, name: str) -> None:
        response = await self._client.request(
            "DELETE",
            f"/apis/networking.k8s.io/v1/namespaces/{namespace}/networkpolicies/{name}",
            json={"gracePeriodSeconds": 0, "propagationPolicy": "Background"},
        )
        if response.status_code not in (200, 202, 404):
            raise SandboxError(
                f"failed to delete sandbox network policy: HTTP {response.status_code} "
                f"{_kube_message(response)}"
            )

    async def aclose(self) -> None:
        await self._client.aclose()


def _kube_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(payload, dict):
        message = payload.get("message")
        if isinstance(message, str):
            return message[:200]
    return ""


class KubernetesSandboxSession(SandboxSession):
    def __init__(
        self,
        *,
        profile_name: str,
        profile: SandboxProfile,
        config: SandboxConfig,
        api_transport: httpx.AsyncBaseTransport | None = None,
        runner_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(
            profile_name=profile_name,
            profile=profile,
            backend_name="kubernetes",
        )
        self._config = config
        self._token = secrets.token_urlsafe(32)
        self._pod_name = f"brass-sbx-{self.id}"
        self._api: KubernetesApi | None = None
        self._http: httpx.AsyncClient | None = None
        self._created = False
        self._policy_created = False
        self._api_transport = api_transport
        self._runner_transport = runner_transport

    @property
    def workspace(self) -> Path:
        raise SandboxError("kubernetes sandbox has no local workspace path")

    async def start(self) -> None:
        if self._started:
            return
        self._api = KubernetesApi(transport=self._api_transport)
        manifest = build_pod_manifest(
            session_id=self.id,
            profile=self.profile,
            token=self._token,
            config=self._config,
        )
        self._created = True
        try:
            if (
                not self.profile.network
                and self._config.manage_network_policy
            ):
                policy_name = f"brass-sbx-{self.id}-netpol"
                self._policy_created = True
                await self._api.create_network_policy(
                    self._config.namespace,
                    policy_name,
                    build_network_policy_manifest(
                        session_id=self.id,
                        namespace=self._config.namespace,
                        profile=self.profile,
                    ),
                )
            await self._api.create_pod(self._config.namespace, manifest)
            pod_ip = await self._wait_for_pod()
            self._http = httpx.AsyncClient(
                base_url=f"http://{pod_ip}:{self._config.runner_port}",
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=float(self.profile.timeout_seconds + 10),
                transport=self._runner_transport,
            )
            await self._wait_for_runner()
        except BaseException:
            try:
                await self.stop()
            except Exception:
                logger.exception("failed to clean up sandbox pod after start failure")
            raise
        self._started = True

    async def _wait_for_pod(self) -> str:
        assert self._api is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._config.startup_timeout_seconds
        last_error = "pod did not become ready"
        while loop.time() < deadline:
            try:
                pod = await self._api.get_pod(self._config.namespace, self._pod_name)
            except SandboxError as exc:
                last_error = str(exc)
                await asyncio.sleep(0.5)
                continue
            phase = (pod.get("status") or {}).get("phase")
            pod_ip = (pod.get("status") or {}).get("podIP")
            if phase in ("Failed", "Succeeded"):
                raise SandboxError(f"sandbox pod ended in phase {phase}")
            if phase == "Running" and isinstance(pod_ip, str) and pod_ip:
                return pod_ip
            last_error = f"pod phase {phase!r}, no pod IP yet"
            await asyncio.sleep(0.5)
        raise SandboxError(
            f"sandbox pod did not start within "
            f"{self._config.startup_timeout_seconds}s: {last_error}"
        )

    async def _wait_for_runner(self) -> None:
        if self._http is None:
            raise SandboxError("sandbox HTTP client is not initialized")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._config.startup_timeout_seconds
        while loop.time() < deadline:
            try:
                response = await self._http.get("/health", timeout=2.0)
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.5)
        raise SandboxError(
            f"sandbox runner did not become healthy within "
            f"{self._config.startup_timeout_seconds}s"
        )

    async def stop(self) -> None:
        http = self._http
        self._http = None
        if http is not None:
            try:
                await http.aclose()
            except Exception:
                logger.exception("failed to close sandbox HTTP client for %s", self._pod_name)
        api = self._api
        self._api = None
        if api is not None:
            if self._created:
                try:
                    await api.delete_pod(self._config.namespace, self._pod_name)
                except Exception:
                    logger.exception("failed to delete sandbox pod %s", self._pod_name)
            if self._policy_created:
                try:
                    await api.delete_network_policy(
                        self._config.namespace, f"brass-sbx-{self.id}-netpol"
                    )
                except Exception:
                    logger.exception(
                        "failed to delete sandbox network policy for %s", self._pod_name
                    )
            try:
                await api.aclose()
            except Exception:
                logger.exception("failed to close Kubernetes API client")
        self._created = False
        self._policy_created = False
        self._started = False
        self.root = None

    async def _post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if self._http is None:
            raise SandboxError("sandbox is not running")
        try:
            response = await self._http.post(
                path,
                json=payload,
                timeout=timeout or float(self.profile.timeout_seconds + 10),
            )
        except httpx.TimeoutException as exc:
            raise SandboxError("sandbox runner timed out") from exc
        except httpx.HTTPError as exc:
            raise SandboxError(f"sandbox runner unavailable: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            try:
                error = response.json().get("error")
            except ValueError:
                error = response.text[:200]
            raise SandboxError(str(error or f"runner HTTP {response.status_code}"))
        try:
            data = response.json()
        except ValueError as exc:
            raise SandboxError("invalid sandbox runner response") from exc
        return data if isinstance(data, dict) else {}

    async def exec(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout_seconds: int | None = None,
    ) -> SandboxExecResult:
        command = command.strip()
        if not command:
            raise SandboxError("command is required")
        timeout = max(
            1, min(timeout_seconds or self.profile.timeout_seconds, 600)
        )
        payload: dict[str, Any] = {
            "command": command,
            "timeout_seconds": timeout,
        }
        if cwd:
            payload["cwd"] = cwd
        try:
            data = await self._post("/exec", payload, timeout=timeout + 10)
        except SandboxError as exc:
            if "timed out" in str(exc):
                return SandboxExecResult(
                    exit_code=-1,
                    stdout="",
                    stderr=f"Command timed out after {timeout}s.",
                    timed_out=True,
                )
            raise
        return _exec_result(data, self.profile)

    async def read_file(
        self, path: str | Path, *, offset: int = 1, limit: int = 200
    ) -> str:
        data = await self._post(
            "/read_file",
            {"path": str(path), "offset": int(offset), "limit": int(limit)},
        )
        return str(data.get("content", ""))

    async def read_text(
        self, path: str | Path, *, max_chars: int = 500_000
    ) -> str:
        data = await self._post(
            "/read_text",
            {"path": str(path), "max_chars": int(max_chars)},
        )
        return str(data.get("content", ""))

    async def write_file(self, path: str | Path, content: str) -> str:
        data = await self._post(
            "/write_file", {"path": str(path), "content": content}
        )
        return str(data.get("message", ""))

    async def edit_file(
        self,
        path: str | Path,
        old_text: str,
        new_text: str,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "path": str(path),
            "old_text": old_text,
            "new_text": new_text,
        }
        if start_line is not None:
            payload["start_line"] = int(start_line)
        if end_line is not None:
            payload["end_line"] = int(end_line)
        data = await self._post("/edit_file", payload)
        return str(data.get("message", ""))

    async def apply_patch(self, patch: str) -> SandboxExecResult:
        if not isinstance(patch, str) or not patch.strip():
            raise SandboxError("patch is required")
        if len(patch) > self.profile.max_patch_chars:
            raise SandboxError(
                f"patch too large ({len(patch)} chars; max {self.profile.max_patch_chars})"
            )
        data = await self._post("/apply_patch", {"patch": patch})
        return _exec_result(data, self.profile)

    async def list_dir(self, path: str | Path = ".") -> str:
        data = await self._post("/list_dir", {"path": str(path)})
        return str(data.get("output", ""))

    async def grep(
        self, pattern: str, *, path: str | Path = ".", max_hits: int = 50
    ) -> str:
        data = await self._post(
            "/grep",
            {"pattern": pattern, "path": str(path), "max_hits": int(max_hits)},
        )
        return str(data.get("output", ""))

    async def git_status(self) -> SandboxExecResult:
        data = await self._post("/git_status", {})
        return _exec_result(data, self.profile)

    async def git_diff(self, *, path: str | None = None) -> SandboxExecResult:
        payload = {"path": path} if path else {}
        data = await self._post("/git_diff", payload)
        return _exec_result(data, self.profile)

    async def extract_patch(self) -> str:
        data = await self._post("/extract_patch", {})
        return str(data.get("patch", ""))


def _exec_result(
    data: dict[str, Any], profile: SandboxProfile
) -> SandboxExecResult:
    stdout, truncated_out = _truncate(
        str(data.get("stdout", "")), profile.max_output_chars
    )
    stderr, truncated_err = _truncate(
        str(data.get("stderr", "")), profile.max_output_chars
    )
    return SandboxExecResult(
        exit_code=int(data.get("exit_code", -1)),
        stdout=stdout,
        stderr=stderr,
        truncated=bool(data.get("truncated")) or truncated_out or truncated_err,
        timed_out=bool(data.get("timed_out", False)),
        duration_ms=float(data.get("duration_ms", 0.0)),
    )
