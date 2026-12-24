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
from .adapters.registry import AdapterRegistry
from .adapters.textual import TextualAdapter
from .artifacts import (
    ArtifactAccessor,
    FilesystemArtifactAccessor,
    SandboxArtifactAccessor,
    default_artifact_path,
    parse_capsule,
    parse_capsule_ref,
    read_artifact,
    write_artifact,
)
from .builder import BuildRequest, CapsuleBuildError, build_and_write, build_capsule
from .renderer import RENDERER_VERSION, render_capsule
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
from .validation import (
    CapsuleOutputError,
    CapsuleOutputValidation,
    validate_capsule_output,
    validate_capsule_output_with_meta,
)
from .version import (
    BUILDER_NAME,
    BUILDER_VERSION,
    SCHEMA_VERSION,
)

__all__ = [
    "AdapterError",
    "AdapterExtraction",
    "AdapterRegistry",
    "AdapterUnavailable",
    "ArtifactAccessor",
    "Budget",
    "BuildRequest",
    "BUILDER_NAME",
    "BUILDER_VERSION",
    "Capsule",
    "CapsuleBuildError",
    "CapsuleOutputError",
    "CapsuleOutputValidation",
    "CapsuleRef",
    "EvidenceCandidate",
    "EvidenceItem",
    "FilesystemArtifactAccessor",
    "LanguageAdapter",
    "PascalAdapter",
    "Problem",
    "Provenance",
    "PythonAdapter",
    "RENDERER_VERSION",
    "RelationCandidate",
    "SandboxArtifactAccessor",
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
    "parse_capsule_ref",
    "read_artifact",
    "render_capsule",
    "validate_capsule_output",
    "validate_capsule_output_with_meta",
    "write_artifact",
]
