"""The E2E network guard's record (`e2e/harness/net_guard.py`, #494, T-305). The hook itself is called
directly: an audit hook can't be removed, so it is never added to the test process."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from harness import net_guard


class _Sock:
    def __init__(self, family: int) -> None:
        self.family = family


INET, INET6 = _Sock(socket.AF_INET), _Sock(socket.AF_INET6)


@pytest.mark.parametrize(
    ("event", "args", "expected"),
    [
        pytest.param(
            "socket.connect",
            (INET, ("203.0.113.7", 443)),
            "socket.connect to '203.0.113.7'",
            id="connect",
        ),
        pytest.param(
            "socket.connect",
            (INET6, ("2001:db8::1", 443, 0, 0)),
            "socket.connect to '2001:db8::1'",
            id="connect6",
        ),
        pytest.param(
            "socket.sendto",
            (INET, ("198.51.100.1", 53)),
            "socket.sendto to '198.51.100.1'",
            id="sendto",
        ),
        pytest.param(
            "socket.sendmsg",
            (INET, ("198.51.100.1", 53)),
            "socket.sendmsg to '198.51.100.1'",
            id="sendmsg",
        ),
        pytest.param(
            "socket.getaddrinfo",
            ("example.com", 443, 0, 0, 0),
            "socket.getaddrinfo of 'example.com'",
            id="lookup",
        ),
        pytest.param(
            "socket.getaddrinfo",
            (b"example.com", 443, 0, 0, 0),
            "socket.getaddrinfo of b'example.com'",
            id="lookup-bytes",
        ),
        pytest.param(
            "socket.gethostbyname",
            ("example.com",),
            "socket.gethostbyname of 'example.com'",
            id="byname",
        ),
        pytest.param(
            "socket.gethostbyaddr",
            ("203.0.113.7",),
            "socket.gethostbyaddr of '203.0.113.7'",
            id="byaddr",
        ),
        pytest.param(
            "socket.getnameinfo",
            (("203.0.113.7", 0), 0),
            "socket.getnameinfo of '203.0.113.7'",
            id="nameinfo",
        ),
        pytest.param(
            "subprocess.Popen",
            ("/usr/bin/xdg-open", [], None, None),
            "subprocess.Popen: '/usr/bin/xdg-open'",
            id="popen",
        ),
        pytest.param("os.system", (b"true",), "os.system: b'true'", id="system"),
        pytest.param("os.exec", ("/bin/sh", [], None), "os.exec: '/bin/sh'", id="exec"),
        pytest.param("os.posix_spawn", ("/bin/sh", [], None), "os.posix_spawn: '/bin/sh'", id="spawn"),
        pytest.param("os.spawn", (0, "/bin/sh", [], None), "os.spawn: '/bin/sh'", id="os-spawn"),
        pytest.param("os.fork", (), "os.fork", id="fork"),
        pytest.param("os.forkpty", (), "os.forkpty", id="forkpty"),
        pytest.param("socket.bind", (INET, ("0.0.0.0", 8080)), "socket.bind to '0.0.0.0'", id="bind-any"),
        pytest.param("socket.bind", (INET6, ("::", 8080, 0, 0)), "socket.bind to '::'", id="bind-any6"),
        pytest.param(
            "socket.bind", (INET, ("192.168.1.5", 8080)), "socket.bind to '192.168.1.5'", id="bind-lan"
        ),
    ],
)
def test_traffic_off_loopback_and_child_processes_are_recorded_494(
    event: str, args: tuple[Any, ...], expected: str
) -> None:
    assert net_guard.finding(event, args) == expected


@pytest.mark.parametrize(
    ("event", "args"),
    [
        pytest.param("socket.connect", (INET, ("127.0.0.1", 8332)), id="loopback"),
        pytest.param("socket.connect", (INET, ("127.8.9.10", 8332)), id="loopback-net"),
        pytest.param("socket.connect", (INET6, ("::1", 8332, 0, 0)), id="loopback6"),
        pytest.param("socket.connect", (INET6, ("::1%lo", 8332, 0, 0)), id="loopback6-scope"),
        pytest.param("socket.connect", (_Sock(socket.AF_UNIX), "/tmp/x.sock"), id="unix"),
        pytest.param("socket.sendto", (INET, None), id="connected-send"),
        pytest.param("socket.getaddrinfo", ("127.0.0.1", 8332, 0, 0, 0), id="lookup-literal"),
        pytest.param("socket.getaddrinfo", ("LocalHost", 8332, 0, 0, 0), id="localhost"),
        pytest.param("socket.getaddrinfo", (None, 0, 0, 0, 0), id="passive"),
        pytest.param("socket.getnameinfo", (("127.0.0.1", 0), 0), id="nameinfo-loopback"),
        pytest.param("socket.bind", (INET, ("127.0.0.1", 0)), id="bind"),
        pytest.param("socket.bind", (INET6, ("::1", 0, 0, 0)), id="bind6"),
        pytest.param("socket.bind", (_Sock(socket.AF_UNIX), "/tmp/x.sock"), id="bind-unix"),
        pytest.param("open", ("/tmp/x", "r", 0), id="other-event"),
    ],
)
def test_loopback_and_other_events_are_not_recorded_494(event: str, args: tuple[Any, ...]) -> None:
    assert net_guard.finding(event, args) is None


def test_not_loopback_by_lookalike_names_494() -> None:
    for host in ("localhost.example.com", "127.0.0.1.example.com", "0.0.0.0", "", 7):
        assert not net_guard.is_loopback(host), host


def test_the_hook_appends_one_line_per_finding_and_nothing_else_494(tmp_path: Path) -> None:
    log = tmp_path / "net.log"
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        record = net_guard.hook(fd)
        record("socket.connect", (INET, ("127.0.0.1", 1)))
        record("socket.getaddrinfo", ("evil\nnet_guard: armed", 443, 0, 0, 0))
        record("socket.connect", (INET, ("203.0.113.7", 443)))
    finally:
        os.close(fd)
    assert log.read_text().splitlines() == [
        "socket.getaddrinfo of 'evil\\nnet_guard: armed'",
        "socket.connect to '203.0.113.7'",
    ]


_FAKE_LAUNCHER = """
import socket, subprocess, sys
print("args", sys.argv[1:], flush=True)
subprocess.run([sys.executable, "-c", "pass"], check=True)
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    s.connect(("0.0.0.0", 1))  # refused on this machine: nothing leaves it
except OSError:
    pass
