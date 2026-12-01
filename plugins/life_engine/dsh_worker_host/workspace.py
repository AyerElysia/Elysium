"""Immutable task input snapshots and heartbeat-readable Worker deliveries."""

from __future__ import annotations

import hashlib
import json
import os
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any

from src.app.plugin_system.api.llm_api import get_model_set_by_task

from ..storage.workspace_file_io import project_exact_bytes, read_exact_bytes, run_workspace_file_io
from ..tools.managed_files import selected_file_session
from ..tools.web_tools import _resolve_deepseek_api_key


def _authorized_path(relative: str, patterns: list[str]) -> None:
    parts = relative.split("/")
    if (not relative or "\\" in relative or any(not p or p.startswith(".") for p in parts)
            or PurePosixPath(relative).is_absolute()):
        raise PermissionError("WorkerInputOutsideGrant")
    for pattern in patterns:
        rule = pattern.split("/")
        recursive = rule[-1] == "**"
        prefix = rule[:-1] if recursive else rule
        if len(parts) < len(prefix) or (not recursive and len(parts) != len(prefix)):
            continue
        if all(fnmatchcase(part, token) for part, token in zip(parts, prefix)):
            return
    raise PermissionError("WorkerInputOutsideGrant")


async def ensure_worker_prompts(service: Any) -> None:
    """Seed operator-editable Markdown on first use, preserving all subsequent edits."""
    root = Path(service._cfg().settings.workspace_path).resolve()
    templates = Path(__file__).resolve().parents[1] / "templates"
    for name in ("WORKER.md", "WORKER_GUIDE.md"):
        target = root / name
        if target.is_symlink():
            raise PermissionError("WorkerPromptPathAlias")
        if not target.exists():
            content = await run_workspace_file_io(read_exact_bytes, templates, name)
            await run_workspace_file_io(project_exact_bytes, root, name, content)


async def snapshot_inputs(service: Any, inputs: list[str]) -> dict[str, str]:
    """Resolve explicitly granted UTF-8 materials against the selected authority."""
    config = service._cfg()
    policy = config.worker
    if not isinstance(inputs, list) or len(inputs) > policy.max_files:
        raise ValueError("WorkerInputCountInvalid")
    workspace = Path(config.settings.workspace_path).resolve()
    session = selected_file_session(SimpleNamespace(plugin=service.plugin), service)
    result: dict[str, str] = {}
    remaining = policy.max_material_bytes
    for selector in inputs:
        if not isinstance(selector, str):
            raise ValueError("WorkerInputReferenceInvalid")
        version_id = ""
        if selector.startswith("subject-file:"):
            if session is None:
                raise RuntimeError("WorkerSelectedFileStoreRequired")
            target, _, version_id = await session.resolve_reference(selector)
            relative = session.relative(target)
        else:
            relative = selector
            target = workspace / relative
        _authorized_path(relative, policy.input_patterns)
        if relative in result:
            raise ValueError("WorkerInputPathDuplicated")
        if target.resolve() != target:
            raise PermissionError("WorkerInputPathAlias")
        if session is None:
            content = await run_workspace_file_io(
                read_exact_bytes, workspace, relative, max_bytes=max(remaining, 1),
            )
        else:
            snapshot = await session.read(target, version_id=version_id, max_bytes=max(remaining, 1))
            if version_id and snapshot.reference != selector:
                raise ValueError("WorkerInputReferenceMismatch")
            content = snapshot.content
        if content is None:
            raise FileNotFoundError("WorkerInputMissing")
        remaining -= len(content)
        if remaining < 0:
            raise ValueError("WorkerInputBytesExceeded")
        result[relative] = content.decode("utf-8")
    return result


