"""The coin-tracing routes (ADR 0041 §1, §4; M6): tracking starts and lot links, through
`services.tracing.Tracing`. Synthetic data only."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from coinacct.api.app import create_app
from coinacct.api.session import Sessions
from coinacct.domain.chain import Outpoint, Tx, TxIn, TxOut
from coinacct.services.events import Events
from coinacct.services.startup import NodeStatus
from coinacct.services.tracing import Tracing
from coinacct.storage import accounts as ac
from coinacct.storage import chain_cache as cc
from coinacct.storage.chain_state import Tip, record_chain, set_tip
from coinacct.storage.datadir import DataDir, open_data_dir
from coinacct.storage.db import open_db, open_reader, transaction

from .asgi import PORT, Reply, call

TOKEN = "launch-token-for-tests"
NOW = "2026-10-14T12:00:00+00:00"
START = "2025-01-01T00:00:00Z"
TXID = "ab" * 32
BLOCK_TIME = datetime(2024, 3, 2, 23, 30, tzinfo=UTC)
OTHER = "cd" * 32


class Failing:
    """A connection whose statements starting with `prefix` raise SQLite's error `code`."""

    def __init__(self, conn: sqlite3.Connection, prefix: str, code: str) -> None:
        self.conn, self.prefix, self.code = conn, prefix, code

    @property
    def in_transaction(self) -> bool:
        return self.conn.in_transaction

    def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
        if sql.startswith(self.prefix):
            e = sqlite3.OperationalError(f"disk I/O error in /secret/user.db near {TXID}")
            e.sqlite_errorname = self.code
            raise e
        return self.conn.execute(sql, params)

    def close(self) -> None:
        self.conn.close()


class World:
    def __init__(self, tmp_path: Path, timeout: float = 5.0, failing: tuple[str, str] | None = None) -> None:
        d = tmp_path / "data"
        d.mkdir(mode=0o700)
        data = open_data_dir(str(d))
        self.db = open_db(data, timeout=timeout)
        record_chain(self.db, "regtest")
        self.wallet = ac.add_tax_account(self.db, "Wallet", "self_custody")
        exchange = ac.add_entity(self.db, "Some exchange", "exchange")
        self.exchange = ac.add_tax_account(self.db, "Exchange", "custodial", entity_id=exchange)
        self.app = create_app(
            port=PORT,
            sessions=Sessions(TOKEN),
            status=lambda: NodeStatus(online=False, chain="regtest", reasons=()),
            on_quit=lambda: None,
            events=Events(self.db, lambda: open_reader(data), now=lambda: NOW),
            tracing=self._tracing(data, failing),
        )
        session = call(self.app, "POST", "/api/session", json_body={"bootstrap": TOKEN}).json()["session"]
        self.auth = {"Authorization": f"Bearer {session}"}

    def _tracing(self, data: DataDir, failing: tuple[str, str] | None) -> Tracing:
        if failing is None:
            return Tracing(self.db, lambda: open_reader(data), now=lambda: NOW)
        prefix, code = failing  # the writer and every reader fail so
        writer = cast(sqlite3.Connection, Failing(self.db, prefix, code))
        return Tracing(
            writer, lambda: cast(sqlite3.Connection, Failing(open_reader(data), prefix, code)), lambda: NOW
        )

    def post(self, path: str, body: dict[str, Any]) -> Reply:
        return call(self.app, "POST", path, headers=self.auth, json_body=body)

    def get(self, path: str) -> Reply:
        return call(self.app, "GET", path, headers=self.auth)

    def bought(self) -> int:
        body = {
            "kind": "buy",
            "account": self.wallet,
            "at": "2025-03-01T12:00:00Z",
            "sats": 1000,
            "usd": "10.00",
        }
        event_id: int = self.post("/api/events", body).json()["id"]
        return event_id

    def logged(self, kind: str) -> list[tuple[str, str, str]]:
        return self.db.execute(
            "SELECT at, subject, origin FROM change_log WHERE kind = ? ORDER BY id", (kind,)
        ).fetchall()

    def log_size(self) -> int:
        count: int = self.db.execute("SELECT count(*) FROM change_log").fetchone()[0]
        return count


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    w = World(tmp_path)
    yield w
    w.db.close()


