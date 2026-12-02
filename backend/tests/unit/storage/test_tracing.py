"""Coin tracing's records in the user DB: wallet tracking starts and lot links (migration m0014, ADR 0041;
PLAN §2 `lot_link`; THREAT_MODEL T-408, T-509). Synthetic data only."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

from coinacct.storage import accounts as ac
from coinacct.storage import events as ev
from coinacct.storage import tracing as tr
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import DbBusy, open_db
from coinacct.storage.migrations import STEPS

AT = "2026-10-14T12:00:00+00:00"
LATER = "2026-10-15T12:00:00+00:00"
WHEN = datetime(2025, 3, 1, 12, tzinfo=UTC)
START = datetime(2025, 1, 1, tzinfo=UTC)
TXID = "ab" * 32
OTHER = "cd" * 32
D = Decimal


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    c = open_db(open_data_dir(str(d)))
    record_chain(c, "regtest")
    yield c
    c.close()


@pytest.fixture
def accounts(conn: sqlite3.Connection) -> tuple[int, int]:
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody")
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    return wallet, ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange)


def buy(account: int, **kw: Any) -> ev.Event:
    return ev.Event(
        "buy", account, kw.pop("at", WHEN), kw.pop("sats", 1_000), kw.pop("usd", D("10.00")), **kw
    )


def logged(conn: sqlite3.Connection, kind: str, subject: str) -> list[tuple[Any, Any, str]]:
    rows = conn.execute(
        "SELECT before, after, origin FROM change_log WHERE kind = ? AND subject = ? ORDER BY id",
        (kind, subject),
    ).fetchall()
    return [(None if b is None else json.loads(b), json.loads(a), o) for b, a, o in rows]


class Failing:
    """A connection whose statements starting with `prefix` raise SQLite's error `code`, with text that
    names a path and a value, as SQLite's own can."""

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


def refuse_log_rows(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TEMP TRIGGER refuse_log BEFORE INSERT ON change_log BEGIN SELECT RAISE(ABORT, 'refused'); END"
    )


# tracking starts


