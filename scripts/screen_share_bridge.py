"""Relay an authenticated SSH session to Elysium's private screen-share socket."""

from __future__ import annotations

import os
import select
import socket
import stat
import sys
from pathlib import Path


def _socket_path() -> Path:
    return Path("/tmp") / f"elysium-screen-{os.getuid()}" / "share.sock"


def _write_all(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        view = view[os.write(fd, view):]


def relay(path: Path) -> None:
    uid = os.getuid()
    directory, endpoint = path.parent.lstat(), path.lstat()
    if (
        not stat.S_ISDIR(directory.st_mode)
        or directory.st_uid != uid
        or stat.S_IMODE(directory.st_mode) != 0o700
        or not stat.S_ISSOCK(endpoint.st_mode)
        or endpoint.st_uid != uid
        or stat.S_IMODE(endpoint.st_mode) != 0o600
    ):
        raise OSError("unsafe screen share endpoint")

    stdin = sys.stdin.fileno()
    stdout = sys.stdout.fileno()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.connect(str(path))
        inputs = [stdin, peer]
        while True:
            ready, _, _ = select.select(inputs, [], [])
            if peer in ready:
                payload = peer.recv(65_536)
                if not payload:
                    return
                _write_all(stdout, payload)
            if stdin in ready:
                payload = os.read(stdin, 65_536)
                if payload:
                    peer.sendall(payload)
                else:
                    inputs.remove(stdin)
                    peer.shutdown(socket.SHUT_WR)


def main() -> int:
    try:
        relay(_socket_path())
    except OSError:
        print("Elysium screen share is unavailable.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
