"""Skill registry (Phase 2, D-26).

YAML metadata in ``config/registries/skills.yaml`` plus a markdown body per skill.
MVP skills are instruction-only (no code / tool-composition); agents reference
them by id via ``resources.skills``. The body is loaded once at registry build.
"""

from pathlib import Path

from pydantic import BaseModel

from ._loader import entry_fields, load_mapping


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
        raw = load_mapping(path, "skills")
        base = Path(base_dir).resolve()

        skills: list[Skill] = []
        for skill_id, fields in raw.items():
            sid = str(skill_id)
            skill = Skill(id=sid, **entry_fields(path, "skill", sid, fields))
            body_path = (base / skill.file).resolve()
            if not body_path.is_relative_to(base):
                raise ValueError(
                    f"{path}: skill {sid!r} file {skill.file!r} escapes {base}"
                )
            if not body_path.is_file():
                raise ValueError(
                    f"{path}: skill {sid!r} references missing file {skill.file!r}"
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
