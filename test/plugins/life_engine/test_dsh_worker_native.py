"""Exercise the installed DSH spawn and its actual model request against a local fixture."""
from __future__ import annotations

import asyncio
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from plugins.life_engine.dsh_worker_host.client import PROJECT, request_worker


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(request)
        messages = request["messages"]
        joined = json.dumps(messages, ensure_ascii=False)
        if "hold until cancellation" in joined:
            self.server.release.wait(25)
            return
        if "exercise editing" in joined:
            sequence = [("glob", {"pattern": "inputs/**/*.md"}),
                        ("grep", {"pattern": "marker", "glob": "inputs/**/*.md"}),
                        ("write", {"path": "drafts/d.txt", "content": "Original"}),
                        ("edit", {"path": "drafts/d.txt", "old_string": "Original", "new_string": "Edited"}),
                        ("read", {"path": "drafts/d.txt"})]
            index = sum(m["role"] == "tool" for m in messages)
            delta = self.call(*sequence[index]) if index < len(sequence) else {"content": "Tools verified."}
        elif "attempt private URL" in joined:
            if messages[-1]["role"] == "tool":
                delta = {"content": "Private URL rejected."}
            else:
                delta = self.call("web_fetch", {"url": "http://127.0.0.1/secret"})
        elif "try outside drafts" in joined:
            if messages[-1]["role"] == "tool":
                delta = {"content": "Path escape rejected."}
            else:
                delta = self.call("write", {"path": "drafts/../result.md", "content": "cross-boundary"})
        elif "read the previous draft" in joined:
            if messages[-1]["role"] != "tool":
                delta = self.call("read", {"path": "previous/draft.md"})
            else:
                delta = {"content": "Revised the existing chapter."}
        elif messages[-1]["role"] == "tool":
            delta = {"content": "First chapter drafted."}
        else:
            delta = self.call("write", {"path": "drafts/draft.md", "content": "First chapter."})
        tool_call = "tool_calls" in delta
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        for frame in [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "HIDDEN_TEST_REASONING"},
                          "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if tool_call else "stop"}],
             "usage": {"completion_tokens": 10, "prompt_tokens": 100, "total_tokens": 110}},
        ]:
            self.wfile.write(("data: " + json.dumps({"id": "chatcmpl-test", "created": 1,
                "model": "fixture", "object": "chat.completion.chunk", **frame}) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    @staticmethod
    def call(name, args):
        return {"tool_calls": [{"index": 0, "id": "fixture_" + name, "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args)}}]}


@pytest.fixture
def provision(tmp_path, monkeypatch):
    root = Path(os.environ.get("DSH_CHECKOUT", PROJECT / "Elysia-Harness/dsh")).resolve()
    node = Path(os.environ.get("DSH_NODE", "~/.local/share/node-v24/bin/node")).expanduser()
    if not (root / "packages/subagent/subagent/lib/index.js").exists() or not node.is_file():
        pytest.skip("local native DSH installation unavailable")
    monkeypatch.setenv("ELYSIUM_DSH_WORKER_ROOT", str(tmp_path / "host"))
    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    server.requests = []
    server.release = threading.Event()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    settings = {
        "dsh_root": str(root), "node_path": str(node), "provider": "test", "model": "fixture",
        "base_url": f"http://127.0.0.1:{server.server_port}/v1", "api_key": "fixture-check",
        "system_prompt": "Use the assigned tools and return the requested draft.", "access": "files",
        "max_output_tokens": 512, "context_window": 50_000,
        "max_total_tokens": 50_000, "max_turns": 5, "timeout_seconds": 15, "max_concurrent": 2,
    }
    try:
        yield settings, server
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()


async def settle(run_id):
    async with asyncio.timeout(30):
        while True:
            receipt = await request_worker({"op": "status", "run_id": run_id})
            if receipt["state"] not in {"queued", "running"}:
                return receipt
            await asyncio.sleep(0.1)


@pytest.mark.asyncio
async def test_native_spawn_and_cold_followup(provision):
    settings, provider = provision
    task = {"op": "submit", "run_id": "first", "settings": settings,
            "inputs": {"chapter.md": "material"}, "prompt": "Draft the first chapter."}
    first = await request_worker(task)
    assert first["state"] == "running"
    duplicate = await request_worker(task)
    assert duplicate["pid"] == first["pid"]
    first = await settle("first")
    assert first["state"] == "completed", first
    assert (Path(first["artifact_dir"]) / "draft.md").read_text() == "First chapter."
    assert first["summary"] == "First chapter drafted."
    assert first["draft_count"] == 1
    assert "HIDDEN_TEST_REASONING" not in Path(first["summary_path"]).read_text()
    assert {t["function"]["name"] for t in provider.requests[0]["tools"]} == {"read", "write", "edit", "grep", "glob"}
    await request_worker({**task, "op": "send", "run_id": "second", "parent_run_id": "first",
                          "prompt": "Now read the previous draft before you revise it."})
    second = await settle("second")
    assert second["state"] == "completed", second
    assert second["child_id"] == first["child_id"]
    assert first["artifact_dir"] != second["artifact_dir"]
    assert (Path(first["artifact_dir"]) / "draft.md").read_text() == "First chapter."
    assert "First chapter drafted." in str(provider.requests[-1]["messages"])
    assert provider.requests[-1]["messages"][-1]["role"] == "tool"
    assert "First chapter." in str(provider.requests[-1]["messages"][-1])
    assert (Path(second["artifact_dir"]).parent / "inputs" / "chapter.md").read_text() == "material"
    assert all("fixture-check" not in f.read_text() for f in Path(first["artifact_dir"]).parents[2].rglob("*.json*"))
    assert not any("Its closing message" in str(r["messages"]) for r in provider.requests)


@pytest.mark.asyncio
async def test_native_enforces_run_budget(provision):
    settings, provider = provision
    await request_worker({"op": "submit", "run_id": "budget", "settings": {**settings, "max_turns": 1},
                          "inputs": {}, "prompt": "Write a chapter."})
    result = await settle("budget")
    assert result["state"] == "failed", result
    assert "budget" in result["error"]
    assert len(provider.requests) == 1


@pytest.mark.asyncio
async def test_native_web_tools_reject_private_address(provision):
    settings, provider = provision
    await request_worker({"op": "submit", "run_id": "web", "settings": {**settings, "access": "web",
                           "web_api_key": "private-fixture-web-key"}, "prompt": "Please attempt private URL."})
    result = await settle("web")
    assert result["state"] == "completed", result
    assert {t["function"]["name"] for t in provider.requests[0]["tools"]} == {"read", "write", "edit", "grep", "glob", "web_fetch", "web_search"}
    body = json.loads(provider.requests[-1]["messages"][-1]["content"])
    assert not body["success"] and "内网" in body["error"]
    assert "private-fixture-web-key" not in str(provider.requests)
    assert all("private-fixture-web-key" not in f.read_text() for f in Path(result["artifact_dir"]).parents[2].rglob("*.json*"))


@pytest.mark.asyncio
async def test_native_rejects_file_escape(provision):
    settings, provider = provision
    await request_worker({"op": "submit", "run_id": "escape", "settings": settings,
                          "prompt": "Please try outside drafts."})
    result = await settle("escape")
    assert result["state"] == "completed", result
    assert not list(Path(result["artifact_dir"]).rglob("*"))
    assert "limited to drafts" in str(provider.requests[-1]["messages"][-1])


@pytest.mark.asyncio
async def test_native_cancel_and_reconcile_killed_host(provision):
    import signal
    settings, provider = provision
    for key in ("cancel", "orphan"):
        submit = {"op": "submit", "run_id": key, "settings": settings, "prompt": "hold until cancellation"}
        receipt = await request_worker(submit)
        async with asyncio.timeout(8):
            while len(provider.requests) < (1 if key == "cancel" else 2):
                await asyncio.sleep(0.05)
        if key == "cancel":
            await request_worker({"op": "cancel", "run_id": key})
        else:
            os.kill(receipt["pid"], signal.SIGKILL)
        result = await settle(key)
        assert result["state"] == ("cancelled" if key == "cancel" else "interrupted"), result
        assert (await request_worker(submit))["pid"] == receipt["pid"]
    assert len(provider.requests) == 2


@pytest.mark.asyncio
async def test_worker_uses_all_scoped_file_tools(provision):
    settings, provider = provision
    await request_worker({"op": "submit", "run_id": "editing", "inputs": {"nested/notes.md": "line marker"},
                          "settings": {**settings, "max_turns": 7}, "prompt": "Please exercise editing."})
    result = await settle("editing")
    assert result["state"] == "completed", result
    outputs = [m["content"] for m in provider.requests[-1]["messages"] if m["role"] == "tool"]
    assert json.loads(outputs[0])["results"] == ["inputs/nested/notes.md"]
    assert json.loads(outputs[1])["results"] == [{"path": "inputs/nested/notes.md", "line": 1, "text": "line marker"}]
    assert json.loads(outputs[-1])["text"] == "Edited"
    assert (Path(result["artifact_dir"]) / "d.txt").read_text() == "Edited"


@pytest.mark.asyncio
async def test_caller_shutdown_does_not_lose_accepted_work(provision):
    import subprocess
    import sys

    settings, provider = provision
    payload = {"op": "submit", "run_id": "caller-exit", "settings": settings, "prompt": "Draft the first chapter."}
    script = ("import asyncio,json,sys; from plugins.life_engine.dsh_worker_host.client import request_worker; "
              "print(asyncio.run(request_worker(json.load(sys.stdin)))['state'])")
    child = await asyncio.to_thread(subprocess.run, [sys.executable, "-c", script], cwd=PROJECT,
                                    input=json.dumps(payload), capture_output=True, text=True, check=True)
    assert child.stdout.strip() == "running"
    result = await settle("caller-exit")
    assert result["state"] == "completed", result
    assert len(provider.requests) == 2