def test_a_tracking_start_is_set_replaced_listed_and_cleared_t408(world: World) -> None:
    assert world.get("/api/tracking-starts").json() == {"tracking_starts": []}
    reply = world.post("/api/tracking-starts", {"account": world.wallet, "start": START})
    assert (reply.status, reply.json()) == (200, {"account": world.wallet})
    later = "2025-06-01T02:00:00+02:00"
    assert world.post("/api/tracking-starts", {"account": world.wallet, "start": later}).status == 200
    assert world.get("/api/tracking-starts").json() == {
        "tracking_starts": [
            {"account": world.wallet, "start": "2025-06-01T00:00:00+00:00", "entered_at": NOW}  # in UTC
        ]
    }
    assert world.post("/api/tracking-starts/clear", {"account": world.wallet}).status == 200
    assert world.get("/api/tracking-starts").json() == {"tracking_starts": []}
    assert world.logged("tracking_start") == [(NOW, str(world.wallet), "user")] * 3


def test_a_link_is_added_listed_and_removed_as_the_users_t408(world: World) -> None:
    event = world.bought()
    reply = world.post("/api/events/links", {"id": event, "txid": TXID, "vout": 2**32 - 1, "sats": 600})
    assert (reply.status, reply.json()) == (201, {"id": event})
    assert world.get(f"/api/events/links?event_id={event}").json() == {
        "id": event,
        "links": [{"txid": TXID, "vout": 2**32 - 1, "sats": 600, "source": "user", "linked_at": NOW}],
    }
    removed = world.post("/api/events/links/remove", {"id": event, "txid": TXID, "vout": 2**32 - 1})
    assert (removed.status, removed.json()) == (200, {"id": event})
    assert world.get(f"/api/events/links?event_id={event}").json() == {"id": event, "links": []}
    subject = f"{event}:{TXID}:{2**32 - 1}"
    assert world.logged("lot_link") == [(NOW, subject, "user")] * 2


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/tracking-starts"),
        ("POST", "/api/tracking-starts"),
        ("POST", "/api/tracking-starts/clear"),
        ("GET", "/api/events/links?event_id=1"),
        ("POST", "/api/events/links"),
        ("POST", "/api/events/links/remove"),
    ],
)
def test_every_route_needs_a_session_t104(world: World, method: str, path: str) -> None:
    assert call(world.app, method, path, json_body={}).status == 401


@pytest.mark.parametrize(
    "body",
    [
        {"start": "2025-01-01T00:00:00"},  # no time zone
        {"start": "2025-01-01"},  # a date isn't a moment
        {"start": 1735689600},  # no Unix time
        {"start": "1735689600"},
        {"start": "0001-01-01T00:00:00+05:00"},  # at the calendar's edge
        {"start": "2009-01-02T00:00:00Z"},  # before the genesis block
        {"start": "2026-10-14T12:00:01Z"},  # later than now
        {"account": True},  # strict: no bool for an id
        {"account": "1"},
        {"account": 0},
        {"extra": 1},
    ],
)
def test_an_invalid_tracking_start_is_refused_without_echoing_it(world: World, body: dict[str, Any]) -> None:
    reply = world.post("/api/tracking-starts", {"account": world.wallet, "start": START, **body})
    assert reply.status == 422
    assert all(str(v).encode() not in reply.body for v in body.values() if v not in (True, 0, 1))
    assert world.get("/api/tracking-starts").json() == {"tracking_starts": []}
    assert world.log_size() == 0


def test_only_a_known_self_custody_account_has_a_tracking_start(world: World) -> None:
    for account in (world.exchange, 9999):
        reply = world.post("/api/tracking-starts", {"account": account, "start": START})
        assert reply.status == 422 and b"9999" not in reply.body
    assert world.post("/api/tracking-starts/clear", {"account": True}).status == 422
    assert world.log_size() == 0


def test_clearing_refuses_an_unknown_or_custodial_account_as_setting_does(world: World) -> None:
    for account, message in (
        (world.exchange, "only a self-custody account has a tracking start"),
        (9999, "no such account"),
    ):
        reply = world.post("/api/tracking-starts/clear", {"account": account})
        assert (reply.status, reply.json()) == (422, {"error": message})
    assert world.log_size() == 0


