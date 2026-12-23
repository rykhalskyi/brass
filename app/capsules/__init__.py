"""Brass Context Capsule schema, deterministic builder and language adapters."""

from __future__ import annotations

from .adapters.base import (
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
from .adapters.pascal import PascalAdapter
from .adapters.python import PythonAdapter
from .adapters.textual import TextualAdapter
from .artifacts import (
    ArtifactAccessor,
    FilesystemArtifactAccessor,
    default_artifact_path,
    parse_capsule,
    read_artifact,
    write_artifact,
)
from .builder import BuildRequest, CapsuleBuildError, build_and_write, build_capsule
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
from .version import (
    BUILDER_NAME,
    BUILDER_VERSION,
    SCHEMA_VERSION,
)

__all__ = [
    "AdapterError",
    "AdapterExtraction",
    "AdapterUnavailable",
    "ArtifactAccessor",
    "Budget",
    "BuildRequest",
    "BUILDER_NAME",
    "BUILDER_VERSION",
    "Capsule",
    "CapsuleBuildError",
    "CapsuleRef",
    "EvidenceCandidate",
    "EvidenceItem",
    "FilesystemArtifactAccessor",
    "LanguageAdapter",
    "PascalAdapter",
    "Problem",
    "Provenance",
    "PythonAdapter",
    "RelationCandidate",
    "SCHEMA_VERSION",
    "Span",
    "Target",
    "TargetMatch",
    "TargetRequest",
    "Task",
    "TestCandidate",
    "TextualAdapter",
    "build_and_write",
    "build_capsule",
    "default_artifact_path",
    "parse_capsule",
    "read_artifact",
    "write_artifact",
]
