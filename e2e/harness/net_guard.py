"""The E2E network guard (PLAN Verification, "End-to-end"; THREAT_MODEL T-305; #494): run the app's
launcher with an audit hook that records every connection, datagram, listening socket and name lookup
that isn't for loopback, and every child process, started through Python's audited socket, subprocess
and os calls, to a log in the E2E workdir. A spec asserts the log holds only its
first line, so a flow outside F1-F3 (architecture §5) fails the spec. The flows the E2E specs drive
need none: the chain node is on loopback, and price refreshes run only when the user starts one.

Run as `python -m harness.net_guard <log> <launcher argument>...`. Unlike the pytest socket guard
(`backend/tests/socket_guard.py`) it records rather than refuses, so the app behaves as it would for a
user; and its hook sees the socket calls asyncio makes too (the launcher pins uvicorn's `asyncio` loop,
never uvloop, whose libuv sockets bypass the audit events). Not covered: native code that calls the
C library's network functions directly, children started without an audit event (`multiprocessing`'s
spawn and forkserver modes), a socket the kernel binds implicitly (a listen or send without a
bind), and whatever runs before the hook goes on (interpreter start-up,
including `site` and `.pth` files), other interpreters in the process (each subinterpreter
has its own hooks), and `localhost` itself, which is trusted to resolve to loopback without a
resolver, as the pytest guard trusts it. An event whose arguments make the judgement fail (a
missing argument, a repr that raises) is logged as unjudged, so the spec fails but the app's call
goes on; a shape that still parses, such as a target moved to another position, is judged as
parsed and may pass unlogged. A failed
log write ends the app, so a finding can't be lost while the spec passes. Like the pytest guard, it
catches accidental phoning home, not malicious code in the process (R-4). Harness-only: never imported
by the app.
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
PROBE: Final = "net_guard.probe"  # a private audit event: only a live hook writes ARMED

# The audit events (Python's audit events table) and how to find each one's target.
_ADDRESS: Final = {"socket.connect": 1, "socket.sendto": 1, "socket.sendmsg": 1, "socket.bind": 1}
_HOST: Final = {"socket.getaddrinfo": 0, "socket.gethostbyname": 0, "socket.gethostbyaddr": 0}
_PROGRAM: Final = {"subprocess.Popen": 0, "os.exec": 0, "os.posix_spawn": 0, "os.spawn": 1, "os.system": 0}
WRITE_FAILED: Final = 97  # the exit status when a finding can't be logged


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


def _target(event: str, args: tuple[Any, ...]) -> tuple[str, object] | None:
    """A socket event's preposition and host, or None if it has none to judge (not a socket event, a
    connected socket's send, a local socket file, or a passive lookup)."""
    if event in _ADDRESS:
        sock, address = args[0], args[_ADDRESS[event]]
        if address is None or getattr(sock, "family", None) == getattr(socket, "AF_UNIX", None):
            return None
        return "to", address[0] if isinstance(address, tuple) and address else address  # bind: a listener
    if event in _HOST:
        host = args[_HOST[event]]
        return None if host is None else ("of", host)
    if event == "socket.getnameinfo":
        sockaddr = args[0]
        return "of", sockaddr[0] if isinstance(sockaddr, tuple) and sockaddr else sockaddr
    return None


def finding(event: str, args: tuple[Any, ...]) -> str | None:
    """What the log records for one audit event, or None if it's allowed."""
    if event in _PROGRAM:
        return f"{event}: {args[_PROGRAM[event]]!r}"
    if event in ("os.fork", "os.forkpty"):
        return event  # no arguments; the child keeps this hook and the log
    target = _target(event, args)
    if target is None or is_loopback(target[1]):
        return None
    return f"{event} {target[0]} {target[1]!r}"


def _unjudged(event: str, args: tuple[Any, ...], error: BaseException) -> str:
    """The line for an event the guard couldn't judge. It names the error's and the arguments' types,
    never their reprs (the app's code, and maybe what raised); a type's name can run the app's code
    too (a metaclass), so a failure there leaves a fixed line instead."""
    try:
        types = ", ".join(type(a).__name__ for a in args)
        return f"{event}: the guard couldn't judge it ({type(error).__name__}; arguments: {types or 'none'})"
    except Exception:  # a name that raised: the fixed line
        return f"{event}: the guard couldn't judge it"


def hook(fd: int, die: Callable[[int], object] = os._exit) -> Callable[[str, tuple[Any, ...]], None]:
    def record(event: str, args: tuple[Any, ...]) -> None:
        try:
            line = ARMED.rstrip("\n") if event == PROBE else finding(event, args)
        except Exception as e:  # any error raised here would refuse the app's own call
            # An argument shape the guard doesn't know (a future CPython's): record that the event
            # went unjudged, so the spec fails, rather than raise into the app's call and log nothing.
            line = _unjudged(event, args, e)
        if line is not None:
            data = (line + "\n").encode("utf-8", "backslashreplace")  # each target is a repr: one line
            try:
                written = os.write(fd, data)
            except OSError:
                written = -1
            if written != len(data):
                # An error raised here would reach the app's own call, which may swallow it: end the
                # app instead, so the spec fails rather than pass on a lost finding.
                die(WRITE_FAILED)

    return record


def main(argv: list[str]) -> None:
    log, launcher_args = Path(argv[0]), argv[1:]
    # Opened before the hook is on, and written with os.write, so recording never re-enters it.
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
    sys.addaudithook(hook(fd))  # can't be removed: it lasts as long as the process
    # sys.addaudithook can fail silently (an earlier hook may refuse it): the armed line comes from
    # the hook itself, so a log without it means no guard, and the spec fails.
    sys.audit(PROBE)
    sys.argv = ["coinacct.launcher", *launcher_args]
    runpy.run_module("coinacct.launcher", run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main(sys.argv[1:])
