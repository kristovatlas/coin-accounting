"""The 2025 opening allocation as stored (PLAN §2 `opening_allocation_2025`; ADR 0008 §6; m0021;
THREAT_MODEL T-408, T-508, T-509)."""

from __future__ import annotations

import dataclasses
import decimal
import json
import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from coinacct.storage import accounts as ac
from coinacct.storage import events as ev
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db
from coinacct.storage.migrations import STEPS

AT = "2026-10-14T12:00:00+00:00"
D = Decimal
MADE = datetime(2025, 1, 10, 12, tzinfo=UTC)  # when the user attests they made it
PLAIN = ev.OpeningPart(600, D("30.00"), date(2021, 5, 1))
GIFT = ev.OpeningPart(400, D("50.00"), date(2019, 2, 1), received=date(2023, 7, 1), loss_basis=D("20.00"))


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    c = open_db(open_data_dir(str(d)))
    record_chain(c, "regtest")
    yield c
    c.close()


@pytest.fixture
def wallet(conn: sqlite3.Connection) -> int:
    return ac.add_tax_account(conn, "Wallet", "self_custody")


def opening(account: int, *lots: ev.OpeningPart, **kw: Any) -> ev.Event:
    lots = lots or (PLAIN, GIFT)
    return ev.Event(
        "opening_allocation_2025",
        account,
        kw.pop("at", MADE),
        kw.pop("sats", sum(p.sats for p in lots)),
        kw.pop("usd", sum((p.basis for p in lots), D(0))),
        method=kw.pop("method", "specific unit allocation by wallet"),
        lots=lots,
        **kw,
    )


def logged(conn: sqlite3.Connection, subject: str) -> list[tuple[Any, Any]]:
    rows = conn.execute(
        "SELECT before, after FROM change_log WHERE kind = 'event' AND subject = ? ORDER BY id", (subject,)
    ).fetchall()
    return [(None if b is None else json.loads(b), None if a is None else json.loads(a)) for b, a in rows]


def test_an_opening_allocation_is_stored_read_back_and_logged_with_its_lots_t408(
    conn: sqlite3.Connection, wallet: int
) -> None:
    event = opening(wallet)
    event_id = ev.add_event(conn, event, at=AT)
    assert ev.events(conn) == [ev.Stored(event_id, event)]
    assert ev.read_event(conn, event_id) == event
    ((before, after),) = logged(conn, str(event_id))
    assert before is None
    assert (after["kind"], after["sats"], after["usd"], after["method"]) == (
        "opening_allocation_2025",
        1_000,
        "80.00",
        "specific unit allocation by wallet",
    )
    assert after["lots"] == [
        {
            "sats": 600,
            "basis": "30.00",
            "acquired": "2021-05-01",
            "always_long": 0,
            "received": None,
            "loss_basis": None,
        },
        {
            "sats": 400,
            "basis": "50.00",
            "acquired": "2019-02-01",
            "always_long": 0,
            "received": "2023-07-01",
            "loss_basis": "20.00",
        },
    ]


def test_an_edit_replaces_the_lots_and_a_removal_takes_them_with_it(
    conn: sqlite3.Connection, wallet: int
) -> None:
    event_id = ev.add_event(conn, opening(wallet), at=AT)
    inherited = ev.OpeningPart(1_000, D("80.00"), date(2024, 12, 31), always_long=True)
    edited = opening(wallet, inherited, method="one lot")
    ev.update_event(conn, event_id, edited, at=AT)
    assert ev.read_event(conn, event_id) == edited
    assert conn.execute("SELECT count(*) FROM opening_lot").fetchone() == (1,)
    (_, (before, after)) = logged(conn, str(event_id))
    assert (len(before["lots"]), after["lots"][0]["always_long"], after["method"]) == (2, 1, "one lot")
    ev.remove_event(conn, event_id, at=AT)
    assert ev.events(conn) == []
    for table in ("opening_lot", "opening_allocation"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)  # noqa: S608
    assert logged(conn, str(event_id))[-1][1] is None