def test_without_the_service_there_are_no_tracing_routes() -> None:
    app = create_app(
        port=PORT,
        sessions=Sessions(TOKEN),
        status=lambda: NodeStatus(online=False, chain="regtest", reasons=()),
        on_quit=lambda: None,
    )
    session = call(app, "POST", "/api/session", json_body={"bootstrap": TOKEN}).json()["session"]
    assert (
        call(app, "GET", "/api/tracking-starts", headers={"Authorization": f"Bearer {session}"}).status == 404
    )


@pytest.mark.parametrize(
    "body",
    [
        {"txid": TXID.upper()},  # lowercase hex only
        {"txid": TXID[:-2]},
        {"txid": OTHER + "00"},
        {"vout": -1},
        {"vout": 2**32},
        {"vout": True},  # strict: no bool for an int
        {"vout": "0"},
        {"sats": 0},
        {"sats": True},
        {"sats": "600"},
        {"sats": 401_000_000_000_000_000},  # past the supply
        {"id": True},
        {"source": "record"},  # a link added here is the user's
    ],
)
def test_an_invalid_link_is_refused_without_echoing_it(world: World, body: dict[str, Any]) -> None:
    event = world.bought()
    before = world.log_size()
    reply = world.post("/api/events/links", {"id": event, "txid": TXID, "vout": 0, "sats": 600, **body})
    assert reply.status == 422
    assert TXID.encode() not in reply.body.lower() and OTHER.encode() not in reply.body
    assert world.get(f"/api/events/links?event_id={event}").json()["links"] == []
    assert world.log_size() == before


def test_a_link_storage_refuses_gets_its_fixed_message(world: World) -> None:
    event = world.bought()
    world.post("/api/events/links", {"id": event, "txid": TXID, "vout": 0, "sats": 600})
    before = world.log_size()
    for path, body in (
        ("/api/events/links", {"id": event, "txid": OTHER, "vout": 0, "sats": 1}),  # another transaction
        ("/api/events/links", {"id": event, "txid": TXID, "vout": 1, "sats": 401}),  # more than arrived
        ("/api/events/links", {"id": event, "txid": TXID, "vout": 0, "sats": 1}),  # linked already
        ("/api/events/links/remove", {"id": event, "txid": TXID, "vout": 7}),  # not linked
    ):
        reply = world.post(path, body)
        assert reply.status == 422
        assert TXID.encode() not in reply.body and OTHER.encode() not in reply.body
    sale = {"kind": "sell", "account": world.exchange, "at": "2025-03-01T12:00:00Z", "sats": 1, "usd": "1.00"}
    sold = world.post("/api/events", sale).json()["id"]
    reply = world.post("/api/events/links", {"id": sold, "txid": TXID, "vout": 0, "sats": 1})
    assert reply.status == 422 and b"arrival into a self-custody account" in reply.body
    assert world.log_size() == before + 1  # only the sale


def test_an_unknown_event_is_not_found(world: World) -> None:
    assert world.get("/api/events/links?event_id=12345").status == 404
    assert world.post("/api/events/links", {"id": 12345, "txid": TXID, "vout": 0, "sats": 1}).status == 404
    assert world.post("/api/events/links/remove", {"id": 12345, "txid": TXID, "vout": 0}).status == 404


@pytest.mark.parametrize("query", ["", "?event_id=0", "?event_id=true", "?event_id=x", f"?event_id={2**63}"])
def test_the_links_event_id_is_a_row_id(world: World, query: str) -> None:
    assert world.get(f"/api/events/links{query}").status == 422


def test_a_damaged_stored_record_is_a_422_with_the_remedy_t408(world: World) -> None:
    event = world.bought()
    world.post("/api/tracking-starts", {"account": world.wallet, "start": START})
    world.post("/api/events/links", {"id": event, "txid": TXID, "vout": 0, "sats": 600})
    world.db.execute("DROP TRIGGER tracking_start_is_replaced_never_edited")  # damage past the schema
    world.db.execute("UPDATE tracking_start SET start = '2025-13-01T00:00:00+00:00'")
    world.db.execute("UPDATE event SET usd = '1.001'")
    remedy = {"error": "a stored tracking record is damaged (T-408): restore the user DB from a backup"}
    reply = world.get("/api/tracking-starts")
    assert (reply.status, reply.json()) == (422, remedy)
    reply = world.get(f"/api/events/links?event_id={event}")
    assert reply.status == 422
    assert reply.json() == {"error": "a stored event is damaged (T-408): restore the user DB from a backup"}


