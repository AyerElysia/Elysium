"""Pull exactly one in-memory screen frame from an authorized SSH companion."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import socket
import stat
import struct
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from PIL import Image

_MAX_FRAME_BYTES = 6 * 1024 * 1024
_MAX_PIXELS = 4096 * 2160
_FRAME_LINE_LIMIT = 4 * ((_MAX_FRAME_BYTES + 2) // 3) + 4096
_HELLO_LINE_LIMIT = 4096
_FORMATS = {"PNG": "image/png", "JPEG": "image/jpeg"}


class ScreenShareError(RuntimeError):
    """Content-free protocol failure suitable for a model-visible receipt."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class ScreenFrame:
    data: bytes = field(repr=False)
    mime_type: str
    width: int
    height: int
    generation: str
    captured_at: str


@dataclass(slots=True)
class _Publisher:
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    generation: str
    test_mode: bool
    pending: tuple[str, asyncio.Future[ScreenFrame]] | None = None


def _default_socket_path() -> Path:
    return Path("/tmp") / f"elysium-screen-{os.getuid()}" / "share.sock"


def _decode_frame(payload: dict[str, Any], generation: str) -> ScreenFrame:
    encoded = payload.get("data")
    expected_mime = payload.get("mime_type")
    if (
        not isinstance(encoded, str)
        or len(encoded) > 4 * ((_MAX_FRAME_BYTES + 2) // 3)
        or expected_mime not in ("image/png", "image/jpeg")
    ):
        raise ScreenShareError("invalid_frame")
    try:
        binary = base64.b64decode(encoded, validate=True)
        if not 0 < len(binary) <= _MAX_FRAME_BYTES:
            raise ScreenShareError("invalid_frame")
        with Image.open(io.BytesIO(binary)) as image:
            width, height = image.size
            if _FORMATS.get(image.format) != expected_mime or not 0 < width * height <= _MAX_PIXELS:
                raise ScreenShareError("invalid_frame")
            image.verify()
        with Image.open(io.BytesIO(binary)) as image:
            image.load()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise ScreenShareError("invalid_frame") from exc
    return ScreenFrame(
        binary, expected_mime, width, height, generation,
        datetime.now(UTC).isoformat(timespec="milliseconds"),
    )


def _send(writer: asyncio.StreamWriter, value: dict[str, str]) -> None:
    writer.write(json.dumps(value, separators=(",", ":")).encode("ascii") + b"\n")


async def _receive(reader: asyncio.StreamReader) -> dict[str, Any] | None:
    raw = await reader.readline()
    if not raw:
        return None
    payload = json.loads(raw)
    if not isinstance(payload, dict) or not raw.endswith(b"\n"):
        raise ValueError("invalid screen share envelope")
    return payload


def _same_user(writer: asyncio.StreamWriter) -> bool:
    transport_socket = writer.get_extra_info("socket")
    size = struct.calcsize("3i")
    credential = transport_socket.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size)
    _, uid, _ = struct.unpack("3i", credential)
    return uid == os.getuid()