def test_a_buy_can_become_an_opening_allocation_and_back(conn: sqlite3.Connection, wallet: int) -> None:
    event_id = ev.add_event(conn, ev.Event("buy", wallet, MADE, 1_000, D("80.00")), at=AT)
    ev.update_event(conn, event_id, opening(wallet), at=AT)
    assert ev.read_event(conn, event_id) == opening(wallet)
    back = ev.Event("buy", wallet, MADE, 1_000, D("80.00"))
    ev.update_event(conn, event_id, back, at=AT)
    assert ev.read_event(conn, event_id) == back
    assert conn.execute("SELECT count(*) FROM opening_lot").fetchone() == (0,)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"method": None}, "states the method"),
        ({"method": "  "}, "states the method"),
        ({"method": "x" * 501}, "method is text of 1 to 500"),
        ({"lots": ()}, "1 to 1000 lots"),
        ({"lots": [PLAIN]}, "1 to 1000 lots"),
        ({"lots": (PLAIN,) * 1001, "sats": 600_600, "usd": D("30030.00")}, "1 to 1000 lots"),
        ({"sats": 999}, "sats are its lots' sats"),
        ({"usd": D("80.01")}, "basis is its lots' basis"),
        ({"usd": None}, "the basis is a USD amount"),
        ({"fee_sats": 1}, "no fee, txid or valuation source"),
        ({"txid": "ab" * 32}, "no fee, txid or valuation source"),
        ({"valuation_source": "x"}, "no fee, txid or valuation source"),
        ({"to": 2}, "only a movement, has a destination"),
    ],
)
def test_an_opening_allocation_s_own_fields_are_checked(
    conn: sqlite3.Connection, wallet: int, change: dict[str, Any], message: str
) -> None:
    with pytest.raises(ev.EventError, match=message):
        ev.add_event(conn, dataclasses.replace(opening(wallet), **change), at=AT)
    assert ev.events(conn) == []


@pytest.mark.parametrize(
    ("lot", "message"),
    [
        (dataclasses.replace(PLAIN, sats=0), "a lot's sats"),
        (dataclasses.replace(PLAIN, basis=D("1.001")), "a lot's basis is a USD amount in exact cents"),
        (dataclasses.replace(PLAIN, basis=D("-1.00")), "a lot's basis is a USD amount in exact cents"),
        (dataclasses.replace(PLAIN, acquired=date(2025, 1, 1)), "genesis block to 2024-12-31"),
        (dataclasses.replace(PLAIN, acquired=date(2009, 1, 2)), "genesis block to 2024-12-31"),
        (dataclasses.replace(PLAIN, acquired=datetime(2021, 5, 1, tzinfo=UTC)), "genesis block to 2024"),
        (dataclasses.replace(PLAIN, always_long=1), "always_long is True or False"),  # type: ignore[arg-type]
        (dataclasses.replace(GIFT, received=date(2019, 1, 31)), "received date is from the lot's date"),
        (dataclasses.replace(GIFT, received=date(2025, 1, 1)), "received date is from the lot's date"),
        (dataclasses.replace(GIFT, received=None), "loss basis comes with the date it was received"),
        (dataclasses.replace(GIFT, loss_basis=D("50.00")), "loss basis is below the donor's basis"),
        (dataclasses.replace(GIFT, loss_basis=D("0.001")), "a loss basis is a USD amount in exact cents"),
    ],
)
def test_each_lot_is_checked_as_the_engine_checks_it(
    conn: sqlite3.Connection, wallet: int, lot: ev.OpeningPart, message: str
) -> None:
    event = opening(wallet, lot, sats=lot.sats if isinstance(lot.sats, int) and lot.sats else 1)
    event = dataclasses.replace(event, usd=D("1.00"))  # a valid total: the lots are checked before the sums
    with pytest.raises(ev.EventError, match=message):
        ev.add_event(conn, event, at=AT)