def test_a_busy_db_is_a_503(tmp_path: Path) -> None:
    w = World(tmp_path, timeout=0.1)
    event = w.bought()
    inside, release = threading.Event(), threading.Event()

    def holder() -> None:
        with transaction(w.db):
            inside.set()
            release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    try:
        assert inside.wait(5)
        for path, body in (
            ("/api/tracking-starts", {"account": w.wallet, "start": START}),
            ("/api/tracking-starts/clear", {"account": w.wallet}),
            ("/api/events/links", {"id": event, "txid": TXID, "vout": 0, "sats": 1}),
            ("/api/events/links/remove", {"id": event, "txid": TXID, "vout": 0}),
            ("/api/block-times", {"txid": TXID, "at": "2024-03-03T00:30:00Z"}),  # #479
            ("/api/block-times/withdraw", {"id": 1}),
        ):
            reply = w.post(path, body)
            assert reply.status == 503 and "busy" in reply.json()["error"]
    finally:
        release.set()
        t.join(5)
        w.db.close()


@pytest.mark.parametrize(
    ("code", "status", "error"),
    [
        ("SQLITE_BUSY", 503, "the user DB is busy; try again in a moment"),
        ("SQLITE_IOERR_READ", 422, "the user DB can't be used right now; see the log"),
        (
            "SQLITE_CORRUPT",
            422,
            "a stored tracking record is damaged (T-408): restore the user DB from a backup",
        ),
    ],
)
@pytest.mark.parametrize("prefix", ["BEGIN", "SELECT", "COMMIT"])
def test_a_sqlite_error_is_a_503_or_a_fixed_422_never_a_500(
    tmp_path: Path, prefix: str, code: str, status: int, error: str
) -> None:
    w = World(tmp_path, failing=(prefix, code))
    try:
        event = w.bought()
        for reply in (
            w.get("/api/tracking-starts"),
            w.get(f"/api/events/links?event_id={event}"),
            w.post("/api/tracking-starts", {"account": w.wallet, "start": START}),
            w.post("/api/tracking-starts/clear", {"account": w.wallet}),
            w.post("/api/events/links", {"id": event, "txid": TXID, "vout": 0, "sats": 1}),
        ):
            assert (reply.status, reply.json()) == (status, {"error": error})
        assert w.log_size() == 1  # only the buy
    finally:
        w.db.close()


# Block time overrides (ADR 0046 §6; T-408, T-403)


def _cached(world: World) -> str:
    """A stranger's transaction, cached confirmed in block 120 at 23:30 on 2 March 2024; no log rows."""
    tip = Tip(f"{10_200:064x}", 200)
    set_tip(world.db, tip)
    tx = Tx(
        TXID,
        f"{10_120:064x}",
        81,
        int(BLOCK_TIME.timestamp()),
        (TxIn(Outpoint(OTHER, 0), 0, None),),
        (TxOut(4_900, "0014" + "33" * 20, "witness_v0_keyhash"),),
    )
    cc.put_tx(world.db, tx, 120, tip)
    return TXID


def test_a_block_time_override_is_set_listed_and_withdrawn_as_the_users_t408(world: World) -> None:
    txid = _cached(world)
    reply = world.post("/api/block-times", {"txid": txid, "at": "2024-03-03T01:30:00+01:00"})
    assert reply.status == 201
    new = reply.json()["id"]
    [held] = world.get("/api/block-times").json()["block_times"]
    assert (held["id"], held["txid"], held["at"], held["made_at"]) == (
        new,
        txid,
        "2024-03-03T00:30:00+00:00",  # in UTC
        NOW,
    )
    # #479: the cached block's own time, and whether the override applies there
    assert (held["block_time"], held["applies"], held["not_applying"]) == (BLOCK_TIME.isoformat(), True, None)
    assert world.post("/api/block-times/withdraw", {"id": new}).json() == {"id": new}
    assert world.get("/api/block-times").json() == {"block_times": []}
    assert [s for _, s, _ in world.logged("override")] == [txid, txid]


