"""Ephemeral sandbox sessions and code tools (Phase 4.5 v1).

The agent loop stays in Brass; a sandbox provides an ephemeral workspace plus
bounded exec/file/git tools. Backends: `local` (dev/tests, host temp dir),
`docker` (one container per workflow run with a bind-mounted workspace) and
`kubernetes` (one Pod per workflow run with an HTTP sandbox runner).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
import shutil
import signal
import stat
import tempfile
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from .. import sandbox_runner
from .mcp import McpTool, McpToolResult

logger = logging.getLogger(__name__)


class SandboxError(RuntimeError):
    pass


BackendName = Literal["local", "docker", "kubernetes"]

_ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_K8S_LABEL_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
_SECRET_KEY_RE = re.compile(r"^[-._a-zA-Z0-9]+$")
_RESERVED_SECRET_ENV = {"BRASS_SANDBOX_TOKEN", "SANDBOX_REDACT_ENV"}


def _valid_k8s_secret_name(value: str) -> bool:
    if not value or len(value) > 253:
        return False
    labels = value.split(".")
    return all(
        bool(label) and len(label) <= 63 and _K8S_LABEL_RE.fullmatch(label) is not None
        for label in labels
    )


class SecretEnvRef(BaseModel):
    """Reference to a Kubernetes Secret key; never carries the value."""

    secret: str = Field(min_length=1, max_length=253)
    key: str = Field(min_length=1, max_length=253)

    @field_validator("secret")
    @classmethod
    def _validate_secret_name(cls, value: str) -> str:
        if not _valid_k8s_secret_name(value):
            raise ValueError(f"invalid Kubernetes Secret name: {value!r}")
        return value

    @field_validator("key")
    @classmethod
    def _validate_secret_key(cls, value: str) -> str:
        if not _SECRET_KEY_RE.fullmatch(value):
            raise ValueError(f"invalid Kubernetes Secret key: {value!r}")
        return value


class SandboxProfile(BaseModel):
    image: str = (
        "ghcr.io/rykhalskyi/brass-sandbox:"
        "sha-c9e139e8d70939a59769aaea11baecee822ecd97@"
        "sha256:b8765a9a262a94b1188d181be39de9e6ff742e1bcba5a7253b0e8d5faa4de7ed"
    )
    backend: BackendName | None = None
    workdir: str = "/workspace"
    timeout_seconds: int = 30
    session_timeout_seconds: int = 900
    max_output_chars: int = 8000
    max_file_chars: int = 20000
    max_patch_chars: int = 50000
    network: bool = False
    env: dict[str, str] = Field(default_factory=dict)
    secret_env: dict[str, SecretEnvRef] = Field(default_factory=dict)
    keep_alive_command: str = "sleep infinity"
    cpu_request: str = "100m"
    cpu_limit: str = "1"
    memory_request: str = "128Mi"
    memory_limit: str = "512Mi"

    @model_validator(mode="after")
    def _validate_secret_env(self) -> SandboxProfile:
        for var in self.env:
            if var in _RESERVED_SECRET_ENV or var.startswith("SANDBOX_"):
                raise ValueError(f"reserved env var name: {var!r}")
        for var in self.secret_env:
            if not _ENV_NAME_RE.fullmatch(var):
                raise ValueError(f"invalid secret env var name: {var!r}")
            if var in _RESERVED_SECRET_ENV or var.startswith("SANDBOX_"):
                raise ValueError(f"reserved secret env var name: {var!r}")
            if var in self.env:
                raise ValueError(f"env var {var!r} is set in both env and secret_env")
        if self.secret_env:
            if not self.network:
                raise ValueError("secret_env requires network: true")
            if self.backend in ("local", "docker"):
                raise ValueError(
                    f"secret_env is not supported by the {self.backend!r} sandbox backend"
                )
        return self


class SandboxConfig(BaseModel):
    backend: BackendName = "local"
    allow_local_backend: bool = False
    manage_network_policy: bool = True
    namespace: str = "brass-sandboxes"
    runner_port: int = 8080
    startup_timeout_seconds: int = 60
    default_profile: str = "default"
    allowed_secrets: list[str] = Field(default_factory=list)
    profiles: dict[str, SandboxProfile] = Field(
        default_factory=lambda: {"default": SandboxProfile()}
    )

    @field_validator("allowed_secrets")
    @classmethod
    def _validate_allowed_secrets(cls, values: list[str]) -> list[str]:
        for value in values:
            if not _valid_k8s_secret_name(value):
                raise ValueError(f"invalid allowed secret name: {value!r}")
        return values

    @model_validator(mode="after")
    def _validate_secret_refs(self) -> SandboxConfig:
        allowed = set(self.allowed_secrets)
        for profile_name, profile in self.profiles.items():
            for ref in profile.secret_env.values():
                if ref.secret not in allowed:
                    raise ValueError(
                        f"sandbox profile {profile_name!r} references secret "
                        f"{ref.secret!r} not in allowed_secrets"
                    )
        return self

    @classmethod
    def load(cls, path: Path) -> SandboxConfig:
        if not path.exists():
            return cls()
        data = yaml.safe_load(path.read_text()) or {}
        return cls.model_validate(data)

    def with_overrides(
        self,
        *,
        backend: str | None = None,
        allow_local_backend: bool | None = None,
        namespace: str | None = None,
        image: str | None = None,
        runner_port: int | None = None,
        startup_timeout_seconds: int | None = None,
    ) -> SandboxConfig:
        data = self.model_dump()
        if backend is not None:
            data["backend"] = backend
        if allow_local_backend is not None:
            data["allow_local_backend"] = allow_local_backend
        if namespace is not None:
            data["namespace"] = namespace
        if runner_port is not None:
            data["runner_port"] = runner_port
        if startup_timeout_seconds is not None:
            data["startup_timeout_seconds"] = startup_timeout_seconds
        if image is not None:
            for profile in data["profiles"].values():
                profile["image"] = image
        return SandboxConfig.model_validate(data)

    def profile(self, name: str | None) -> SandboxProfile:
        key = name or self.default_profile
        profile = self.profiles.get(key)
        if profile is None:
            raise SandboxError(f"sandbox profile {key!r} is not configured")
        return profile


SANDBOX_GLOBAL_FIELDS = (
    "backend",
    "allow_local_backend",
    "manage_network_policy",
    "namespace",
    "runner_port",
    "startup_timeout_seconds",
    "default_profile",
    "allowed_secrets",
)


def sandbox_global_spec(config: SandboxConfig) -> dict[str, Any]:
    return {field: getattr(config, field) for field in SANDBOX_GLOBAL_FIELDS}


def parse_sandbox_settings(spec: dict[str, Any]) -> SandboxConfig:
    data = SandboxConfig().model_dump()
    data.update(spec)
    data["profiles"] = {}
    return SandboxConfig.model_validate(data)


@dataclass(frozen=True)
class RawExecResult:
    exit_code: int
    stdout: str
    stderr: str
    truncated: bool = False


@dataclass(frozen=True)
class SandboxExecResult:
    exit_code: int
    stdout: str
    stderr: str
    truncated: bool = False
    timed_out: bool = False
    duration_ms: float = 0.0

    def format(self) -> str:
        parts = [f"exit_code: {self.exit_code}"]
        if self.timed_out:
            parts.append("timed_out: true")
        if self.stdout:
            parts.extend(["stdout:", self.stdout])
        if self.stderr:
            parts.extend(["stderr:", self.stderr])
        if self.truncated:
            parts.append("[output truncated]")
        return "\n".join(parts)


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return f"{text[:limit]}\n... [truncated {len(text) - limit} chars]", True


_MAX_REGEX_CHARS = 512


def _safe_regex(pattern: str, error_cls: type[Exception]) -> re.Pattern[str]:
    if len(pattern) > _MAX_REGEX_CHARS:
        raise error_cls("regex too long")
    if re.search(r"\\[1-9]", pattern) or "(?P=" in pattern:
        raise error_cls("regex backreferences are not supported")
    # Conservative ReDoS guard: reject nested quantifiers and quantified
    # alternation groups. Some safe patterns are rejected by design.
    stack: list[dict[str, bool]] = []
    escaped = False
    in_class = False
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if char == "\\":
            escaped = True
            i += 1
            continue
        if in_class:
            if char == "]":
                in_class = False
            i += 1
            continue
        if char == "[":
            in_class = True
            i += 1
            continue
        if char == "(":
            stack.append({"quant": False, "alt": False})
            # Skip group prefixes such as (?:, (?=, (?!, (?<=, (?<!
            if i + 1 < len(pattern) and pattern[i + 1] == "?":
                i += 2
                if i < len(pattern) and pattern[i] in "=!<":
                    i += 1
                continue
            i += 1
            continue
        if char == ")":
            group = stack.pop() if stack else {"quant": False, "alt": False}
            j = i + 1
            if j < len(pattern) and pattern[j] in "*+?{":
                if group["quant"] or group["alt"]:
                    raise error_cls("nested or ambiguous regex quantifiers are not allowed")
            i += 1
            continue
        if char == "|" and stack:
            stack[-1]["alt"] = True
            i += 1
            continue
        if char in "*+?{":
            if stack:
                stack[-1]["quant"] = True
            i += 1
            continue
        i += 1
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise error_cls(f"invalid regex: {exc}") from exc


def _docker_cpu_limit(value: str) -> str:
    text = str(value).strip()
    if text.endswith("m"):
        try:
            return str(max(1, int(text[:-1])) / 1000)
        except ValueError:
            pass
    return text


def _docker_memory_limit(value: str) -> str:
    text = str(value).strip()
    suffixes = {"Ki": "k", "Mi": "m", "Gi": "g", "Ti": "t"}
    for suffix, replacement in suffixes.items():
        if text.endswith(suffix):
            return f"{text[: -len(suffix)]}{replacement}"
    return text


def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, AttributeError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


async def _read_capped(
    stream: asyncio.StreamReader | None,
    cap: int,
    overflow: asyncio.Event,
) -> bytes:
    if stream is None:
        return b""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        room = cap - total
        if room > 0:
            part = chunk[:room]
            chunks.append(part)
            total += len(part)
        if len(chunk) > max(room, 0):
            overflow.set()
            break
    return b"".join(chunks)


async def _communicate_bounded(
    proc: asyncio.subprocess.Process,
    *,
    stdin: bytes | None,
    timeout: float,
    max_chars: int,
) -> tuple[bytes, bytes, bool, bool]:
    """Return (stdout, stderr, truncated, timed_out) with bounded memory."""
    cap = max(1, int(max_chars)) * 4 + 4
    overflow = asyncio.Event()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, float(timeout))

    async def feed_stdin() -> None:
        if stdin is None or proc.stdin is None:
            return
        try:
            proc.stdin.write(stdin)
            await proc.stdin.drain()
            proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    out_task = asyncio.create_task(_read_capped(proc.stdout, cap, overflow))
    err_task = asyncio.create_task(_read_capped(proc.stderr, cap, overflow))
    writer = asyncio.create_task(feed_stdin()) if stdin is not None else None
    pending: set[asyncio.Task[bytes]] = {out_task, err_task}
    timed_out = False
    try:
        while pending:
            if overflow.is_set():
                _kill_process_group(proc)
                break
            remaining = deadline - loop.time()
            if remaining <= 0:
                timed_out = True
                _kill_process_group(proc)
                break
            done, pending = await asyncio.wait(
                pending,
                timeout=min(remaining, 0.05),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                task.result()
        if pending:
            try:
                await asyncio.wait_for(asyncio.gather(*pending), timeout=1.0)
            except TimeoutError:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        if writer is not None:
            if not writer.done():
                writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
        await proc.wait()
    except asyncio.CancelledError:
        _kill_process_group(proc)
        for task in pending:
            if not task.done():
                task.cancel()
        if writer is not None and not writer.done():
            writer.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if writer is not None:
            await asyncio.gather(writer, return_exceptions=True)
        raise
    stdout = out_task.result() if out_task.done() and not out_task.cancelled() else b""
    stderr = err_task.result() if err_task.done() and not err_task.cancelled() else b""
    return stdout, stderr, overflow.is_set(), timed_out


def _read_line_range(
    path: Path,
    *,
    offset: int,
    limit: int,
    max_chars: int,
) -> tuple[list[str], bool]:
    """Read a bounded line range without loading the whole file into memory."""
    start = max(0, offset - 1)
    max_line_bytes = max(1024, max_chars * 4)
    max_scan_bytes = max(8_000_000, max_chars * 256)
    selected: list[str] = []
    more = False
    line_no = 0
    scanned = 0
    with path.open("rb") as handle:
        while True:
            raw = handle.readline(max_line_bytes + 1)
            if not raw:
                break
            scanned += len(raw)
            line_no += 1
            if len(raw) > max_line_bytes and not raw.endswith(b"\n"):
                while scanned < max_scan_bytes:
                    tail = handle.readline(
                        min(65536, max_scan_bytes - scanned + 1)
                    )
                    scanned += len(tail)
                    if not tail or tail.endswith(b"\n"):
                        break
                raw = raw[:max_line_bytes]
            text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            index = line_no - 1
            if start <= index < start + limit:
                selected.append(f"{line_no}: {text}")
            elif index >= start + limit:
                more = True
                break
            if scanned >= max_scan_bytes:
                more = True
                break
    return selected, more


class SandboxBackend(Protocol):
    async def start(self, session_id: str, profile: SandboxProfile, root: Path) -> None: ...
    async def stop(self) -> None: ...
    async def exec(
        self,
        command: str,
        *,
        cwd: str | None,
        timeout_seconds: int,
        env: dict[str, str],
        stdin: str | None,
    ) -> RawExecResult: ...


class LocalSandboxBackend:
    def __init__(self, root: Path, profile: SandboxProfile) -> None:
        self._root = root
        self._profile = profile

    async def start(self, session_id: str, profile: SandboxProfile, root: Path) -> None:
        self._root = root
        self._profile = profile

    async def stop(self) -> None:
        return None

    async def exec(
        self,
        command: str,
        *,
        cwd: str | None,
        timeout_seconds: int,
        env: dict[str, str],
        stdin: str | None,
    ) -> RawExecResult:
        workdir = self._root / cwd if cwd else self._root
        child_env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(workdir),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "SANDBOX_WORKDIR": str(self._root),
            **self._profile.env,
            **env,
        }
        proc = await asyncio.create_subprocess_exec(
            "/bin/sh",
            "-lc",
            command,
            cwd=str(workdir),
            env=child_env,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        stdout, stderr, truncated, timed_out = await _communicate_bounded(
            proc,
            stdin=stdin.encode() if stdin is not None else None,
            timeout=timeout_seconds,
            max_chars=self._profile.max_output_chars,
        )
        if timed_out:
            raise TimeoutError
        return RawExecResult(
            exit_code=proc.returncode or 0,
            stdout=stdout.decode(errors="replace"),
            stderr=stderr.decode(errors="replace"),
            truncated=truncated,
        )


class DockerSandboxBackend:
    def __init__(self, session_id: str, profile: SandboxProfile) -> None:
        self._session_id = session_id
        self._profile = profile
        self._name = f"brass-sbx-{session_id}"
        self._root: Path | None = None
        self._started = False

    async def _run(
        self,
        args: list[str],
        *,
        stdin: str | None = None,
        timeout: float = 60.0,
    ) -> RawExecResult:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        stdout, stderr, truncated, timed_out = await _communicate_bounded(
            proc,
            stdin=stdin.encode() if stdin is not None else None,
            timeout=timeout,
            max_chars=self._profile.max_output_chars,
        )
        if timed_out:
            raise TimeoutError
        return RawExecResult(
            exit_code=proc.returncode or 0,
            stdout=stdout.decode(errors="replace"),
            stderr=stderr.decode(errors="replace"),
            truncated=truncated,
        )

    async def start(self, session_id: str, profile: SandboxProfile, root: Path) -> None:
        self._name = f"brass-sbx-{session_id}"
        self._root = root
        self._profile = profile
        uid = os.getuid()
        gid = os.getgid()
        if uid == 0:
            try:
                os.chown(root, 10001, 10001)
            except OSError:
                pass
            uid, gid = 10001, 10001
        args = [
            "docker",
            "run",
            "--rm",
            "-d",
            "--init",
            "--name",
            self._name,
            "--user",
            f"{uid}:{gid}",
            "--workdir",
            profile.workdir,
            "--mount",
            f"type=bind,source={root},target={profile.workdir}",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=64m",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "256",
            "--cpus",
            _docker_cpu_limit(profile.cpu_limit),
            "--memory",
            _docker_memory_limit(profile.memory_limit),
            "-e",
            f"SANDBOX_WORKDIR={profile.workdir}",
        ]
        if not profile.network:
            args.extend(["--network", "none"])
        for key, value in profile.env.items():
            args.extend(["-e", f"{key}={value}"])
        args.extend([profile.image, "sh", "-lc", profile.keep_alive_command])
        try:
            result = await self._run(args)
        except FileNotFoundError as exc:
            raise SandboxError("docker CLI is not available") from exc
        if result.exit_code != 0:
            raise SandboxError(f"failed to start sandbox container: {result.stderr.strip()}")
        self._started = True

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        try:
            await self._run(["docker", "rm", "-f", self._name], timeout=15.0)
        except Exception:
            logger.exception("failed to remove sandbox container %s", self._name)

    async def exec(
        self,
        command: str,
        *,
        cwd: str | None,
        timeout_seconds: int,
        env: dict[str, str],
        stdin: str | None,
    ) -> RawExecResult:
        if not self._started:
            raise SandboxError("sandbox container is not running")
        container_cwd = self._profile.workdir
        if cwd:
            container_cwd = f"{container_cwd.rstrip('/')}/{cwd}"
        args = ["docker", "exec", "-i", "-w", container_cwd]
        for key, value in env.items():
            args.extend(["-e", f"{key}={value}"])
        quoted = shlex.quote(command)
        inner = (
            f"if command -v timeout >/dev/null 2>&1; then "
            f"exec timeout -k 1 -s TERM {int(timeout_seconds)}s /bin/sh -lc {quoted}; "
            f"else exec /bin/sh -lc {quoted}; fi"
        )
        args.extend([self._name, "sh", "-lc", inner])
        try:
            result = await self._run(
                args, stdin=stdin, timeout=float(timeout_seconds) + 2
            )
        except TimeoutError:
            raise
        except FileNotFoundError as exc:
            raise SandboxError("docker CLI is not available") from exc
        if result.exit_code == 124:
            raise TimeoutError
        return result


@dataclass(frozen=True)
class SandboxTool:
    name: str
    description: str
    input_schema: dict[str, Any]
    mutating: bool = False


SANDBOX_TOOLS: tuple[SandboxTool, ...] = (
    SandboxTool(
        name="exec",
        description="Run a shell command in the sandbox workspace (tests, builds, git).",
        input_schema={
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "cwd": {"type": "string"},
                "timeout_seconds": {"type": "integer"},
            },
            "required": ["command"],
        },
        mutating=True,
    ),
    SandboxTool(
        name="read_file",
        description="Read a bounded line range from a file in the sandbox workspace.",
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "offset": {"type": "integer"},
                "limit": {"type": "integer"},
            },
            "required": ["path"],
        },
    ),
    SandboxTool(
        name="write_file",
        description="Create or overwrite a file in the sandbox workspace.",
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
        mutating=True,
    ),
    SandboxTool(
        name="edit_file",
        description="Replace an existing code block in a file inside the sandbox workspace.",
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
                "start_line": {"type": "integer"},
                "end_line": {"type": "integer"},
            },
            "required": ["path", "old_text", "new_text"],
        },
        mutating=True,
    ),
    SandboxTool(
        name="apply_patch",
        description="Apply a unified diff inside the sandbox workspace.",
        input_schema={
            "type": "object",
            "properties": {"patch": {"type": "string"}},
            "required": ["patch"],
        },
        mutating=True,
    ),
    SandboxTool(
        name="list_dir",
        description="List files and directories in the sandbox workspace.",
        input_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}},
        },
    ),
    SandboxTool(
        name="grep",
        description="Search file contents in the sandbox workspace with a regex.",
        input_schema={
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "path": {"type": "string"},
                "max_hits": {"type": "integer"},
            },
            "required": ["pattern"],
        },
    ),
    SandboxTool(
        name="git_status",
        description="Show short git status in the sandbox workspace.",
        input_schema={"type": "object", "properties": {}},
    ),
    SandboxTool(
        name="git_diff",
        description="Show the git diff in the sandbox workspace.",
        input_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}},
        },
    ),
    SandboxTool(
        name="extract_patch",
        description="Extract the current working tree changes as a unified diff.",
        input_schema={"type": "object", "properties": {}},
        mutating=True,
    ),
)


class SandboxSession:
    def __init__(
        self,
        *,
        profile_name: str,
        profile: SandboxProfile,
        backend_name: str,
        allow_local_backend: bool = False,
    ) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.profile_name = profile_name
        self.profile = profile
        self.backend_name = profile.backend or backend_name
        self._allow_local_backend = allow_local_backend
        self.root: Path | None = None
        self._backend: SandboxBackend | None = None
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        if self.backend_name not in ("docker", "kubernetes") and not self._allow_local_backend:
            raise SandboxError(
                "local sandbox backend is disabled; set allow_local_backend=true "
                "only for development/tests"
            )
        if self.profile.secret_env and self.backend_name != "kubernetes":
            raise SandboxError(
                "sandbox secret_env requires the kubernetes backend"
            )
        root = Path(tempfile.mkdtemp(prefix=f"brass-sandbox-{self.id}-"))
        self.root = root
        if self.backend_name == "docker":
            backend: SandboxBackend = DockerSandboxBackend(self.id, self.profile)
        else:
            backend = LocalSandboxBackend(root, self.profile)
        self._backend = backend
        try:
            await backend.start(self.id, self.profile, root)
        except BaseException:
            shutil.rmtree(root, ignore_errors=True)
            self.root = None
            raise
        self._started = True

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        try:
            if self._backend is not None:
                await self._backend.stop()
        finally:
            if self.root is not None:
                shutil.rmtree(self.root, ignore_errors=True)
                self.root = None

    @property
    def workspace(self) -> Path:
        if self.root is None:
            raise SandboxError("sandbox is not started")
        return self.root

    def _resolve(self, raw: str | Path) -> Path:
        text = str(raw).strip() or "."
        root = self.workspace.resolve()
        if text.startswith("/"):
            absolute = Path(text).resolve(strict=False)
            if absolute.is_relative_to(root):
                return absolute
        workdir = self.profile.workdir.rstrip("/") or "/"
        if text == workdir:
            text = "."
        elif text.startswith(f"{workdir}/"):
            text = text[len(workdir) + 1 :]
        elif text.startswith("/"):
            raise SandboxError(f"path {raw!r} escapes the workspace")
        candidate = (self.workspace / text).resolve(strict=False)
        if not candidate.is_relative_to(root):
            raise SandboxError(f"path {raw!r} escapes the workspace")
        return candidate

    def _relative(self, path: Path) -> str:
        relative = path.relative_to(self.workspace.resolve())
        return "." if str(relative) == "." else relative.as_posix()

    async def exec(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout_seconds: int | None = None,
    ) -> SandboxExecResult:
        if self._backend is None or not self._started:
            raise SandboxError("sandbox is not running")
        command = command.strip()
        if not command:
            raise SandboxError("command is required")
        timeout = max(1, min(timeout_seconds or self.profile.timeout_seconds, 600))
        relative_cwd: str | None = None
        if cwd:
            relative_cwd = self._relative(self._resolve(cwd))
        started = time.perf_counter()
        try:
            raw = await self._backend.exec(
                command,
                cwd=relative_cwd,
                timeout_seconds=timeout,
                env={},
                stdin=None,
            )
        except TimeoutError:
            return SandboxExecResult(
                exit_code=-1,
                stdout="",
                stderr=f"Command timed out after {timeout}s.",
                timed_out=True,
                duration_ms=(time.perf_counter() - started) * 1000,
            )
        stdout, truncated_out = _truncate(raw.stdout, self.profile.max_output_chars)
        stderr, truncated_err = _truncate(raw.stderr, self.profile.max_output_chars)
        return SandboxExecResult(
            exit_code=raw.exit_code,
            stdout=stdout,
            stderr=stderr,
            truncated=raw.truncated or truncated_out or truncated_err,
            duration_ms=(time.perf_counter() - started) * 1000,
        )

    async def read_file(
        self, path: str | Path, *, offset: int = 1, limit: int = 200
    ) -> str:
        target = self._resolve(path)
        try:
            info = target.stat()
        except OSError as exc:
            raise SandboxError(f"file not found: {path}") from exc
        if not stat.S_ISREG(info.st_mode):
            raise SandboxError(f"file not found: {path}")
        offset = max(1, int(offset))
        limit = max(1, min(int(limit), 1000))
        selected, more = await asyncio.to_thread(
            _read_line_range,
            target,
            offset=offset,
            limit=limit,
            max_chars=self.profile.max_file_chars,
        )
        rendered = "\n".join(selected)
        if not rendered:
            rendered = "(no lines)"
        if more:
            rendered += f"\n... [more lines; use offset={offset + len(selected)}]"
        rendered, _ = _truncate(rendered, self.profile.max_file_chars)
        return rendered

    async def read_text(
        self, path: str | Path, *, max_chars: int = 500_000
    ) -> str:
        """Read a full file without line numbers/truncation for artifacts."""
        target = self._resolve(path)
        try:
            info = await asyncio.to_thread(target.stat)
        except OSError as exc:
            raise SandboxError(f"file not found: {path}") from exc
        if not stat.S_ISREG(info.st_mode):
            raise SandboxError(f"file not found: {path}")
        if info.st_size > max_chars * 4:
            raise SandboxError(f"file too large to read: {path}")
        data = await asyncio.to_thread(target.read_bytes)
        if len(data) > max_chars * 4:
            raise SandboxError(f"file too large to read: {path}")
        return data.decode("utf-8")

    async def write_file(self, path: str | Path, content: str) -> str:
        if not isinstance(content, str):
            raise SandboxError("content must be a string")
        if len(content) > self.profile.max_file_chars:
            raise SandboxError(
                f"content too large ({len(content)} chars; max {self.profile.max_file_chars})"
            )
        target = self._resolve(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        return f"Wrote {len(content.encode())} bytes to {self._relative(target)}"

    async def edit_file(
        self,
        path: str | Path,
        old_text: str,
        new_text: str,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        if not isinstance(old_text, str) or not old_text:
            raise SandboxError("old_text is required")
        if not isinstance(new_text, str):
            raise SandboxError("new_text must be a string")
        target = self._resolve(path)
        rel = self._relative(target)
        try:
            return await asyncio.to_thread(
                sandbox_runner.edit_file,
                rel,
                old_text,
                new_text,
                start_line=start_line,
                end_line=end_line,
                max_chars=self.profile.max_file_chars,
                root=self.workspace.resolve(),
            )
        except sandbox_runner.RunnerError as exc:
            raise SandboxError(str(exc)) from exc

    async def apply_patch(self, patch: str) -> SandboxExecResult:
        if not isinstance(patch, str) or not patch.strip():
            raise SandboxError("patch is required")
        if len(patch) > self.profile.max_patch_chars:
            raise SandboxError(
                f"patch too large ({len(patch)} chars; max {self.profile.max_patch_chars})"
            )
        if self._backend is None or not self._started:
            raise SandboxError("sandbox is not running")
        try:
            raw = await self._backend.exec(
                "git apply --whitespace=nowarn --recount -",
                cwd=None,
                timeout_seconds=self.profile.timeout_seconds,
                env={},
                stdin=patch,
            )
        except TimeoutError:
            return SandboxExecResult(
                exit_code=-1,
                stdout="",
                stderr=f"Patch timed out after {self.profile.timeout_seconds}s.",
                timed_out=True,
            )
        except FileNotFoundError as exc:
            raise SandboxError("git is not available in the sandbox") from exc
        if raw.exit_code != 0 and self.root is not None:
            applied, detail = await asyncio.to_thread(
                sandbox_runner.apply_patch_tolerant,
                patch,
                root=self.workspace.resolve(),
            )
            if applied:
                return SandboxExecResult(exit_code=0, stdout="", stderr="")
            if detail:
                combined = f"{raw.stderr.strip()}\n{detail}".strip()
                stderr, truncated_err = _truncate(combined, self.profile.max_output_chars)
                return SandboxExecResult(
                    exit_code=raw.exit_code,
                    stdout="",
                    stderr=stderr,
                    truncated=raw.truncated or truncated_err,
                )
        stdout, truncated_out = _truncate(raw.stdout, self.profile.max_output_chars)
        stderr, truncated_err = _truncate(raw.stderr, self.profile.max_output_chars)
        return SandboxExecResult(
            exit_code=raw.exit_code,
            stdout=stdout,
            stderr=stderr,
            truncated=raw.truncated or truncated_out or truncated_err,
        )

    async def list_dir(self, path: str | Path = ".") -> str:
        target = self._resolve(path)
        if not target.is_dir():
            raise SandboxError(f"directory not found: {path}")
        entries = sorted(target.iterdir(), key=lambda item: item.name)
        lines = [
            f"{entry.name}/" if entry.is_dir() else entry.name
            for entry in entries
            if entry.name != ".brass_sandbox"
        ]
        if len(lines) > 500:
            lines = [*lines[:500], f"... [{len(lines) - 500} more entries]"]
        return "\n".join(lines) if lines else "(empty directory)"

    async def grep(self, pattern: str, *, path: str | Path = ".", max_hits: int = 50) -> str:
        regex = _safe_regex(pattern, SandboxError)
        target = self._resolve(path)
        max_hits = max(1, min(int(max_hits), 200))
        hits: list[str] = []
        files: list[Path] = []
        root = self.workspace.resolve()
        if target.is_file():
            try:
                info = target.stat()
            except OSError:
                info = None
            if info is not None and stat.S_ISREG(info.st_mode) and info.st_size <= 200_000:
                files = [target]
        elif target.is_dir():
            for current, dirs, names in os.walk(target):
                dirs[:] = sorted(
                    name
                    for name in dirs
                    if name not in {".git", "node_modules", ".venv"}
                    and not (Path(current) / name).is_symlink()
                )
                for name in sorted(names):
                    candidate = Path(current) / name
                    try:
                        info = candidate.lstat()
                    except OSError:
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        continue
                    try:
                        resolved = candidate.resolve(strict=True)
                    except OSError:
                        continue
                    if not resolved.is_relative_to(root):
                        continue
                    if info.st_size <= 200_000:
                        files.append(resolved)
        else:
            raise SandboxError(f"path not found: {path}")
        def scan_files() -> list[str]:
            found: list[str] = []
            for file_path in files:
                try:
                    if file_path.is_symlink() or not file_path.is_file():
                        continue
                    lines = file_path.read_text(errors="replace").splitlines()
                except OSError:
                    continue
                for number, line in enumerate(lines, start=1):
                    if regex.search(line[:10_000]):
                        relative = file_path.relative_to(root).as_posix()
                        found.append(f"{relative}:{number}:{line[:240]}")
                        if len(found) >= max_hits:
                            break
                if len(found) >= max_hits:
                    break
            return found

        hits = await asyncio.to_thread(scan_files)
        if not hits:
            return "(no matches)"
        if len(hits) == max_hits:
            hits.append(f"... [capped at {max_hits} matches]")
        return "\n".join(hits)

    async def git_status(self) -> SandboxExecResult:
        return await self.exec("git status --short")

    async def git_diff(self, *, path: str | None = None) -> SandboxExecResult:
        if path:
            relative = self._relative(self._resolve(path))
            command = f"git diff --binary -- {shlex.quote(relative)}"
        else:
            command = "git diff --binary"
        return await self.exec(command)

    async def extract_patch(self) -> str:
        result = await self.exec("git add -N . >/dev/null 2>&1; git diff --binary")
        if result.exit_code != 0:
            raise SandboxError(result.stderr.strip() or "failed to extract patch")
        patch, truncated = _truncate(result.stdout, self.profile.max_patch_chars)
        if not patch.strip():
            return "(no changes)"
        return patch + ("\n... [patch truncated]" if truncated else "")


class SandboxManager:
    def __init__(self, config: SandboxConfig) -> None:
        self.config = config
        self._sessions: dict[str, SandboxSession] = {}
        self._retention_tasks: dict[str, asyncio.Task[None]] = {}

    @classmethod
    def from_file(cls, path: Path) -> SandboxManager:
        return cls(SandboxConfig.load(path))

    def has_profile(self, name: str) -> bool:
        return name in self.config.profiles

    async def open(self, profile_name: str | None = None) -> SandboxSession:
        profile = self.config.profile(profile_name)
        backend = profile.backend or self.config.backend
        if profile.secret_env and backend != "kubernetes":
            raise SandboxError("sandbox secret_env requires the kubernetes backend")
        if backend == "local" and not self.config.allow_local_backend:
            raise SandboxError(
                "local sandbox backend is disabled; set allow_local_backend=true "
                "only for development/tests"
            )
        if backend == "kubernetes":
            from .kubernetes_sandbox import KubernetesSandboxSession

            session: SandboxSession = KubernetesSandboxSession(
                profile_name=profile_name or self.config.default_profile,
                profile=profile,
                config=self.config,
            )
        else:
            session = SandboxSession(
                profile_name=profile_name or self.config.default_profile,
                profile=profile,
                backend_name=backend,
                allow_local_backend=self.config.allow_local_backend,
            )
        await session.start()
        self._sessions[session.id] = session
        return session

    def _cancel_retention(self, session_id: str) -> None:
        task = self._retention_tasks.pop(session_id, None)
        if task is None or task.done():
            return
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if task is not current:
            task.cancel()

    def retain_until(self, session: SandboxSession, expires_at: datetime) -> None:
        """Close a paused sandbox when its approval expires if never resumed."""
        self._cancel_retention(session.id)
        now = datetime.now(UTC)
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        delay = max(0.0, (expires_at - now).total_seconds())

        async def _reap() -> None:
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                return
            # Remove our own entry before close() cancels retention tasks.
            self._retention_tasks.pop(session.id, None)
            if self._sessions.get(session.id) is not session:
                return
            logger.info("closing expired sandbox session %s", session.id)
            try:
                await self.close(session)
            except Exception:
                logger.exception("failed to close expired sandbox %s", session.id)

        self._retention_tasks[session.id] = asyncio.create_task(
            _reap(), name=f"sandbox-retention-{session.id}"
        )

    def get(self, session_id: str | None) -> SandboxSession | None:
        if not session_id:
            return None
        session = self._sessions.get(session_id)
        if session is not None and not getattr(session, "_started", True):
            return None
        if session is not None:
            self._cancel_retention(session.id)
        return session

    async def close(self, session: SandboxSession) -> None:
        self._cancel_retention(session.id)
        self._sessions.pop(session.id, None)
        await session.stop()

    @asynccontextmanager
    async def session(self, profile_name: str | None = None) -> AsyncIterator[SandboxSession]:
        sandbox = await self.open(profile_name)
        try:
            yield sandbox
        finally:
            await self.close(sandbox)

    async def close_all(self) -> None:
        for session_id in list(self._retention_tasks):
            self._cancel_retention(session_id)
        self._retention_tasks.clear()
        sessions = list(self._sessions.values())
        self._sessions.clear()
        for session in sessions:
            try:
                await session.stop()
            except Exception:
                logger.exception("failed to stop sandbox session %s", session.id)


async def call_sandbox_tool(
    session: SandboxSession, name: str, arguments: dict[str, Any]
) -> McpToolResult:
    try:
        if name == "exec":
            command = arguments.get("command")
            if not isinstance(command, str) or not command.strip():
                raise SandboxError("command is required")
            timeout = arguments.get("timeout_seconds")
            result = await session.exec(
                command,
                cwd=arguments.get("cwd"),
                timeout_seconds=timeout if isinstance(timeout, int) else None,
            )
            return McpToolResult(result.format(), is_error=result.exit_code != 0)
        if name == "read_file":
            path = arguments.get("path")
            if not isinstance(path, str) or not path.strip():
                raise SandboxError("path is required")
            offset = arguments.get("offset", 1)
            limit = arguments.get("limit", 200)
            return McpToolResult(
                await session.read_file(
                    path,
                    offset=offset if isinstance(offset, int) else 1,
                    limit=limit if isinstance(limit, int) else 200,
                )
            )
        if name == "write_file":
            path = arguments.get("path")
            content = arguments.get("content")
            if not isinstance(path, str) or not path.strip():
                raise SandboxError("path is required")
            if not isinstance(content, str):
                raise SandboxError("content must be a string")
            return McpToolResult(await session.write_file(path, content))
        if name == "edit_file":
            path = arguments.get("path")
            old_text = arguments.get("old_text")
            new_text = arguments.get("new_text")
            if not isinstance(path, str) or not path.strip():
                raise SandboxError("path is required")
            if not isinstance(old_text, str) or not old_text:
                raise SandboxError("old_text is required")
            if not isinstance(new_text, str):
                raise SandboxError("new_text must be a string")
            start_line = arguments.get("start_line")
            end_line = arguments.get("end_line")
            return McpToolResult(
                await session.edit_file(
                    path,
                    old_text,
                    new_text,
                    start_line=start_line
                    if isinstance(start_line, int) and not isinstance(start_line, bool)
                    else None,
                    end_line=end_line
                    if isinstance(end_line, int) and not isinstance(end_line, bool)
                    else None,
                )
            )
        if name == "apply_patch":
            patch = arguments.get("patch")
            if not isinstance(patch, str):
                raise SandboxError("patch must be a string")
            result = await session.apply_patch(patch)
            return McpToolResult(result.format(), is_error=result.exit_code != 0)
        if name == "list_dir":
            path = arguments.get("path", ".")
            return McpToolResult(
                await session.list_dir(path if isinstance(path, str) else ".")
            )
        if name == "grep":
            pattern = arguments.get("pattern")
            if not isinstance(pattern, str) or not pattern:
                raise SandboxError("pattern is required")
            path = arguments.get("path", ".")
            max_hits = arguments.get("max_hits", 50)
            return McpToolResult(
                await session.grep(
                    pattern,
                    path=path if isinstance(path, str) else ".",
                    max_hits=max_hits if isinstance(max_hits, int) else 50,
                )
            )
        if name == "git_status":
            result = await session.git_status()
            return McpToolResult(result.format(), is_error=result.exit_code != 0)
        if name == "git_diff":
            path = arguments.get("path")
            result = await session.git_diff(path=path if isinstance(path, str) else None)
            return McpToolResult(result.format(), is_error=result.exit_code != 0)
        if name == "extract_patch":
            return McpToolResult(await session.extract_patch())
        raise SandboxError(f"unknown sandbox tool {name!r}")
    except SandboxError as exc:
        return McpToolResult(str(exc), is_error=True)


def sandbox_tool_specs(*, read_only: bool = False) -> list[SandboxTool]:
    return [tool for tool in SANDBOX_TOOLS if not read_only or not tool.mutating]


def sandbox_mcp_tool(tool: SandboxTool) -> McpTool:
    return McpTool(
        name=tool.name,
        description=tool.description,
        input_schema=tool.input_schema,
    )