async def settings_for_worker(service: Any, *, name: str, description: str, access: str) -> dict:
    """Build ephemeral host settings; callers must never persist or log credentials."""
    config = service._cfg()
    worker = config.worker
    if access not in ("web", "files"):
        raise ValueError("WorkerAccessInvalid")
    models = get_model_set_by_task(worker.task_name)
    route = next((m for m in models if m.get("client_type") == "openai"), None)
    if route is None:
        raise RuntimeError("WorkerOpenAIRouteMissing")
    key = route["api_key"]
    if isinstance(key, list):
        key = next((k for k in key if isinstance(k, str) and k.strip()), "")
    if not isinstance(key, str) or not key.strip():
        raise RuntimeError("WorkerProviderKeyMissing")
    workspace = Path(config.settings.workspace_path).resolve()
    prompt = await run_workspace_file_io(read_exact_bytes, workspace, "WORKER.md")
    if not prompt.strip():
        raise RuntimeError("WorkerSystemPromptEmpty")
    project = Path(__file__).resolve().parents[3]
    settings = {
        "dsh_root": str((project / Path(worker.dsh_root).expanduser()).resolve()),
        "node_path": os.path.expanduser(worker.node_path),
        "provider": route["api_provider"], "model": route["model_identifier"],
        "base_url": route["base_url"], "api_key": key, "system_prompt": prompt.decode("utf-8"),
        "max_output_tokens": min(worker.max_output_tokens, route["max_tokens"]),
        "context_window": min(route.get("context_tokens") or route["max_context"], route["max_context"]),
        "max_turns": worker.max_turns, "max_total_tokens": worker.max_total_tokens,
        "timeout_seconds": worker.timeout_seconds, "max_concurrent": worker.max_active,
        "max_files": worker.max_files, "max_material_bytes": worker.max_material_bytes,
        "access": access,
    }
    if access == "web":
        settings["web_api_key"] = await _resolve_deepseek_api_key(service.plugin)
        settings["web_options"] = {
            key: getattr(config.web, key)
            for key in ("search_max_queries", "default_search_max_results", "search_timeout_seconds",
                        "extract_timeout_seconds", "default_fetch_max_chars")
        }
    return settings


def _export(workspace: Path, run_id: str, source: Path, max_bytes: int, max_files: int) -> dict:
    from .client import artifact_directory

    expected = artifact_directory(run_id)
    if source != expected or source.resolve() != expected:
        raise PermissionError("WorkerArtifactDirectoryMismatch")
    digest = hashlib.sha256(run_id.encode()).hexdigest()
    destination = f"runtime/worker_artifacts/{digest}"
    files = []
    total_bytes = 0
    report = ""

    def save(src: str, dst: str) -> None:
        nonlocal total_bytes
        content = read_exact_bytes(source.parent, src, max_bytes=max(max_bytes - total_bytes, 1))
        content.decode("utf-8")
        total_bytes += len(content)
        if total_bytes > max_bytes:
            raise ValueError("WorkerArtifactBytesExceeded")
        project_exact_bytes(workspace, dst, content, max_bytes=max_bytes)
        files.append({"path": dst, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()})

    if (source.parent / "result.md").exists():
        report = f"{destination}/report.md"
        save("result.md", report)
    draft_count = 0
    if source.exists():
        if not source.is_dir():
            raise ValueError("WorkerArtifactDirectoryInvalid")
        for folder, dirs, names in os.walk(source):
            dirs.sort()
            folder = Path(folder)
            if any((folder / d).is_symlink() for d in dirs):
                raise PermissionError("WorkerArtifactPathAlias")
            for name in sorted(names):
                draft_count += 1
                if draft_count > max_files:
                    raise ValueError("WorkerArtifactCountExceeded")
                rel = (folder / name).relative_to(source).as_posix()
                save(f"artifacts/{rel}", f"{destination}/drafts/{rel}")
    manifest = f"{destination}/manifest.json"
    data = json.dumps({"author": "dsh_worker", "run_id": run_id, "files": files},
                      ensure_ascii=False, indent=2).encode()
    project_exact_bytes(workspace, manifest, data)
    return {"manifest": manifest, "report": report, "files": draft_count, "total_bytes": total_bytes}


async def publish_artifacts(service: Any, run_id: str, absolute_dir: str) -> dict:
    """Publish once to the existing read-only runtime tree; the manifest is written last."""
    config = service._cfg()
    return await run_workspace_file_io(
        _export, Path(config.settings.workspace_path).resolve(), run_id, Path(absolute_dir),
        config.worker.max_material_bytes, config.worker.max_files,
    )
