"""HTTP sandbox runner executed inside a Kubernetes sandbox Pod.

Stdlib-only so the sandbox image stays small. Exposes bounded exec/file/git
operations over HTTP, authenticated with the per-session bearer token.
"""

import json
import os
import re
import signal
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


class RunnerError(ValueError):
    pass


def workdir_root() -> Path:
    return Path(os.environ.get("SANDBOX_WORKDIR", "/workspace")).resolve()


def workdir_name() -> str:
    return os.environ.get("SANDBOX_WORKDIR", "/workspace").rstrip("/") or "/"


def max_output_chars() -> int:
    return int(os.environ.get("SANDBOX_MAX_OUTPUT_CHARS", "8000"))


def max_file_chars() -> int:
    return int(os.environ.get("SANDBOX_MAX_FILE_CHARS", "20000"))


def max_patch_chars() -> int:
    return int(os.environ.get("SANDBOX_MAX_PATCH_CHARS", "50000"))


def truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return f"{text[:limit]}\n... [truncated {len(text) - limit} chars]", True


def resolve_path(raw: str | Path, root: Path | None = None) -> Path:
    root = (root or workdir_root()).resolve()
    text = str(raw).strip() or "."
    workdir = workdir_name()
    if text == workdir:
        text = "."
    elif text.startswith(f"{workdir}/"):
        text = text[len(workdir) + 1 :]
    elif text.startswith("/"):
        raise RunnerError(f"path {raw!r} escapes the workspace")
    candidate = (root / text).resolve(strict=False)
    if not candidate.is_relative_to(root):
        raise RunnerError(f"path {raw!r} escapes the workspace")
    return candidate


def relative_path(path: Path, root: Path | None = None) -> str:
    root = (root or workdir_root()).resolve()
    relative = path.relative_to(root)
    return "." if str(relative) == "." else relative.as_posix()


def _child_env() -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"BRASS_SANDBOX_TOKEN"}
    }
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.setdefault("HOME", "/tmp")
    env.setdefault("LANG", "C.UTF-8")
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    return env


