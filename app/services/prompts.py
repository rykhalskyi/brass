"""Local prompt definitions and registry (Phase 5 / A2.2)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel

if TYPE_CHECKING:
    from ..agents.registry import AgentCard


class PromptDefinition(BaseModel):
    id: str
    body: str
    name: str = ""
    enabled: bool = True
    version: int = 1


class PromptRegistry:
    def __init__(
        self, prompts: list[PromptDefinition], *, include_disabled: bool = False
    ) -> None:
        selected = prompts if include_disabled else [p for p in prompts if p.enabled]
        self._prompts = {prompt.id: prompt for prompt in selected}

    @classmethod
    def from_definitions(
        cls, prompts: list[PromptDefinition], *, include_disabled: bool = False
    ) -> PromptRegistry:
        ids = [prompt.id for prompt in prompts]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate prompt ids")
        return cls(prompts, include_disabled=include_disabled)

    @classmethod
    def load_directory(cls, prompts_dir: Path) -> PromptRegistry:
        path = Path(prompts_dir)
        if not path.exists():
            return cls([])
        definitions = [
            PromptDefinition(id=file.stem, name=file.stem, body=file.read_text())
            for file in sorted(path.glob("*.md"))
        ]
        return cls.from_definitions(definitions)

    def get(self, prompt_id: str) -> PromptDefinition | None:
        return self._prompts.get(prompt_id)

    def all(self) -> list[PromptDefinition]:
        return list(self._prompts.values())

    def __len__(self) -> int:
        return len(self._prompts)

    def resolve(self, card: AgentCard) -> str | None:
        candidates = [card.id]
        if card.prompt.name and card.prompt.name not in candidates:
            candidates.append(card.prompt.name)
        for candidate in candidates:
            prompt = self._prompts.get(candidate)
            if prompt is not None and prompt.body:
                return prompt.body
        return None
