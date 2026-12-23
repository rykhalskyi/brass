"""Deterministic Brass Context Capsule builder."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .adapters.base import (
    AdapterError,
    AdapterExtraction,
    EvidenceCandidate,
    LanguageAdapter,
    TargetMatch,
    TargetRequest,
    language_from_suffix,
    numbered_lines,
    read_lines,
    resolve_repo_path,
    split_file_symbol,
    split_target_prefix,
)
from .adapters.pascal import PascalAdapter
from .adapters.python import PythonAdapter
from .adapters.textual import TextualAdapter
from .artifacts import compute_capsule_id, write_artifact
from .redaction import redact_text
from .schema import (
    Budget,
    Capsule,
    CapsuleRef,
    EvidenceItem,
    Problem,
    Provenance,
    Span,
    Target,
    Task,
)
from .version import BUILDER_NAME, BUILDER_VERSION, SCHEMA_VERSION

MAX_PROBLEM_CHARS = 2000
MAX_QUESTION_CHARS = 1000

_TRACE_EXT_RE = re.compile(
    r"[A-Za-z0-9_./\\-]+\.(pyi?|pas|pp|lpr|dpr|cs|go|rs|tsx?|jsx?|mjs|vue|php|dart|kts?|sh|bash|html?|css|scss)\b",
    re.IGNORECASE,
)

ADAPTER_ALIASES = {
    "python": "python",
    "python-ast": "python",
    "py": "python",
    "pascal": "pascal",
    "pas": "pascal",
    "pas-tree-sitter": "pascal",
    "tree-sitter-pascal": "pascal",
    "textual": "textual",
    "text": "textual",
    "textual-scan": "textual",
    "fallback": "textual",
}


class CapsuleBuildError(RuntimeError):
    pass


@dataclass
class BuildRequest:
    repo_root: Path
    task_kind: str = "investigate_bug"
    question: str = ""
    problem_text: str = ""
    problem_source: str = "user_request"
    hints: str = ""
    output_contract: str = "root_cause_v1"
    target_mode: str = "auto"
    explicit_target: str | None = None
    adapters: str = "auto"
    include_source: bool = True
    include_scope: bool = True
    dependency_depth: int = 1
    caller_depth: int = 1
    include_tests: bool = True
    include_contracts: bool = True
    max_tokens: int = 1200
    reserve_output_tokens: int = 0
    constraints: list[str] = field(default_factory=list)
    workflow_id: str | None = None
    node_id: str | None = None
    config_version: str | None = None
    repo_commit: str | None = None


def _default_adapters() -> dict[str, LanguageAdapter]:
    return {
        "python": PythonAdapter(),
        "pascal": PascalAdapter(),
        "textual": TextualAdapter(),
    }


def _parse_adapters(raw: str, adapters: dict[str, LanguageAdapter]) -> list[LanguageAdapter] | None:
    value = (raw or "auto").strip().lower()
    if value in ("", "auto"):
        return None
    names = [part.strip() for part in value.split(",") if part.strip()]
    if not names:
        raise CapsuleBuildError("adapters list is empty; use 'auto' or explicit adapter names")
    selected: list[LanguageAdapter] = []
    seen: set[str] = set()
    for name in names:
        key = ADAPTER_ALIASES.get(name)
        if key is None:
            known = ", ".join(sorted(set(ADAPTER_ALIASES))) + ", auto"
            raise CapsuleBuildError(f"unknown adapter {name!r} (known: {known})")
        if key in seen:
            continue
        seen.add(key)
        selected.append(adapters[key])
    return selected


def _git_commit(repo_root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    # Deterministic, dependency-free approximation (~4 chars/token).
    return max(1, (len(text) + 3) // 4)


def _truncate_text(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[:limit] + "\n...[truncated]"


def _redact_any(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {key: _redact_any(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_any(item) for item in value]
    return value


def _preferred_adapter_keys(request: TargetRequest) -> set[str] | None:
    if request.explicit_target:
        prefix, value = split_target_prefix(request.explicit_target)
        if prefix in ("py", "python"):
            return {"python"}
        if prefix in ("pas", "pascal"):
            return {"pascal"}
        if prefix in ("text", "generic"):
            return {"textual"}
        if prefix is not None:
            return {"textual"}
        file_part, _ = split_file_symbol(value)
        language = language_from_suffix(file_part)
        if language == "python":
            return {"python"}
        if language == "pascal":
            return {"pascal"}
        if language != "unknown":
            return {"textual"}
    if request.target_mode == "stack_trace":
        keys: set[str] = set()
        for match in _TRACE_EXT_RE.finditer(request.hints_text):
            language = language_from_suffix(match.group(0))
            if language == "python":
                keys.add("python")
            elif language == "pascal":
                keys.add("pascal")
            elif language != "unknown":
                keys.add("textual")
        if keys:
            return keys
    return None


def _match_score(match: TargetMatch, request: TargetRequest) -> int:
    score = match.score
    hints = request.hints_text.lower()
    if not hints:
        return score
    file_lower = match.file.lower()
    if file_lower and file_lower in hints:
        score += 5
    elif Path(match.file).name.lower() in hints:
        score += 3
    if match.language and match.language.lower() in hints:
        score += 1
    return score


def _resolve_match(
    adapters: list[LanguageAdapter] | None,
    all_adapters: dict[str, LanguageAdapter],
    request: TargetRequest,
) -> tuple[LanguageAdapter, TargetMatch]:
    preferred = _preferred_adapter_keys(request) if adapters is None else None
    if adapters is None:
        syntactic: list[tuple[str, LanguageAdapter]] = [
            ("python", all_adapters["python"]),
            ("pascal", all_adapters["pascal"]),
        ]
        if preferred is not None:
            syntactic = [(key, adapter) for key, adapter in syntactic if key in preferred]
        candidates: list[tuple[int, int, LanguageAdapter, TargetMatch]] = []
        any_preferred_available = False
        for index, (_key, adapter) in enumerate(syntactic):
            if not adapter.available():
                continue
            any_preferred_available = True
            try:
                match = adapter.resolve_target(request)
            except AdapterError:
                match = None
            if match is not None:
                candidates.append((_match_score(match, request), -index, adapter, match))
        if candidates:
            candidates.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
            _, _, adapter, match = candidates[0]
            return adapter, match
        if (
            preferred is not None
            and "textual" not in preferred
            and any_preferred_available
        ):
            raise CapsuleBuildError(
                "could not resolve a target using the language implied by the target/trace"
            )
        textual = all_adapters["textual"]
        match = textual.resolve_target(request)
        if match is not None:
            return textual, match
        raise CapsuleBuildError(
            "could not resolve a target from the repository and task hints"
        )

    available: list[LanguageAdapter] = []
    for adapter in adapters:
        if not adapter.available():
            raise CapsuleBuildError(
                f"requested adapter {adapter.id!r} is unavailable"
                + (f": {adapter.availability_reason()}" if adapter.availability_reason() else "")
            )
        available.append(adapter)
    results: list[tuple[int, int, LanguageAdapter, TargetMatch]] = []
    for index, adapter in enumerate(available):
        try:
            match = adapter.resolve_target(request)
        except AdapterError as exc:
            raise CapsuleBuildError(f"adapter {adapter.id!r} failed: {exc}") from exc
        if match is not None:
            results.append((_match_score(match, request), -index, adapter, match))
    if not results:
        names = ", ".join(adapter.id for adapter in available)
        raise CapsuleBuildError(f"no adapter ({names}) could resolve a target")
    results.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    _, _, adapter, match = results[0]
    return adapter, match


def _target_evidence_candidate(
    match: TargetMatch,
    request: BuildRequest,
    producer: str,
    confidence: str,
) -> EvidenceCandidate:
    repo_root = request.repo_root.resolve()
    path = resolve_repo_path(repo_root, match.file)
    if path is None:
        text = ""
    else:
        lines = read_lines(path)
        text = numbered_lines(lines or [], match.span[0], match.span[1])
    return EvidenceCandidate(
        key="target",
        kind="source",
        symbol=match.symbol_id,
        file=match.file,
        span=match.span,
        text=text,
        producer=producer,
        confidence=confidence,
        priority=0,
        order=0,
    )


@dataclass
class _BudgetItem:
    kind: str  # evidence | contract | constraint
    priority: int
    order: int
    tokens: int
    text: str = ""
    candidate: EvidenceCandidate | None = None


def build_capsule(request: BuildRequest) -> Capsule:
    repo_root = Path(request.repo_root).resolve()
    if not repo_root.is_dir():
        raise CapsuleBuildError(f"repository not found: {repo_root}")
    if request.max_tokens <= 0:
        raise CapsuleBuildError("max_tokens must be positive")
    if request.dependency_depth < 0 or request.dependency_depth > 3:
        raise CapsuleBuildError("dependency_depth must be between 0 and 3")
    if request.caller_depth < 0 or request.caller_depth > 3:
        raise CapsuleBuildError("caller_depth must be between 0 and 3")

    all_adapters = _default_adapters()
    selected_adapters = _parse_adapters(request.adapters, all_adapters)
    target_request = TargetRequest(
        repo_root=repo_root,
        explicit_target=request.explicit_target,
        target_mode=request.target_mode,
        hints=request.hints,
        question=request.question,
        problem=request.problem_text,
        include_source=request.include_source,
        include_scope=request.include_scope,
        dependency_depth=request.dependency_depth,
        caller_depth=request.caller_depth,
        include_tests=request.include_tests,
        include_contracts=request.include_contracts,
    )
    adapter, match = _resolve_match(selected_adapters, all_adapters, target_request)
    extraction: AdapterExtraction = adapter.extract(target_request, match)

    evidence_candidates: list[EvidenceCandidate] = list(extraction.evidence)
    if request.include_source and not any(item.key == "target" for item in evidence_candidates):
        evidence_candidates.insert(
            0,
            _target_evidence_candidate(match, request, "textual", "textual"),
        )
    if request.include_source:
        for candidate in evidence_candidates:
            if candidate.key == "target":
                candidate.order = -1
                candidate.priority = -1
            if candidate.text:
                candidate.text = redact_text(candidate.text)
    else:
        evidence_candidates = []

    scope = _redact_any(extraction.scope) if request.include_scope else {}
    contracts = (
        [redact_text(contract) for contract in extraction.contracts]
        if request.include_contracts
        else []
    )
    constraints = [redact_text(constraint) for constraint in request.constraints]
    problem_text = redact_text(_truncate_text(request.problem_text, MAX_PROBLEM_CHARS))
    question = redact_text(_truncate_text(request.question, MAX_QUESTION_CHARS))
    if not question:
        question = problem_text or f"Investigate {match.qualified_name}"

    # Budget items: target source is never dropped; contracts/constraints are
    # higher priority than dependencies, callers and tests.
    items: list[_BudgetItem] = []
    for order, candidate in enumerate(evidence_candidates):
        items.append(
            _BudgetItem(
                kind="evidence",
                priority=candidate.priority if candidate.key != "target" else -100,
                order=order,
                tokens=_estimate_tokens(candidate.text),
                text=candidate.text,
                candidate=candidate,
            )
        )
    for order, text in enumerate(contracts):
        items.append(
            _BudgetItem(
                kind="contract",
                priority=5,
                order=10_000 + order,
                tokens=_estimate_tokens(text),
                text=text,
            )
        )
    for order, text in enumerate(constraints):
        items.append(
            _BudgetItem(
                kind="constraint",
                priority=5,
                order=20_000 + order,
                tokens=_estimate_tokens(text),
                text=text,
            )
        )
    items.sort(key=lambda item: (item.priority, item.order))

    baseline = _estimate_tokens(problem_text)
    if question != problem_text:
        baseline += _estimate_tokens(question)
    used = baseline
    omitted: list[dict[str, Any]] = list(extraction.omitted)
    selected_evidence: list[EvidenceCandidate] = []
    selected_contracts: list[str] = []
    selected_constraints: list[str] = []

    for budget_item in items:
        cand = budget_item.candidate
        is_target = cand is not None and cand.key == "target"
        if not is_target and used + budget_item.tokens > request.max_tokens:
            if cand is not None:
                omitted.append(
                    {
                        "kind": cand.kind,
                        "symbol": cand.symbol,
                        "file": cand.file,
                        "reason": "token_budget",
                    }
                )
            else:
                omitted.append({"kind": budget_item.kind, "reason": "token_budget"})
            continue
        used += budget_item.tokens
        if budget_item.kind == "evidence" and cand is not None:
            selected_evidence.append(cand)
        elif budget_item.kind == "contract":
            selected_contracts.append(budget_item.text)
        elif budget_item.kind == "constraint":
            selected_constraints.append(budget_item.text)

    evidence_items: list[EvidenceItem] = []
    evidence_ids: dict[str, str] = {}
    for index, candidate in enumerate(selected_evidence, start=1):
        evidence_id = f"E{index}"
        evidence_ids[candidate.key] = evidence_id
        evidence_items.append(
            EvidenceItem(
                id=evidence_id,
                kind=candidate.kind,
                symbol=candidate.symbol,
                file=candidate.file,
                lines=f"{candidate.span[0]}-{candidate.span[1]}",
                text=candidate.text,
                producer=candidate.producer,
                confidence=candidate.confidence,
            )
        )

    relations: list[dict[str, Any]] = []
    for relation in extraction.relations:
        if relation.evidence_key and relation.evidence_key not in evidence_ids:
            continue
        relation_entry: dict[str, Any] = {
            "relation": relation.relation,
            "target": relation.target,
            "confidence": relation.confidence,
            "producer": relation.producer,
        }
        if relation.evidence_key and relation.evidence_key in evidence_ids:
            relation_entry["evidence"] = evidence_ids[relation.evidence_key]
        relations.append(relation_entry)

    tests: list[dict[str, Any]] = []
    for test in extraction.tests:
        if test.evidence_key and test.evidence_key not in evidence_ids:
            continue
        test_entry: dict[str, Any] = {"id": test.id, "relation": test.relation}
        if test.evidence_key and test.evidence_key in evidence_ids:
            test_entry["evidence"] = evidence_ids[test.evidence_key]
        if test.file:
            test_entry["file"] = test.file
        if test.lines:
            test_entry["lines"] = test.lines
        tests.append(test_entry)

    target_candidate = next(
        (item for item in selected_evidence if item.key == "target"),
        None,
    )
    target_confidence = target_candidate.confidence if target_candidate else match.confidence
    target = Target(
        id=match.symbol_id,
        language=match.language,
        kind=match.kind,
        file=match.file,
        span=Span(start=match.span[0], end=match.span[1]),
        confidence=target_confidence,
        candidates=list(match.candidates),
    )
    provenance = Provenance(
        repo_commit=request.repo_commit or _git_commit(repo_root),
        workflow_id=request.workflow_id,
        node_id=request.node_id,
        builder=f"{BUILDER_NAME}/{BUILDER_VERSION}",
        adapters=[adapter.id],
        config_version=request.config_version,
        parser_versions=adapter.parser_versions(),
    )
    budget = Budget(
        max_tokens=request.max_tokens,
        used_tokens=used,
        truncated=bool(omitted) or used > request.max_tokens,
        omitted=omitted,
    )
    capsule = Capsule(
        capsule_id="",
        version=SCHEMA_VERSION,
        provenance=provenance,
        task=Task(
            kind=request.task_kind,
            question=question,
            output_contract=request.output_contract,
        ),
        problem=Problem(text=problem_text, source=request.problem_source),
        target=target,
        evidence=evidence_items,
        scope=scope,
        relations=relations,
        tests=tests,
        contracts=selected_contracts,
        constraints=selected_constraints,
        budget=budget,
    )
    capsule.capsule_id = compute_capsule_id(capsule)
    return capsule


def build_and_write(
    request: BuildRequest,
    path: str | Path | None = None,
) -> tuple[Capsule, CapsuleRef]:
    capsule = build_capsule(request)
    ref = write_artifact(capsule, path)
    return capsule, ref


def ref_json(ref: CapsuleRef) -> str:
    return json.dumps(ref.to_dict(), sort_keys=True, separators=(",", ":"))
