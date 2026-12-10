from pathlib import Path

import pytest

from app.config import get_settings
from app.registries.skill_registry import SkillRegistry


def test_loads_body(tmp_path: Path):
    (tmp_path / "skills").mkdir()
    (tmp_path / "skills" / "s.md").write_text("# Skill\nDo X.")
    (tmp_path / "skills.yaml").write_text(
        """
skills:
  s:
    name: S
    file: skills/s.md
"""
    )
    registry = SkillRegistry.load(tmp_path / "skills.yaml", tmp_path)
    skill = registry.get("s")
    assert skill is not None
    assert "Do X." in skill.body


def test_missing_body_file_fails(tmp_path: Path):
    (tmp_path / "skills.yaml").write_text(
        """
skills:
  s:
    name: S
    file: skills/missing.md
"""
    )
    with pytest.raises(ValueError):
        SkillRegistry.load(tmp_path / "skills.yaml", tmp_path)


def test_disabled_skill_filtered(tmp_path: Path):
    (tmp_path / "s.md").write_text("body")
    (tmp_path / "skills.yaml").write_text(
        """
skills:
  s:
    name: S
    file: s.md
    enabled: false
"""
    )
    assert len(SkillRegistry.load(tmp_path / "skills.yaml", tmp_path)) == 0


def test_missing_file_is_empty(tmp_path: Path):
    assert len(SkillRegistry.load(tmp_path / "none.yaml", tmp_path)) == 0


def test_duplicate_skill_id_fails(tmp_path: Path):
    (tmp_path / "s.md").write_text("body")
    (tmp_path / "skills.yaml").write_text(
        """
skills:
  s:
    name: S
    file: s.md
  s:
    name: S2
    file: s.md
"""
    )
    with pytest.raises(ValueError):
        SkillRegistry.load(tmp_path / "skills.yaml", tmp_path)


def test_inline_id_rejected(tmp_path: Path):
    (tmp_path / "s.md").write_text("body")
    (tmp_path / "skills.yaml").write_text(
        """
skills:
  s:
    id: t
    name: S
    file: s.md
"""
    )
    with pytest.raises(ValueError):
        SkillRegistry.load(tmp_path / "skills.yaml", tmp_path)


def test_file_must_stay_under_base(tmp_path: Path):
    (tmp_path / "escape.md").write_text("nope")
    (tmp_path / "skills.yaml").write_text(
        """
skills:
  s:
    name: S
    file: ../escape.md
"""
    )
    with pytest.raises(ValueError):
        SkillRegistry.load(tmp_path / "skills.yaml", tmp_path)


def test_shipped_skill_registry_loads():
    settings = get_settings()
    registry = SkillRegistry.load(settings.registries_dir / "skills.yaml", settings.config_dir)
    skill = registry.get("k8s-triage")
    assert skill is not None
    assert skill.body.strip()
