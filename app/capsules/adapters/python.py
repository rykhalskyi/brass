"""Python adapter using the standard library ``ast`` module."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

from ..version import PYTHON_ADAPTER_NAME, PYTHON_ADAPTER_VERSION
from .base import (
    AdapterExtraction,
    EvidenceCandidate,
    LanguageAdapter,
    RelationCandidate,
    TargetMatch,
    TargetRequest,
    TestCandidate,
    clamp_span,
    extract_tokens,
    iter_repo_files,
    normalize_rel_path,
    numbered_lines,
    read_lines,
    read_source_text,
    resolve_repo_path,
    split_file_symbol,
    split_target_prefix,
    word_present,
)

PRODUCER = "ast"
CONFIDENCE = "syntactic"
MAX_DEPTH = 3
MAX_RELATED_EVIDENCE = 10
MAX_CALLERS = 10
MAX_TESTS = 8


@dataclass
class _DefInfo:
    node: ast.AST
    file: str
    path: Path
    qualname: str
    name: str
    kind: str
    start: int
    end: int
    parent_class: str | None = None

    @property
    def symbol_id(self) -> str:
        return f"py:{self.file}#{self.qualname}"


@dataclass
class _PyFile:
    path: Path
    file: str
    lines: list[str]
    tree: ast.Module


class PythonAdapter(LanguageAdapter):
    name = PYTHON_ADAPTER_NAME
    version = PYTHON_ADAPTER_VERSION
    languages = ("python",)
    aliases = ("python", "python-ast", "py")
    prefixes = ("py", "python")
    extensions = (".py", ".pyi")

    def __init__(self) -> None:
        self._cache_root: Path | None = None
        self._defs: list[_DefInfo] = []
        self._files: dict[str, _PyFile] = {}

    def parser_versions(self) -> dict[str, str]:
        return {"python-ast": "stdlib"}

    # ------------------------------------------------------------------ index
    def _load(self, repo_root: Path) -> None:
        root = repo_root.resolve()
        if self._cache_root == root:
            return
        self._cache_root = root
        self._defs = []
        self._files = {}
        files = iter_repo_files(root, extensions=self.extensions)
        for path in files:
            source = read_source_text(path)
            if source is None:
                continue
            try:
                tree = ast.parse(source, filename=str(path))
            except (SyntaxError, ValueError):
                continue
            lines = source.splitlines()
            rel = normalize_rel_path(path.relative_to(root))
            self._files[rel] = _PyFile(path=path, file=rel, lines=lines, tree=tree)
            self._index_defs(tree, rel, path)
        # Deterministic public order; definitions in different files sorted.
        self._defs.sort(key=lambda item: (item.file, item.start, item.qualname))

    def _index_defs(self, tree: ast.Module, rel: str, path: Path) -> None:
        def visit(node: ast.AST, parents: list[str], parent_class: str | None) -> None:
            if isinstance(node, ast.ClassDef):
                qual = ".".join([*parents, node.name])
                self._defs.append(
                    _DefInfo(
                        node=node,
                        file=rel,
                        path=path,
                        qualname=qual,
                        name=node.name,
                        kind="class",
                        start=node.lineno,
                        end=getattr(node, "end_lineno", node.lineno) or node.lineno,
                        parent_class=parent_class,
                    )
                )
                for child in node.body:
                    visit(child, [*parents, node.name], node.name)
                return
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                is_method = parent_class is not None
                qual = ".".join([*parents, node.name])
                self._defs.append(
                    _DefInfo(
                        node=node,
                        file=rel,
                        path=path,
                        qualname=qual,
                        name=node.name,
                        kind="method" if is_method else "function",
                        start=node.lineno,
                        end=getattr(node, "end_lineno", node.lineno) or node.lineno,
                        parent_class=parent_class,
                    )
                )
                for child in node.body:
                    visit(child, [*parents, node.name], parent_class)
                return
            for nested in ast.iter_child_nodes(node):
                visit(nested, parents, parent_class)

        visit(tree, [], None)

    # -------------------------------------------------------------- resolving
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
        file_candidate = resolve_repo_path(request.repo_root, file_part)
        if file_candidate is not None:
            rel = normalize_rel_path(file_candidate.relative_to(request.repo_root.resolve()))
            if symbol:
                matches = [
                    item
                    for item in self._defs
                    if item.file == rel
                    and (
                        item.qualname == symbol
                        or item.name == symbol
                        or item.qualname.endswith(f".{symbol}")
                    )
                ]
                if not matches:
                    return None
                chosen = sorted(matches, key=lambda item: (item.start, item.qualname))[0]
                return self._match_from_def(chosen, score=100)
            if Path(rel).suffix.lower() not in self.extensions:
                return None
            indexed = self._files.get(rel)
            lines = indexed.lines if indexed is not None else read_lines(file_candidate)
            if lines is None:
                return None
            total = len(lines)
            span = clamp_span(1, min(total, 200), total_lines=total)
            stem = Path(rel).stem
            return TargetMatch(
                language="python",
                kind="file",
                file=rel,
                span=span,
                symbol_id=f"py:{rel}#{stem}",
                name=stem,
                qualified_name=stem,
                confidence=CONFIDENCE,
                score=100,
            )
        # Symbol-only explicit target (e.g. UserService.validate or #validate).
        symbol_value = symbol or value
        matches = [
            item
            for item in self._defs
            if item.qualname == symbol_value or item.name == symbol_value
        ]
        if not matches:
            matches = [
                item
                for item in self._defs
                if item.qualname.lower() == symbol_value.lower()
                or item.name.lower() == symbol_value.lower()
            ]
        if not matches:
            return None
        chosen = sorted(matches, key=lambda item: (item.file, item.start))[0]
        return self._match_from_def(chosen, score=95)

    def _resolve_stack_trace(self, request: TargetRequest) -> TargetMatch | None:
        text = request.hints_text
        pattern = re.compile(r'File "([^"]+\.py)", line (\d+)')
        matches = list(pattern.finditer(text))
        if not matches:
            return None
        # Tracebacks list outermost frames first and the failing frame last;
        # walk backwards and pick the deepest frame that exists in this repo.
        for match in reversed(matches):
            file_raw = match.group(1)
            line = int(match.group(2))
            path = resolve_repo_path(request.repo_root, file_raw)
            if path is None:
                for rel in sorted(self._files):
                    if rel.endswith(file_raw.lstrip("/")):
                        path = self._files[rel].path
                        break
            if path is None:
                continue
            rel = normalize_rel_path(path.relative_to(request.repo_root.resolve()))
            contained = [
                item
                for item in self._defs
                if item.file == rel and item.start <= line <= item.end
            ]
            if contained:
                chosen = sorted(
                    contained, key=lambda item: (item.end - item.start, item.start)
                )[0]
                return self._match_from_def(chosen, score=100)
            indexed = self._files.get(rel)
            lines = indexed.lines if indexed is not None else read_lines(path)
            if lines is None:
                continue
            span = clamp_span(line - 10, line + 10, total_lines=len(lines))
            stem = Path(rel).stem
            return TargetMatch(
                language="python",
                kind="file",
                file=rel,
                span=span,
                symbol_id=f"py:{rel}#{stem}",
                name=stem,
                qualified_name=stem,
                confidence=CONFIDENCE,
                score=100,
            )
        return None

    def _resolve_from_hints(self, request: TargetRequest) -> TargetMatch | None:
        tokens = extract_tokens(request.hints_text)
        if not tokens:
            return None
        scored: list[tuple[int, _DefInfo]] = []
        for item in self._defs:
            if self._is_test_file(item.file):
                continue
            parent = self._files.get(item.file)
            body = ""
            if parent is not None:
                body = "\n".join(parent.lines[item.start - 1 : item.end]).lower()
            name = item.name.lower()
            qual = item.qualname.lower()
            file_lower = item.file.lower()
            score = 0
            for token in tokens:
                if token == name:
                    score += 8
                elif token in name:
                    score += 5
                if token in qual:
                    score += 2
                if token in file_lower:
                    score += 2
                if token in body:
                    score += 1
            if score > 0:
                scored.append((score, item))
        if not scored:
            return None
        scored.sort(key=lambda pair: (-pair[0], pair[1].file, pair[1].start, pair[1].qualname))
        best_score, best = scored[0]
        candidates = [
            {
                "id": item.symbol_id,
                "kind": item.kind,
                "file": item.file,
                "lines": f"{item.start}-{item.end}",
                "score": score,
            }
            for score, item in scored[:5]
        ]
        return self._match_from_def(best, score=best_score, candidates=candidates)

    def _match_from_def(
        self,
        item: _DefInfo,
        *,
        score: int,
        candidates: list[dict] | None = None,
    ) -> TargetMatch:
        return TargetMatch(
            language="python",
            kind=item.kind,
            file=item.file,
            span=(item.start, item.end),
            symbol_id=item.symbol_id,
            name=item.name,
            qualified_name=item.qualname,
            confidence=CONFIDENCE,
            score=score,
            candidates=candidates or [],
            metadata={"parent_class": item.parent_class},
        )

    # -------------------------------------------------------------- extracting
    def extract(self, request: TargetRequest, match: TargetMatch) -> AdapterExtraction:
        self._load(request.repo_root)
        file_data = self._files.get(match.file)
        if file_data is None:
            return AdapterExtraction()
        target_def = self._find_def(match)
        extraction = AdapterExtraction()
        order = 0

        if request.include_source:
            text = numbered_lines(file_data.lines, match.span[0], match.span[1])
            extraction.evidence.append(
                EvidenceCandidate(
                    key="target",
                    kind="source",
                    symbol=match.symbol_id,
                    file=match.file,
                    span=match.span,
                    text=text,
                    producer=PRODUCER,
                    confidence=CONFIDENCE,
                    priority=0,
                    order=order,
                )
            )
            order += 1

        if request.include_scope:
            extraction.scope = self._extract_scope(file_data, match, target_def)
        if request.include_contracts and target_def is not None:
            extraction.contracts = self._extract_contracts(target_def, file_data)

        dep_depth = max(0, min(request.dependency_depth, MAX_DEPTH))
        caller_depth = max(0, min(request.caller_depth, MAX_DEPTH))
        if target_def is not None:
            self._extract_relations(
                extraction,
                request,
                match,
                target_def,
                dep_depth=dep_depth,
                caller_depth=caller_depth,
                order_start=order,
            )
        return extraction

    def _find_def(self, match: TargetMatch) -> _DefInfo | None:
        for item in self._defs:
            if item.symbol_id == match.symbol_id:
                return item
        return None

    def _extract_scope(
        self,
        file_data: _PyFile,
        match: TargetMatch,
        target_def: _DefInfo | None,
    ) -> dict:
        imports: list[str] = []
        for node in file_data.tree.body:
            if isinstance(node, ast.Import):
                imports.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                module = "." * node.level + (node.module or "")
                names = ", ".join(alias.name for alias in node.names)
                imports.append(f"from {module} import {names}" if module else names)
        fields: list[str] = []
        parent_class = target_def.parent_class if target_def else None
        class_node: ast.ClassDef | None = None
        if parent_class:
            for candidate in ast.walk(file_data.tree):
                if isinstance(candidate, ast.ClassDef) and candidate.name == parent_class:
                    class_node = candidate
                    break
        if class_node is not None:
            seen_fields: set[str] = set()

            def add_field(value: str) -> None:
                value = value.strip()
                if value and value not in seen_fields:
                    seen_fields.add(value)
                    fields.append(value)

            for stmt in class_node.body:
                if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                    segment = ast.get_source_segment(
                        "\n".join(file_data.lines), stmt
                    ) or ""
                    if segment:
                        add_field(segment.splitlines()[0])
            for stmt in class_node.body:
                if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if stmt.name != "__init__":
                    continue
                for child in ast.walk(stmt):
                    if (
                        isinstance(child, ast.AnnAssign)
                        and isinstance(child.target, ast.Attribute)
                        and isinstance(child.target.value, ast.Name)
                        and child.target.value.id == "self"
                        and child.annotation is not None
                    ):
                        add_field(
                            f"{child.target.attr}: {ast.unparse(child.annotation)}"
                        )
                    elif (
                        isinstance(child, ast.Assign)
                        and len(child.targets) == 1
                        and isinstance(child.targets[0], ast.Attribute)
                        and isinstance(child.targets[0].value, ast.Name)
                        and child.targets[0].value.id == "self"
                    ):
                        add_field(child.targets[0].attr)
        signature = ""
        if target_def is not None and isinstance(
            target_def.node, (ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            node = target_def.node
            args = ast.unparse(node.args)
            returns = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
            signature = f"{node.name}({args}){returns}"
        scope: dict = {
            "module": Path(match.file).stem,
            "imports": imports[:40],
            "fields": fields[:40],
        }
        if parent_class:
            scope["class"] = parent_class
        if signature:
            scope["signature"] = signature
        return scope

    def _extract_contracts(self, target_def: _DefInfo, file_data: _PyFile) -> list[str]:
        contracts: list[str] = []
        node = target_def.node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            doc = ast.get_docstring(node, clean=True)
            if doc:
                contracts.append(doc.strip()[:1000])
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.returns is not None:
                    contracts.append(f"returns: {ast.unparse(node.returns)}")
                for arg in [*node.args.args, *node.args.kwonlyargs]:
                    if arg.annotation is not None:
                        contracts.append(f"arg {arg.arg}: {ast.unparse(arg.annotation)}")
        return contracts[:8]

    def _calls_in(self, node: ast.AST) -> list[str]:
        names: list[str] = []
        seen: set[str] = set()
        for child in ast.walk(node):
            if isinstance(child, ast.Call):
                func = child.func
                name = None
                if isinstance(func, ast.Name):
                    name = func.id
                elif isinstance(func, ast.Attribute):
                    name = func.attr
                if name and name not in seen:
                    seen.add(name)
                    names.append(name)
        return names

    def _definition_for_call(self, name: str, origin: _DefInfo) -> _DefInfo | None:
        matches = [item for item in self._defs if item.name == name]
        if not matches:
            return None
        same_file = [item for item in matches if item.file == origin.file]
        pool = same_file or matches
        return sorted(pool, key=lambda item: (item.file, item.start, item.qualname))[0]

    def _callers_of(self, target: _DefInfo) -> list[_DefInfo]:
        callers: list[_DefInfo] = []
        for item in self._defs:
            if item.symbol_id == target.symbol_id:
                continue
            if item.kind not in ("function", "method"):
                continue
            if self._is_test_file(item.file):
                continue
            if target.name in self._calls_in(item.node):
                callers.append(item)
        return sorted(callers, key=lambda item: (item.file, item.start))

    def _extract_relations(
        self,
        extraction: AdapterExtraction,
        request: TargetRequest,
        match: TargetMatch,
        target_def: _DefInfo,
        *,
        dep_depth: int,
        caller_depth: int,
        order_start: int,
    ) -> None:
        if not request.include_source:
            return
        order = order_start
        seen_evidence: set[str] = {"target"}

        # Dependencies (calls) BFS.
        frontier = [target_def]
        visited = {target_def.symbol_id}
        for depth in range(dep_depth):
            next_frontier: list[_DefInfo] = []
            for origin in frontier:
                for call_name in self._calls_in(origin.node):
                    dep = self._definition_for_call(call_name, origin)
                    if dep is None or dep.symbol_id in visited:
                        continue
                    visited.add(dep.symbol_id)
                    next_frontier.append(dep)
                    if len(seen_evidence) > MAX_RELATED_EVIDENCE:
                        extraction.omitted.append(
                            {
                                "kind": "dependency",
                                "symbol": dep.symbol_id,
                                "file": dep.file,
                                "reason": "adapter_limit",
                            }
                        )
                        continue
                    key = f"dep:{dep.symbol_id}"
                    extraction.relations.append(
                        RelationCandidate(
                            relation="calls",
                            target=dep.symbol_id,
                            confidence=CONFIDENCE,
                            producer=PRODUCER,
                            evidence_key=key,
                        )
                    )
                    if key in seen_evidence:
                        continue
                    seen_evidence.add(key)
                    dep_file = self._files.get(dep.file)
                    if dep_file is None:
                        continue
                    span = clamp_span(dep.start, dep.end, total_lines=len(dep_file.lines))
                    extraction.evidence.append(
                        EvidenceCandidate(
                            key=key,
                            kind="dependency",
                            symbol=dep.symbol_id,
                            file=dep.file,
                            span=span,
                            text=numbered_lines(dep_file.lines, span[0], span[1]),
                            producer=PRODUCER,
                            confidence=CONFIDENCE,
                            priority=10 + depth,
                            order=order,
                        )
                    )
                    order += 1
            frontier = next_frontier
            if not frontier:
                break

        # Callers BFS.
        frontier = [target_def]
        visited_callers = {target_def.symbol_id}
        for depth in range(caller_depth):
            next_frontier = []
            for origin in frontier:
                for caller in self._callers_of(origin):
                    if caller.symbol_id in visited_callers:
                        continue
                    visited_callers.add(caller.symbol_id)
                    next_frontier.append(caller)
                    if len(seen_evidence) > MAX_RELATED_EVIDENCE + MAX_CALLERS:
                        extraction.omitted.append(
                            {
                                "kind": "caller",
                                "symbol": caller.symbol_id,
                                "file": caller.file,
                                "reason": "adapter_limit",
                            }
                        )
                        continue
                    key = f"caller:{caller.symbol_id}"
                    extraction.relations.append(
                        RelationCandidate(
                            relation="called_by",
                            target=caller.symbol_id,
                            confidence=CONFIDENCE,
                            producer=PRODUCER,
                            evidence_key=key,
                        )
                    )
                    if key in seen_evidence:
                        continue
                    seen_evidence.add(key)
                    caller_file = self._files.get(caller.file)
                    if caller_file is None:
                        continue
                    span = clamp_span(caller.start, caller.end, total_lines=len(caller_file.lines))
                    extraction.evidence.append(
                        EvidenceCandidate(
                            key=key,
                            kind="caller",
                            symbol=caller.symbol_id,
                            file=caller.file,
                            span=span,
                            text=numbered_lines(caller_file.lines, span[0], span[1]),
                            producer=PRODUCER,
                            confidence=CONFIDENCE,
                            priority=20 + depth,
                            order=order,
                        )
                    )
                    order += 1
                    if len([e for e in extraction.evidence if e.kind == "caller"]) >= MAX_CALLERS:
                        break
            frontier = next_frontier
            if not frontier:
                break

        if not request.include_tests:
            return
        test_count = 0
        for test_def in self._defs:
            if test_def.kind not in ("function", "method"):
                continue
            if not self._is_test_file(test_def.file):
                continue
            test_data = self._files.get(test_def.file)
            if test_data is None:
                continue
            body = "\n".join(test_data.lines[test_def.start - 1 : test_def.end])
            if not word_present(body, target_def.name):
                continue
            key = f"test:{test_def.symbol_id}"
            span = clamp_span(test_def.start, test_def.end, total_lines=len(test_data.lines))
            extraction.tests.append(
                TestCandidate(
                    id=test_def.symbol_id,
                    relation="mentions",
                    evidence_key=key,
                    file=test_def.file,
                    lines=f"{span[0]}-{span[1]}",
                    confidence=CONFIDENCE,
                )
            )
            if key not in seen_evidence:
                seen_evidence.add(key)
                extraction.evidence.append(
                    EvidenceCandidate(
                        key=key,
                        kind="test",
                        symbol=test_def.symbol_id,
                        file=test_def.file,
                        span=span,
                        text=numbered_lines(test_data.lines, span[0], span[1]),
                        producer=PRODUCER,
                        confidence=CONFIDENCE,
                        priority=30,
                        order=order,
                    )
                )
                order += 1
            test_count += 1
            if test_count >= MAX_TESTS:
                break

    @staticmethod
    def _is_test_file(rel: str) -> bool:
        name = Path(rel).name.lower()
        parts = [part.lower() for part in Path(rel).parts]
        return (
            name.startswith("test_")
            or name.endswith("_test.py")
            or "tests" in parts
            or "test" in parts
        )
