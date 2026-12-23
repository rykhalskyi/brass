"""Shared adapter interfaces and bounded repo/file helpers."""

from __future__ import annotations

import os
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".brass",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    "dist",
    "build",
    "target",
    ".idea",
    ".gradle",
    "vendor",
    ".next",
    ".nuxt",
    "coverage",
}

MAX_SOURCE_FILE_BYTES = 512 * 1024
MAX_SCAN_FILES = 3000
MAX_LINES_PER_EVIDENCE = 220
MAX_TEXT_CHARS_PER_EVIDENCE = 12000
MAX_TOKENS = 60

_PREFIX_RE = re.compile(r"^(py|python|pas|pascal|text|generic):(.*)$", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "that",
    "this",
    "into",
    "when",
    "then",
    "else",
    "not",
    "but",
    "are",
    "was",
    "were",
    "has",
    "have",
    "had",
    "does",
    "did",
    "bug",
    "bugs",
    "fix",
    "fixes",
    "error",
    "errors",
    "issue",
    "problem",
    "fails",
    "failing",
    "failure",
    "please",
    "could",
    "should",
    "would",
    "function",
    "method",
    "class",
    "file",
    "line",
    "lines",
    "return",
    "returns",
    "true",
    "false",
    "none",
    "null",
    "using",
    "used",
    "use",
    "after",
    "before",
    "only",
    "more",
    "less",
    "than",
    "what",
    "why",
    "how",
    "can",
    "may",
    "must",
    "will",
    "you",
    "your",
    "our",
    "its",
    "their",
    "they",
    "there",
    "here",
}


class AdapterError(RuntimeError):
    pass


class AdapterUnavailable(AdapterError):
    pass


@dataclass
class TargetRequest:
    repo_root: Path
    explicit_target: str | None = None
    target_mode: str = "auto"
    hints: str = ""
    question: str = ""
    problem: str = ""
    include_source: bool = True
    include_scope: bool = True
    dependency_depth: int = 1
    caller_depth: int = 1
    include_tests: bool = True
    include_contracts: bool = True

    @property
    def hints_text(self) -> str:
        parts = (self.explicit_target or "", self.hints, self.question, self.problem)
        return "\n".join(part for part in parts if part)


@dataclass
class TargetMatch:
    language: str
    kind: str
    file: str
    span: tuple[int, int]
    symbol_id: str
    name: str
    qualified_name: str
    confidence: str = "syntactic"
    score: int = 0
    candidates: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class EvidenceCandidate:
    key: str
    kind: str
    symbol: str | None
    file: str
    span: tuple[int, int]
    text: str
    producer: str
    confidence: str
    priority: int
    order: int = 0


@dataclass
class RelationCandidate:
    relation: str
    target: str
    confidence: str
    producer: str
    evidence_key: str | None = None


@dataclass
class TestCandidate:
    id: str
    relation: str = "mentions"
    evidence_key: str | None = None
    file: str | None = None
    lines: str | None = None
    confidence: str | None = None


@dataclass
class AdapterExtraction:
    scope: dict[str, Any] = field(default_factory=dict)
    evidence: list[EvidenceCandidate] = field(default_factory=list)
    relations: list[RelationCandidate] = field(default_factory=list)
    tests: list[TestCandidate] = field(default_factory=list)
    contracts: list[str] = field(default_factory=list)
    omitted: list[dict[str, Any]] = field(default_factory=list)


class LanguageAdapter(ABC):
    name: str
    version: str
    languages: tuple[str, ...] = ()

    @property
    def id(self) -> str:
        return f"{self.name}/{self.version}"

    def available(self) -> bool:
        return True

    def availability_reason(self) -> str:
        return ""

    def parser_versions(self) -> dict[str, str]:
        """Parser/grammar package versions recorded in provenance."""
        return {}

    @abstractmethod
    def resolve_target(self, request: TargetRequest) -> TargetMatch | None: ...

    @abstractmethod
    def extract(self, request: TargetRequest, match: TargetMatch) -> AdapterExtraction: ...


def extract_tokens(text: str, limit: int = MAX_TOKENS) -> list[str]:
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _TOKEN_RE.finditer(text or ""):
        token = match.group(0).lower()
        if len(token) < 3 or token in _STOPWORDS or token in seen:
            continue
        seen.add(token)
        tokens.append(token)
        if len(tokens) >= limit:
            break
    return tokens


