"""Adapter registry and generic target/language dispatch metadata."""

from __future__ import annotations

from pathlib import Path

from .base import LanguageAdapter
from .pascal import PascalAdapter
from .python import PythonAdapter
from .textual import TextualAdapter


class AdapterRegistry:
    """Resolve adapter aliases, prefixes and file types from declarations."""

    def __init__(self, adapters: list[LanguageAdapter] | None = None) -> None:
        self.adapters = (
            list(adapters)
            if adapters is not None
            else [PythonAdapter(), PascalAdapter(), TextualAdapter()]
        )
        self._aliases: dict[str, LanguageAdapter] = {}
        for adapter in self.adapters:
            for alias in adapter.supported_aliases():
                self._aliases[alias] = adapter
        self.fallback = next((adapter for adapter in self.adapters if adapter.fallback), None)
        if self.fallback is None:
            raise ValueError("adapter registry requires a textual fallback adapter")
        self._prefixes: dict[str, LanguageAdapter] = {}
        for adapter in self.adapters:
            for prefix in adapter.prefixes:
                self._prefixes.setdefault(prefix.lower(), adapter)

    def all(self) -> list[LanguageAdapter]:
        return list(self.adapters)

    def syntactic_adapters(self) -> list[LanguageAdapter]:
        return [adapter for adapter in self.adapters if not adapter.fallback]

    def get_alias(self, name: str) -> LanguageAdapter | None:
        return self._aliases.get(name.strip().lower())

    def known_aliases(self) -> list[str]:
        return sorted(self._aliases)

    def adapter_for_prefix(self, prefix: str | None) -> LanguageAdapter | None:
        if prefix is None:
            return None
        return self._prefixes.get(prefix.strip().lower())

    def adapter_for_path(self, path: str | Path) -> LanguageAdapter | None:
        for adapter in self.syntactic_adapters():
            if adapter.detect_language(path) is not None:
                return adapter
        if self.fallback is not None and self.fallback.detect_language(path) is not None:
            return self.fallback
        return None

    def detect_language(self, path: str | Path) -> str:
        adapter = self.adapter_for_path(path)
        if adapter is not None:
            language = adapter.detect_language(path)
            if language:
                return language
        return "unknown"


__all__ = ["AdapterRegistry"]
