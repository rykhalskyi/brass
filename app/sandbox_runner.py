"""HTTP sandbox runner executed inside a Kubernetes sandbox Pod.

Stdlib-only so the sandbox image stays small. Exposes bounded exec/file/git
operations over HTTP, authenticated with the per-session bearer token.
"""

import hmac
import json
import os
import re
import signal
import stat
import subprocess
import threading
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


_MAX_REGEX_CHARS = 512


def safe_regex(pattern: str) -> re.Pattern[str]:
    if len(pattern) > _MAX_REGEX_CHARS:
        raise RunnerError("regex too long")
    if re.search(r"\\[1-9]", pattern) or "(?P=" in pattern:
        raise RunnerError("regex backreferences are not supported")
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
                    raise RunnerError("nested or ambiguous regex quantifiers are not allowed")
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
        raise RunnerError(f"invalid regex: {exc}") from exc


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


_MIN_REDACT_CHARS = 4


def _secret_values() -> list[str]:
    names = [
        name.strip()
        for name in os.environ.get("SANDBOX_REDACT_ENV", "").split(",")
        if name.strip()
    ]
    values: list[str] = []
    for name in names:
        value = os.environ.get(name, "")
        # Short values are skipped to avoid mangling ordinary output.
        if len(value) >= _MIN_REDACT_CHARS and value not in values:
            values.append(value)
    return sorted(values, key=len, reverse=True)


def _redaction_headroom() -> int:
    return max((len(value) for value in _secret_values()), default=0) + 16


def redact(text: str) -> str:
    for value in _secret_values():
        text = text.replace(value, "[redacted]")
    return text


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