def split_target_prefix(raw: str) -> tuple[str | None, str]:
    value = (raw or "").strip()
    match = _PREFIX_RE.match(value)
    if not match:
        return None, value
    return match.group(1).lower(), match.group(2)


def split_file_symbol(value: str) -> tuple[str, str | None]:
    text = value.strip()
    if text.startswith("#"):
        return "", text[1:].strip() or None
    for sep in ("#", "::"):
        if sep in text:
            file_part, symbol = text.split(sep, 1)
            return file_part.strip(), symbol.strip() or None
    return text, None


def normalize_rel_path(path: str | Path) -> str:
    value = Path(path).as_posix()
    while value.startswith("./"):
        value = value[2:]
    return value


def resolve_repo_path(repo_root: Path, raw: str) -> Path | None:
    candidate = Path(raw)
    if candidate.is_absolute():
        try:
            resolved = candidate.resolve()
            root = repo_root.resolve()
            resolved.relative_to(root)
            return resolved if resolved.is_file() else None
        except (OSError, ValueError):
            return None
    target = (repo_root / raw).resolve()
    try:
        target.relative_to(repo_root.resolve())
    except ValueError:
        return None
    return target if target.is_file() else None


def iter_repo_files(
    repo_root: Path,
    *,
    extensions: tuple[str, ...] | None = None,
    max_files: int = MAX_SCAN_FILES,
    max_bytes: int = MAX_SOURCE_FILE_BYTES,
) -> list[Path]:
    """Deterministically list bounded source files under the repo root."""

    root = repo_root.resolve()
    results: list[Path] = []
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS and not d.startswith(".git"))
        for name in sorted(files):
            if extensions is not None and not name.lower().endswith(extensions):
                continue
            path = Path(current) / name
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                if path.stat().st_size > max_bytes:
                    continue
            except OSError:
                continue
            results.append(path)
            if len(results) >= max_files:
                return results
    return results


def read_source_bytes(path: Path) -> bytes | None:
    try:
        if path.stat().st_size > MAX_SOURCE_FILE_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data[:4096]:
        return None
    return data


def read_source_text(path: Path) -> str | None:
    data = read_source_bytes(path)
    if data is None:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace")


def read_lines(path: Path) -> list[str] | None:
    text = read_source_text(path)
    if text is None:
        return None
    return text.splitlines()


def numbered_lines(lines: list[str], start: int, end: int) -> str:
    start = max(1, start)
    end = min(len(lines), end, start + MAX_LINES_PER_EVIDENCE - 1)
    if end < start:
        return ""
    rendered = "\n".join(f"{number}: {lines[number - 1]}" for number in range(start, end + 1))
    if len(rendered) > MAX_TEXT_CHARS_PER_EVIDENCE:
        rendered = rendered[:MAX_TEXT_CHARS_PER_EVIDENCE] + "\n... [bounded excerpt]"
    return rendered


def span_text(path: Path, span: tuple[int, int]) -> str:
    lines = read_lines(path)
    if lines is None:
        return ""
    return numbered_lines(lines, span[0], span[1])


def word_present(text: str, word: str) -> bool:
    if not word:
        return False
    return re.search(rf"\b{re.escape(word)}\b", text) is not None


def language_from_suffix(path: str | Path) -> str:
    suffix = Path(str(path)).suffix.lower()
    mapping = {
        ".py": "python",
        ".pyi": "python",
        ".pas": "pascal",
        ".pp": "pascal",
        ".lpr": "pascal",
        ".dpr": "pascal",
        ".lpi": "pascal",
        ".cs": "csharp",
        ".go": "go",
        ".rs": "rust",
        ".ts": "typescript",
        ".tsx": "typescript",
        ".js": "javascript",
        ".jsx": "javascript",
        ".mjs": "javascript",
        ".vue": "vue",
        ".php": "php",
        ".dart": "dart",
        ".kt": "kotlin",
        ".kts": "kotlin",
        ".sh": "bash",
        ".bash": "bash",
        ".html": "html",
        ".htm": "html",
        ".css": "css",
        ".scss": "css",
    }
    return mapping.get(suffix, "unknown")


def file_line_count(path: Path) -> int:
    lines = read_lines(path)
    return len(lines) if lines else 0


def clamp_span(start: int, end: int, *, total_lines: int) -> tuple[int, int]:
    total = max(1, total_lines)
    start = max(1, min(start, total))
    end = max(start, min(end, total))
    return start, min(end, start + MAX_LINES_PER_EVIDENCE - 1)
