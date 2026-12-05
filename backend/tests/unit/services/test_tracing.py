"""The coin-tracing service (ADR 0041 §1, §4; M6): tracking starts and lot links through
`storage.tracing`, its refusals as the event service's, and reads from one snapshot. Synthetic data only."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

from coinacct.services.graph import NotFound
from coinacct.services.imports import Busy, ImportRefused
from coinacct.services.tracing import Tracing, TrackingStart
from coinacct.storage import accounts as ac
from coinacct.storage import events as ev
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import DataDir, open_data_dir
from coinacct.storage.db import DbBusy, open_db, open_reader

AT = "2026-10-14T12:00:00+00:00"
START = datetime(2025, 1, 1, tzinfo=UTC)
TXID = "ab" * 32
OTHER = "cd" * 32


@pytest.fixture
def data(tmp_path: Path) -> DataDir:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    return open_data_dir(str(d))


@pytest.fixture
def conn(data: DataDir) -> Iterator[sqlite3.Connection]:
    c = open_db(data, timeout=0.1)
    record_chain(c, "regtest")
    yield c
    c.close()


class Readers:
    """Opens readers and remembers each, to check how a read used them."""

    def __init__(self, data: DataDir) -> None:
        self.data, self.statements, self.opened = data, list[str](), list[sqlite3.Connection]()

    def __call__(self) -> sqlite3.Connection:
        reader = open_reader(self.data)
        reader.set_trace_callback(self.statements.append)
        self.opened.append(reader)
        return reader

    def all_closed(self) -> bool:
        for reader in self.opened:
            try:
                reader.execute("SELECT 1")
            except sqlite3.ProgrammingError:  # a closed connection
                continue
            return False
        return True


@pytest.fixture
def readers(data: DataDir) -> Readers:
    return Readers(data)


@pytest.fixture
def service(conn: sqlite3.Connection, readers: Readers) -> Tracing:
    return Tracing(conn, readers, now=lambda: AT)


@pytest.fixture
def wallet(conn: sqlite3.Connection) -> int:
    return ac.add_tax_account(conn, "Wallet", "self_custody")


def bought(conn: sqlite3.Connection, wallet: int) -> int:
    event = ev.Event("buy", wallet, datetime(2025, 3, 1, 12, tzinfo=UTC), 1_000, Decimal("10.00"))
    return ev.add_event(conn, event, at=AT)


def log(conn: sqlite3.Connection) -> list[tuple[str, str, str, str]]:
    return conn.execute("SELECT at, kind, subject, origin FROM change_log ORDER BY id").fetchall()


def test_a_tracking_start_is_set_listed_and_cleared_at_the_apps_clock_t408(
    service: Tracing, conn: sqlite3.Connection, wallet: int
) -> None:
    service.set_tracking_start(wallet, START)
    assert service.tracking_starts() == {wallet: TrackingStart(START, datetime.fromisoformat(AT))}
    service.clear_tracking_start(wallet)
    assert service.tracking_starts() == {}
    assert log(conn) == [(AT, "tracking_start", str(wallet), "user")] * 2


def test_a_link_is_added_listed_and_removed_as_the_users_t408(
    service: Tracing, conn: sqlite3.Connection, wallet: int
) -> None:
    event = bought(conn, wallet)
    service.add_link(event, TXID, 1, 600)
    (held,) = service.links(event)
    assert (held.link.outpoint, held.link.sats, held.link.source) == (f"{TXID}:1", 600, "user")
    service.remove_link(event, TXID, 1)
    assert service.links(event) == ()
    subject = f"{event}:{TXID}:1"
    assert log(conn)[1:] == [(AT, "lot_link", subject, "user")] * 2


def test_an_unknown_event_is_not_found(service: Tracing) -> None:
    attempts: tuple[Callable[[], object], ...] = (
        lambda: service.links(404),
        lambda: service.add_link(404, TXID, 0, 1),
        lambda: service.remove_link(404, TXID, 0),
    )
    for attempt in attempts:
        with pytest.raises(NotFound):
            attempt()


def test_refusals_carry_storages_fixed_message_never_the_value(
    service: Tracing, conn: sqlite3.Connection, wallet: int
) -> None:
    exchange = ac.add_tax_account(
        conn, "Exchange", "custodial", entity_id=ac.add_entity(conn, "X", "exchange")
    )
    event = bought(conn, wallet)
    service.add_link(event, TXID, 0, 600)
    before = log(conn)
    wallets_only = "only a self-custody account has a tracking start"
    attempts: tuple[tuple[Callable[[], object], str], ...] = (
        (lambda: service.set_tracking_start(exchange, START), wallets_only),
        (lambda: service.set_tracking_start(9999, START), "no such account"),
        (lambda: service.clear_tracking_start(exchange), wallets_only),  # cleared as set
        (lambda: service.clear_tracking_start(9999), "no such account"),
        (
            lambda: service.set_tracking_start(wallet, datetime(2027, 1, 1, tzinfo=UTC)),
            "the tracking start can't be later than when it is entered",
        ),
        (
            lambda: service.add_link(event, OTHER, 0, 1),  # another transaction's output
            "an event's links name the outputs of one transaction",
        ),
        (
            lambda: service.add_link(event, TXID, 1, 401),  # more sats than arrived
            "an event's links hold no more sats than arrived",
        ),
        (lambda: service.remove_link(event, TXID, 7), "the event doesn't link that output"),
    )
    for attempt, message in attempts:
        with pytest.raises(ImportRefused) as refused:
            attempt()
        assert str(refused.value) == message
        assert OTHER not in str(refused.value) and TXID not in str(refused.value)
    assert log(conn) == before


def test_a_damaged_row_keeps_its_t408_message(
    service: Tracing, conn: sqlite3.Connection, wallet: int
) -> None:
    service.set_tracking_start(wallet, START)
    conn.execute("DROP TRIGGER tracking_start_is_replaced_never_edited")  # damage past the schema's rules
    conn.execute("UPDATE tracking_start SET start = '2025-13-01T00:00:00+00:00'")
    with pytest.raises(ImportRefused, match=r"damaged \(T-408\): restore the user DB from a backup"):
        service.tracking_starts()


def test_reads_hold_one_read_transaction_and_close_the_reader(
    service: Tracing, readers: Readers, conn: sqlite3.Connection, wallet: int
) -> None:
    event = bought(conn, wallet)
    service.add_link(event, TXID, 0, 1)
    service.links(event)
    assert readers.statements[0] == "BEGIN" and readers.statements[-1] == "COMMIT"
    readers.statements.clear()
    service.tracking_starts()
    assert readers.statements[0] == "BEGIN" and readers.statements[-1] == "COMMIT"
    with pytest.raises(NotFound):
        service.links(404)  # a refused read closes its reader too
    assert len(readers.opened) == 3 and readers.all_closed()


@pytest.mark.parametrize("writer", ["set_tracking_start", "clear_tracking_start", "add_link", "remove_link"])
def test_a_busy_db_is_busy(service: Tracing, monkeypatch: pytest.MonkeyPatch, writer: str) -> None:
    def busy(*args: object, **kwargs: object) -> None:
        raise DbBusy("the user DB is busy")

    monkeypatch.setattr(f"coinacct.storage.tracing.{writer}", busy)
    call: Callable[[], None] = {
        "set_tracking_start": lambda: service.set_tracking_start(1, START),
        "clear_tracking_start": lambda: service.clear_tracking_start(1),
        "add_link": lambda: service.add_link(1, TXID, 0, 1),
        "remove_link": lambda: service.remove_link(1, TXID, 0),
    }[writer]
    with pytest.raises(Busy):
        call()


def test_the_clock_is_read_under_the_writers_lock_t508(
    conn: sqlite3.Connection, readers: Readers, wallet: int
) -> None:
    """Read before the lock, two writes' times could be out of order, and a replacement refused as
    entered before the one it replaces."""
    inside: list[bool] = []

    def now() -> str:
        inside.append(conn.in_transaction)
        return AT

    service = Tracing(conn, readers, now=now)
    event = bought(conn, wallet)
    service.set_tracking_start(wallet, START)
    service.clear_tracking_start(wallet)
    service.add_link(event, TXID, 0, 1)
    service.remove_link(event, TXID, 0)
    assert inside == [True] * 4


class FailingReader:
    """A reader whose statements starting with `prefix` raise SQLite's error `code`."""

    def __init__(self, reader: sqlite3.Connection, prefix: str, code: str) -> None:
        self.reader, self.prefix, self.code = reader, prefix, code

    def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
        if sql.startswith(self.prefix):
            e = sqlite3.OperationalError(f"disk I/O error in /secret/user.db near {TXID}")
            e.sqlite_errorname = self.code
            raise e
        return self.reader.execute(sql, params)

    def close(self) -> None:
        self.reader.close()


