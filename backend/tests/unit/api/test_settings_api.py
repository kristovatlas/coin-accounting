"""The settings routes (PLAN §2; THREAT_MODEL T-207, T-403, T-408): the time zone and the confirmation
threshold, through `services.settings.Settings`. Synthetic data only."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from coinacct.api.app import create_app
from coinacct.api.session import Sessions
from coinacct.services.settings import Settings
from coinacct.services.startup import NodeStatus
from coinacct.storage import settings
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader, transaction

from .asgi import PORT, Reply, call

TOKEN = "launch-token-for-tests"


class World:
    def __init__(self, tmp_path: Path, timeout: float = 5.0) -> None:
        d = tmp_path / "data"
        d.mkdir(mode=0o700)
        data = open_data_dir(str(d))
        self.db = open_db(data, timeout=timeout)
        record_chain(self.db, "regtest")
        self.app = create_app(
            port=PORT,
            sessions=Sessions(TOKEN),
            status=lambda: NodeStatus(online=False, chain="regtest", reasons=()),
            on_quit=lambda: None,
            settings=Settings(self.db, lambda: open_reader(data)),
        )
        session = call(self.app, "POST", "/api/session", json_body={"bootstrap": TOKEN}).json()["session"]
        self.auth = {"Authorization": f"Bearer {session}"}

    def post(self, body: Any) -> Reply:
        return call(self.app, "POST", "/api/settings/confirmations", headers=self.auth, json_body=body)

    def get(self) -> Reply:
        return call(self.app, "GET", "/api/settings", headers=self.auth)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    w = World(tmp_path)
    yield w
    w.db.close()


def test_the_settings_have_their_defaults_until_set_t207(world: World) -> None:
    reply = world.get()
    assert reply.status == 200
    assert reply.json() == {
        "time_zone": "UTC",
        "confirmations": 6,
        "price_proxy": None,
        "price_proxy_error": None,
    }


def test_the_confirmation_threshold_is_set_and_read_back_t207(world: World) -> None:
    settings.set_time_zone(world.db, "Europe/Berlin")
    reply = world.post({"confirmations": 3})
    assert (reply.status, reply.json()) == (200, {"confirmations": 3})
    assert world.get().json() == {
        "time_zone": "Europe/Berlin",
        "confirmations": 3,
        "price_proxy": None,
        "price_proxy_error": None,
    }
    assert settings.confirmations(world.db) == 3
    assert world.post({"confirmations": 100}).status == 200
    assert world.get().json()["confirmations"] == 100


@pytest.mark.parametrize("value", [0, -1, 101, 10**30])
def test_a_threshold_out_of_range_is_a_422_that_states_the_rule_t207_t403(world: World, value: int) -> None:
    world.post({"confirmations": 8})
    reply = world.post({"confirmations": value})
    assert reply.status == 422
    error = reply.json()["error"]
    assert error == "the confirmation threshold is a whole number from 1 to 100"
    assert world.get().json()["confirmations"] == 8


@pytest.mark.parametrize(
    "body",
    [
        {"confirmations": "6"},
        {"confirmations": 6.0},
        {"confirmations": True},
        {"confirmations": None},
        {},
        {"confirmations": 6, "time_zone": "UTC"},
        [6],
    ],
)
def test_a_body_that_isnt_a_whole_number_is_refused_t403(world: World, body: Any) -> None:
    reply = world.post(body)
    assert (reply.status, reply.json()) == (422, {"error": "invalid request"})
    assert world.get().json()["confirmations"] == 6


def test_a_damaged_stored_threshold_is_a_422_with_its_remedy_t408(world: World) -> None:
    world.db.execute("PRAGMA ignore_check_constraints = ON")
    world.db.execute("INSERT INTO setting (key, value) VALUES ('confirmations', '0')")
    world.db.execute("PRAGMA ignore_check_constraints = OFF")
    reply = world.get()
    assert reply.status == 422
    assert reply.json()["error"] == "the stored confirmation threshold is damaged (T-408): set it again"
    assert world.post({"confirmations": 6}).status == 200  # the remedy
    assert world.get().json()["confirmations"] == 6


def test_a_damaged_stored_time_zone_is_a_422_with_its_remedy_t408(world: World) -> None:
    world.db.execute("INSERT INTO setting (key, value) VALUES ('time_zone', 'Not/A_Zone')")
    reply = world.get()
    assert reply.status == 422 and "set the time zone again" in reply.json()["error"]
    assert "Not/A_Zone" not in reply.json()["error"]


@pytest.mark.parametrize(
    ("method", "path"), [("GET", "/api/settings"), ("POST", "/api/settings/confirmations")]
)
def test_the_settings_routes_need_a_session(world: World, method: str, path: str) -> None:
    assert call(world.app, method, path, json_body={"confirmations": 3}).status == 401
    assert settings.confirmations(world.db) == 6


def test_a_busy_db_is_a_503(tmp_path: Path) -> None:
    w = World(tmp_path, timeout=0.1)
    inside, release = threading.Event(), threading.Event()

    def holder() -> None:
        with transaction(w.db):
            inside.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    try:
        assert inside.wait(5)
        reply = w.post({"confirmations": 3})
        assert reply.status == 503 and "busy" in reply.json()["error"]
    finally:
        release.set()
        t.join(5)
    assert settings.confirmations(w.db) == 6
    w.db.close()


def test_sqlites_error_on_a_write_is_a_fixed_422(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(conn: sqlite3.Connection, value: int) -> None:
        e = sqlite3.OperationalError("disk I/O error in /secret/user.db")
        e.sqlite_errorname = "SQLITE_IOERR"
        raise e

    monkeypatch.setattr(settings, "set_confirmations", failing)
    reply = world.post({"confirmations": 3})
    assert (reply.status, reply.json()) == (
        422,
        {"error": "the user DB can't be used right now; see the log"},
    )