def test_it_is_made_no_earlier_than_the_lots_it_allocates_with_a_day_s_slack(
    conn: sqlite3.Connection, wallet: int
) -> None:
    late_gift = dataclasses.replace(GIFT, received=date(2024, 12, 31))
    early = datetime(2024, 12, 29, 23, tzinfo=UTC)  # two days before the gift arrived
    with pytest.raises(ev.EventError, match="after the lots it allocates were acquired"):
        ev.add_event(conn, opening(wallet, late_gift, at=early), at=AT)
    on_the_eve = datetime(2024, 12, 30, 1, tzinfo=UTC)  # a UTC moment can be a day behind the tax date
    assert ev.add_event(conn, opening(wallet, late_gift, at=on_the_eve), at=AT)


def test_another_kind_has_no_method_or_lots(conn: sqlite3.Connection, wallet: int) -> None:
    buy = ev.Event("buy", wallet, MADE, 600, D("30.00"))
    for change in ({"method": "fifo"}, {"lots": (PLAIN,)}):
        with pytest.raises(ev.EventError, match="only an opening allocation states a method and has lots"):
            ev.add_event(conn, dataclasses.replace(buy, **change), at=AT)


def test_one_opening_allocation_per_account(conn: sqlite3.Connection, wallet: int) -> None:
    ev.add_event(conn, opening(wallet), at=AT)
    with pytest.raises(ev.EventError, match="an account has one opening allocation"):
        ev.add_event(conn, opening(wallet), at=AT)
    buy = ev.add_event(conn, ev.Event("buy", wallet, MADE, 1_000, D("80.00")), at=AT)
    with pytest.raises(ev.EventError, match="an account has one opening allocation"):
        ev.update_event(conn, buy, opening(wallet), at=AT)
    other = ac.add_tax_account(conn, "Other", "self_custody")
    ev.add_event(conn, opening(other), at=AT)
    assert len(ev.events(conn)) == 3  # and the buy
    assert conn.execute("SELECT count(*) FROM opening_lot").fetchone() == (4,)


def test_a_choice_naming_its_lots_guards_it_as_any_event_s(conn: sqlite3.Connection, wallet: int) -> None:
    event_id = ev.add_event(conn, opening(wallet), at=AT)
    when = datetime(2025, 3, 1, tzinfo=UTC)
    sale = ev.add_event(conn, ev.Event("sell", wallet, when, 600, D("90.00")), at=AT)
    ev.identify(conn, sale, (ev.Choice(f"{event_id}@1", 600),), when, at=AT)
    with pytest.raises(ev.EventError, match="other events' choices name this event's lots"):
        ev.remove_event(conn, event_id, at=AT)
    swapped = opening(wallet, GIFT, PLAIN)  # lot 1 would be the gift
    with pytest.raises(ev.EventError, match="other events' choices name this event's lots"):
        ev.update_event(conn, event_id, swapped, at=AT)
    ev.update_event(conn, event_id, opening(wallet, method="restated"), at=AT)  # its lots unchanged


def test_the_schema_holds_the_lots_to_their_allocation_t408(conn: sqlite3.Connection, wallet: int) -> None:
    event_id = ev.add_event(conn, opening(wallet), at=AT)
    buy = ev.add_event(conn, ev.Event("buy", wallet, MADE, 600, D("30.00")), at=AT)
    lot = (
        "INSERT INTO opening_lot (event_id, n, sats, basis, acquired) VALUES (?, 3, 1, '1.00', '2020-01-01')"
    )
    for sql, args in [
        (lot, (buy,)),  # a buy has no opening lots
        ("INSERT INTO opening_allocation (event_id, method) VALUES (?, 'x')", (buy,)),
        ("UPDATE opening_lot SET sats = 1 WHERE event_id = ?", (event_id,)),  # replaced, never changed
        ("UPDATE opening_allocation SET event_id = ? WHERE event_id = ?", (buy, event_id)),
        ("UPDATE event SET kind = 'buy' WHERE id = ?", (event_id,)),  # it stays one while it has lots
        ("DELETE FROM event WHERE id = ?", (event_id,)),  # its lots first
        (lot.replace("'2020-01-01'", "'2025-01-01'"), (event_id,)),  # a lot's date is before 2025
        (lot.replace("'1.00'", "'-1'"), (event_id,)),  # a basis is never negative
        (
            "INSERT INTO opening_lot (event_id, n, sats, basis, acquired, loss_basis)"
            " VALUES (?, 3, 1, '2.00', '2020-01-01', '1.00')",  # a loss basis without its received date
            (event_id,),
        ),
    ]:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql, args)
    assert ev.read_event(conn, event_id) == opening(wallet)