@pytest.mark.parametrize(
    "body",
    [
        {"at": "2024-03-03T00:30:00"},  # no time zone
        {"at": "2024-03-03T00:30:00.5Z"},  # not whole seconds
        {"at": "2024-03-03T01:30:01Z"},  # more than two hours off
        {"at": 1709425800},  # no Unix time
        {"txid": "ef" * 32},  # not cached
        {"txid": "AB" * 32},
        {"extra": 1},
    ],
)
def test_an_invalid_block_time_override_is_refused_without_echoing_it(
    world: World, body: dict[str, Any]
) -> None:
    txid = _cached(world)
    reply = world.post("/api/block-times", {"txid": txid, "at": "2024-03-03T00:30:00Z", **body})
    assert reply.status == 422
    assert all(str(v).encode() not in reply.body for v in body.values())
    assert world.get("/api/block-times").json() == {"block_times": []}
    assert world.log_size() == 0


def test_a_new_override_replaces_the_holding_one_479(world: World) -> None:
    """One override per transaction: setting another withdraws the first, in the same transaction; both
    are logged, and only the new one is listed."""
    txid = _cached(world)
    first = world.post("/api/block-times", {"txid": txid, "at": "2024-03-03T00:30:00Z"}).json()["id"]
    second = world.post("/api/block-times", {"txid": txid, "at": "2024-03-03T00:45:00Z"}).json()["id"]
    assert second != first
    [held] = world.get("/api/block-times").json()["block_times"]
    assert (held["id"], held["at"], held["applies"]) == (second, "2024-03-03T00:45:00+00:00", True)
    assert world.post("/api/block-times/withdraw", {"id": first}).status == 422  # no longer holds
    assert [s for _, s, _ in world.logged("override")] == [txid, txid, txid]  # set, withdrawn, set


def test_an_override_a_reorg_moved_is_listed_as_not_applying_479(world: World) -> None:
    """ADR 0046 §6: the transaction is now in another block, so the override set against the old one no
    longer applies (the ledger blocks); the listing says so, with the block time it has now."""
    txid = _cached(world)
    world.post("/api/block-times", {"txid": txid, "at": "2024-03-03T00:30:00Z"})
    world.db.execute("DELETE FROM tx_cache WHERE txid = ?", (txid,))
    moved = BLOCK_TIME + timedelta(minutes=20)
    tip = Tip(f"{10_200:064x}", 200)
    cc.put_tx(
        world.db,
        Tx(
            TXID,
            f"{10_121:064x}",
            80,
            int(moved.timestamp()),
            (TxIn(Outpoint(OTHER, 0), 0, None),),
            (TxOut(4_900, "0014" + "33" * 20, "witness_v0_keyhash"),),
        ),
        121,
        tip,
    )
    [held] = world.get("/api/block-times").json()["block_times"]
    assert (held["block_time"], held["applies"], held["not_applying"]) == (moved.isoformat(), False, "moved")
    world.db.execute("DELETE FROM tx_cache WHERE txid = ?", (txid,))  # then not cached at all
    [held] = world.get("/api/block-times").json()["block_times"]
    assert (held["block_time"], held["applies"], held["not_applying"]) == (None, False, "not_cached")


@pytest.mark.parametrize("body", [{}, {"id": "1"}, {"id": 1.0}, {"id": True}, {"id": 1, "extra": 1}])
def test_a_malformed_withdraw_body_is_refused_479(world: World, body: dict[str, Any]) -> None:
    txid = _cached(world)
    new = world.post("/api/block-times", {"txid": txid, "at": "2024-03-03T00:30:00Z"}).json()["id"]
    assert new == 1
    assert world.post("/api/block-times/withdraw", body).status == 422
    assert [h["id"] for h in world.get("/api/block-times").json()["block_times"]] == [new]  # still holds


def test_withdrawing_an_unknown_override_is_refused(world: World) -> None:
    assert world.post("/api/block-times/withdraw", {"id": 9999}).status == 422
    assert world.log_size() == 0


@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", "/api/block-times"), ("POST", "/api/block-times"), ("POST", "/api/block-times/withdraw")],
)
def test_every_block_time_route_needs_a_session_t104(world: World, method: str, path: str) -> None:
    assert call(world.app, method, path, json_body={}).status == 401
