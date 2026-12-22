"""Registry label validation, selector matching and label mutations."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

_MAX_LABELS = 64
_KEY_SEGMENT_RE = re.compile(r"^[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?$")
_KEY_PREFIX_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$")
_VALUE_RE = re.compile(r"^[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?$")


def _valid_label_key(key: Any) -> bool:
    if not isinstance(key, str) or not key or len(key) > 128:
        return False
    if key.count("/") > 1:
        return False
    if "/" in key:
        prefix, name = key.split("/", 1)
        if len(prefix) > 64 or not _KEY_PREFIX_RE.fullmatch(prefix):
            return False
    else:
        name = key
    return len(name) <= 63 and _KEY_SEGMENT_RE.fullmatch(name) is not None


def _valid_label_value(value: Any) -> bool:
    if not isinstance(value, str) or len(value) > 63:
        return False
    if value == "":
        return True
    return _VALUE_RE.fullmatch(value) is not None


def validate_labels(value: Any) -> dict[str, str]:
    """Validate and normalize a label map (string keys/values only)."""
    if not isinstance(value, dict):
        raise ValueError("labels must be a mapping of string keys to string values")
    if len(value) > _MAX_LABELS:
        raise ValueError(f"labels must contain at most {_MAX_LABELS} entries")
    normalized: dict[str, str] = {}
    for raw_key, raw_value in value.items():
        if not _valid_label_key(raw_key):
            raise ValueError("invalid label key")
        if not _valid_label_value(raw_value):
            raise ValueError("invalid label value")
        normalized[str(raw_key)] = str(raw_value)
    return normalized


def validate_label_key(key: Any) -> str:
    if not _valid_label_key(key):
        raise ValueError("invalid label key")
    return str(key)


def validate_label_value(value: Any) -> str:
    if not _valid_label_value(value):
        raise ValueError("invalid label value")
    return str(value)


@dataclass(frozen=True)
class LabelRequirement:
    key: str
    operator: str = "="
    value: str = ""


def parse_label_selector(terms: Sequence[str] | None) -> list[LabelRequirement]:
    """Parse simple label selector terms.

    Supported forms: ``key=value``, ``key!=value`` and bare ``key`` (exists).
    Repeated terms are ANDed.
    """
    if terms is None:
        return []
    if isinstance(terms, str):
        terms = [terms]
    requirements: list[LabelRequirement] = []
    for raw in terms:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("label selector term must be a non-empty string")
        term = raw.strip()
        if "!=" in term:
            key, value = term.split("!=", 1)
            requirements.append(
                LabelRequirement(
                    validate_label_key(key),
                    "!=",
                    validate_label_value(value),
                )
            )
        elif "=" in term:
            key, value = term.split("=", 1)
            requirements.append(
                LabelRequirement(
                    validate_label_key(key),
                    "=",
                    validate_label_value(value),
                )
            )
        else:
            requirements.append(LabelRequirement(validate_label_key(term), "exists", ""))
    return requirements


def selector_matches(
    labels: dict[str, str] | None,
    requirements: Sequence[LabelRequirement],
) -> bool:
    current = labels or {}
    for req in requirements:
        if req.operator == "exists":
            if req.key not in current:
                return False
        elif req.operator == "=":
            if current.get(req.key) != req.value:
                return False
        elif req.operator == "!=":
            if req.key in current and current.get(req.key) == req.value:
                return False
        else:
            return False
    return True


def apply_label_mutation(
    current: dict[str, str] | None,
    *,
    set_labels: dict[str, Any] | None = None,
    remove_labels: Sequence[str] | None = None,
) -> dict[str, str]:
    labels = dict(current or {})
    if set_labels is not None:
        if not isinstance(set_labels, dict):
            raise ValueError("labels.set must be a mapping")
        validated_sets = validate_labels(set_labels)
        labels.update(validated_sets)
    for raw_key in remove_labels or []:
        key = validate_label_key(raw_key)
        labels.pop(key, None)
    return validate_labels(labels)


def format_labels(labels: dict[str, str] | None) -> str:
    if not labels:
        return ""
    return ",".join(f"{key}={value}" for key, value in sorted(labels.items()))