@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM opening_lot WHERE n = 2",  # its sats no longer add up
        "DELETE FROM opening_allocation",  # no method
        "DELETE FROM opening_lot",  # no lots
        "UPDATE event SET sats = 999 WHERE kind = 'opening_allocation_2025'",
        # a gap in the numbers: lot 2 renumbered as 3, the rest intact
        "INSERT INTO opening_lot SELECT event_id, 3, sats, basis, acquired, always_long, received, loss_basis"
        " FROM opening_lot WHERE n = 2; DELETE FROM opening_lot WHERE n = 2",
        "INSERT INTO opening_lot (event_id, n, sats, basis, acquired) SELECT id, 1, 1, '1.00', '2020-01-01'"
        " FROM event WHERE kind = 'buy'",  # lots on another kind (the trigger dropped)
        "UPDATE opening_lot SET basis = '50.000' WHERE n = 2",  # not as the module writes cents
    ],
)
def test_a_damaged_allocation_is_refused_on_read_never_half_used_t408(
    conn: sqlite3.Connection, wallet: int, damage: str
) -> None:
    ev.add_event(conn, opening(wallet), at=AT)  # id 1
    ev.add_event(conn, ev.Event("buy", wallet, MADE, 600, D("30.00")), at=AT)
    conn.executescript(
        "DROP TRIGGER opening_lot_stays_its_events; DROP TRIGGER opening_lot_is_an_openings;"
        " DROP TRIGGER event_opening_keeps_its_kind; DROP TRIGGER opening_allocation_is_an_openings;"
        " PRAGMA foreign_keys = OFF;"
    )
    conn.executescript(damage)
    with pytest.raises(ev.EventError, match="a stored event is damaged"):
        ev.events(conn)


def test_the_upgrade_from_schema_20_keeps_every_event_adr0038(tmp_path: Path) -> None:
    d = tmp_path / "old"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    old = open_db(data, steps=list(STEPS[:20]))
    try:
        record_chain(old, "regtest")
        wallet = ac.add_tax_account(old, "Wallet", "self_custody")
        bought = ev.add_event(old, ev.Event("buy", wallet, MADE, 600, D("30.00")), at=AT)
        rows = old.execute("SELECT * FROM event").fetchall()
        log = old.execute("SELECT * FROM change_log").fetchall()
    finally:
        old.close()
    conn = open_db(data)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(STEPS) == 21
        assert conn.execute("SELECT * FROM event").fetchall() == rows
        assert conn.execute("SELECT * FROM change_log").fetchall() == log
        made = ev.add_event(conn, opening(wallet), at=AT)
        assert [s.id for s in ev.events(conn)] == [bought, made]
    finally:
        conn.close()


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE event SET kind = 'buy' WHERE kind = 'opening_allocation_2025'",  # its lots on a buy
        "DELETE FROM event WHERE kind = 'opening_allocation_2025'",  # its lots on no event
        "DELETE FROM opening_lot; UPDATE event SET kind = 'buy' WHERE kind = 'opening_allocation_2025'",
    ],
)
def test_rows_left_on_another_kind_or_no_event_are_refused_t408(
    conn: sqlite3.Connection, wallet: int, damage: str
) -> None:
    """The only opening allocation changed outside the app: never read as a buy without its lots."""
    event_id = ev.add_event(conn, opening(wallet), at=AT)
    conn.executescript("DROP TRIGGER event_opening_keeps_its_kind; PRAGMA foreign_keys = OFF;")
    conn.executescript(damage)
    with pytest.raises(ev.EventError, match="a stored event is damaged"):
        ev.events(conn)
    if conn.execute("SELECT 1 FROM event WHERE id = ?", (event_id,)).fetchone() is not None:
        with pytest.raises(ev.EventError, match="a stored event is damaged"):
            ev.read_event(conn, event_id)


