"""Free Pascal adapter backed by the pinned Tree-sitter Pascal grammar."""

from __future__ import annotations

import importlib.metadata
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..version import PASCAL_ADAPTER_NAME, PASCAL_ADAPTER_VERSION
from .base import (
    AdapterExtraction,
    AdapterUnavailable,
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
    read_source_bytes,
    resolve_repo_path,
    split_file_symbol,
    split_target_prefix,
    word_present,
)

PRODUCER = "tree_sitter"
CONFIDENCE = "syntactic"
MAX_DEPTH = 3
MAX_RELATED_EVIDENCE = 10
MAX_CALLERS = 10
MAX_TESTS = 8
_FPC_STACK_RE = re.compile(
    r"([A-Za-z0-9_./\\-]+\.(?:pas|pp|lpr|dpr))\((\d+)(?:,\d+)?\)", re.IGNORECASE
)
_FPC_FILE_LINE_RE = re.compile(
    r"([A-Za-z0-9_./\\-]+\.(?:pas|pp|lpr|dpr)):(\d+)", re.IGNORECASE
)
_FPC_LINE_OF_RE = re.compile(
    r"line\s+(\d+)\s+of\s+([A-Za-z0-9_./\\-]+\.(?:pas|pp|lpr|dpr))", re.IGNORECASE
)
_CALL_NAME_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*$")


def _load_tree_sitter() -> tuple[Any, Any]:
    try:
        import tree_sitter  # type: ignore[import-not-found]
        import tree_sitter_pascal  # type: ignore[import-not-found]
    except Exception as exc:  # pragma: no cover - exercised when dependency missing
        raise AdapterUnavailable(
            f"tree-sitter Pascal grammar unavailable: {exc}"
        ) from exc
    return tree_sitter, tree_sitter_pascal


@dataclass
class _PasDef:
    node: Any
    file: str
    path: Path
    qualname: str
    name: str
    kind: str
    start: int
    end: int
    owner: str | None = None
    has_body: bool = True

    @property
    def symbol_id(self) -> str:
        return f"pas:{self.file}#{self.qualname}"


@dataclass
class _PasFile:
    path: Path
    file: str
    lines: list[str]
    source: bytes
    tree: Any


