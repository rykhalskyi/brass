"""Version constants for the Brass Context Capsule builder and adapters."""

from __future__ import annotations

BUILDER_NAME = "brass-capsule"
BUILDER_VERSION = "0.1.0"
SCHEMA_VERSION = 1

PYTHON_ADAPTER_NAME = "python-ast"
PYTHON_ADAPTER_VERSION = "0.1.0"
PASCAL_ADAPTER_NAME = "pas-tree-sitter"
PASCAL_ADAPTER_VERSION = "0.1.0"
TEXTUAL_ADAPTER_NAME = "textual-scan"
TEXTUAL_ADAPTER_VERSION = "0.1.0"

CONFIDENCE_LEVELS = ("textual", "syntactic", "semantic")
PRODUCER_VOCABULARY = ("ast", "tree_sitter", "lsp", "ctags", "ripgrep", "textual", "manual")