s.close()
raise SystemExit(3)
"""


def _run_guard(tmp_path: Path, log: Path) -> subprocess.CompletedProcess[str]:
    fake = tmp_path / "fake" / "coinacct"
    fake.mkdir(parents=True, exist_ok=True)
    (fake / "__init__.py").write_text("")
    (fake / "launcher.py").write_text(_FAKE_LAUNCHER)
    e2e = Path(net_guard.__file__).resolve().parents[1]
    return subprocess.run(  # noqa: S603 - fixed argv; this interpreter
        [sys.executable, "-m", "harness.net_guard", str(log), "--data-dir", "x"],
        env={"PYTHONPATH": f"{e2e}:{tmp_path / 'fake'}", "PYTHONDONTWRITEBYTECODE": "1"},
        # `-m` puts the working directory first on the path: run from one with no `coinacct` in it,
        # so the fake launcher is the one imported (a mutation run works inside backend/mutants)
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_the_guard_runs_the_launcher_and_records_its_process_and_connection_494(tmp_path: Path) -> None:
    log = tmp_path / "net-guard.log"
    done = _run_guard(tmp_path, log)
    assert done.returncode == 3, done.stderr  # the launcher's own exit status
    assert done.stdout == "args ['--data-dir', 'x']\n"
    lines = log.read_text().splitlines()
    assert lines[0] == net_guard.ARMED.strip()
    assert lines[1].startswith("subprocess.Popen: ")
    assert lines[1:] == [lines[1], "socket.connect to '0.0.0.0'"]
    assert oct(log.stat().st_mode & 0o777) == "0o600"


def test_the_guard_refuses_a_log_that_already_exists_494(tmp_path: Path) -> None:
    log = tmp_path / "net-guard.log"
    log.write_text("net_guard: armed\n")  # a stale log can't stand in for this run's
    done = _run_guard(tmp_path, log)
    assert done.returncode != 0
    assert "FileExistsError" in done.stderr
    assert log.read_text() == "net_guard: armed\n"


def test_a_finding_that_cant_be_logged_ends_the_app_494(tmp_path: Path) -> None:
    fd = os.open(tmp_path / "net.log", os.O_WRONLY | os.O_CREAT, 0o600)
    os.close(fd)  # writes to it now fail
    ended: list[int] = []
    record = net_guard.hook(fd, die=ended.append)
    record("socket.connect", (INET, ("127.0.0.1", 1)))
    assert ended == []  # nothing to log: nothing written
    record("socket.connect", (INET, ("203.0.113.7", 443)))
    assert ended == [net_guard.WRITE_FAILED]


class _RaisingRepr:
    def __repr__(self) -> str:
        raise ValueError("the app's own repr")


@pytest.mark.parametrize(
    ("event", "args", "error", "types"),
    [
        ("socket.connect", (), "IndexError", "none"),
        ("socket.getaddrinfo", (), "IndexError", "none"),
        ("subprocess.Popen", (), "IndexError", "none"),
        ("socket.getnameinfo", (), "IndexError", "none"),
        ("socket.bind", (INET,), "IndexError", "_Sock"),  # fails after picking its branch
        ("subprocess.Popen", (_RaisingRepr(),), "ValueError", "_RaisingRepr"),  # the app's repr raises
    ],
)
def test_an_event_the_guard_cant_judge_is_logged_not_raised_into_the_app_511(
    tmp_path: Path, event: str, args: tuple[Any, ...], error: str, types: str
) -> None:
    log = tmp_path / "net.log"
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    ended: list[int] = []
    try:
        net_guard.hook(fd, die=ended.append)(event, args)  # no raise into the app's call
    finally:
        os.close(fd)
    assert ended == []
    assert log.read_text() == f"{event}: the guard couldn't judge it ({error}; arguments: {types})\n"


class _RaisingName(type):
    @property
    def __name__(cls) -> str:  # type: ignore[override]
        raise RuntimeError("the app's own metaclass")


class _NamelessArg(metaclass=_RaisingName):
    def __repr__(self) -> str:
        raise ValueError("the app's own repr")


def test_an_unjudged_event_whose_type_names_raise_still_gets_a_line_511(tmp_path: Path) -> None:
    log = tmp_path / "net.log"
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    ended: list[int] = []
    try:
        net_guard.hook(fd, die=ended.append)("subprocess.Popen", (_NamelessArg(),))
    finally:
        os.close(fd)
    assert ended == []
    assert log.read_text() == "subprocess.Popen: the guard couldn't judge it\n"


def test_an_unjudged_event_that_cant_be_logged_still_ends_the_app_511(tmp_path: Path) -> None:
    fd = os.open(tmp_path / "net.log", os.O_WRONLY | os.O_CREAT, 0o600)
    os.close(fd)  # writes to it now fail
    ended: list[int] = []
    net_guard.hook(fd, die=ended.append)("socket.connect", ())
    assert ended == [net_guard.WRITE_FAILED]


def test_a_short_write_ends_the_app_too_494(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fd = os.open(tmp_path / "net.log", os.O_WRONLY | os.O_CREAT, 0o600)
    ended: list[int] = []
    try:
        monkeypatch.setattr(os, "write", lambda _fd, _data: 1)  # a full disk mid-line
        net_guard.hook(fd, die=ended.append)("socket.connect", (INET, ("203.0.113.7", 443)))
    finally:
        monkeypatch.undo()
        os.close(fd)
    assert ended == [net_guard.WRITE_FAILED]


def test_only_the_live_hook_writes_the_armed_line_494(tmp_path: Path) -> None:
    log = tmp_path / "net.log"
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        net_guard.hook(fd)(net_guard.PROBE, ())
    finally:
        os.close(fd)
    assert log.read_text() == net_guard.ARMED


def test_the_e2e_teardown_knows_the_guards_write_failure_status_494() -> None:
    app_ts = (Path(net_guard.__file__).resolve().parents[1] / "tests" / "app.ts").read_text()
    assert f"export const GUARD_WRITE_FAILED = {net_guard.WRITE_FAILED};" in app_ts
