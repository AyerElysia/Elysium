"""Regression coverage for updating an existing operator workspace."""
from pathlib import Path

from scripts.install_skill_authoring import install


def test_reinstall_preserves_custom_guide_and_heartbeat(tmp_path: Path) -> None:
    templates = Path(__file__).resolve().parents[2] / "plugins/life_engine/templates"
    heartbeat = tmp_path / "HEARTBEAT.md"
    heartbeat.write_text("# 心跳\n原有指引。\n", encoding="utf-8")
    install(tmp_path, "methods/custom", templates)
    guide = tmp_path / "SKILL_AUTHORING.md"
    assert "methods/custom/check-segment-timing/SKILL.md" in guide.read_text(encoding="utf-8")
    installed = heartbeat.read_text(encoding="utf-8")
    assert installed.startswith("# 心跳\n原有指引。\n")
    assert installed.count("SKILL_AUTHORING.md") == 1
    guide.write_text("编辑后的教程。", encoding="utf-8")
    install(tmp_path, "methods/custom", templates)
    assert heartbeat.read_text(encoding="utf-8") == installed
    assert guide.read_text(encoding="utf-8") == "编辑后的教程。"
