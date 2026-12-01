"""Install editable file-skill guidance in the configured operator workspace."""

import argparse
import hashlib
import tomllib
from pathlib import Path

from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.storage.workspace_file_io import project_exact_bytes, read_exact_bytes


def install(workspace: Path, skill_root: str, templates: Path) -> None:
    """Preserve existing guidance and append the discovery hint only once."""
    heartbeat = read_exact_bytes(workspace, "HEARTBEAT.md")
    for name in ("SKILL_AUTHORING.md", "SKILL_AUTHORING_HINT.md"):
        target = workspace / name
        if target.is_symlink():
            raise ValueError(f"Workspace guide is a symlink: {name}")
        if target.exists():
            read_exact_bytes(workspace, name)
            continue
        template = read_exact_bytes(templates, name)
        project_exact_bytes(workspace, name, template.replace(b"{{skill_root}}", skill_root.encode("utf-8")))
    if b"SKILL_AUTHORING.md" not in heartbeat:
        hint = read_exact_bytes(workspace, "SKILL_AUTHORING_HINT.md").strip()
        project_exact_bytes(
            workspace,
            "HEARTBEAT.md",
            heartbeat + b"\n\n" + hint + b"\n",
            expected_parent_hash=hashlib.sha256(heartbeat).hexdigest(),
        )


def main() -> None:
    project = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=project / "config/plugins/life_engine/config.toml")
    args = parser.parse_args()
    with args.config.open("rb") as stream:
        config = LifeEngineConfig.model_validate(tomllib.load(stream))
    workspace = (project / Path(config.settings.workspace_path).expanduser()).resolve(strict=True)
    install(workspace, config.settings.file_skill_root, project / "plugins/life_engine/templates")
    print(workspace / "SKILL_AUTHORING.md")


if __name__ == "__main__":
    main()