def _run_process(
    args: list[str],
    *,
    cwd: Path,
    timeout_seconds: int,
    stdin: str | None = None,
    max_chars: int | None = None,
) -> dict[str, Any]:
    limit = max_chars or max_output_chars()
    started = time.perf_counter()
    proc = subprocess.Popen(
        args,
        cwd=str(cwd),
        env=_child_env(),
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(
            stdin, timeout=max(1, min(int(timeout_seconds), 600))
        )
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        return {
            "exit_code": -1,
            "stdout": "",
            "stderr": f"Command timed out after {timeout_seconds}s.",
            "timed_out": True,
            "truncated": False,
            "duration_ms": (time.perf_counter() - started) * 1000,
        }
    stdout, truncated_out = truncate(stdout, limit)
    stderr, truncated_err = truncate(stderr, limit)
    return {
        "exit_code": proc.returncode or 0,
        "stdout": stdout,
        "stderr": stderr,
        "timed_out": False,
        "truncated": truncated_out or truncated_err,
        "duration_ms": (time.perf_counter() - started) * 1000,
    }


def exec_command(
    command: str,
    *,
    cwd: str | None = None,
    timeout_seconds: int | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    command = command.strip()
    if not command:
        raise RunnerError("command is required")
    root = (root or workdir_root()).resolve()
    target = resolve_path(cwd, root) if cwd else root
    if not target.is_dir():
        raise RunnerError(f"working directory not found: {cwd}")
    timeout = timeout_seconds or int(os.environ.get("SANDBOX_TIMEOUT_SECONDS", "30"))
    return _run_process(
        ["/bin/sh", "-lc", command],
        cwd=target,
        timeout_seconds=timeout,
    )


def read_file(
    path: str,
    *,
    offset: int = 1,
    limit: int = 200,
    root: Path | None = None,
) -> str:
    root = (root or workdir_root()).resolve()
    target = resolve_path(path, root)
    if not target.is_file():
        raise RunnerError(f"file not found: {path}")
    offset = max(1, int(offset))
    limit = max(1, min(int(limit), 1000))
    lines = target.read_text(errors="replace").splitlines()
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
    rendered, _ = truncate(rendered, max_file_chars())
    return rendered


def write_file(path: str, content: str, *, root: Path | None = None) -> str:
    if not isinstance(content, str):
        raise RunnerError("content must be a string")
    if len(content) > max_file_chars():
        raise RunnerError(
            f"content too large ({len(content)} chars; max {max_file_chars()})"
        )
    root = (root or workdir_root()).resolve()
    target = resolve_path(path, root)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.parent.resolve().is_relative_to(root):
        raise RunnerError(f"path {path!r} escapes the workspace")
    target.write_text(content)
    return f"Wrote {len(content.encode())} bytes to {relative_path(target, root)}"


def apply_patch(patch: str, *, root: Path | None = None) -> dict[str, Any]:
    if not isinstance(patch, str) or not patch.strip():
        raise RunnerError("patch is required")
    root = (root or workdir_root()).resolve()
    return _run_process(
        ["git", "apply", "--whitespace=nowarn", "--recount", "-"],
        cwd=root,
        timeout_seconds=int(os.environ.get("SANDBOX_TIMEOUT_SECONDS", "30")),
        stdin=patch,
    )


def list_dir(path: str = ".", *, root: Path | None = None) -> str:
    root = (root or workdir_root()).resolve()
    target = resolve_path(path, root)
    if not target.is_dir():
        raise RunnerError(f"directory not found: {path}")
    entries = sorted(target.iterdir(), key=lambda item: item.name)
    lines = [f"{entry.name}/" if entry.is_dir() else entry.name for entry in entries]
    if len(lines) > 500:
        lines = [*lines[:500], f"... [{len(lines) - 500} more entries]"]
    return "\n".join(lines) if lines else "(empty directory)"


def grep(
    pattern: str,
    *,
    path: str = ".",
    max_hits: int = 50,
    root: Path | None = None,
) -> str:
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        raise RunnerError(f"invalid regex: {exc}") from exc
    root = (root or workdir_root()).resolve()
    target = resolve_path(path, root)
    max_hits = max(1, min(int(max_hits), 200))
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
                try:
                    if candidate.stat().st_size <= 200_000:
                        files.append(candidate)
                except OSError:
                    continue
    else:
        raise RunnerError(f"path not found: {path}")
    hits: list[str] = []
    for file_path in files:
        try:
            lines = file_path.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for number, line in enumerate(lines, start=1):
            if regex.search(line):
                relative = file_path.relative_to(root).as_posix()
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


def git_status(*, root: Path | None = None) -> dict[str, Any]:
    root = (root or workdir_root()).resolve()
    return _run_process(
        ["git", "status", "--short"],
        cwd=root,
        timeout_seconds=int(os.environ.get("SANDBOX_TIMEOUT_SECONDS", "30")),
    )


def git_diff(path: str | None = None, *, root: Path | None = None) -> dict[str, Any]:
    root = (root or workdir_root()).resolve()
    command = ["git", "diff", "--binary"]
    if path:
        relative = relative_path(resolve_path(path, root), root)
        command.extend(["--", relative])
    return _run_process(
        command,
        cwd=root,
        timeout_seconds=int(os.environ.get("SANDBOX_TIMEOUT_SECONDS", "30")),
    )


def extract_patch(*, root: Path | None = None) -> str:
    root = (root or workdir_root()).resolve()
    result = exec_command(
        "git add -N . >/dev/null 2>&1; git diff --binary",
        root=root,
    )
    if result["exit_code"] != 0:
        raise RunnerError(result["stderr"].strip() or "failed to extract patch")
    patch, truncated = truncate(result["stdout"], max_patch_chars())
    if not patch.strip():
        return "(no changes)"
    return patch + ("\n... [patch truncated]" if truncated else "")


class SandboxRequestHandler(BaseHTTPRequestHandler):
    server_version = "BrassSandbox/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        return None

    def _send(self, status: int, payload: Any) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        token = os.environ.get("BRASS_SANDBOX_TOKEN", "")
        if not token:
            return False
        header = self.headers.get("Authorization", "")
        return header == f"Bearer {token}"

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length > 5_000_000:
            raise RunnerError("request body too large")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise RunnerError("invalid JSON body") from exc
        if not isinstance(data, dict):
            raise RunnerError("JSON body must be an object")
        return data

    def do_GET(self) -> None:
        if self.path != "/health":
            self._send(404, {"error": "not found"})
            return
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        self._send(200, {"status": "ok"})

    def do_POST(self) -> None:
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        try:
            body = self._read_json()
            if self.path == "/exec":
                result = exec_command(
                    str(body.get("command", "")),
                    cwd=body.get("cwd") if isinstance(body.get("cwd"), str) else None,
                    timeout_seconds=(
                        body.get("timeout_seconds")
                        if isinstance(body.get("timeout_seconds"), int)
                        else None
                    ),
                )
                self._send(200, result)
            elif self.path == "/read_file":
                content = read_file(
                    str(body.get("path", "")),
                    offset=body.get("offset", 1)
                    if isinstance(body.get("offset"), int)
                    else 1,
                    limit=body.get("limit", 200)
                    if isinstance(body.get("limit"), int)
                    else 200,
                )
                self._send(200, {"content": content})
            elif self.path == "/write_file":
                raw_content = body.get("content")
                if not isinstance(raw_content, str):
                    raise RunnerError("content must be a string")
                message = write_file(str(body.get("path", "")), raw_content)
                self._send(200, {"message": message})
            elif self.path == "/apply_patch":
                result = apply_patch(str(body.get("patch", "")))
                self._send(200, result)
            elif self.path == "/list_dir":
                output = list_dir(
                    body.get("path", ".") if isinstance(body.get("path"), str) else "."
                )
                self._send(200, {"output": output})
            elif self.path == "/grep":
                output = grep(
                    str(body.get("pattern", "")),
                    path=body.get("path", ".")
                    if isinstance(body.get("path"), str)
                    else ".",
                    max_hits=body.get("max_hits", 50)
                    if isinstance(body.get("max_hits"), int)
                    else 50,
                )
                self._send(200, {"output": output})
            elif self.path == "/git_status":
                self._send(200, git_status())
            elif self.path == "/git_diff":
                path = body.get("path")
                self._send(200, git_diff(path if isinstance(path, str) else None))
            elif self.path == "/extract_patch":
                self._send(200, {"patch": extract_patch()})
            else:
                self._send(404, {"error": "not found"})
        except RunnerError as exc:
            self._send(400, {"error": str(exc)})
        except Exception as exc:
            self._send(500, {"error": type(exc).__name__})


def main() -> None:
    if not os.environ.get("BRASS_SANDBOX_TOKEN"):
        raise SystemExit("BRASS_SANDBOX_TOKEN is required")
    root = workdir_root()
    root.mkdir(parents=True, exist_ok=True)
    port = int(os.environ.get("SANDBOX_PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), SandboxRequestHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()
