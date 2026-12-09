"""Skill registry (Phase 2, D-26).

YAML metadata in ``config/registries/skills.yaml`` plus a markdown body per skill.
MVP skills are instruction-only (no code / tool-composition); agents reference
them by id via ``resources.skills``. The body is loaded once at registry build.
"""

from pathlib import Path

import yaml
from pydantic import BaseModel


class Skill(BaseModel):
    id: str
    name: str
    description: str = ""
    enabled: bool = True
    version: int = 1
    file: str
    body: str = ""


class SkillRegistry:
    """Enabled skills, keyed by logical id (`skills:` map in YAML)."""

    def __init__(self, skills: list[Skill]) -> None:
        self._skills = {skill.id: skill for skill in skills}

    @classmethod
    def load(cls, path: Path, base_dir: Path) -> "SkillRegistry":
        path = Path(path)
        if not path.exists():
            return cls([])
        data = yaml.safe_load(path.read_text()) or {}
        raw = data.get("skills") or {}
        if not isinstance(raw, dict):
            raise ValueError(f"{path}: 'skills' must be a mapping of id -> configuration")

        skills: list[Skill] = []
        for skill_id, fields in raw.items():
            if not isinstance(fields, dict):
                raise ValueError(f"{path}: skill {skill_id!r} must be a mapping")
            skill = Skill(id=str(skill_id), **fields)
            body_path = Path(base_dir) / skill.file
            if not body_path.is_file():
                raise ValueError(
                    f"{path}: skill {skill_id!r} references missing file {skill.file!r}"
                )
            skill.body = body_path.read_text()
            skills.append(skill)

        enabled = [skill for skill in skills if skill.enabled]
        return cls(enabled)

    def get(self, skill_id: str) -> Skill | None:
        return self._skills.get(skill_id)

    def all(self) -> list[Skill]:
        return list(self._skills.values())

    def __len__(self) -> int:
        return len(self._skills)
