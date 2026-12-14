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
import tempfile
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

import yaml
from pydantic import BaseModel, Field

from .mcp import McpTool, McpToolResult

logger = logging.getLogger(__name__)


class SandboxError(RuntimeError):
    pass


BackendName = Literal["local", "docker", "kubernetes"]


class SandboxProfile(BaseModel):
    image: str = "ghcr.io/rykhalskyi/brass-sandbox:latest"
    backend: BackendName | None = None
    workdir: str = "/workspace"
    timeout_seconds: int = 30
    session_timeout_seconds: int = 900
    max_output_chars: int = 8000
    max_file_chars: int = 20000
    max_patch_chars: int = 50000
    network: bool = False
    env: dict[str, str] = Field(default_factory=dict)
    keep_alive_command: str = "sleep infinity"
    cpu_request: str = "100m"
    cpu_limit: str = "1"
    memory_request: str = "128Mi"
    memory_limit: str = "512Mi"


class SandboxConfig(BaseModel):
    backend: BackendName = "local"
    namespace: str = "brass-sandboxes"
    runner_port: int = 8080
    startup_timeout_seconds: int = 60
    default_profile: str = "default"
    profiles: dict[str, SandboxProfile] = Field(
        default_factory=lambda: {"default": SandboxProfile()}
    )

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
        namespace: str | None = None,
        image: str | None = None,
        runner_port: int | None = None,
        startup_timeout_seconds: int | None = None,
    ) -> SandboxConfig:
        data = self.model_dump()
        if backend is not None:
            data["backend"] = backend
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


@dataclass(frozen=True)
class RawExecResult:
    exit_code: int
    stdout: str
    stderr: str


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
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(stdin.encode() if stdin is not None else None),
                timeout=timeout_seconds,
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise
        return RawExecResult(
            exit_code=proc.returncode or 0,
            stdout=stdout.decode(errors="replace"),
            stderr=stderr.decode(errors="replace"),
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
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(stdin.encode() if stdin is not None else None),
                timeout=timeout,
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise
        return RawExecResult(
            exit_code=proc.returncode or 0,
            stdout=stdout.decode(errors="replace"),
            stderr=stderr.decode(errors="replace"),
        )

    async def start(self, session_id: str, profile: SandboxProfile, root: Path) -> None:
        self._name = f"brass-sbx-{session_id}"
        self._root = root
        self._profile = profile
        args = [
            "docker",
            "run",
            "--rm",
            "-d",
            "--name",
            self._name,
            "--workdir",
            profile.workdir,
            "--mount",
            f"type=bind,source={root},target={profile.workdir}",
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
        args.extend([self._name, "sh", "-lc", command])
        try:
            return await self._run(args, stdin=stdin, timeout=timeout_seconds)
        except TimeoutError:
            raise
        except FileNotFoundError as exc:
            raise SandboxError("docker CLI is not available") from exc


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
    ),
)


class SandboxSession:
    def __init__(
        self,
        *,
        profile_name: str,
        profile: SandboxProfile,
        backend_name: str,
    ) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.profile_name = profile_name
        self.profile = profile
        self.backend_name = profile.backend or backend_name
        self.root: Path | None = None
        self._backend: SandboxBackend | None = None
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        root = Path(tempfile.mkdtemp(prefix=f"brass-sandbox-{self.id}-"))
        self.root = root
        if self.backend_name == "docker":
            backend: SandboxBackend = DockerSandboxBackend(self.id, self.profile)
        else:
            backend = LocalSandboxBackend(root, self.profile)
        self._backend = backend
        try:
            await backend.start(self.id, self.profile, root)
        except Exception:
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
        workdir = self.profile.workdir.rstrip("/") or "/"
        if text == workdir:
            text = "."
        elif text.startswith(f"{workdir}/"):
            text = text[len(workdir) + 1 :]
        elif text.startswith("/"):
            raise SandboxError(f"path {raw!r} escapes the workspace")
        candidate = (self.workspace / text).resolve(strict=False)
        root = self.workspace.resolve()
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
            truncated=truncated_out or truncated_err,
            duration_ms=(time.perf_counter() - started) * 1000,
        )

    async def read_file(
        self, path: str | Path, *, offset: int = 1, limit: int = 200
    ) -> str:
        target = self._resolve(path)
        if not target.is_file():
            raise SandboxError(f"file not found: {path}")
        offset = max(1, int(offset))
        limit = max(1, min(int(limit), 1000))
        text = target.read_text(errors="replace")
        lines = text.splitlines()
        start = offset - 1
        selected = lines[start : start + limit]
        rendered = "\n".join(
            f"{start + index + 1}: {line}" for index, line in enumerate(selected)
        )
        if not rendered:
            rendered = "(no lines)"
        more = len(lines) - (start + len(selected))
        if more > 0:
            rendered += f"\n... [{more} more lines; use offset={start + len(selected) + 1}]"
        rendered, _ = _truncate(rendered, self.profile.max_file_chars)
        return rendered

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

    async def apply_patch(self, patch: str) -> SandboxExecResult:
        if not isinstance(patch, str) or not patch.strip():
            raise SandboxError("patch is required")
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
        stdout, truncated_out = _truncate(raw.stdout, self.profile.max_output_chars)
        stderr, truncated_err = _truncate(raw.stderr, self.profile.max_output_chars)
        return SandboxExecResult(
            exit_code=raw.exit_code,
            stdout=stdout,
            stderr=stderr,
            truncated=truncated_out or truncated_err,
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
        try:
            regex = re.compile(pattern)
        except re.error as exc:
            raise SandboxError(f"invalid regex: {exc}") from exc
        target = self._resolve(path)
        max_hits = max(1, min(int(max_hits), 200))
        hits: list[str] = []
        files: list[Path] = []
        if target.is_file():
            files = [target]
        elif target.is_dir():
            for current, dirs, names in os.walk(target):
                dirs[:] = sorted(
                    name
                    for name in dirs
                    if name not in {".git", "node_modules", ".venv"}
                )
                for name in sorted(names):
                    candidate = Path(current) / name
                    if candidate.stat().st_size <= 200_000:
                        files.append(candidate)
        else:
            raise SandboxError(f"path not found: {path}")
        for file_path in files:
            try:
                lines = file_path.read_text(errors="replace").splitlines()
            except OSError:
                continue
            for number, line in enumerate(lines, start=1):
                if regex.search(line):
                    relative = file_path.relative_to(self.workspace.resolve()).as_posix()
                    hits.append(f"{relative}:{number}:{line[:240]}")
                    if len(hits) >= max_hits:
                        break
            if len(hits) >= max_hits:
                break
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

    @classmethod
    def from_file(cls, path: Path) -> SandboxManager:
        return cls(SandboxConfig.load(path))

    def has_profile(self, name: str) -> bool:
        return name in self.config.profiles

    async def open(self, profile_name: str | None = None) -> SandboxSession:
        profile = self.config.profile(profile_name)
        backend = profile.backend or self.config.backend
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
            )
        await session.start()
        self._sessions[session.id] = session
        return session

    async def close(self, session: SandboxSession) -> None:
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
        sessions = list(self._sessions.values())
        self._sessions.clear()
        for session in sessions:
            await session.stop()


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