def _run_process(
    args: list[str],
    *,
    cwd: Path,
    timeout_seconds: int,
    stdin: str | None = None,
    max_chars: int | None = None,
) -> dict[str, Any]:
    limit = max_chars or max_output_chars()
    # Buffer extra chars beyond the output limit so a secret straddling the
    # truncation point is still fully present before redaction.
    cap = (max(1, int(limit)) + _redaction_headroom()) * 4 + 4
    timeout = max(1, min(int(timeout_seconds), 600))
    started = time.perf_counter()
    proc = subprocess.Popen(
        args,
        cwd=str(cwd),
        env=_child_env(),
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    out = bytearray()
    err = bytearray()
    overflow = threading.Event()

    def read_stream(stream: Any, buffer: bytearray) -> None:
        try:
            while not overflow.is_set() and len(buffer) <= cap:
                chunk = stream.read(65536)
                if not chunk:
                    break
                room = cap - len(buffer)
                if room > 0:
                    buffer.extend(chunk[:room])
                if len(chunk) > max(room, 0):
                    overflow.set()
                    break
        except OSError:
            pass

    def write_stdin() -> None:
        if stdin is None or proc.stdin is None:
            return
        try:
            proc.stdin.write(stdin.encode())
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass

    out_thread = threading.Thread(target=read_stream, args=(proc.stdout, out), daemon=True)
    err_thread = threading.Thread(target=read_stream, args=(proc.stderr, err), daemon=True)
    writer = threading.Thread(target=write_stdin, daemon=True) if stdin is not None else None
    out_thread.start()
    err_thread.start()
    if writer is not None:
        writer.start()
    deadline = time.monotonic() + timeout
    timed_out = False
    try:
        while True:
            if overflow.is_set():
                _kill_group(proc)
                break
            if not out_thread.is_alive() and not err_thread.is_alive():
                break
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_group(proc)
                break
            time.sleep(0.01)
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        proc.wait()
    except BaseException:
        _kill_group(proc)
        raise
    finally:
        for thread in (out_thread, err_thread, writer):
            if thread is not None:
                thread.join(timeout=1)
    if timed_out:
        return {
            "exit_code": -1,
            "stdout": "",
            "stderr": f"Command timed out after {timeout_seconds}s.",
            "timed_out": True,
            "truncated": False,
            "duration_ms": (time.perf_counter() - started) * 1000,
        }
    stdout_text = redact(bytes(out).decode(errors="replace"))
    stderr_text = redact(bytes(err).decode(errors="replace"))
    stdout_text, truncated_out = truncate(stdout_text, limit)
    stderr_text, truncated_err = truncate(stderr_text, limit)
    return {
        "exit_code": proc.returncode or 0,
        "stdout": stdout_text,
        "stderr": stderr_text,
        "timed_out": False,
        "truncated": overflow.is_set() or truncated_out or truncated_err,
        "duration_ms": (time.perf_counter() - started) * 1000,
    }


def _read_line_range(
    path: Path, *, offset: int, limit: int, max_chars: int
) -> tuple[list[tuple[int, str]], bool]:
    start = max(0, offset - 1)
    max_line_bytes = max(1024, max_chars * 4) + _redaction_headroom() * 4
    max_scan_bytes = max(8_000_000, max_chars * 256)
    selected: list[tuple[int, str]] = []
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
                selected.append((line_no, text))
            elif index >= start + limit:
                more = True
                break
            if scanned >= max_scan_bytes:
                more = True
                break
    return selected, more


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
    try:
        info = target.stat()
    except OSError as exc:
        raise RunnerError(f"file not found: {path}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise RunnerError(f"file not found: {path}")
    offset = max(1, int(offset))
    limit = max(1, min(int(limit), 1000))
    selected, more = _read_line_range(
        target, offset=offset, limit=limit, max_chars=max_file_chars()
    )
    raw = "\n".join(text for _, text in selected)
    redacted = redact(raw)
    redacted_lines = redacted.split("\n") if selected else []
    first_line = selected[0][0] if selected else offset
    rendered = "\n".join(
        f"{first_line + index}: {text}"
        for index, text in enumerate(redacted_lines)
    )
    if not rendered:
        rendered = "(no lines)"
    if more:
        rendered += f"\n... [more lines; use offset={offset + len(selected)}]"
    rendered = redact(rendered)
    rendered, _ = truncate(rendered, max_file_chars())
    return rendered


def read_text(
    path: str,
    *,
    max_chars: int = 500_000,
    root: Path | None = None,
) -> str:
    """Read a full UTF-8 file without line numbers for artifact verification."""
    root = (root or workdir_root()).resolve()
    target = resolve_path(path, root)
    try:
        info = target.stat()
    except OSError as exc:
        raise RunnerError(f"file not found: {path}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise RunnerError(f"file not found: {path}")
    max_chars = max(1, min(int(max_chars), 1_000_000))
    if info.st_size > max_chars * 4:
        raise RunnerError(f"file too large to read: {path}")
    try:
        data = target.read_bytes()
    except OSError as exc:
        raise RunnerError(f"failed to read file: {path}") from exc
    if len(data) > max_chars * 4:
        raise RunnerError(f"file too large to read: {path}")
    return data.decode("utf-8", errors="replace")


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
    return redact(f"Wrote {len(content.encode())} bytes to {relative_path(target, root)}")


_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_LINE_PREFIX_RE = re.compile(r"^(\d+): ?(.*)$")


def _strip_line_number_prefixes(lines: list[str]) -> list[str]:
    """Strip ``N: `` prefixes from read_file output only when lines are sequential."""
    if len(lines) < 2:
        return lines
    parsed: list[tuple[int, str]] = []
    for line in lines:
        match = _LINE_PREFIX_RE.match(line)
        if not match:
            return lines
        parsed.append((int(match.group(1)), match.group(2)))
    if all(parsed[i + 1][0] == parsed[i][0] + 1 for i in range(len(parsed) - 1)):
        return [text for _, text in parsed]
    return lines


def _match_line_block(
    lines: list[str],
    old_lines: list[str],
    *,
    win_start: int,
    win_end: int,
) -> tuple[int, int] | None:
    """Find a unique block match in lines[win_start:win_end]; returns (index, tier) or None."""
    count = len(old_lines)
    if count == 0 or win_end - win_start < count:
        return None
    comparators = (
        lambda s: s,
        lambda s: s.rstrip(),
        lambda s: s.strip(),
    )
    for tier, norm in enumerate(comparators, start=1):
        target = [norm(line) for line in old_lines]
        if tier == 3 and not any(target):
            continue
        hits = [
            idx
            for idx in range(win_start, win_end - count + 1)
            if [norm(line) for line in lines[idx : idx + count]] == target
        ]
        if len(hits) == 1:
            return hits[0], tier
        if len(hits) > 1:
            raise RunnerError(
                f"old_text matched {len(hits)} locations (lines "
                f"{', '.join(str(idx + 1) for idx in hits[:5])}); "
                "include more lines or set start_line/end_line"
            )
    return None


def _leading_indent(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


def _shift_new_lines_indent(
    old_lines: list[str],
    matched_lines: list[str],
    new_lines: list[str],
) -> list[str]:
    """Preserve matched file indentation when unindented old_text matched via strip()."""
    if any(_leading_indent(line) for line in old_lines if line.strip()):
        return new_lines
    base_indent = next(
        (_leading_indent(line) for line in matched_lines if line.strip()),
        "",
    )
    if not base_indent:
        return new_lines
    shifted: list[str] = []
    for line in new_lines:
        if line.strip() and not line.startswith(base_indent):
            shifted.append(base_indent + line.lstrip(" \t"))
        else:
            shifted.append(line)
    return shifted


def _format_window_snippet(
    lines: list[str], *, start_line: int | None, end_line: int | None
) -> str:
    if not lines:
        return "(empty file)"
    center = max(1, start_line or 1)
    lo = max(1, center - 3)
    hi = min(len(lines), max(end_line or center + 5, lo + 8))
    return "\n".join(f"{num}: {lines[num - 1]}" for num in range(lo, hi + 1))


def _split_file_lines(raw: str) -> tuple[list[str], str, bool]:
    newline = "\r\n" if "\r\n" in raw else "\n"
    text = raw.replace("\r\n", "\n")
    had_trailing_nl = text.endswith("\n")
    lines = text[:-1].split("\n") if had_trailing_nl else (text.split("\n") if text else [])
    return lines, newline, had_trailing_nl


def _join_file_lines(lines: list[str], newline: str, had_trailing_nl: bool) -> str:
    body = "\n".join(lines)
    if had_trailing_nl and lines:
        body += "\n"
    return body.replace("\n", newline)


def edit_file(
    path: str,
    old_text: str,
    new_text: str,
    *,
    start_line: int | None = None,
    end_line: int | None = None,
    max_chars: int | None = None,
    root: Path | None = None,
) -> str:
    if not isinstance(old_text, str) or not old_text:
        raise RunnerError("old_text is required")
    if not isinstance(new_text, str):
        raise RunnerError("new_text must be a string")
    limit = max_chars or max_file_chars()
    if len(old_text) > limit or len(new_text) > limit:
        raise RunnerError(f"edit text too large (max {limit} chars)")
    root = (root or workdir_root()).resolve()
    target = resolve_path(path, root)
    try:
        info = target.lstat()
    except OSError as exc:
        raise RunnerError(f"file not found: {path}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise RunnerError(f"file not found: {path}")
    if info.st_size > limit * 4:
        raise RunnerError(f"file too large to edit: {path}")
    lines, newline, had_trailing_nl = _split_file_lines(
        target.read_text(encoding="utf-8", errors="replace")
    )

    old_norm = old_text.replace("\r\n", "\n")
    if old_norm.endswith("\n"):
        old_norm = old_norm[:-1]
    new_norm = new_text.replace("\r\n", "\n")
    if new_norm.endswith("\n"):
        new_norm = new_norm[:-1]

    old_lines = _strip_line_number_prefixes(old_norm.split("\n"))
    if new_text == "":
        new_lines: list[str] = []
    else:
        new_lines = _strip_line_number_prefixes(new_norm.split("\n"))

    windows: list[tuple[int, int]] = []
    if start_line is not None or end_line is not None:
        s = max(1, int(start_line or 1))
        e = max(s, int(end_line or (s + len(old_lines) - 1)))
        exact_win = (max(0, s - 1), min(len(lines), e))
        padded_win = (max(0, s - 6), min(len(lines), e + 5))
        windows.append(exact_win)
        if padded_win != exact_win:
            windows.append(padded_win)
    windows.append((0, len(lines)))

    matched: tuple[int, int] | None = None
    for win_start, win_end in windows:
        matched = _match_line_block(
            lines, old_lines, win_start=win_start, win_end=win_end
        )
        if matched is not None:
            break

    if matched is not None:
        idx, tier = matched
        count = len(old_lines)
        applied_new = (
            _shift_new_lines_indent(old_lines, lines[idx : idx + count], new_lines)
            if tier == 3
            else new_lines
        )
        updated_lines = [*lines[:idx], *applied_new, *lines[idx + count :]]
        edited_start = idx + 1
        edited_end = idx + max(1, len(applied_new))
    elif len(old_lines) == 1:
        # Support inline single-line substring replacement when unique.
        needle = old_lines[0]
        replacement = "\n".join(new_lines)
        inline_updated: list[str] | None = None
        for win_start, win_end in windows:
            chunk = "\n".join(lines[win_start:win_end])
            occurrences = chunk.count(needle)
            if occurrences == 1:
                replaced_chunk = chunk.replace(needle, replacement, 1)
                before = lines[:win_start]
                after = lines[win_end:]
                mid = replaced_chunk.split("\n") if replaced_chunk or (win_end > win_start) else []
                inline_updated = [*before, *mid, *after]
                line_offset = chunk[: chunk.index(needle)].count("\n")
                edited_start = win_start + line_offset + 1
                edited_end = edited_start + max(0, len(new_lines) - 1)
                break
            if occurrences > 1:
                raise RunnerError(
                    f"old_text matched {occurrences} places; "
                    "pass start_line/end_line or more context"
                )
        if inline_updated is None:
            snippet = _format_window_snippet(lines, start_line=start_line, end_line=end_line)
            raise RunnerError(
                f"old_text not found in {relative_path(target, root)}. Current lines:\n{snippet}"
            )
        updated_lines = inline_updated
    else:
        snippet = _format_window_snippet(lines, start_line=start_line, end_line=end_line)
        raise RunnerError(
            f"old_text not found in {relative_path(target, root)}. Current lines:\n{snippet}"
        )

    target.write_text(
        _join_file_lines(updated_lines, newline, had_trailing_nl), encoding="utf-8"
    )
    return redact(
        f"Edited {relative_path(target, root)} (lines {edited_start}-{edited_end})"
    )


def _strip_diff_prefix(raw_path: str) -> str:
    value = raw_path.strip()
    if value.startswith(("a/", "b/")):
        return value[2:]
    return value


def _parse_unified_diff(
    patch: str,
) -> list[tuple[str, list[tuple[int, list[str], list[str]]]]] | None:
    lines = patch.replace("\r\n", "\n").splitlines()
    files: list[tuple[str, list[tuple[int, list[str], list[str]]]]] = []
    idx = 0
    current_path: str | None = None
    current_hunks: list[tuple[int, list[str], list[str]]] = []
    while idx < len(lines):
        line = lines[idx]
        if line.startswith(("GIT binary patch", "rename from ", "copy from ")):
            return None
        if line.startswith("--- "):
            old_p = line[4:].strip()
            if idx + 1 >= len(lines) or not lines[idx + 1].startswith("+++ "):
                return None
            new_p = lines[idx + 1][4:].strip()
            if old_p == "/dev/null" or new_p == "/dev/null":
                return None
            if current_path is not None:
                if not current_hunks:
                    return None
                files.append((current_path, current_hunks))
            current_path = _strip_diff_prefix(new_p)
            current_hunks = []
            idx += 2
            continue
        match = _HUNK_HEADER_RE.match(line)
        if match:
            if current_path is None:
                return None
            old_start = int(match.group(1))
            idx += 1
            old_block: list[str] = []
            new_block: list[str] = []
            while idx < len(lines):
                hline = lines[idx]
                if hline.startswith(("--- ", "@@ ", "diff --git ")):
                    break
                if hline.startswith("\\ No newline"):
                    idx += 1
                    continue
                if hline == "":
                    # Tolerate unprefixed blank context line inside a hunk if next line continues it
                    if idx + 1 < len(lines) and lines[idx + 1].startswith((" ", "+", "-")):
                        old_block.append("")
                        new_block.append("")
                        idx += 1
                        continue
                    break
                tag = hline[0]
                if tag == " ":
                    old_block.append(hline[1:])
                    new_block.append(hline[1:])
                elif tag == "-":
                    old_block.append(hline[1:])
                elif tag == "+":
                    new_block.append(hline[1:])
                else:
                    return None
                idx += 1
            if not old_block:
                return None
            current_hunks.append((old_start, old_block, new_block))
            continue
        idx += 1
    if current_path is not None:
        if not current_hunks:
            return None
        files.append((current_path, current_hunks))
    return files or None


def apply_patch_tolerant(patch: str, *, root: Path) -> tuple[bool, str]:
    """Pure-Python whitespace-tolerant unified-diff fallback for existing files."""
    parsed = _parse_unified_diff(patch)
    if not parsed:
        return False, ""
    root = root.resolve()
    pending_writes: list[tuple[Path, str]] = []
    for rel_path, hunks in parsed:
        try:
            target = resolve_path(rel_path, root)
            info = target.lstat()
        except (RunnerError, OSError):
            return False, f"file not found: {rel_path}"
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return False, f"file not found: {rel_path}"
        file_lines, newline, had_trailing_nl = _split_file_lines(
            target.read_text(encoding="utf-8", errors="replace")
        )
        delta = 0
        for old_start, old_block, new_block in hunks:
            approx = max(0, old_start - 1 + delta)
            matched: tuple[int, int] | None = None
            for win_start, win_end in (
                (max(0, approx - 15), min(len(file_lines), approx + len(old_block) + 15)),
                (0, len(file_lines)),
            ):
                try:
                    matched = _match_line_block(
                        file_lines, old_block, win_start=win_start, win_end=win_end
                    )
                except RunnerError as exc:
                    return False, str(exc)
                if matched is not None and matched[1] <= 2:
                    break
                matched = None
            if matched is None:
                snippet = _format_window_snippet(
                    file_lines, start_line=old_start, end_line=old_start + len(old_block) - 1
                )
                return False, (
                    f"patch hunk at {rel_path}:{old_start} did not match. Current lines:\n{snippet}"
                )
            pos, _tier = matched
            file_lines = [*file_lines[:pos], *new_block, *file_lines[pos + len(old_block) :]]
            delta += len(new_block) - len(old_block)
        pending_writes.append(
            (target, _join_file_lines(file_lines, newline, had_trailing_nl))
        )
    for target, content in pending_writes:
        target.write_text(content, encoding="utf-8")
    return True, ""


def apply_patch(patch: str, *, root: Path | None = None) -> dict[str, Any]:
    if not isinstance(patch, str) or not patch.strip():
        raise RunnerError("patch is required")
    if len(patch) > max_patch_chars():
        raise RunnerError(
            f"patch too large ({len(patch)} chars; max {max_patch_chars()})"
        )
    root = (root or workdir_root()).resolve()
    result = _run_process(
        ["git", "apply", "--whitespace=nowarn", "--recount", "-"],
        cwd=root,
        timeout_seconds=int(os.environ.get("SANDBOX_TIMEOUT_SECONDS", "30")),
        stdin=patch,
    )
    if result["exit_code"] == 0 or result.get("timed_out"):
        return result
    applied, detail = apply_patch_tolerant(patch, root=root)
    if applied:
        return {
            **result,
            "exit_code": 0,
            "stdout": "",
            "stderr": "",
        }
    if detail:
        stderr = (result.get("stderr") or "").strip()
        combined = f"{stderr}\n{detail}".strip() if stderr else detail
        result = {**result, "stderr": redact(truncate(combined, max_output_chars())[0])}
    return result


def list_dir(path: str = ".", *, root: Path | None = None) -> str:
    root = (root or workdir_root()).resolve()
    target = resolve_path(path, root)
    if not target.is_dir():
        raise RunnerError(f"directory not found: {path}")
    entries = sorted(target.iterdir(), key=lambda item: item.name)
    lines = [
        redact(f"{entry.name}/") if entry.is_dir() else redact(entry.name)
        for entry in entries
    ]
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
    regex = safe_regex(pattern)
    root = (root or workdir_root()).resolve()
    target = resolve_path(path, root)
    max_hits = max(1, min(int(max_hits), 200))
    files: list[Path] = []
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
        raise RunnerError(f"path not found: {path}")
    hits: list[str] = []
    for file_path in files:
        try:
            if file_path.is_symlink() or not file_path.is_file():
                continue
            lines = redact(file_path.read_text(errors="replace")).splitlines()
        except OSError:
            continue
        for number, line in enumerate(lines, start=1):
            if regex.search(line[:10_000]):
                relative = redact(file_path.relative_to(root).as_posix())
                hit = redact(f"{relative}:{number}:{line}")
                hits.append(hit[:240])
                if len(hits) >= max_hits:
                    break
        if len(hits) >= max_hits:
            break
    if not hits:
        return "(no matches)"
    if len(hits) == max_hits:
        hits.append(f"... [capped at {max_hits} matches]")
    return redact("\n".join(hits))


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


class SandboxHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, *args: Any, max_workers: int = 16, **kwargs: Any) -> None:
        self._slots = threading.BoundedSemaphore(max_workers)
        super().__init__(*args, **kwargs)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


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

    timeout = 30

    def setup(self) -> None:
        super().setup()
        if self.connection is not None:
            self.connection.settimeout(self.timeout)

    def _authorized(self) -> bool:
        token = os.environ.get("BRASS_SANDBOX_TOKEN", "")
        if not token:
            return False
        header = self.headers.get("Authorization", "")
        return hmac.compare_digest(header, f"Bearer {token}")

    def _read_json(self) -> dict[str, Any]:
        if self.headers.get("Transfer-Encoding"):
            raise RunnerError("chunked transfer encoding is not supported")
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise RunnerError("Content-Length is required")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise RunnerError("invalid Content-Length") from exc
        if length < 0:
            raise RunnerError("invalid Content-Length")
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
            elif self.path == "/read_text":
                content = read_text(
                    str(body.get("path", "")),
                    max_chars=body.get("max_chars", 500_000)
                    if isinstance(body.get("max_chars"), int)
                    else 500_000,
                )
                self._send(200, {"content": content})
            elif self.path == "/write_file":
                raw_content = body.get("content")
                if not isinstance(raw_content, str):
                    raise RunnerError("content must be a string")
                message = write_file(str(body.get("path", "")), raw_content)
                self._send(200, {"message": message})
            elif self.path == "/edit_file":
                old_text = body.get("old_text")
                new_text = body.get("new_text")
                if not isinstance(old_text, str):
                    raise RunnerError("old_text must be a string")
                if not isinstance(new_text, str):
                    raise RunnerError("new_text must be a string")
                start_line = body.get("start_line")
                end_line = body.get("end_line")
                message = edit_file(
                    str(body.get("path", "")),
                    old_text,
                    new_text,
                    start_line=start_line
                    if isinstance(start_line, int) and not isinstance(start_line, bool)
                    else None,
                    end_line=end_line
                    if isinstance(end_line, int) and not isinstance(end_line, bool)
                    else None,
                )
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
    server = SandboxHTTPServer(("0.0.0.0", port), SandboxRequestHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()