@pytest.mark.parametrize("prefix", ["BEGIN", "SELECT", "COMMIT"])
@pytest.mark.parametrize(
    "case",
    [
        ("SQLITE_BUSY", Busy, "busy"),
        ("SQLITE_IOERR_READ", ImportRefused, "the user DB can't be used right now; see the log"),
        ("SQLITE_CORRUPT", ImportRefused, r"damaged \(T-408\): restore the user DB from a backup"),
    ],
)
@pytest.mark.parametrize("read", ["tracking_starts", "links"])
def test_a_sqlite_error_in_a_read_is_busy_or_a_fixed_refusal_and_closes_the_reader(
    conn: sqlite3.Connection,
    readers: Readers,
    read: str,
    prefix: str,
    case: tuple[str, type[Exception], str],
) -> None:
    code, error, message = case
    event = bought(conn, ac.add_tax_account(conn, "Wallet", "self_custody"))
    Tracing(conn, readers, now=lambda: AT).add_link(event, TXID, 0, 1)
    service = Tracing(conn, lambda: cast(sqlite3.Connection, FailingReader(readers(), prefix, code)))
    call: Callable[[], object] = {
        "tracking_starts": service.tracking_starts,
        "links": lambda: service.links(event),
    }[read]
    with pytest.raises(error, match=message) as raised:
        call()
    assert "/secret" not in str(raised.value) and TXID not in str(raised.value)
    assert readers.all_closed()


@pytest.mark.parametrize(
    "case",
    [
        ("SQLITE_BUSY", Busy, "busy"),
        ("SQLITE_IOERR_WRITE", ImportRefused, "the user DB can't be used right now; see the log"),
    ],
)
def test_a_sqlite_error_in_a_writes_commit_is_busy_or_a_fixed_refusal(
    conn: sqlite3.Connection, readers: Readers, wallet: int, case: tuple[str, type[Exception], str]
) -> None:
    code, error, message = case

    class FailingCommit:
        in_transaction = property(lambda self: conn.in_transaction)

        def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
            if sql == "COMMIT":
                e = sqlite3.OperationalError("disk I/O error in /secret/user.db")
                e.sqlite_errorname = code
                raise e
            return conn.execute(sql, params)

    service = Tracing(cast(sqlite3.Connection, FailingCommit()), readers, now=lambda: AT)
    with pytest.raises(error, match=message) as raised:
        service.set_tracking_start(wallet, START)
    assert "/secret" not in str(raised.value)
    assert not conn.in_transaction and log(conn) == []
