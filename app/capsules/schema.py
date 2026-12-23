"""Brass Context Capsule artifact schema (stdlib-only).

The schema is deliberately dataclass-based and dependency-free so the same
package can be copied into the sandbox image and imported from the host app.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .version import CONFIDENCE_LEVELS, PRODUCER_VOCABULARY, SCHEMA_VERSION


def _clean_dict(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _clean_dict(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_clean_dict(item) for item in value]
    return value


def _require_mapping(value: Any, context: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{context} must be an object")
    return value


def _check_mapping(
    data: dict[str, Any],
    context: str,
    *,
    required: set[str],
    allowed: set[str],
) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ValueError(f"{context} has unknown field(s): {', '.join(unknown)}")
    missing = sorted(required - set(data))
    if missing:
        raise ValueError(f"{context} is missing required field(s): {', '.join(missing)}")


def _require_str(
    data: dict[str, Any],
    key: str,
    context: str,
    *,
    nonempty: bool = False,
) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise ValueError(f"{context}.{key} must be a string")
    if nonempty and not value.strip():
        raise ValueError(f"{context}.{key} must not be empty")
    return value


def _optional_str(data: dict[str, Any], key: str, context: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{context}.{key} must be a string or null")
    return value


def _require_int(data: dict[str, Any], key: str, context: str) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{context}.{key} must be an integer")
    return value


def _require_bool(data: dict[str, Any], key: str, context: str) -> bool:
    value = data.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"{context}.{key} must be a boolean")
    return value


def _validate_confidence(value: str, context: str) -> str:
    if value not in CONFIDENCE_LEVELS:
        raise ValueError(
            f"{context} has invalid confidence {value!r}; expected one of "
            f"{', '.join(CONFIDENCE_LEVELS)}"
        )
    return value


def _validate_producer(value: str, context: str) -> str:
    if value not in PRODUCER_VOCABULARY:
        raise ValueError(
            f"{context} has invalid producer {value!r}; expected one of "
            f"{', '.join(PRODUCER_VOCABULARY)}"
        )
    return value


@dataclass(frozen=True)
class Span:
    start: int
    end: int

    def to_dict(self) -> dict[str, int]:
        return {"start": self.start, "end": self.end}

    @classmethod
    def from_dict(cls, data: Any) -> Span:
        data = _require_mapping(data, "span")
        _check_mapping(data, "span", required={"start", "end"}, allowed={"start", "end"})
        start = _require_int(data, "start", "span")
        end = _require_int(data, "end", "span")
        if start < 1 or end < 1:
            raise ValueError("span line numbers must be positive")
        if start > end:
            raise ValueError("span start must be <= end")
        return cls(start=start, end=end)


@dataclass(frozen=True)
class Provenance:
    repo_commit: str | None
    workflow_id: str | None
    node_id: str | None
    builder: str
    adapters: list[str] = field(default_factory=list)
    config_version: str | None = None
    parser_versions: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_commit": self.repo_commit,
            "workflow_id": self.workflow_id,
            "node_id": self.node_id,
            "builder": self.builder,
            "adapters": list(self.adapters),
            "config_version": self.config_version,
            "parser_versions": dict(self.parser_versions),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Provenance:
        data = _require_mapping(data, "provenance")
        _check_mapping(
            data,
            "provenance",
            required={"builder", "adapters"},
            allowed={
                "repo_commit",
                "workflow_id",
                "node_id",
                "builder",
                "adapters",
                "config_version",
                "parser_versions",
            },
        )
        builder = _require_str(data, "builder", "provenance", nonempty=True)
        adapters_value = data.get("adapters")
        if not isinstance(adapters_value, list) or not all(
            isinstance(item, str) and item.strip() for item in adapters_value
        ):
            raise ValueError("provenance.adapters must be a list of non-empty strings")
        parser_versions_value = data.get("parser_versions", {})
        if not isinstance(parser_versions_value, dict) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in parser_versions_value.items()
        ):
            raise ValueError("provenance.parser_versions must be a string map")
        return cls(
            repo_commit=_optional_str(data, "repo_commit", "provenance"),
            workflow_id=_optional_str(data, "workflow_id", "provenance"),
            node_id=_optional_str(data, "node_id", "provenance"),
            builder=builder,
            adapters=list(adapters_value),
            config_version=_optional_str(data, "config_version", "provenance"),
            parser_versions=dict(parser_versions_value),
        )


@dataclass(frozen=True)
class Task:
    kind: str
    question: str
    output_contract: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "question": self.question,
            "output_contract": self.output_contract,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Task:
        data = _require_mapping(data, "task")
        _check_mapping(
            data,
            "task",
            required={"kind", "question", "output_contract"},
            allowed={"kind", "question", "output_contract"},
        )
        return cls(
            kind=_require_str(data, "kind", "task", nonempty=True),
            question=_require_str(data, "question", "task"),
            output_contract=_require_str(data, "output_contract", "task", nonempty=True),
        )


@dataclass(frozen=True)
class Problem:
    text: str
    source: str = "user_request"

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "source": self.source}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Problem:
        data = _require_mapping(data, "problem")
        _check_mapping(data, "problem", required={"text"}, allowed={"text", "source"})
        return cls(
            text=_require_str(data, "text", "problem"),
            source=_require_str(data, "source", "problem") if "source" in data else "user_request",
        )


@dataclass(frozen=True)
class Target:
    id: str
    language: str
    kind: str
    file: str
    span: Span
    confidence: str = "syntactic"
    candidates: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "language": self.language,
            "kind": self.kind,
            "file": self.file,
            "span": self.span.to_dict(),
            "confidence": self.confidence,
        }
        if self.candidates:
            payload["candidates"] = list(self.candidates)
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Target:
        data = _require_mapping(data, "target")
        _check_mapping(
            data,
            "target",
            required={"id", "language", "kind", "file", "span"},
            allowed={"id", "language", "kind", "file", "span", "confidence", "candidates"},
        )
        candidates = data.get("candidates", [])
        if not isinstance(candidates, list) or not all(
            isinstance(item, dict) for item in candidates
        ):
            raise ValueError("target.candidates must be a list of objects")
        return cls(
            id=_require_str(data, "id", "target", nonempty=True),
            language=_require_str(data, "language", "target", nonempty=True),
            kind=_require_str(data, "kind", "target", nonempty=True),
            file=_require_str(data, "file", "target", nonempty=True),
            span=Span.from_dict(data["span"]),
            confidence=_validate_confidence(
                _require_str(data, "confidence", "target")
                if "confidence" in data
                else "syntactic",
                "target",
            ),
            candidates=list(candidates),
        )


@dataclass
class EvidenceItem:
    id: str
    kind: str
    symbol: str | None
    file: str
    lines: str
    text: str
    producer: str
    confidence: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "symbol": self.symbol,
            "file": self.file,
            "lines": self.lines,
            "text": self.text,
            "producer": self.producer,
            "confidence": self.confidence,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EvidenceItem:
        data = _require_mapping(data, "evidence item")
        _check_mapping(
            data,
            "evidence item",
            required={"id", "kind", "file", "lines", "text", "producer", "confidence"},
            allowed={
                "id",
                "kind",
                "symbol",
                "file",
                "lines",
                "text",
                "producer",
                "confidence",
            },
        )
        return cls(
            id=_require_str(data, "id", "evidence item", nonempty=True),
            kind=_require_str(data, "kind", "evidence item", nonempty=True),
            symbol=_optional_str(data, "symbol", "evidence item"),
            file=_require_str(data, "file", "evidence item", nonempty=True),
            lines=_require_str(data, "lines", "evidence item", nonempty=True),
            text=_require_str(data, "text", "evidence item"),
            producer=_validate_producer(
                _require_str(data, "producer", "evidence item"), "evidence item"
            ),
            confidence=_validate_confidence(
                _require_str(data, "confidence", "evidence item"), "evidence item"
            ),
        )


@dataclass
class Budget:
    max_tokens: int
    used_tokens: int
    truncated: bool = False
    omitted: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_tokens": self.max_tokens,
            "used_tokens": self.used_tokens,
            "truncated": self.truncated,
            "omitted": list(self.omitted),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Budget:
        data = _require_mapping(data, "budget")
        _check_mapping(
            data,
            "budget",
            required={"max_tokens", "used_tokens", "truncated", "omitted"},
            allowed={"max_tokens", "used_tokens", "truncated", "omitted"},
        )
        max_tokens = _require_int(data, "max_tokens", "budget")
        used_tokens = _require_int(data, "used_tokens", "budget")
        if max_tokens < 0 or used_tokens < 0:
            raise ValueError("budget token counts must be non-negative")
        omitted = data.get("omitted")
        if not isinstance(omitted, list) or not all(
            isinstance(item, dict) for item in omitted
        ):
            raise ValueError("budget.omitted must be a list of objects")
        return cls(
            max_tokens=max_tokens,
            used_tokens=used_tokens,
            truncated=_require_bool(data, "truncated", "budget"),
            omitted=list(omitted),
        )


@dataclass
class Capsule:
    capsule_id: str
    version: int
    provenance: Provenance
    task: Task
    problem: Problem
    target: Target
    evidence: list[EvidenceItem] = field(default_factory=list)
    scope: dict[str, Any] = field(default_factory=dict)
    relations: list[dict[str, Any]] = field(default_factory=list)
    tests: list[dict[str, Any]] = field(default_factory=list)
    contracts: list[str] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)
    budget: Budget = field(default_factory=lambda: Budget(0, 0))

    def to_dict(self) -> dict[str, Any]:
        return _clean_dict(
            {
                "capsule_id": self.capsule_id,
                "version": self.version,
                "provenance": self.provenance.to_dict(),
                "task": self.task.to_dict(),
                "problem": self.problem.to_dict(),
                "target": self.target.to_dict(),
                "evidence": [item.to_dict() for item in self.evidence],
                "scope": self.scope,
                "relations": list(self.relations),
                "tests": list(self.tests),
                "contracts": list(self.contracts),
                "constraints": list(self.constraints),
                "budget": self.budget.to_dict(),
            }
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Capsule:
        data = _require_mapping(data, "capsule")
        _check_mapping(
            data,
            "capsule",
            required={
                "capsule_id",
                "version",
                "provenance",
                "task",
                "problem",
                "target",
                "evidence",
                "scope",
                "relations",
                "tests",
                "contracts",
                "constraints",
                "budget",
            },
            allowed={
                "capsule_id",
                "version",
                "provenance",
                "task",
                "problem",
                "target",
                "evidence",
                "scope",
                "relations",
                "tests",
                "contracts",
                "constraints",
                "budget",
            },
        )
        capsule_id = _require_str(data, "capsule_id", "capsule", nonempty=True)
        version = _require_int(data, "version", "capsule")
        if version != SCHEMA_VERSION:
            raise ValueError(f"unsupported capsule schema version: {version}")
        evidence_data = data.get("evidence")
        if not isinstance(evidence_data, list):
            raise ValueError("capsule.evidence must be a list")
        evidence = [EvidenceItem.from_dict(item) for item in evidence_data]
        evidence_ids = [item.id for item in evidence]
        if len(set(evidence_ids)) != len(evidence_ids):
            raise ValueError("capsule.evidence ids must be unique")
        scope = data.get("scope")
        if not isinstance(scope, dict):
            raise ValueError("capsule.scope must be an object")
        relations = data.get("relations")
        if not isinstance(relations, list) or not all(
            isinstance(item, dict) for item in relations
        ):
            raise ValueError("capsule.relations must be a list of objects")
        for index, relation in enumerate(relations):
            context = f"relation[{index}]"
            _check_mapping(
                relation,
                context,
                required={"relation", "target", "confidence", "producer"},
                allowed={"relation", "target", "confidence", "producer", "evidence"},
            )
            _require_str(relation, "relation", context, nonempty=True)
            _require_str(relation, "target", context, nonempty=True)
            _validate_confidence(_require_str(relation, "confidence", context), context)
            _validate_producer(_require_str(relation, "producer", context), context)
            if "evidence" in relation:
                _require_str(relation, "evidence", context, nonempty=True)
        tests = data.get("tests")
        if not isinstance(tests, list) or not all(
            isinstance(item, dict) for item in tests
        ):
            raise ValueError("capsule.tests must be a list of objects")
        for index, test in enumerate(tests):
            context = f"test[{index}]"
            _check_mapping(
                test,
                context,
                required={"id", "relation"},
                allowed={"id", "relation", "evidence", "file", "lines", "confidence"},
            )
            _require_str(test, "id", context, nonempty=True)
            _require_str(test, "relation", context, nonempty=True)
            for key in ("evidence", "file", "lines"):
                if key in test:
                    _require_str(test, key, context)
            if "confidence" in test:
                _validate_confidence(_require_str(test, "confidence", context), context)
        contracts = data.get("contracts")
        if not isinstance(contracts, list) or not all(
            isinstance(item, str) for item in contracts
        ):
            raise ValueError("capsule.contracts must be a list of strings")
        constraints = data.get("constraints")
        if not isinstance(constraints, list) or not all(
            isinstance(item, str) for item in constraints
        ):
            raise ValueError("capsule.constraints must be a list of strings")
        return cls(
            capsule_id=capsule_id,
            version=version,
            provenance=Provenance.from_dict(data["provenance"]),
            task=Task.from_dict(data["task"]),
            problem=Problem.from_dict(data["problem"]),
            target=Target.from_dict(data["target"]),
            evidence=evidence,
            scope=dict(scope),
            relations=list(relations),
            tests=list(tests),
            contracts=[str(item) for item in contracts],
            constraints=[str(item) for item in constraints],
            budget=Budget.from_dict(data["budget"]),
        )


@dataclass
class CapsuleRef:
    """Compact artifact reference stored in workflow state/events."""

    capsule_id: str
    node_id: str | None
    path: str
    sha256: str
    version: int
    task_kind: str
    target_ids: list[str]
    max_tokens: int
    used_tokens: int
    truncated: bool
    builder: str
    adapters: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "capsule_id": self.capsule_id,
            "node_id": self.node_id,
            "path": self.path,
            "sha256": self.sha256,
            "version": self.version,
            "task_kind": self.task_kind,
            "target_ids": list(self.target_ids),
            "max_tokens": self.max_tokens,
            "used_tokens": self.used_tokens,
            "truncated": self.truncated,
            "builder": self.builder,
            "adapters": list(self.adapters),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CapsuleRef:
        data = _require_mapping(data, "capsule_ref")
        _check_mapping(
            data,
            "capsule_ref",
            required={
                "capsule_id",
                "path",
                "sha256",
                "version",
                "task_kind",
                "target_ids",
                "max_tokens",
                "used_tokens",
                "truncated",
                "builder",
                "adapters",
            },
            allowed={
                "capsule_id",
                "node_id",
                "path",
                "sha256",
                "version",
                "task_kind",
                "target_ids",
                "max_tokens",
                "used_tokens",
                "truncated",
                "builder",
                "adapters",
            },
        )
        sha256 = _require_str(data, "sha256", "capsule_ref", nonempty=True)
        if len(sha256) != 64 or any(char not in "0123456789abcdef" for char in sha256):
            raise ValueError("capsule_ref.sha256 must be a lowercase hex sha256 digest")
        target_ids = data.get("target_ids")
        if not isinstance(target_ids, list) or not all(
            isinstance(item, str) and item.strip() for item in target_ids
        ):
            raise ValueError("capsule_ref.target_ids must be a list of non-empty strings")
        adapters = data.get("adapters")
        if not isinstance(adapters, list) or not all(
            isinstance(item, str) and item.strip() for item in adapters
        ):
            raise ValueError("capsule_ref.adapters must be a list of non-empty strings")
        max_tokens = _require_int(data, "max_tokens", "capsule_ref")
        used_tokens = _require_int(data, "used_tokens", "capsule_ref")
        if max_tokens < 0 or used_tokens < 0:
            raise ValueError("capsule_ref token counts must be non-negative")
        return cls(
            capsule_id=_require_str(data, "capsule_id", "capsule_ref", nonempty=True),
            node_id=_optional_str(data, "node_id", "capsule_ref"),
            path=_require_str(data, "path", "capsule_ref", nonempty=True),
            sha256=sha256,
            version=_require_int(data, "version", "capsule_ref"),
            task_kind=_require_str(data, "task_kind", "capsule_ref", nonempty=True),
            target_ids=list(target_ids),
            max_tokens=max_tokens,
            used_tokens=used_tokens,
            truncated=_require_bool(data, "truncated", "capsule_ref"),
            builder=_require_str(data, "builder", "capsule_ref", nonempty=True),
            adapters=list(adapters),
        )
