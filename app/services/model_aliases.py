"""Model alias registry (Phase 5 / A2.2)."""

from __future__ import annotations

from pydantic import BaseModel


class ModelAlias(BaseModel):
    id: str
    provider: str = "litellm"
    description: str = ""
    enabled: bool = True
    context_tokens: int | None = None
    max_output_tokens: int | None = None


class ModelAliasRegistry:
    def __init__(
        self, aliases: list[ModelAlias], *, include_disabled: bool = False
    ) -> None:
        selected = aliases if include_disabled else [a for a in aliases if a.enabled]
        self._aliases = {alias.id: alias for alias in selected}

    @classmethod
    def from_aliases(
        cls, aliases: list[ModelAlias], *, include_disabled: bool = False
    ) -> ModelAliasRegistry:
        ids = [alias.id for alias in aliases]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate model alias ids")
        return cls(aliases, include_disabled=include_disabled)

    def get(self, alias_id: str) -> ModelAlias | None:
        return self._aliases.get(alias_id)

    def all(self) -> list[ModelAlias]:
        return list(self._aliases.values())

    def __len__(self) -> int:
        return len(self._aliases)