class PascalAdapter(LanguageAdapter):
    name = PASCAL_ADAPTER_NAME
    version = PASCAL_ADAPTER_VERSION
    languages = ("pascal",)
    aliases = ("pascal", "pas", "pas-tree-sitter", "tree-sitter-pascal")
    prefixes = ("pas", "pascal")
    extensions = (".pas", ".pp", ".lpr", ".dpr")

    def __init__(self) -> None:
        self._cache_root: Path | None = None
        self._defs: list[_PasDef] = []
        self._files: dict[str, _PasFile] = {}
        self._availability: tuple[bool, str] | None = None

    def available(self) -> bool:
        if self._availability is None:
            try:
                _load_tree_sitter()
                self._availability = (True, "")
            except AdapterUnavailable as exc:
                self._availability = (False, str(exc))
        return self._availability[0]

    def availability_reason(self) -> str:
        if self._availability is None:
            self.available()
        return self._availability[1] if self._availability else ""

    def parser_versions(self) -> dict[str, str]:
        versions: dict[str, str] = {}
        for package in ("tree-sitter", "tree-sitter-pascal"):
            try:
                versions[package] = importlib.metadata.version(package)
            except importlib.metadata.PackageNotFoundError:
                continue
        return versions

    def _parser(self) -> Any:
        tree_sitter, tree_sitter_pascal = _load_tree_sitter()
        language = tree_sitter.Language(tree_sitter_pascal.language())
        return tree_sitter.Parser(language)

    # ------------------------------------------------------------------ index
    def _load(self, repo_root: Path) -> None:
        root = repo_root.resolve()
        if self._cache_root == root:
            return
        if not self.available():
            raise AdapterUnavailable(self.availability_reason())
        self._cache_root = root
        self._defs = []
        self._files = {}
        parser = self._parser()
        files = iter_repo_files(root, extensions=self.extensions)
        for path in files:
            source = read_source_bytes(path)
            if source is None:
                continue
            text = source.decode("utf-8", errors="replace")
            lines = text.splitlines()
            rel = normalize_rel_path(path.relative_to(root))
            tree = parser.parse(source)
            file_data = _PasFile(path=path, file=rel, lines=lines, source=source, tree=tree)
            self._files[rel] = file_data
            self._index_tree(tree.root_node, rel, path, lines)
        self._defs.sort(key=lambda item: (item.file, item.start, item.qualname, not item.has_body))
        # Prefer implementation/body definitions over interface declarations.
        deduped: dict[str, _PasDef] = {}
        for item in self._defs:
            existing = deduped.get(item.symbol_id)
            if existing is None or (item.has_body and not existing.has_body):
                deduped[item.symbol_id] = item
        self._defs = sorted(
            deduped.values(), key=lambda item: (item.file, item.start, item.qualname)
        )

    def _index_tree(
        self,
        root: Any,
        rel: str,
        path: Path,
        lines: list[str],
    ) -> None:
        seen_impl_names: set[str] = set()

        def visit(node: Any, parent_class: str | None = None) -> None:
            node_type = node.type
            if node_type == "defProc":
                header = node.child_by_field_name("header")
                if header is None:
                    for child in node.children:
                        if child.type in ("declProc", "declType"):
                            header = child
                            break
                if header is not None:
                    name_node = header.child_by_field_name("name")
                    if name_node is None:
                        for child in header.children:
                            if child.type in ("identifier", "genericDot"):
                                name_node = child
                                break
                    if name_node is not None:
                        raw_name = _node_text(name_node)
                        qualname = _normalize_qualname(raw_name)
                        if qualname:
                            parts = qualname.split(".")
                            name = parts[-1]
                            owner = parts[-2] if len(parts) > 1 else parent_class
                            kind = "method" if owner else "function"
                            if owner is None and _lower_text(header).strip().startswith(
                                "procedure"
                            ):
                                kind = "procedure"
                            start, end = _line_span(node)
                            self._defs.append(
                                _PasDef(
                                    node=node,
                                    file=rel,
                                    path=path,
                                    qualname=qualname,
                                    name=name,
                                    kind=kind,
                                    start=start,
                                    end=end,
                                    owner=owner,
                                    has_body=True,
                                )
                            )
                            seen_impl_names.add(qualname)
                for child in node.children:
                    visit(child, parent_class)
                return

            if node_type == "declType":
                class_name: str | None = None
                for child in node.children:
                    if child.type == "identifier":
                        class_name = _node_text(child).strip()
                        break
                has_class = any(child.type == "declClass" for child in node.children)
                if class_name and has_class:
                    start, end = _line_span(node)
                    self._defs.append(
                        _PasDef(
                            node=node,
                            file=rel,
                            path=path,
                            qualname=class_name,
                            name=class_name,
                            kind="class",
                            start=start,
                            end=end,
                            has_body=True,
                        )
                    )
                for child in node.children:
                    visit(child, class_name if has_class else parent_class)
                return

            if node_type == "declClass":
                owner = parent_class
                if owner is None:
                    # Look for parent declType identifier via traversal order fallback.
                    parent = node.parent
                    while parent is not None:
                        if parent.type == "declType":
                            for child in parent.children:
                                if child.type == "identifier":
                                    owner = _node_text(child).strip()
                                    break
                            break
                        parent = parent.parent
                for child in node.children:
                    if child.type == "declProc":
                        name_node = child.child_by_field_name("name")
                        if name_node is None:
                            for item in child.children:
                                if item.type in ("identifier", "genericDot"):
                                    name_node = item
                                    break
                        if name_node is not None:
                            raw_name = _node_text(name_node)
                            qualname = _normalize_qualname(raw_name)
                            if qualname:
                                parts = qualname.split(".")
                                name = parts[-1]
                                full_owner = parts[-2] if len(parts) > 1 else owner
                                full_qual = qualname if len(parts) > 1 else (
                                    f"{full_owner}.{name}" if full_owner else name
                                )
                                start, end = _line_span(child)
                                self._defs.append(
                                    _PasDef(
                                        node=child,
                                        file=rel,
                                        path=path,
                                        qualname=full_qual,
                                        name=name,
                                        kind="method" if full_owner else "function",
                                        start=start,
                                        end=end,
                                        owner=full_owner,
                                        has_body=False,
                                    )
                                )
                    else:
                        visit(child, owner)
                return

            if node_type == "declProc" and parent_class is None:
                # Interface/top-level declaration without body.
                name_node = node.child_by_field_name("name")
                if name_node is None:
                    for item in node.children:
                        if item.type in ("identifier", "genericDot"):
                            name_node = item
                            break
                if name_node is not None:
                    qualname = _normalize_qualname(_node_text(name_node))
                    if qualname and qualname not in seen_impl_names:
                        start, end = _line_span(node)
                        self._defs.append(
                            _PasDef(
                                node=node,
                                file=rel,
                                path=path,
                                qualname=qualname,
                                name=qualname.split(".")[-1],
                                kind="function",
                                start=start,
                                end=end,
                                has_body=False,
                            )
                        )
                return

            for child in node.children:
                visit(child, parent_class)

        visit(root)

    # -------------------------------------------------------------- resolving
    def resolve_target(self, request: TargetRequest) -> TargetMatch | None:
        if not self.available():
            raise AdapterUnavailable(self.availability_reason())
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
            if Path(rel).suffix.lower() not in self.extensions:
                return None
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
            lines = self._files[rel].lines if rel in self._files else read_lines(file_candidate)
            if lines is None:
                return None
            span = clamp_span(1, min(len(lines), 200), total_lines=len(lines))
            stem = Path(rel).stem
            return TargetMatch(
                language="pascal",
                kind="file",
                file=rel,
                span=span,
                symbol_id=f"pas:{rel}#{stem}",
                name=stem,
                qualified_name=stem,
                confidence=CONFIDENCE,
                score=100,
            )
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
        candidates: list[tuple[int, str, int]] = []
        for pattern in (_FPC_STACK_RE, _FPC_FILE_LINE_RE):
            for match in pattern.finditer(text):
                candidates.append(
                    (match.start(), match.group(1).replace("\\", "/"), int(match.group(2)))
                )
        for match in _FPC_LINE_OF_RE.finditer(text):
            candidates.append(
                (match.start(), match.group(2).replace("\\", "/"), int(match.group(1)))
            )
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1]))
        for _, file_raw, line in candidates:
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
                if item.file == rel and item.start <= line <= item.end and item.has_body
            ]
            if contained:
                chosen = sorted(
                    contained, key=lambda item: (item.end - item.start, item.start)
                )[0]
                return self._match_from_def(chosen, score=100)
            lines = self._files[rel].lines if rel in self._files else read_lines(path)
            if lines is None:
                continue
            span = clamp_span(line - 10, line + 10, total_lines=len(lines))
            stem = Path(rel).stem
            return TargetMatch(
                language="pascal",
                kind="file",
                file=rel,
                span=span,
                symbol_id=f"pas:{rel}#{stem}",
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
        scored: list[tuple[int, _PasDef]] = []
        for item in self._defs:
            if self._is_test_file(item.file):
                continue
            file_data = self._files.get(item.file)
            body = ""
            if file_data is not None:
                body = "\n".join(
                    file_data.lines[item.start - 1 : item.end]
                ).lower()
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
        item: _PasDef,
        *,
        score: int,
        candidates: list[dict] | None = None,
    ) -> TargetMatch:
        return TargetMatch(
            language="pascal",
            kind=item.kind,
            file=item.file,
            span=(item.start, item.end),
            symbol_id=item.symbol_id,
            name=item.name,
            qualified_name=item.qualname,
            confidence=CONFIDENCE,
            score=score,
            candidates=candidates or [],
            metadata={"owner": item.owner},
        )

    # -------------------------------------------------------------- extracting
    def extract(self, request: TargetRequest, match: TargetMatch) -> AdapterExtraction:
        self._load(request.repo_root)
        file_data = self._files.get(match.file)
        target_def = self._find_def(match)
        if file_data is None:
            return AdapterExtraction()
        extraction = AdapterExtraction()
        order = 0
        if request.include_source:
            extraction.evidence.append(
                EvidenceCandidate(
                    key="target",
                    kind="source",
                    symbol=match.symbol_id,
                    file=match.file,
                    span=match.span,
                    text=numbered_lines(file_data.lines, match.span[0], match.span[1]),
                    producer=PRODUCER,
                    confidence=CONFIDENCE,
                    priority=0,
                    order=order,
                )
            )
            order += 1
        if request.include_scope:
            extraction.scope = self._extract_scope(file_data, match, target_def)
        if request.include_contracts:
            extraction.contracts = self._extract_contracts(file_data, match, target_def)
        if target_def is not None and target_def.kind != "class":
            self._extract_relations(
                extraction,
                request,
                target_def,
                dep_depth=max(0, min(request.dependency_depth, MAX_DEPTH)),
                caller_depth=max(0, min(request.caller_depth, MAX_DEPTH)),
                order_start=order,
            )
        return extraction

    def _find_def(self, match: TargetMatch) -> _PasDef | None:
        for item in self._defs:
            if item.symbol_id == match.symbol_id:
                return item
        return None

    def _extract_scope(
        self,
        file_data: _PasFile,
        match: TargetMatch,
        target_def: _PasDef | None,
    ) -> dict:
        imports: list[str] = []
        module = Path(match.file).stem
        for node in _walk(file_data.tree.root_node):
            if node.type == "moduleName":
                parent = getattr(node, "parent", None)
                if parent is not None and parent.type == "unit":
                    module = _node_text(node).strip() or module
                    break
        for node in _walk(file_data.tree.root_node):
            if node.type == "declUses":
                for child in node.children:
                    if child.type == "moduleName":
                        name = _node_text(child).strip()
                        if name and name not in imports:
                            imports.append(name)
        fields: list[str] = []
        owner = target_def.owner if target_def else None
        if owner:
            for node in _walk(file_data.tree.root_node):
                if node.type == "declClass":
                    # Confirm this class belongs to owner via parent declType.
                    class_owner = None
                    parent = getattr(node, "parent", None)
                    if parent is not None and parent.type == "declType":
                        for child in parent.children:
                            if child.type == "identifier":
                                class_owner = _node_text(child).strip()
                                break
                    if class_owner == owner:
                        for child in _walk(node):
                            if child.type == "declField":
                                name_node = child.child_by_field_name("name")
                                if name_node is not None:
                                    fields.append(_node_text(name_node).strip())
                        break
        scope: dict = {
            "unit": module,
            "module": module,
            "imports": imports[:40],
            "fields": fields[:40],
        }
        if owner:
            scope["class"] = owner
        if target_def is not None and target_def.kind != "class":
            header = _proc_header(target_def.node)
            if header:
                scope["signature"] = _normalize_space(header)
        return scope

    def _extract_contracts(
        self,
        file_data: _PasFile,
        match: TargetMatch,
        target_def: _PasDef | None,
    ) -> list[str]:
        contracts: list[str] = []
        if target_def is not None and target_def.kind != "class":
            header = _proc_header(target_def.node)
            if header:
                contracts.append(f"signature: {_normalize_space(header)}")
        # Collect contiguous comments immediately preceding the target.
        comments: list[str] = []
        start = max(1, match.span[0])
        index = start - 2
        while index >= 0 and len(comments) < 4:
            line = file_data.lines[index].strip()
            if not line:
                break
            if line.startswith("//"):
                comments.append(line[2:].strip())
            elif line.startswith("(*") and line.endswith("*)"):
                comments.append(line[2:-2].strip())
            elif line.startswith("{") and line.endswith("}"):
                comments.append(line[1:-1].strip())
            else:
                break
            index -= 1
        if comments:
            contracts.extend(reversed(comments))
        return contracts[:8]

    def _call_names(self, node: Any) -> list[str]:
        names: list[str] = []
        seen: set[str] = set()
        for child in _walk(node):
            if child.type != "exprCall":
                continue
            entity = child.child_by_field_name("entity")
            if entity is None:
                for item in child.children:
                    if item.type in ("identifier", "exprDot", "exprCall"):
                        entity = item
                        break
            if entity is None:
                continue
            raw = _node_text(entity).strip()
            match = _CALL_NAME_RE.search(raw)
            if not match:
                continue
            name = match.group(1)
            if name.lower() in {"exit", "result", "length", "high", "low", "ord", "round"}:
                continue
            if name not in seen:
                seen.add(name)
                names.append(name)
        return names

    def _definition_for_call(self, name: str, origin: _PasDef) -> _PasDef | None:
        matches = [item for item in self._defs if item.name == name and item.kind != "class"]
        if not matches:
            return None
        same_file = [item for item in matches if item.file == origin.file]
        pool = same_file or matches
        return sorted(pool, key=lambda item: (item.file, item.start, item.qualname))[0]

    def _callers_of(self, target: _PasDef) -> list[_PasDef]:
        callers: list[_PasDef] = []
        for item in self._defs:
            if item.symbol_id == target.symbol_id or item.kind == "class":
                continue
            if not item.has_body or self._is_test_file(item.file):
                continue
            if target.name in self._call_names(item.node):
                callers.append(item)
        return sorted(callers, key=lambda item: (item.file, item.start))

    def _extract_relations(
        self,
        extraction: AdapterExtraction,
        request: TargetRequest,
        target_def: _PasDef,
        *,
        dep_depth: int,
        caller_depth: int,
        order_start: int,
    ) -> None:
        if not request.include_source:
            return
        order = order_start
        seen: set[str] = {"target"}

        frontier = [target_def]
        visited = {target_def.symbol_id}
        for depth in range(dep_depth):
            next_frontier: list[_PasDef] = []
            for origin in frontier:
                for call_name in self._call_names(_proc_body(origin.node)):
                    dep = self._definition_for_call(call_name, origin)
                    if dep is None or dep.symbol_id in visited:
                        continue
                    visited.add(dep.symbol_id)
                    next_frontier.append(dep)
                    if len(seen) > MAX_RELATED_EVIDENCE:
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
                    if key in seen:
                        continue
                    seen.add(key)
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
                    if len(seen) > MAX_RELATED_EVIDENCE + MAX_CALLERS:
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
                    if key in seen:
                        continue
                    seen.add(key)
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
        for item in self._defs:
            if item.kind == "class" or not item.has_body:
                continue
            if not self._is_test_file(item.file):
                continue
            body = _node_text(item.node)
            if not word_present(body, target_def.name):
                continue
            test_data = self._files.get(item.file)
            if test_data is None:
                continue
            key = f"test:{item.symbol_id}"
            span = clamp_span(item.start, item.end, total_lines=len(test_data.lines))
            extraction.tests.append(
                TestCandidate(
                    id=item.symbol_id,
                    relation="mentions",
                    evidence_key=key,
                    file=item.file,
                    lines=f"{span[0]}-{span[1]}",
                    confidence=CONFIDENCE,
                )
            )
            if key not in seen:
                seen.add(key)
                extraction.evidence.append(
                    EvidenceCandidate(
                        key=key,
                        kind="test",
                        symbol=item.symbol_id,
                        file=item.file,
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
        return "test" in name or "tests" in parts


def _node_text(node: Any) -> str:
    raw = getattr(node, "text", b"")
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _normalize_qualname(value: str) -> str:
    cleaned = _normalize_space(value).rstrip(";")
    cleaned = re.sub(r"\s*\.\s*", ".", cleaned)
    return cleaned.strip()


def _line_span(node: Any) -> tuple[int, int]:
    start = int(node.start_point.row) + 1
    end_row = int(node.end_point.row)
    if int(node.end_point.column) == 0 and end_row > int(node.start_point.row):
        end_row -= 1
    end = max(start, end_row + 1)
    return start, min(end, start + 220 - 1)


def _walk(node: Any, depth: int = 0):
    if depth > 80:
        return
    yield node
    for child in getattr(node, "children", []) or []:
        yield from _walk(child, depth + 1)


def _proc_body(node: Any) -> Any:
    body = node.child_by_field_name("body")
    if body is not None:
        return body
    for child in _walk(node):
        if child.type == "block":
            return child
    return node


def _proc_header(node: Any) -> str:
    header = node.child_by_field_name("header")
    if header is not None:
        return _node_text(header).strip()
    for child in node.children:
        if child.type == "declProc":
            return _node_text(child).strip()
    return ""


def _lower_text(node: Any) -> str:
    return _node_text(node).lower()