def test_a_tracking_start_is_stored_read_back_and_logged_t408(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    wallet, _ = accounts
    tr.set_tracking_start(conn, wallet, START, at=AT)
    entered = datetime.fromisoformat(AT)
    assert tr.tracking_start(conn, wallet) == tr.TrackingStart(START, entered)
    assert tr.tracking_starts(conn) == {wallet: tr.TrackingStart(START, entered)}
    assert logged(conn, "tracking_start", str(wallet)) == [
        (None, {"start": START.isoformat(), "entered_at": AT}, "user")
    ]


def test_a_later_tracking_start_replaces_it_with_before_and_after_t408(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    wallet, _ = accounts
    tr.set_tracking_start(conn, wallet, START, at=AT)
    tr.set_tracking_start(conn, wallet, START, at=LATER)  # the same start again: no row, entry kept
    moved = START + timedelta(days=30)
    tr.set_tracking_start(conn, wallet, moved, at=LATER)
    rows = logged(conn, "tracking_start", str(wallet))
    assert [(b and b["start"], a["start"], a["entered_at"]) for b, a, _ in rows] == [
        (None, START.isoformat(), AT),
        (START.isoformat(), moved.isoformat(), LATER),
    ]
    assert tr.tracking_start(conn, wallet) == tr.TrackingStart(moved, datetime.fromisoformat(LATER))
    tr.clear_tracking_start(conn, wallet, at=LATER)
    tr.clear_tracking_start(conn, wallet, at=LATER)  # nothing left: no row
    assert tr.tracking_start(conn, wallet) is None
    assert logged(conn, "tracking_start", str(wallet))[-1] == (
        {"start": moved.isoformat(), "entered_at": LATER},
        None,
        "user",
    )
    assert len(logged(conn, "tracking_start", str(wallet))) == 3


def test_a_tracking_start_in_another_zone_is_stored_as_utc(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    wallet, _ = accounts
    local = datetime(2024, 12, 31, 19, tzinfo=timezone(timedelta(hours=-5)))
    tr.set_tracking_start(conn, wallet, local, at="2026-10-14T17:00:00+05:00")
    stored = tr.tracking_start(conn, wallet)
    assert stored == tr.TrackingStart(START, datetime.fromisoformat(AT))
    assert stored is not None and stored.start.utcoffset() == timedelta(0)


@pytest.mark.parametrize(
    ("start", "message"),
    [
        (datetime(2026, 10, 14, 12, 0, 1, tzinfo=UTC), "later than when it is entered"),
        (datetime(2008, 12, 31, tzinfo=UTC), "genesis"),
        (datetime(2025, 1, 1), "timezone-aware"),  # a naive moment
        ("2025-01-01T00:00:00+00:00", "timezone-aware"),
    ],
)
def test_an_invalid_tracking_start_is_refused(
    conn: sqlite3.Connection, accounts: tuple[int, int], start: Any, message: str
) -> None:
    wallet, _ = accounts
    with pytest.raises(tr.TracingError, match=message):
        tr.set_tracking_start(conn, wallet, start, at=AT)
    assert tr.tracking_starts(conn) == {}


def test_a_tracking_start_within_the_second_it_is_entered_in_is_accepted(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    wallet, _ = accounts
    tr.set_tracking_start(conn, wallet, datetime(2026, 10, 14, 12, 0, 0, 500_000, tzinfo=UTC), at=AT)
    assert tr.tracking_start(conn, wallet) is not None


def test_only_a_self_custody_account_has_a_tracking_start(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    _, exchange = accounts
    with pytest.raises(tr.TracingError, match="only a self-custody account"):
        tr.set_tracking_start(conn, exchange, START, at=AT)
    with pytest.raises(tr.TracingError, match="no such account"):
        tr.set_tracking_start(conn, 999, START, at=AT)
    with pytest.raises(tr.TracingError, match="an account id"):
        tr.set_tracking_start(conn, True, START, at=AT)  # a bool isn't an id
    with pytest.raises(sqlite3.IntegrityError, match="only a self-custody account"):
        conn.execute("INSERT INTO tracking_start VALUES (?, ?, ?)", (exchange, START.isoformat(), AT))


def test_clearing_refuses_an_unknown_or_custodial_account_as_setting_does(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    _, exchange = accounts
    with pytest.raises(tr.TracingError, match="only a self-custody account"):
        tr.clear_tracking_start(conn, exchange, at=AT)
    with pytest.raises(tr.TracingError, match="no such account"):
        tr.clear_tracking_start(conn, 9999, at=AT)
    with pytest.raises(tr.TracingError, match="an account id"):
        tr.clear_tracking_start(conn, True, at=AT)
    assert conn.execute("SELECT count(*) FROM change_log").fetchone()[0] == 0


def test_a_tracking_start_is_never_entered_before_the_one_it_replaces_t408(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    wallet, _ = accounts
    tr.set_tracking_start(conn, wallet, START, at=LATER)
    with pytest.raises(tr.TracingError, match="before the one it replaces"):
        tr.set_tracking_start(conn, wallet, START + timedelta(days=1), at=AT)
    assert tr.tracking_start(conn, wallet) == tr.TrackingStart(START, datetime.fromisoformat(LATER))


def test_a_tracking_start_whose_log_row_is_refused_is_undone_t408(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    wallet, _ = accounts
    tr.set_tracking_start(conn, wallet, START, at=AT)
    refuse_log_rows(conn)
    with pytest.raises(tr.TracingError, match="refused"):
        tr.set_tracking_start(conn, wallet, START + timedelta(days=1), at=LATER)
    with pytest.raises(tr.TracingError, match="refused"):
        tr.clear_tracking_start(conn, wallet, at=LATER)
    assert tr.tracking_start(conn, wallet) == tr.TrackingStart(START, datetime.fromisoformat(AT))


def test_the_schema_refuses_editing_or_post_dating_a_tracking_start_t408(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    wallet, _ = accounts
    tr.set_tracking_start(conn, wallet, START, at=AT)
    with pytest.raises(sqlite3.IntegrityError, match="replaced, never edited"):
        conn.execute("UPDATE tracking_start SET start = '2025-02-01T00:00:00+00:00'")
    conn.execute("DELETE FROM tracking_start")
    with pytest.raises(sqlite3.IntegrityError):  # a start later than its entry
        conn.execute("INSERT INTO tracking_start VALUES (?, '2026-10-14T12:00:01+00:00', ?)", (wallet, AT))
    with pytest.raises(sqlite3.IntegrityError):  # not UTC
        conn.execute("INSERT INTO tracking_start VALUES (?, '2025-01-01T00:00:00+05:00', ?)", (wallet, AT))


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE tracking_start SET start = '2025-01-01T00:00:00.000+00:00'",  # not as the module writes it
        "UPDATE tracking_start SET start = '2025-13-01T00:00:00+00:00'",
        "UPDATE tracking_start SET entered_at = '2008-01-01T00:00:00+00:00',"
        " start = '2008-01-01T00:00:00+00:00'",
        "UPDATE tax_account SET kind = 'custodial', entity_id = 2 WHERE kind = 'self_custody'",
    ],
)
def test_a_damaged_tracking_start_is_refused_when_read_t408(
    conn: sqlite3.Connection, accounts: tuple[int, int], damage: str
) -> None:
    wallet, _ = accounts
    tr.set_tracking_start(conn, wallet, START, at=AT)
    for trigger in (
        "tracking_start_is_replaced_never_edited",
        "tax_account_with_tracing_records_stays_self_custody",
    ):
        conn.execute(f"DROP TRIGGER {trigger}")  # damage that bypasses the module and the schema's rules
    conn.execute(damage)
    with pytest.raises(tr.TracingError, match=r"damaged \(T-408\): restore"):
        tr.tracking_start(conn, wallet)
    with pytest.raises(tr.TracingError, match=r"damaged \(T-408\): restore"):
        tr.tracking_starts(conn)


# links


def test_a_link_is_stored_read_back_and_logged_t408(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    wallet, _ = accounts
    bought = ev.add_event(conn, buy(wallet), at=AT)
    tr.add_link(conn, bought, tr.Link(TXID, 1, 600, "record"), at=AT)
    tr.add_link(conn, bought, tr.Link(TXID, 0, 400), at=LATER)
    held = tr.links(conn, bought)
    assert held == (
        tr.Linked(tr.Link(TXID, 0, 400, "user"), datetime.fromisoformat(LATER)),
        tr.Linked(tr.Link(TXID, 1, 600, "record"), datetime.fromisoformat(AT)),
    )
    assert held[1].link.outpoint == f"{TXID}:1"
    assert tr.all_links(conn) == {bought: held}
    assert logged(conn, "lot_link", f"{bought}:{TXID}:1") == [
        (None, {"txid": TXID, "vout": 1, "sats": 600, "source": "record", "linked_at": AT}, "user")
    ]
    tr.remove_link(conn, bought, TXID, 1, at=LATER)
    assert tr.links(conn, bought) == held[:1]
    before, after, _ = logged(conn, "lot_link", f"{bought}:{TXID}:1")[-1]
    assert (before["sats"], after) == (600, None)


def test_a_withdrawal_into_a_wallet_links_its_arriving_sats_less_its_fee(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    wallet, exchange = accounts
    out = ev.add_event(conn, ev.Event("withdrawal", exchange, WHEN, 1_000, to=wallet, fee_sats=100), at=AT)
    with pytest.raises(tr.TracingError, match="no more sats than arrived"):
        tr.add_link(conn, out, tr.Link(TXID, 0, 901), at=AT)
    tr.add_link(conn, out, tr.Link(TXID, 0, 900), at=AT)
    with pytest.raises(tr.TracingError, match="no more sats than arrived"):
        tr.add_link(conn, out, tr.Link(TXID, 1, 1), at=AT)
    assert [h.link.sats for h in tr.links(conn, out)] == [900]


@pytest.mark.parametrize(
    "event",
    [
        lambda w, x: ev.Event("buy", x, WHEN, 1_000, D("1.00")),  # into an exchange account
        lambda w, x: ev.Event("deposit", w, WHEN, 1_000, to=x),
        lambda w, x: ev.Event("withdrawal", w, WHEN, 1_000, to=x),  # out of the wallet
        lambda w, x: ev.Event("self_transfer", x, WHEN, 1_000, to=w),
        lambda w, x: ev.Event("sell", w, WHEN, 1_000, D("1.00")),
    ],
)
def test_only_an_arrival_into_a_self_custody_account_links_an_output(
    conn: sqlite3.Connection, accounts: tuple[int, int], event: Any
) -> None:
    wallet, exchange = accounts
    event_id = ev.add_event(conn, event(wallet, exchange), at=AT)
    with pytest.raises(tr.TracingError, match="only an arrival"):
        tr.add_link(conn, event_id, tr.Link(TXID, 0, 1), at=AT)
    with pytest.raises(sqlite3.IntegrityError, match="only an arrival"):
        conn.execute("INSERT INTO lot_link VALUES (?, ?, 0, 1, ?, 'user')", (event_id, TXID, AT))
    assert tr.all_links(conn) == {}


@pytest.mark.parametrize(
    ("link", "message"),
    [
        (tr.Link("AB" * 32, 0, 1), "txid"),
        (tr.Link("ab" * 31, 0, 1), "txid"),
        (tr.Link(TXID, -1, 1), "output index"),
        (tr.Link(TXID, 2**32, 1), "output index"),
        (tr.Link(TXID, True, 1), "output index"),  # a bool isn't an index
        (tr.Link(TXID, 0, 0), "sats"),
        (tr.Link(TXID, 0, 2_100_000_000_000_001), "sats"),
        (tr.Link(TXID, 0, 1, "guess"), "record or the user"),  # type: ignore[arg-type] # unknown source
        ((TXID, 0, 1), "a Link"),
    ],
)
def test_an_invalid_link_is_refused_before_anything_is_written(
    conn: sqlite3.Connection, accounts: tuple[int, int], link: Any, message: str
) -> None:
    wallet, _ = accounts
    bought = ev.add_event(conn, buy(wallet), at=AT)
    with pytest.raises(tr.TracingError, match=message):
        tr.add_link(conn, bought, link, at=AT)
    assert logged(conn, "lot_link", f"{bought}:{TXID}:0") == []


def test_an_events_links_name_one_transactions_outputs_each_once(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    wallet, _ = accounts
    bought = ev.add_event(conn, buy(wallet), at=AT)
    tr.add_link(conn, bought, tr.Link(TXID, 0, 100), at=AT)
    with pytest.raises(tr.TracingError, match="links an output once"):
        tr.add_link(conn, bought, tr.Link(TXID, 0, 100), at=AT)
    with pytest.raises(tr.TracingError, match="one transaction"):
        tr.add_link(conn, bought, tr.Link(OTHER, 0, 100), at=AT)
    with pytest.raises(sqlite3.IntegrityError, match="one transaction"):
        conn.execute("INSERT INTO lot_link VALUES (?, ?, 0, 1, ?, 'user')", (bought, OTHER, AT))
    with pytest.raises(sqlite3.IntegrityError):  # the primary key
        conn.execute("INSERT INTO lot_link VALUES (?, ?, 0, 1, ?, 'user')", (bought, TXID, AT))
    with pytest.raises(sqlite3.IntegrityError, match="more sats than arrived"):
        conn.execute("INSERT INTO lot_link VALUES (?, ?, 1, 901, ?, 'user')", (bought, TXID, AT))
    # two events may name the same output (its value holding them is the engine's check)
    other = ev.add_event(conn, buy(wallet), at=AT)
    tr.add_link(conn, other, tr.Link(TXID, 0, 100), at=AT)
    assert sorted(tr.all_links(conn)) == [bought, other]


def test_link_writes_name_a_stored_event_and_an_existing_link(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    wallet, _ = accounts
    with pytest.raises(ev.EventNotFound):
        tr.add_link(conn, 999, tr.Link(TXID, 0, 1), at=AT)
    bought = ev.add_event(conn, buy(wallet), at=AT)
    with pytest.raises(tr.TracingError, match="doesn't link that output"):
        tr.remove_link(conn, bought, TXID, 0, at=AT)
    with pytest.raises(ev.EventError, match="the log's time"):
        tr.add_link(conn, bought, tr.Link(TXID, 0, 1), at="2026-10-14T12:00:00")


def test_a_link_whose_log_row_is_refused_is_undone_t408(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    wallet, _ = accounts
    bought = ev.add_event(conn, buy(wallet), at=AT)
    tr.add_link(conn, bought, tr.Link(TXID, 0, 100), at=AT)
    refuse_log_rows(conn)
    with pytest.raises(tr.TracingError, match="refused"):
        tr.add_link(conn, bought, tr.Link(TXID, 1, 100), at=AT)
    with pytest.raises(tr.TracingError, match="refused"):
        tr.remove_link(conn, bought, TXID, 0, at=AT)
    assert [h.link.vout for h in tr.links(conn, bought)] == [0]


@pytest.mark.parametrize("change", ["sats = 1", "vout = 3", "source = 'record'"])
def test_the_schema_refuses_editing_a_link_t408(
    conn: sqlite3.Connection, accounts: tuple[int, int], change: str
) -> None:
    wallet, _ = accounts
    bought = ev.add_event(conn, buy(wallet), at=AT)
    tr.add_link(conn, bought, tr.Link(TXID, 0, 100), at=AT)
    with pytest.raises(sqlite3.IntegrityError, match="replaced, never edited"):
        conn.execute(f"UPDATE lot_link SET {change}")  # noqa: S608 - constant test SQL


# a linked event


def test_a_linked_event_is_kept_until_its_links_are_removed(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    wallet, _ = accounts
    bought = ev.add_event(conn, buy(wallet), at=AT)
    tr.add_link(conn, bought, tr.Link(TXID, 0, 600), at=AT)
    with pytest.raises(ev.EventError, match="remove the links first"):
        ev.remove_event(conn, bought, at=AT)
    with pytest.raises(sqlite3.IntegrityError, match="kept until its links are removed"):
        conn.execute("DELETE FROM event WHERE id = ?", (bought,))
    tr.remove_link(conn, bought, TXID, 0, at=AT)
    ev.remove_event(conn, bought, at=AT)
    assert ev.events(conn) == []


@pytest.mark.parametrize(
    "edit",
    [
        lambda w, x: buy(w, sats=599),  # fewer sats than its links hold
        lambda w, x: buy(w, fee_sats=401),  # the fee leaves fewer arriving
        lambda w, x: buy(x),  # into another account
        lambda w, x: ev.Event("sell", w, WHEN, 1_000, D("1.00")),  # no arrival
        lambda w, x: ev.Event("withdrawal", x, WHEN, 1_000, to=w),  # another kind of arrival
    ],
)
def test_a_linked_event_stays_an_arrival_into_its_wallet_with_its_linked_sats(
    conn: sqlite3.Connection, accounts: tuple[int, int], edit: Any
) -> None:
    wallet, exchange = accounts
    bought = ev.add_event(conn, buy(wallet), at=AT)
    tr.add_link(conn, bought, tr.Link(TXID, 0, 600), at=AT)
    with pytest.raises(ev.EventError, match="remove the links first"):
        ev.update_event(conn, bought, edit(wallet, exchange), at=AT)
    assert ev.read_event(conn, bought) == buy(wallet)


@pytest.mark.parametrize(
    "change",
    [
        "sats = 599",
        "fee_sats = 401",
        "kind = 'sell'",
        "tax_account_id = (SELECT max(id) FROM tax_account)",
    ],
)
def test_the_schema_keeps_a_linked_event_an_arrival_into_its_wallet(
    conn: sqlite3.Connection, accounts: tuple[int, int], change: str
) -> None:
    wallet, _ = accounts
    bought = ev.add_event(conn, buy(wallet), at=AT)
    tr.add_link(conn, bought, tr.Link(TXID, 0, 600), at=AT)
    with pytest.raises(sqlite3.IntegrityError, match="stays an arrival into its wallet"):
        conn.execute(f"UPDATE event SET {change} WHERE id = ?", (bought,))  # noqa: S608 - constant test SQL


def test_a_linked_event_may_change_what_its_links_dont_depend_on(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    wallet, exchange = accounts
    bought = ev.add_event(conn, buy(wallet), at=AT)
    tr.add_link(conn, bought, tr.Link(TXID, 0, 600), at=AT)
    ev.update_event(conn, bought, buy(wallet, sats=600, usd=D("12.00"), note="fixed"), at=AT)
    ev.update_event(conn, bought, ev.Event("income", wallet, WHEN, 600, D("12.00")), at=AT)
    out = ev.add_event(conn, ev.Event("withdrawal", exchange, WHEN, 1_000, to=wallet), at=AT)
    tr.add_link(conn, out, tr.Link(TXID, 1, 1_000), at=AT)
    other = ac.add_tax_account(conn, "Exchange 2", "custodial", entity_id=ac.entities(conn)[-1].id)
    ev.update_event(conn, out, ev.Event("withdrawal", other, WHEN, 1_000, to=wallet), at=AT)  # its source
    assert ev.read_event(conn, out).account == other


def test_an_account_with_tracing_records_stays_self_custody(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    wallet, _ = accounts
    other = ac.add_tax_account(conn, "Wallet 2", "self_custody")
    tr.set_tracking_start(conn, wallet, START, at=AT)
    bought = ev.add_event(conn, buy(other), at=AT)
    tr.add_link(conn, bought, tr.Link(TXID, 0, 1), at=AT)
    for account in (wallet, other):
        with pytest.raises(sqlite3.IntegrityError, match="stays self-custody"):
            conn.execute("UPDATE tax_account SET kind = 'custodial', entity_id = 2 WHERE id = ?", (account,))


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE lot_link SET txid = upper(txid)",
        "UPDATE lot_link SET linked_at = '2025-01-01T00:00:00+05:00'",
        "UPDATE lot_link SET linked_at = '2008-01-01T00:00:00+00:00'",
        "UPDATE lot_link SET sats = 2000",  # over the sats that arrived
        "UPDATE lot_link SET source = 'guess'",
        "UPDATE event SET kind = 'sell'",
        "UPDATE tax_account SET kind = 'custodial', entity_id = 2 WHERE kind = 'self_custody'",
        f"INSERT INTO lot_link VALUES ((SELECT id FROM event), '{'cd' * 32}', 5, 1, '{AT}', 'user')",  # noqa: S608
    ],
)
def test_a_damaged_link_is_refused_when_read_t408(
    conn: sqlite3.Connection, accounts: tuple[int, int], damage: str
) -> None:
    wallet, _ = accounts
    bought = ev.add_event(conn, buy(wallet), at=AT)
    tr.add_link(conn, bought, tr.Link(TXID, 0, 600), at=AT)
    for trigger in (
        "lot_link_is_replaced_never_edited",
        "lot_link_names_one_transaction",
        "event_with_links_stays_an_arrival_into_its_wallet",
        "tax_account_with_tracing_records_stays_self_custody",
    ):
        conn.execute(f"DROP TRIGGER {trigger}")  # damage that bypasses the module and the schema's rules
    conn.execute("PRAGMA ignore_check_constraints = ON")
    conn.execute(damage)
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises((tr.TracingError, ev.EventError), match=r"damaged"):
        tr.links(conn, bought)
    with pytest.raises((tr.TracingError, ev.EventError), match=r"damaged"):
        tr.all_links(conn)


# the upgrade


def test_the_upgrade_from_schema_13_keeps_every_row_and_trigger_t408(tmp_path: Path) -> None:
    d = tmp_path / "old"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    old = open_db(data, steps=list(STEPS[:13]))
    tables = ("tax_account", "event", "identification", "change_log", "setting", "price_batch", "price")
    try:
        record_chain(old, "regtest")
        wallet = ac.add_tax_account(old, "Wallet", "self_custody")
        bought = ev.add_event(old, buy(wallet), at=AT)
        sale = ev.add_event(old, ev.Event("sell", wallet, WHEN, 10, D("1.00")), at=AT)
        ev.identify(old, sale, (ev.Choice(str(bought), 10),), WHEN, at=AT)
        old.execute("INSERT INTO setting VALUES ('time_zone', 'Europe/Berlin')")
        triggers = old.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' ORDER BY name"
        ).fetchall()
        before = [old.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in tables]  # noqa: S608 - constant names
    finally:
        old.close()
    conn = open_db(data, steps=list(STEPS[:14]))  # m0014 itself; m0015's upgrade is test_settings.py's
    try:
        assert conn.execute("PRAGMA user_version").fetchone() == (14,)
        assert [conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in tables] == before  # noqa: S608
        now = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' ORDER BY name"
        ).fetchall()
        assert set(triggers) <= set(now)  # every earlier trigger kept, unchanged
        for sql in ("UPDATE change_log SET subject = 'x'", "DELETE FROM change_log"):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(sql)
        tr.set_tracking_start(conn, wallet, START, at=LATER)
        tr.add_link(conn, bought, tr.Link(TXID, 0, 1_000), at=LATER)
        assert tr.all_links(conn) == {
            bought: (tr.Linked(tr.Link(TXID, 0, 1_000), datetime.fromisoformat(LATER)),)
        }
        assert ev.identifications(conn)[sale][0] == (ev.Choice(str(bought), 10),)
    finally:
        conn.close()


def test_a_gift_received_links_its_sats(conn: sqlite3.Connection, accounts: tuple[int, int]) -> None:
    wallet, _ = accounts
    gift = ev.add_event(
        conn,
        ev.Event("gift_in", wallet, WHEN, 10, None, fmv=D("1.00"), donor_acquired=date(2020, 1, 1)),
        at=AT,
    )
    tr.add_link(conn, gift, tr.Link(TXID, 0, 10), at=AT)
    assert len(tr.links(conn, gift)) == 1


# SQLite's errors

BUSY_OR_REFUSED = [
    ("SQLITE_BUSY", DbBusy, "busy"),
    ("SQLITE_LOCKED_SHAREDCACHE", DbBusy, "busy"),
    ("SQLITE_IOERR_WRITE", tr.TracingError, "the user DB can't be used right now; see the log"),
    ("SQLITE_FULL", tr.TracingError, "the user DB can't be used right now; see the log"),
    ("SQLITE_CORRUPT", tr.TracingError, r"damaged \(T-408\): restore the user DB from a backup"),
    ("SQLITE_NOTADB", tr.TracingError, r"damaged \(T-408\): restore the user DB from a backup"),
]


def refused_without_sqlites_text(
    caplog: pytest.LogCaptureFixture,
    raised: pytest.ExceptionInfo[Exception],
    code: str,
    *,
    logged: bool = True,
) -> None:
    assert "/secret" not in str(raised.value) and TXID not in str(raised.value)
    assert "disk I/O" not in str(raised.value)
    assert "/secret" not in caplog.text and TXID not in caplog.text
    assert (code in caplog.text) is logged


@pytest.mark.parametrize("case", BUSY_OR_REFUSED)
@pytest.mark.parametrize(
    "prefix",
    ["BEGIN", "SELECT t.tax_account_id", "SELECT txid", "SELECT id, kind", "COMMIT"],  # the read's own too
)
def test_a_sqlite_error_in_a_snapshot_is_a_fixed_refusal(
    conn: sqlite3.Connection,
    accounts: tuple[int, int],
    caplog: pytest.LogCaptureFixture,
    prefix: str,
    case: tuple[str, type[Exception], str],
) -> None:
    code, error, message = case
    wallet, _ = accounts
    tr.set_tracking_start(conn, wallet, START, at=AT)
    event = ev.add_event(conn, buy(wallet), at=AT)
    tr.add_link(conn, event, tr.Link(TXID, 0, 600), at=AT)
    reader = cast(sqlite3.Connection, Failing(conn, prefix, code))
    with pytest.raises(error, match=message) as raised:
        with tr.snapshot(reader):
            tr.tracking_starts(reader)
            tr.links(reader, event)
            tr.all_links(reader)
    refused_without_sqlites_text(caplog, raised, code)


@pytest.mark.parametrize("case", BUSY_OR_REFUSED)
@pytest.mark.parametrize(
    "prefix", ["BEGIN IMMEDIATE", "INSERT INTO tracking_start", "INSERT INTO change_log"]
)
def test_a_sqlite_error_in_a_write_is_a_fixed_refusal_and_writes_nothing(
    conn: sqlite3.Connection,
    accounts: tuple[int, int],
    caplog: pytest.LogCaptureFixture,
    prefix: str,
    case: tuple[str, type[Exception], str],
) -> None:
    code, error, message = case
    wallet, _ = accounts
    writer = cast(sqlite3.Connection, Failing(conn, prefix, code))
    with pytest.raises(error, match=message) as raised:
        tr.set_tracking_start(writer, wallet, START, at=AT)
    begin_busy = prefix == "BEGIN IMMEDIATE" and error is DbBusy  # `transaction` maps it itself, unlogged
    refused_without_sqlites_text(caplog, raised, code, logged=not begin_busy)
    assert tr.tracking_starts(conn) == {}
    assert conn.execute("SELECT count(*) FROM change_log").fetchone()[0] == 0


@pytest.mark.parametrize("case", BUSY_OR_REFUSED)
def test_a_failed_commit_of_a_grouped_write_is_a_fixed_refusal_and_writes_nothing(
    conn: sqlite3.Connection,
    accounts: tuple[int, int],
    caplog: pytest.LogCaptureFixture,
    case: tuple[str, type[Exception], str],
) -> None:
    code, error, message = case
    wallet, _ = accounts
    writer = cast(sqlite3.Connection, Failing(conn, "COMMIT", code))
    with pytest.raises(error, match=message) as raised:
        with tr.writing(writer):
            tr.set_tracking_start(writer, wallet, START, at=AT)
    refused_without_sqlites_text(caplog, raised, code)
    assert not conn.in_transaction
    assert tr.tracking_starts(conn) == {}
    assert conn.execute("SELECT count(*) FROM change_log").fetchone()[0] == 0


def test_the_schemas_refusals_keep_their_own_message(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    wallet, _ = accounts
    refuse_log_rows(conn)
    with pytest.raises(tr.TracingError, match="refused the tracking record"):
        with tr.writing(conn):
            tr.set_tracking_start(conn, wallet, START, at=AT)


def test_the_history_lists_every_tracking_and_link_row_in_the_order_written_t408(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    """ADR 0041 §5: what a report's input hash covers (T-503), as stored. Other kinds of change-log
    row (the event's own) aren't in it."""
    wallet, _ = accounts
    tr.set_tracking_start(conn, wallet, START, at=AT)
    bought = ev.add_event(conn, buy(wallet), at=AT)
    tr.add_link(conn, bought, tr.Link(TXID, 0, 500), at=AT)
    tr.remove_link(conn, bought, TXID, 0, at=LATER)
    tr.add_link(conn, bought, tr.Link(TXID, 1, 300), at=AT)  # logged after, with an earlier time
    history = tr.history(conn)
    assert [(r.kind, r.at, r.origin) for r in history] == [
        ("tracking_start", AT, "user"),
        ("lot_link", AT, "user"),
        ("lot_link", LATER, "user"),
        ("lot_link", AT, "user"),
    ]
    assert [r.id for r in history] == sorted(r.id for r in history)
    added, removed = history[1:3]
    assert (added.subject, added.before, removed.before, removed.after) == (
        removed.subject,
        None,
        added.after,
        "null",
    )
    assert json.loads(added.after)["sats"] == 500


def test_a_history_row_of_the_wrong_shape_is_refused_as_damage_t408() -> None:
    """The schema keeps these types (STRICT); a row that somehow lacks them is refused, never hashed."""

    class Rows:
        def __init__(self, row: tuple[Any, ...]) -> None:
            self.row = row

        def execute(self, sql: str, params: Any = ()) -> Any:
            row = self.row

            class Cursor:
                def fetchall(self) -> list[tuple[Any, ...]]:
                    return [row]

            return Cursor()

    good = (1, AT, "lot_link", "1:" + TXID + ":0", None, "{}", "user")
    assert len(tr.history(Rows(good))) == 1  # type: ignore[arg-type]
    for i, bad in ((0, "1"), (1, None), (3, 7), (4, b"{}"), (5, None), (6, 3)):
        row: list[Any] = list(good)
        row[i] = bad
        with pytest.raises(tr.TracingError, match="damaged"):
            tr.history(Rows(tuple(row)))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("column", "bad"),
    [
        pytest.param(0, 0, id="id-zero"),
        pytest.param(0, -3, id="id-negative"),
        pytest.param(1, "2026-10-14T12:00:00", id="at-naive"),
        pytest.param(1, "yesterday at noon, UTC", id="at-not-a-moment"),
        pytest.param(1, "2026-10-14T12:00Z", id="at-too-short"),
        pytest.param(2, "address_tag", id="kind-not-tracings"),
        pytest.param(3, "", id="subject-empty"),
        pytest.param(3, "1" * 20_001, id="subject-too-long"),
        pytest.param(4, "{not json", id="before-not-json"),
        pytest.param(5, "", id="after-empty"),
        pytest.param(5, '{"sats": NaN}', id="after-nan"),
        pytest.param(5, "[" * 100_000 + "]" * 100_000, id="after-nested-too-deep"),
        pytest.param(6, "heuristic", id="origin-a-mixing-flags"),
        pytest.param(6, "someone", id="origin-unknown"),
    ],
)
def test_a_history_row_of_the_right_types_that_breaks_the_tables_rules_is_refused_t408(
    column: int, bad: object
) -> None:
    """#503: the schema's rules (m0006-m0010) are checked again when read, so a damaged file's row of the
    right types is refused with the fixed message, never hashed."""

    class Rows:
        def __init__(self, row: tuple[Any, ...]) -> None:
            self.row = row

        def execute(self, sql: str, params: Any = ()) -> Any:
            row = self.row

            class Cursor:
                def fetchall(self) -> list[tuple[Any, ...]]:
                    return [row]

            return Cursor()

    good = (1, AT, "lot_link", "1:" + TXID + ":0", '{"sats": 1}', "null", None)
    assert tr.history(Rows(good))[0].before == '{"sats": 1}'  # type: ignore[arg-type]  # kept as stored
    row: list[Any] = list(good)
    row[column] = bad
    with pytest.raises(tr.TracingError, match="restore the user DB from a backup"):
        tr.history(Rows(tuple(row)))  # type: ignore[arg-type]


def test_a_log_time_in_another_zone_is_read_as_written(
    conn: sqlite3.Connection, accounts: tuple[int, int]
) -> None:
    """A write may log its time in any offset (`events.log_time`), so the read takes it, as stored."""
    wallet, _ = accounts
    tr.set_tracking_start(conn, wallet, START, at="2026-10-14T17:00:00+05:00")
    assert [r.at for r in tr.history(conn)] == ["2026-10-14T17:00:00+05:00"]