class ScreenShareService:
    """One same-UID publisher, with an independently revocable capture lease."""

    def __init__(
        self,
        socket_path: Path | None = None,
        *,
        timeout_seconds: float = 8.0,
        on_test_share: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.socket_path = socket_path or _default_socket_path()
        self.timeout_seconds = timeout_seconds
        self._server: asyncio.AbstractServer | None = None
        self._publisher: _Publisher | None = None
        self._clients: set[asyncio.Task[Any]] = set()
        self._lock_fd: int | None = None
        self._on_test_share = on_test_share

    @property
    def active(self) -> bool:
        publisher = self._publisher
        return (
            publisher is not None
            and not publisher.reader.at_eof()
            and not publisher.writer.is_closing()
        )

    @property
    def lease_id(self) -> str | None:
        publisher = self._publisher
        return publisher.generation if publisher is not None and self.active else None

    @property
    def test_mode(self) -> bool:
        publisher = self._publisher
        return publisher is not None and self.active and publisher.test_mode

    @property
    def test_active(self) -> bool:
        return self.test_mode

    def is_current(self, frame: ScreenFrame) -> bool:
        return self.lease_id == frame.generation

    async def start(self) -> None:
        if self._server is not None:
            return
        import fcntl

        directory = self.socket_path.parent
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        uid = os.getuid()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700:
            raise ScreenShareError("unsafe_socket_directory")
        fd = os.open(directory / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o600:
                raise ScreenShareError("unsafe_socket_lock")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                old_socket = self.socket_path.lstat()
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISSOCK(old_socket.st_mode) or old_socket.st_uid != uid:
                    raise ScreenShareError("unsafe_socket")
                self.socket_path.unlink()
            self._server = await asyncio.start_unix_server(
                self._serve, path=self.socket_path, limit=_FRAME_LINE_LIMIT,
            )
            self.socket_path.chmod(0o600)
        except BaseException:
            if self._server is not None:
                self._server.close()
                await self._server.wait_closed()
                self._server = None
                self.socket_path.unlink(missing_ok=True)
            os.close(fd)
            raise
        self._lock_fd = fd

    async def close(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
        for task in tuple(self._clients):
            task.cancel()
        if self._clients:
            await asyncio.gather(*tuple(self._clients), return_exceptions=True)
        if server is not None:
            await server.wait_closed()
            self.socket_path.unlink(missing_ok=True)
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    async def capture(self) -> ScreenFrame:
        publisher = self._publisher
        if publisher is None or not self.active:
            raise ScreenShareError("unavailable")
        if publisher.pending is not None:
            raise ScreenShareError("busy")
        request_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        publisher.pending = request_id, future
        try:
            _send(publisher.writer, {"type": "capture", "request_id": request_id})
            async with asyncio.timeout(self.timeout_seconds):
                await publisher.writer.drain()
                frame = await future
            if not self.is_current(frame):
                raise ScreenShareError("cancelled")
            return frame
        except TimeoutError as exc:
            raise ScreenShareError("timeout") from exc
        except OSError as exc:
            raise ScreenShareError("cancelled") from exc
        finally:
            publisher.pending = None
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()  # A failed writer drain can leave a completed future.

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._clients.add(task)
        publisher = None
        test_notification = None
        try:
            if self._server is None or not _same_user(writer):
                return
            async with asyncio.timeout(4):
                raw = await reader.readline()
            if len(raw) > _HELLO_LINE_LIMIT:
                return
            hello = json.loads(raw)
            if (
                not isinstance(hello, dict)
                or hello.get("type") != "hello"
                or not isinstance(hello.get("label"), str)
                or not 0 < len(hello["label"]) <= 128
                or not isinstance(hello.get("test", False), bool)
            ):
                return
            if self._publisher is not None:
                _send(writer, {"type": "error", "reason": "busy"})
                await writer.drain()
                return
            publisher = _Publisher(reader, writer, uuid.uuid4().hex, hello.get("test", False))
            _send(writer, {"type": "ready"})
            self._publisher = publisher
            await writer.drain()
            if publisher.test_mode and self._on_test_share is not None:
                test_notification = asyncio.create_task(
                    self._notify_test_share(publisher.generation),
                    name="screen-share-test-notification",
                )

            while (payload := await _receive(reader)) is not None:
                if payload.get("type") == "stop":
                    break
                pending = publisher.pending
                if pending is None or payload.get("request_id") != pending[0] or pending[1].done():
                    continue
                future = pending[1]
                if payload.get("type") == "frame":
                    try:
                        frame = await asyncio.to_thread(_decode_frame, payload, publisher.generation)
                    except ScreenShareError as exc:
                        if not future.done():
                            future.set_exception(exc)
                    else:
                        if not future.done():
                            future.set_result(frame)
                elif payload.get("type") == "error":
                    future.set_exception(ScreenShareError("capture_failed"))
        except (TimeoutError, ValueError, OSError, RecursionError):
            pass
        finally:
            if publisher is not None and self._publisher is publisher:
                self._publisher = None
                if publisher.pending is not None:
                    future = publisher.pending[1]
                    if not future.done():
                        future.set_exception(ScreenShareError("cancelled"))
            writer.close()
            try:
                if test_notification is not None:
                    test_notification.cancel()
                    await asyncio.gather(test_notification, return_exceptions=True)
                with suppress(OSError):
                    await writer.wait_closed()
            finally:
                self._clients.discard(task)

    async def _notify_test_share(self, generation: str) -> None:
        callback = self._on_test_share
        if callback is None or self.lease_id != generation:
            return
        try:
            await callback(generation)
        except Exception:  # noqa: BLE001 - leave the share active if notification fails
            from src.kernel.logger import get_logger

            get_logger("screen_share").warning("Screen share test notification failed")
