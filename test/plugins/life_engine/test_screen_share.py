"""Screen sharing tests with synthetic pixels and no access to a desktop."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import stat
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from PIL import Image

from plugins.life_engine.service.screen_share import (
    ScreenShareError,
    ScreenShareService,
)


def _image() -> bytes:
    with io.BytesIO() as output:
        Image.new("RGB", (48, 32), color="navy").save(output, "PNG")
        return output.getvalue()


async def _write(writer: asyncio.StreamWriter, payload: dict) -> None:
    writer.write(json.dumps(payload).encode("ascii") + b"\n")
    await writer.drain()


async def _read(reader: asyncio.StreamReader) -> dict:
    return json.loads(await asyncio.wait_for(reader.readline(), 2))


def _reply(capture: dict, *, data: bytes | None = None) -> dict:
    return {
        "type": "frame",
        "request_id": capture["request_id"],
        "mime_type": "image/png",
        "data": base64.b64encode(_image() if data is None else data).decode("ascii"),
    }


@asynccontextmanager
async def _running(tmp_path: Path, **kwargs):
    broker = ScreenShareService(tmp_path / "private" / "socket", **kwargs)
    await broker.start()
    try:
        yield broker
    finally:
        await broker.close()


async def test_ssh_stdio_relay_pulls_only_on_request(tmp_path: Path) -> None:
    async with _running(tmp_path) as broker:
        assert stat.S_IMODE(broker.socket_path.stat().st_mode) == 0o600
        command = "from pathlib import Path; from scripts.screen_share_bridge import relay; relay(Path(__import__('sys').argv[1]))"
        bridge = await asyncio.create_subprocess_exec(
            sys.executable, "-c", command, str(broker.socket_path),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        )
        assert bridge.stdin is not None and bridge.stdout is not None
        try:
            await _write(bridge.stdin, {"type": "hello", "label": "synthetic"})
            assert await _read(bridge.stdout) == {"type": "ready"}
            assert broker.active and not broker.test_mode
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(bridge.stdout.readline(), 0.03)
            capture = asyncio.create_task(broker.capture())
            payload = await _read(bridge.stdout)
            assert payload["type"] == "capture"
            await _write(bridge.stdin, _reply(payload))
            frame = await capture
            assert frame.data == _image()
            assert (frame.width, frame.height, frame.mime_type) == (48, 32, "image/png")
            assert broker.is_current(frame)
        finally:
            bridge.stdin.close()
            await asyncio.wait_for(bridge.wait(), 2)
        assert not broker.active
        assert not broker.is_current(frame)


async def test_test_share_notifies_once_and_second_publisher_cannot_replace_it(tmp_path: Path) -> None:
    received = asyncio.Queue()

    async def on_test_share(generation: str) -> None:
        await received.put(generation)

    async with _running(tmp_path, on_test_share=on_test_share) as broker:
        first_reader, first_writer = await asyncio.open_unix_connection(broker.socket_path)
        second_reader, second_writer = await asyncio.open_unix_connection(broker.socket_path)
        try:
            await _write(first_writer, {"type": "hello", "label": "synthetic", "test": True})
            assert await _read(first_reader) == {"type": "ready"}
            generation = await asyncio.wait_for(received.get(), 1)
            assert generation == broker.lease_id and broker.test_mode
            await _write(second_writer, {"type": "hello", "label": "duplicate", "test": True})
            assert await _read(second_reader) == {"type": "error", "reason": "busy"}
            assert received.empty()
            assert broker.lease_id == generation
        finally:
            for writer in (first_writer, second_writer):
                writer.close()
                await writer.wait_closed()


async def test_broker_rejects_corrupt_or_unsolicited_frames_and_disconnects(tmp_path: Path) -> None:
    async with _running(tmp_path) as broker:
        with pytest.raises(ScreenShareError, match="unavailable"):
            await broker.capture()
        reader, writer = await asyncio.open_unix_connection(broker.socket_path)
        await _write(writer, {"type": "hello", "label": "synthetic"})
        await _read(reader)

        capture = asyncio.create_task(broker.capture())
        payload = await _read(reader)
        await _write(writer, {**_reply(payload), "request_id": "unsolicited"})
        await _write(writer, _reply(payload, data=b"bad bytes"))
        with pytest.raises(ScreenShareError, match="invalid_frame"):
            await capture

        capture = asyncio.create_task(broker.capture())
        await _read(reader)
        with pytest.raises(ScreenShareError, match="busy"):
            await broker.capture()
        writer.close()
        await writer.wait_closed()
        with pytest.raises(ScreenShareError, match="cancelled"):
            await capture


async def test_timeout_rejects_late_frame_and_new_lease_invalidates_old(tmp_path: Path) -> None:
    async with _running(tmp_path, timeout_seconds=0.12) as broker:
        reader, writer = await asyncio.open_unix_connection(broker.socket_path)
        await _write(writer, {"type": "hello", "label": "synthetic"})
        await _read(reader)
        capture = asyncio.create_task(broker.capture())
        failed = await _read(reader)
        with pytest.raises(ScreenShareError, match="timeout"):
            await capture

        capture = asyncio.create_task(broker.capture())
        current = await _read(reader)
        await _write(writer, _reply(failed))
        await _write(writer, _reply(current))
        frame = await capture
        assert broker.is_current(frame)
        writer.close()
        await writer.wait_closed()
        assert await asyncio.wait_for(reader.read(), 2) == b""

        reader, writer = await asyncio.open_unix_connection(broker.socket_path)
        try:
            await _write(writer, {"type": "hello", "label": "new synthetic"})
            await _read(reader)
            assert broker.active and not broker.is_current(frame)
        finally:
            writer.close()
            await writer.wait_closed()


async def test_closing_broker_revokes_pending_capture_and_removes_endpoint(tmp_path: Path) -> None:
    async with _running(tmp_path) as broker:
        reader, writer = await asyncio.open_unix_connection(broker.socket_path)
        try:
            await _write(writer, {"type": "hello", "label": "synthetic"})
            await _read(reader)
            capture = asyncio.create_task(broker.capture())
            await _read(reader)
            await broker.close()
            with pytest.raises(ScreenShareError, match="cancelled"):
                await capture
            assert not broker.active and not broker.socket_path.exists()
        finally:
            writer.close()
            await writer.wait_closed()
