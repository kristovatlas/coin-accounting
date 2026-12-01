"""The E2E network guard (PLAN Verification, "End-to-end"; THREAT_MODEL T-305; #494): run the app's
launcher with an audit hook that records every connection, datagram and name lookup that isn't for
loopback, and every child process, to a log in the E2E workdir. A spec asserts the log holds only its
first line, so a flow outside F1-F3 (architecture §5) fails the spec. The flows the E2E specs drive
need none: the chain node is on loopback, and price refreshes run only when the user starts one.

Run as `python -m harness.net_guard <log> <launcher argument>...`. Unlike the pytest socket guard
(`backend/tests/socket_guard.py`) it records rather than refuses, so the app behaves as it would for a
user; and its hook sees the C-level socket calls asyncio makes too. Like that guard, it catches
accidental phoning home, not malicious code in the process (R-4). Harness-only: never imported by the app.
"""

from __future__ import annotations

import ipaddress
import os
import runpy
import socket
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

ARMED: Final = "net_guard: armed\n"

# The audit events (Python's audit events table) and how to find each one's target.
_ADDRESS: Final = {"socket.connect": 1, "socket.sendto": 1, "socket.sendmsg": 1}
_HOST: Final = {"socket.getaddrinfo": 0, "socket.gethostbyname": 0, "socket.gethostbyaddr": 0}


def is_loopback(host: object) -> bool:
    """The pytest socket guard's rule (`backend/tests/socket_guard.py`): a loopback address, or
    `localhost`, which resolves without asking a resolver (RFC 6761 §6.3)."""
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str):
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def finding(event: str, args: tuple[Any, ...]) -> str | None:
    """What the log records for one audit event, or None if it's allowed."""
    if event in _ADDRESS:
        sock, address = args[0], args[_ADDRESS[event]]
        if address is None or getattr(sock, "family", None) == getattr(socket, "AF_UNIX", None):
            return None  # a connected socket's send, or a local socket file: no network
        host = address[0] if isinstance(address, tuple) and address else address
        return None if is_loopback(host) else f"{event} to {host!r}"
    if event in _HOST:
        host = args[_HOST[event]]
        return None if host is None or is_loopback(host) else f"{event} of {host!r}"
    if event == "socket.getnameinfo":
        sockaddr = args[0]
        host = sockaddr[0] if isinstance(sockaddr, tuple) and sockaddr else sockaddr
        return None if is_loopback(host) else f"{event} of {host!r}"
    if event in ("subprocess.Popen", "os.exec", "os.posix_spawn", "os.spawn", "os.system"):
        return f"{event}: {args[0]!r}"
    return None


def hook(fd: int) -> Callable[[str, tuple[Any, ...]], None]:
    def record(event: str, args: tuple[Any, ...]) -> None:
        line = finding(event, args)
        if line is not None:
            os.write(fd, (line + "\n").encode("utf-8", "backslashreplace"))  # each target is a repr: one line

    return record


def main(argv: list[str]) -> None:
    log, launcher_args = Path(argv[0]), argv[1:]
    # Opened before the hook is on, and written with os.write, so recording never re-enters it.
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
    os.write(fd, ARMED.encode())
    sys.addaudithook(hook(fd))  # can't be removed: it lasts as long as the process
    sys.argv = ["coinacct.launcher", *launcher_args]
    runpy.run_module("coinacct.launcher", run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main(sys.argv[1:])
