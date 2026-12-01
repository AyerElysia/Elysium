"""Process ownership and durable receipts for isolated native DSH workers (Spark/Linux)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

PROJECT = Path(__file__).resolve().parents[3]
TERMINAL = {"completed", "failed", "cancelled", "interrupted"}
_CHILDREN: dict[int, subprocess.Popen] = {}


def worker_root() -> Path:
    return Path(os.environ.get("ELYSIUM_DSH_WORKER_ROOT", PROJECT / "data" / "dsh_workers")).resolve()


def _key(identifier: str) -> str:
    if not isinstance(identifier, str) or not identifier.strip():
        raise ValueError("missing Worker run_id")
    return hashlib.sha256(identifier.encode()).hexdigest()


def _directory(run_id: str) -> Path:
    return worker_root() / "runs" / _key(run_id)


def artifact_directory(run_id: str) -> Path:
    return _directory(run_id) / "artifacts"


def _write_status(path: Path, record: dict) -> dict:
    temp = path.with_name(f".{uuid4().hex}.tmp")
    with temp.open("x", encoding="utf8") as out:
        json.dump(record, out, ensure_ascii=False)
        out.flush()
        os.fsync(out.fileno())
    temp.replace(path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return record


def _identity(pid: int) -> str | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
        if stat[0] != "Z":
            return f"{Path('/proc/sys/kernel/random/boot_id').read_text().strip()}:{stat[19]}"
    except (FileNotFoundError, ProcessLookupError):
        pass
    return None


def _status(run_id: str) -> dict:
    path = _directory(run_id) / "status.json"
    if not path.exists():
        return {"run_id": run_id, "state": "missing"}
    record = json.loads(path.read_bytes())
    active = record["state"] not in TERMINAL
    alive = bool(record.get("pid") and record.get("process_start") and _identity(record["pid"]) == record["process_start"])
    if active and alive and time.time() >= record.get("deadline", float("inf")) + 5:
        # Independent watchdog if native teardown or a web helper got stuck after SIGTERM.
        try:
            os.killpg(record["pid"], signal.SIGKILL)
        except ProcessLookupError:
            pass
        return record
    if active and not alive:
        # Re-read after process disappearance: the retiring child may just have renamed its final receipt.
        record = json.loads(path.read_bytes())
        if record["state"] not in TERMINAL:
            intent = path.with_name(".terminal")
            if intent.is_file():
                try:
                    final = json.loads(intent.read_bytes())
                except (ValueError, UnicodeError):
                    final = {}
                if final.get("run_id") == run_id and final.get("state") in TERMINAL:
                    return _write_status(path, final)
            if path.with_name("cancel").exists():
                record.update(state="cancelled", error="cancelled")
            elif time.time() >= record.get("deadline", float("inf")):
                record.update(state="failed", error="Worker time budget exhausted")
            else:
                record.update(state="interrupted", error="Worker host exited before it committed a terminal result")
            _write_status(path, record)
    return record


def _inherit(source: Path, destination: Path) -> None:
    """Link immutable files, preserving relative paths without copying whole chapters each round."""
    if not source.exists():
        return
    for item in source.rglob("*"):
        if item.is_symlink():
            raise ValueError("unexpected link in completed Worker snapshot")
        if item.is_file():
            dest = destination / item.relative_to(source)
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if dest.exists():
                dest.unlink()
            dest.hardlink_to(item)


def _snapshot(directory: Path, inputs: dict[str, str]) -> None:
    for name, content in inputs.items():
        path = PurePosixPath(name)
        if not path.parts or path.is_absolute() or ".." in path.parts or "\\" in name or not isinstance(content, str):
            raise ValueError("invalid Worker input snapshot")
        dest = directory.joinpath(*path.parts)
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if dest.exists():
            dest.unlink()  # The predecessor's read-only snapshot may share this inode.
        dest.write_text(content, encoding="utf8")


def _dispatch(payload: dict[str, Any]) -> dict:
    if sys.platform != "linux":
        raise RuntimeError("DSH Worker isolation requires the Linux runtime")
    import fcntl

    for pid, child in list(_CHILDREN.items()):
        if child.poll() is not None:
            _CHILDREN.pop(pid, None)
    op, run_id = payload["op"], payload["run_id"]
    root = worker_root()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    runs = root / "runs"
    runs.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "dispatch.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = _status(run_id)
        if op == "status":
            return record
        if op == "cancel":
            if record["state"] == "running":
                directory = _directory(run_id)
                (directory / "cancel").touch(mode=0o600)
                try:
                    os.kill(record["pid"], signal.SIGTERM)
                except ProcessLookupError:
                    pass
                return _status(run_id)
            return record
        if op not in {"submit", "send"}:
            raise ValueError("unknown Worker operation")
        if record["state"] != "missing":
            return record
        settings = payload["settings"]
        prior = None
        if op == "send":
            prior = _status(payload["parent_run_id"])
            if prior["state"] not in TERMINAL:
                raise ValueError("Worker follow-up requires a settled predecessor")
        child_id = prior["child_id"] if prior else f"worker-{_key(run_id)}"
        owner = prior["owner_id"] if prior else f"owner-{_key(run_id)}"
        active = []
        for item in runs.glob("*/status.json"):
            candidate = json.loads(item.read_bytes())
            if candidate["state"] not in TERMINAL and _status(candidate["run_id"])["state"] not in TERMINAL:
                active.append(candidate)
        if len(active) >= settings["max_concurrent"] or any(r["child_id"] == child_id for r in active):
            raise RuntimeError("Worker capacity is occupied")
        directory = _directory(run_id)
        directory.mkdir(mode=0o700, exist_ok=True)
        files = directory / "artifacts"
        inputs = directory / "inputs"
        files.mkdir(mode=0o700, exist_ok=True)
        inputs.mkdir(mode=0o700, exist_ok=True)
        previous = None
        if prior:
            previous_dir = directory / "previous"
            previous_dir.mkdir(mode=0o700, exist_ok=True)
            predecessor = _directory(payload["parent_run_id"])
            _inherit(predecessor / "previous", previous_dir)
            _inherit(predecessor / "artifacts", previous_dir)
            _inherit(predecessor / "inputs", inputs)
            previous = str(previous_dir)
        _snapshot(inputs, payload.get("inputs", {}))
        sessions = root / "sessions" / child_id
        sessions.mkdir(mode=0o700, parents=True, exist_ok=True)
        record = {"run_id": run_id, "child_id": child_id, "owner_id": owner, "state": "queued",
                  "artifact_dir": str(files), "summary_path": str(directory / "result.md"),
                  "summary": "", "error": "", "parent_run_id": payload.get("parent_run_id"),
                  "deadline": time.time() + settings["timeout_seconds"]}
        statefile = directory / "status.json"
        _write_status(statefile, record)
        try:
            program = Path(__file__).with_name("host.mjs")
            cmd = [str(Path(settings["node_path"]).expanduser()), str(program)]
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, cwd=directory, start_new_session=True,
                                    env={"PATH": os.defpath, "LANG": "C.UTF-8", "HOME": str(directory)},
                                    umask=0o077)
            _CHILDREN[proc.pid] = proc
            record.update(state="running", pid=proc.pid, process_start=_identity(proc.pid))
            _write_status(statefile, record)
            # Secrets live only on the anonymous stdin pipe. No worker tool exposes the process environment.
            assert proc.stdin is not None
            with proc.stdin:
                proc.stdin.write(json.dumps({
                    "run": record, "settings": settings, "prompt": payload["prompt"],
                    "sessions": str(sessions), "previous": previous, "python": sys.executable,
                    "project": str(PROJECT),
                    "inputNames": [str(p.relative_to(inputs)) for p in inputs.rglob("*") if p.is_file()],
                }, ensure_ascii=False).encode("utf8"))
        except (OSError, ValueError, TypeError, KeyError) as exc:
            record.update(state="failed", error=f"could not start DSH host ({type(exc).__name__})")
            _write_status(statefile, record)
        return record


async def request_worker(payload: dict[str, Any]) -> dict:
    return await asyncio.to_thread(_dispatch, payload)