def test_an_opening_lot_s_number_names_no_event(conn: sqlite3.Connection, wallet: int) -> None:
    """A choice of `<id>@1` names the allocation's first lot, not event 1; a move after it still counts."""
    first = ev.add_event(
        conn, ev.Event("buy", wallet, datetime(2024, 6, 1, tzinfo=UTC), 10, D("1.00")), at=AT
    )
    event_id = ev.add_event(conn, opening(wallet), at=AT)
    other = ac.add_tax_account(conn, "Other", "self_custody")
    when = datetime(2025, 3, 1, tzinfo=UTC)
    move = ev.add_event(conn, ev.Event("self_transfer", wallet, when, 600, to=other), at=AT)
    later = datetime(2025, 4, 1, tzinfo=UTC)
    sale = ev.add_event(conn, ev.Event("sell", other, later, 600, D("90.00")), at=AT)
    assert first == 1
    ev.identify(conn, sale, (ev.Choice(f"{event_id}@{first}@{move}", 600),), later, at=AT)
    ev.remove_event(conn, first, at=AT)  # named only as a lot's number
    with pytest.raises(ev.EventError, match="other events' choices name this event's lots"):
        ev.remove_event(conn, move, at=AT)
    with pytest.raises(ev.EventError, match="other events' choices name this event's lots"):
        ev.remove_event(conn, event_id, at=AT)


def test_its_attested_moment_can_be_corrected_while_its_lots_are_chosen(
    conn: sqlite3.Connection, wallet: int
) -> None:
    """When it was made changes none of its lots, so a choice naming them doesn't hold it."""
    event_id = ev.add_event(conn, opening(wallet), at=AT)
    when = datetime(2025, 3, 1, tzinfo=UTC)
    sale = ev.add_event(conn, ev.Event("sell", wallet, when, 600, D("90.00")), at=AT)
    ev.identify(conn, sale, (ev.Choice(f"{event_id}@1", 600),), when, at=AT)
    corrected = opening(wallet, at=datetime(2025, 1, 4, 9, tzinfo=UTC))
    ev.update_event(conn, event_id, corrected, at=AT)
    assert ev.read_event(conn, event_id) == corrected


def test_its_basis_adds_up_in_the_fixed_money_context_t502(conn: sqlite3.Connection, wallet: int) -> None:
    """The caller's decimal context neither rounds the lots' total nor raises (T-502)."""
    lots = (
        ev.OpeningPart(1, D("123456789012.34"), date(2020, 1, 1)),
        ev.OpeningPart(1, D("0.01"), date(2020, 1, 1)),
    )
    exact, rounded = (opening(wallet, *lots, usd=D(t)) for t in ("123456789012.35", "123456789000.00"))
    with decimal.localcontext(decimal.Context(prec=6, traps=[decimal.Inexact, decimal.Rounded])):
        with pytest.raises(ev.EventError, match="basis is its lots' basis"):
            ev.add_event(conn, rounded, at=AT)
        event_id = ev.add_event(conn, exact, at=AT)
    assert ev.read_event(conn, event_id).usd == D("123456789012.35")


def test_an_allocation_s_rows_left_behind_its_event_are_damage_on_a_direct_read_t408(
    conn: sqlite3.Connection, wallet: int
) -> None:
    event_id = ev.add_event(conn, opening(wallet), at=AT)
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("DELETE FROM event WHERE id = ?", (event_id,))
    with pytest.raises(ev.EventError, match="a stored event is damaged"):
        ev.read_event(conn, event_id)
    with pytest.raises(ev.EventNotFound):
        ev.read_event(conn, event_id + 1)
