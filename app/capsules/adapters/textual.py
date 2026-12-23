"""Generic textual fallback adapter for unsupported languages."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from ..version import TEXTUAL_ADAPTER_NAME, TEXTUAL_ADAPTER_VERSION
from .base import (
    AdapterExtraction,
    EvidenceCandidate,
    LanguageAdapter,
    TargetMatch,
    TargetRequest,
    TestCandidate,
    clamp_span,
    extract_tokens,
    iter_repo_files,
    normalize_rel_path,
    numbered_lines,
    read_source_text,
    resolve_repo_path,
    split_file_symbol,
    split_target_prefix,
    word_present,
)

PRODUCER = "textual"
CONFIDENCE = "textual"
MAX_FILES_SCORED = 300
_SUFFIX_LANGUAGES = {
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
_GENERIC_TRACE_PATTERNS = (
    re.compile(r'File "([^"]+)", line (\d+)'),
    re.compile(r"([A-Za-z0-9_./\\-]+\.[A-Za-z0-9]+)\((\d+)(?:,\d+)?\)"),
    re.compile(r"([A-Za-z0-9_./\\-]+\.[A-Za-z0-9]+):(\d+)"),
    re.compile(r"line\s+(\d+)\s+of\s+([A-Za-z0-9_./\\-]+\.[A-Za-z0-9]+)", re.IGNORECASE),
)


@dataclass
class _TextFile:
    path: Path
    file: str
    lines: list[str]
    text_lower: str


class TextualAdapter(LanguageAdapter):
    name = TEXTUAL_ADAPTER_NAME
    version = TEXTUAL_ADAPTER_VERSION
    languages = ("text",)
    aliases = ("textual", "text", "textual-scan", "fallback")
    fallback = True

    def __init__(self) -> None:
        self._cache_root: Path | None = None
        self._files: list[_TextFile] = []

    def supports_prefix(self, prefix: str | None) -> bool:
        return True

    def detect_language(self, path: str | Path) -> str | None:
        return _SUFFIX_LANGUAGES.get(Path(str(path)).suffix.lower())

    def parser_versions(self) -> dict[str, str]:
        return {"textual-scan": "stdlib"}

    def _load(self, repo_root: Path) -> None:
        root = repo_root.resolve()
        if self._cache_root == root:
            return
        self._cache_root = root
        self._files = []
        for path in iter_repo_files(root, max_files=MAX_FILES_SCORED):
            text = read_source_text(path)
            if text is None:
                continue
            rel = normalize_rel_path(path.relative_to(root))
            self._files.append(
                _TextFile(
                    path=path,
                    file=rel,
                    lines=text.splitlines(),
                    text_lower=text.lower(),
                )
            )

    def resolve_target(self, request: TargetRequest) -> TargetMatch | None:
        self._load(request.repo_root)
        if request.explicit_target:
            return self._resolve_explicit(request, request.explicit_target)
        if request.target_mode == "stack_trace":
            return self._resolve_stack_trace(request)
        if request.target_mode == "auto":
            trace_match = self._resolve_stack_trace(request)
            if trace_match is not None:
                return trace_match
        return self._resolve_from_hints(request)

    def _resolve_explicit(self, request: TargetRequest, raw: str) -> TargetMatch | None:
        prefix, value = split_target_prefix(raw)
        if not self.supports_prefix(prefix):
            return None
        file_part, symbol = split_file_symbol(value)
        path = resolve_repo_path(request.repo_root, file_part)
        if path is not None:
            rel = normalize_rel_path(path.relative_to(request.repo_root.resolve()))
            content = read_source_text(path)
            if content is None:
                return None
            line_list = content.splitlines()
            if not line_list:
                return None
            language = self.detect_language(rel) or "unknown"
            start, end = 1, min(len(line_list), 120)
            if symbol:
                matched_line: int | None = None
                for index, line_text in enumerate(line_list, start=1):
                    if word_present(line_text, symbol) or symbol.lower() in line_text.lower():
                        matched_line = index
                        break
                if matched_line is None:
                    return None
                start, end = clamp_span(
                    matched_line - 10, matched_line + 10, total_lines=len(line_list)
                )
            return TargetMatch(
                language=language,
                kind="symbol" if symbol else "file",
                file=rel,
                span=(start, end),
                symbol_id=f"text:{rel}#{(symbol or Path(rel).stem)}",
                name=symbol or Path(rel).stem,
                qualified_name=symbol or Path(rel).stem,
                confidence=CONFIDENCE,
                score=90,
            )
        if file_part and symbol:
            # An explicit file#symbol target whose file is missing fails closed.
            return None
        # Search the symbol as text across repo files.
        needle = (symbol or value).lower()
        scored: list[tuple[int, _TextFile, int]] = []
        for item in self._files:
            if needle not in item.text_lower:
                continue
            score = 0
            if needle in item.file.lower():
                score += 5
            for line_no, text_line in enumerate(item.lines, start=1):
                if needle in text_line.lower():
                    score += 3
                    scored.append((score, item, line_no))
                    break
            if not any(entry[1] is item for entry in scored):
                scored.append((score, item, 1))
        if not scored:
            return None
        scored.sort(key=lambda entry: (-entry[0], entry[1].file, entry[2]))
        score, item, matched_line = scored[0]
        span = clamp_span(matched_line - 10, matched_line + 10, total_lines=len(item.lines))
        return TargetMatch(
            language=self.detect_language(item.file) or "unknown",
            kind="symbol",
            file=item.file,
            span=span,
            symbol_id=f"text:{item.file}#{symbol or value}",
            name=symbol or value,
            qualified_name=symbol or value,
            confidence=CONFIDENCE,
            score=score,
        )

    def _resolve_stack_trace(self, request: TargetRequest) -> TargetMatch | None:
        text = request.hints_text
        candidates: list[tuple[int, str, int]] = []
        for pattern_index, pattern in enumerate(_GENERIC_TRACE_PATTERNS):
            for match in pattern.finditer(text):
                if pattern_index in (1, 2):
                    file_raw, line_raw = match.group(1), match.group(2)
                elif pattern_index == 3:
                    line_raw, file_raw = match.group(1), match.group(2)
                else:
                    file_raw, line_raw = match.group(1), match.group(2)
                candidates.append((match.start(), file_raw.replace("\\", "/"), int(line_raw)))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1]))
        for _, file_raw, line in candidates:
            path = resolve_repo_path(request.repo_root, file_raw)
            if path is None:
                for candidate_file in self._files:
                    if candidate_file.file.endswith(file_raw.lstrip("/")):
                        path = candidate_file.path
                        break
            if path is None:
                continue
            rel = normalize_rel_path(path.relative_to(request.repo_root.resolve()))
            text_file = next((entry for entry in self._files if entry.file == rel), None)
            lines = (
                text_file.lines
                if text_file is not None
                else (read_source_text(path) or "").splitlines()
            )
            if not lines:
                continue
            span = clamp_span(line - 10, line + 10, total_lines=len(lines))
            stem = Path(rel).stem
            return TargetMatch(
                language=self.detect_language(rel) or "unknown",
                kind="file",
                file=rel,
                span=span,
                symbol_id=f"text:{rel}#{stem}",
                name=stem,
                qualified_name=stem,
                confidence=CONFIDENCE,
                score=95,
            )
        return None

    def _resolve_from_hints(self, request: TargetRequest) -> TargetMatch | None:
        tokens = extract_tokens(request.hints_text)
        if not tokens:
            return None
        scored_files: list[tuple[int, _TextFile]] = []
        for item in self._files:
            score = 0
            path_lower = item.file.lower()
            for token in tokens:
                if token in path_lower:
                    score += 4
                occurrences = item.text_lower.count(token)
                if occurrences:
                    score += min(occurrences, 5)
            if score > 0:
                scored_files.append((score, item))
        if not scored_files:
            return None
        scored_files.sort(key=lambda pair: (-pair[0], pair[1].file))
        best_score, best = scored_files[0]
        # Choose the line containing the most matching tokens.
        best_line = 1
        best_line_score = 0
        for index, line in enumerate(best.lines, start=1):
            line_lower = line.lower()
            line_score = sum(1 for token in tokens if token in line_lower)
            if line_score > best_line_score:
                best_line_score = line_score
                best_line = index
        span = clamp_span(best_line - 10, best_line + 10, total_lines=len(best.lines))
        tokens_matched = [token for token in tokens if token in best.text_lower]
        symbol = tokens_matched[0] if tokens_matched else Path(best.file).stem
        candidates = [
            {
                "id": f"text:{item.file}",
                "kind": "file",
                "file": item.file,
                "lines": "1",
                "score": score,
            }
            for score, item in scored_files[:5]
        ]
        return TargetMatch(
            language=self.detect_language(best.file) or "unknown",
            kind="file",
            file=best.file,
            span=span,
            symbol_id=f"text:{best.file}#{symbol}",
            name=symbol,
            qualified_name=symbol,
            confidence=CONFIDENCE,
            score=best_score,
            candidates=candidates,
        )

    def extract(self, request: TargetRequest, match: TargetMatch) -> AdapterExtraction:
        self._load(request.repo_root)
        item = next((entry for entry in self._files if entry.file == match.file), None)
        if item is None:
            return AdapterExtraction()
        extraction = AdapterExtraction()
        if request.include_source:
            extraction.evidence.append(
                EvidenceCandidate(
                    key="target",
                    kind="source",
                    symbol=match.symbol_id,
                    file=match.file,
                    span=match.span,
                    text=numbered_lines(item.lines, match.span[0], match.span[1]),
                    producer=PRODUCER,
                    confidence=CONFIDENCE,
                    priority=0,
                    order=0,
                )
            )
        if request.include_scope:
            extraction.scope = {
                "file": match.file,
                "language": match.language,
            }
        if request.include_contracts:
            extraction.contracts = []
        if request.include_tests:
            test_matches = 0
            order = len(extraction.evidence)
            for candidate in self._files:
                if candidate.file == match.file:
                    continue
                if not _is_test_file(candidate.file):
                    continue
                if not word_present("\n".join(candidate.lines), match.name):
                    continue
                key = f"test:{candidate.file}"
                span = clamp_span(
                    1, min(len(candidate.lines), 80), total_lines=len(candidate.lines)
                )
                extraction.tests.append(
                    TestCandidate(
                        id=f"text:{candidate.file}",
                        relation="mentions",
                        evidence_key=key,
                        file=candidate.file,
                        lines=f"{span[0]}-{span[1]}",
                        confidence=CONFIDENCE,
                    )
                )
                extraction.evidence.append(
                    EvidenceCandidate(
                        key=key,
                        kind="test",
                        symbol=f"text:{candidate.file}",
                        file=candidate.file,
                        span=span,
                        text=numbered_lines(candidate.lines, span[0], span[1]),
                        producer=PRODUCER,
                        confidence=CONFIDENCE,
                        priority=30,
                        order=order,
                    )
                )
                order += 1
                test_matches += 1
                if test_matches >= 4:
                    break
        return extraction


def _is_test_file(rel: str) -> bool:
    name = Path(rel).name.lower()
    parts = [part.lower() for part in Path(rel).parts]
    return "test" in name or "tests" in parts
