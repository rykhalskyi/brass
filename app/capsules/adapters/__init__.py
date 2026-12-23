"""Language adapters for the Brass Context Capsule builder."""

from __future__ import annotations

from .base import (
    AdapterError,
    AdapterExtraction,
    AdapterUnavailable,
    EvidenceCandidate,
    LanguageAdapter,
    RelationCandidate,
    TargetMatch,
    TargetRequest,
    TestCandidate,
)
from .registry import AdapterRegistry

__all__ = [
    "AdapterError",
    "AdapterExtraction",
    "AdapterRegistry",
    "AdapterUnavailable",
    "EvidenceCandidate",
    "LanguageAdapter",
    "RelationCandidate",
    "TargetMatch",
    "TargetRequest",
    "TestCandidate",
]
