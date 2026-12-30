"""Tests for the ``save_skill`` tool (create / exists / overwrite paths)."""

from pathlib import Path

import pytest

import deeptutor.services.skill as skill_pkg
from deeptutor.services.skill.service import SkillService
from deeptutor.tools.builtin import SaveSkillTool


class TestSaveSkillTool:
    def _use(self, monkeypatch: pytest.MonkeyPatch, service: SkillService) -> None:
        """Point the tool's account-layer lookup at the test service."""
        monkeypatch.setattr(skill_pkg, "get_skill_service", lambda: service)

    @pytest.mark.asyncio
    async def test_create_writes_into_library(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service = SkillService(root=tmp_path / "skills")
        self._use(monkeypatch, service)
        result = await SaveSkillTool().execute(
            name="html-document-creator",
            description="Create standalone .html deliverables.",
            content="# HTML documents\n\nBuild a single self-contained file.",
            tags=["document", "html"],
        )
        assert result.success
        assert "html-document-creator" in result.content
        text = (tmp_path / "skills" / "html-document-creator" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        # The service normalises frontmatter from name/description/tags.
        assert "name: html-document-creator" in text
        assert "description: Create standalone .html deliverables." in text

    @pytest.mark.asyncio
    async def test_existing_name_fails_without_overwrite(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service = SkillService(root=tmp_path / "skills")
        service.create(name="my-skill", description="Original.", content="# Original\n")
        self._use(monkeypatch, service)
        result = await SaveSkillTool().execute(
            name="my-skill",
            description="Replacement.",
            content="# Replacement\n",
        )
        assert not result.success
        assert "already exists" in result.content
        assert "overwrite=true" in result.content
        assert "Original." in (
            tmp_path / "skills" / "my-skill" / "SKILL.md"
        ).read_text(encoding="utf-8")

    @pytest.mark.asyncio
    async def test_overwrite_updates_existing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service = SkillService(root=tmp_path / "skills")
        service.create(name="my-skill", description="Original.", content="# Original\n")
        self._use(monkeypatch, service)
        result = await SaveSkillTool().execute(
            name="my-skill",
            description="Replacement.",
            content="# Replacement\n",
            overwrite=True,
        )
        assert result.success
        text = (tmp_path / "skills" / "my-skill" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        assert "# Replacement" in text
        assert "Replacement." in text

    @pytest.mark.asyncio
    async def test_invalid_name_is_a_soft_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service = SkillService(root=tmp_path / "skills")
        self._use(monkeypatch, service)
        result = await SaveSkillTool().execute(
            name="Bad Name!",
            description="x",
            content="# x\n",
        )
        assert not result.success
        assert "save_skill error" in result.content

    @pytest.mark.asyncio
    async def test_missing_description_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service = SkillService(root=tmp_path / "skills")
        self._use(monkeypatch, service)
        with pytest.raises(ValueError, match="description"):
            await SaveSkillTool().execute(
                name="x-skill", description="", content="# x\n"
            )
