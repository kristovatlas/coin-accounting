"""The user's stored events through the lot engine (PLAN §7, M6): the mapping to the engine's input and the
run. Synthetic data only."""

from __future__ import annotations

import dataclasses
import functools
import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import pytest

from coinacct.chain.spenders import BIP30_OVERWRITTEN
from coinacct.domain.chain import Outpoint, Tx, TxIn, TxOut
from coinacct.services import chain_sync, imports
from coinacct.services.imports import ImportRefused
from coinacct.services.ledger import (
    DEFAULT_CONFIRMATIONS,
    Check,
    Ledger,
    Run,
    Traced,
    Unchecked,
    UncheckedCoin,
    UncheckedWallet,
    _stale_choice,
    automatic_accounts,
    engine_events,
    refused,
    standing_methods,
)
from coinacct.storage import accounts as ac
from coinacct.storage import chain_cache as cc
from coinacct.storage import events as ev
from coinacct.storage import settings
from coinacct.storage import tracing as tr
from coinacct.storage.chain_state import Tip, record_chain, set_tip
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader
from coinacct.tax import engine
from coinacct.tax.engine import Acquisition, Coin, Disposal, Pick, Spent, Transfer, Untraced, WalletTx
from tests.unit.services.test_named_txs import core_json

AT = "2026-10-14T12:00:00+00:00"
D = Decimal
NEW_YORK = ZoneInfo("America/New_York")
ALLOWED = timedelta(hours=2)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Ledger]]:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    conn = open_db(data)
    record_chain(conn, "regtest")
    yield conn, Ledger(functools.partial(open_reader, data))
    conn.close()


def test_a_moment_late_in_the_day_utc_is_the_previous_day_in_new_york() -> None:
    late = ev.Stored(1, ev.Event("buy", 7, datetime(2025, 1, 1, 3, tzinfo=UTC), 1_000, D("10.00")))
    (acq,) = engine_events([late], {}, NEW_YORK)
    assert isinstance(acq, Acquisition)
    assert (acq.id, acq.account, acq.on, acq.sats, acq.basis) == (
        "1",
        "7",
        date(2024, 12, 31),
        1_000,
        D("10.00"),
    )


def test_a_buys_withheld_fee_comes_off_its_lot_adr0043() -> None:
    bought = ev.Stored(
        1, ev.Event("buy", 7, datetime(2025, 1, 1, 12, tzinfo=UTC), 1_000, D("10.00"), fee_sats=1)
    )
    (acq,) = engine_events([bought], {}, NEW_YORK)
    assert isinstance(acq, Acquisition)
    assert (acq.sats, acq.basis) == (999, D("10.00"))  # the sats credited, the full cash paid


def test_a_choice_becomes_the_events_picks() -> None:
    when = datetime(2025, 3, 1, 12, tzinfo=UTC)
    sale = ev.Stored(2, ev.Event("sell", 7, when, 1_000, D("50.00")))
    move = ev.Stored(3, ev.Event("deposit", 7, when, 500, to=8, fee_sats=10))
    chosen = {2: ((ev.Choice("1", 1_000),), when)}
    out = engine_events([move, sale], chosen, NEW_YORK)
    assert [e.id for e in out] == ["2", "3"]  # by moment, then id
    sold, moved = out
    assert isinstance(sold, Disposal) and isinstance(moved, Transfer)
    assert (sold.picks, sold.identified_at, sold.proceeds) == ((Pick("1", 1_000),), when, D("50.00"))
    assert (moved.to, moved.fee_sats, moved.picks) == ("8", 10, None)


def test_only_a_fifo_standing_order_is_passed_on() -> None:
    accounts = [
        ac.TaxAccount(1, "a", "custodial", 2, "fifo", True, True),
        ac.TaxAccount(2, "b", "custodial", 2, "specific", True, True),
        ac.TaxAccount(3, "c", "self_custody", None, None, True, False),
    ]
    assert standing_methods(accounts) == {"1": "fifo"}


def test_the_ledger_runs_the_stored_events(db: tuple[sqlite3.Connection, Ledger]) -> None:
    conn, ledger = db
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    x = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange, automatic=False)  # lots chosen
    bought = ev.add_event(
        conn, ev.Event("buy", x, datetime(2024, 1, 2, tzinfo=UTC), 1_000, D("10.00")), at=AT
    )
    sale = ev.add_event(
        conn, ev.Event("sell", x, datetime(2025, 3, 1, 12, tzinfo=UTC), 400, D("30.00")), at=AT
    )
    ev.identify(conn, sale, (ev.Choice(str(bought), 400),), datetime(2025, 3, 1, 11, tzinfo=UTC), at=AT)
    settings.set_time_zone(conn, "America/New_York")
    run = ledger.run()
    inputs, result = run.inputs, run.result
    assert [e.id for e in inputs] == [str(bought), str(sale)]
    (row,) = result.allocations
    assert (row.lot, row.sats, row.basis, row.proceeds, row.long_term) == (
        str(bought),
        400,
        D("4.00"),
        D("30.00"),
        True,
    )
    assert result.late == ()
    assert run.ignored == ()


def test_the_ledger_takes_tax_dates_in_the_stored_time_zone(db: tuple[sqlite3.Connection, Ledger]) -> None:
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody")
    ev.add_event(conn, ev.Event("buy", wallet, datetime(2025, 1, 1, 3, tzinfo=UTC), 1_000, D("10.00")), at=AT)
    (utc,) = ledger.run().inputs
    assert utc.on == date(2025, 1, 1)  # UTC until the user sets a zone
    settings.set_time_zone(conn, "America/New_York")
    (local,) = ledger.run().inputs
    assert local.on == date(2024, 12, 31)


@pytest.mark.parametrize(("automatic", "lot"), [(True, "first"), (False, "second")])
def test_an_automatic_account_takes_the_standing_method_adr0021(
    db: tuple[sqlite3.Connection, Ledger], automatic: bool, lot: str
) -> None:
    conn, ledger = db
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    x = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange, automatic=automatic)
    first = ev.add_event(conn, ev.Event("buy", x, datetime(2024, 1, 2, tzinfo=UTC), 1_000, D("10.00")), at=AT)
    second = ev.add_event(
        conn, ev.Event("buy", x, datetime(2024, 6, 2, tzinfo=UTC), 1_000, D("50.00")), at=AT
    )
    sale = ev.add_event(
        conn, ev.Event("sell", x, datetime(2025, 3, 1, 12, tzinfo=UTC), 1_000, D("60.00")), at=AT
    )
    ev.identify(conn, sale, (ev.Choice(str(second), 1_000),), datetime(2025, 3, 1, 11, tzinfo=UTC), at=AT)
    run = ledger.run()
    inputs, result = run.inputs, run.result
    (sold,) = [e for e in inputs if e.id == str(sale)]
    assert isinstance(sold, Disposal)
    assert sold.picks == (None if automatic else (Pick(str(second), 1_000),))
    (row,) = result.allocations
    assert row.lot == {"first": str(first), "second": str(second)}[lot]  # FIFO's oldest, or the choice
    assert result.late == ()
    assert (run.automatic, run.stale) == (((sale,) if automatic else ()), ())


def test_engine_events_drops_a_choice_on_an_automatic_account() -> None:
    when = datetime(2025, 3, 1, 12, tzinfo=UTC)
    sale = ev.Stored(2, ev.Event("sell", 7, when, 1_000, D("50.00")))
    chosen = {2: ((ev.Choice("1", 1_000),), when)}
    (manual,) = engine_events([sale], chosen, NEW_YORK)
    (auto,) = engine_events([sale], chosen, NEW_YORK, frozenset({2}))
    assert isinstance(manual, Disposal) and isinstance(auto, Disposal)
    assert (manual.picks, auto.picks, auto.identified_at) == ((Pick("1", 1_000),), None, None)


def test_automatic_mode_over_specific_identification_keeps_the_choices() -> None:
    accounts = [
        ac.TaxAccount(1, "a", "custodial", 2, "fifo", True, True),
        ac.TaxAccount(2, "b", "custodial", 2, "specific", True, True),  # nothing to select automatically
        ac.TaxAccount(3, "c", "self_custody", None, None, True, False),
        ac.TaxAccount(4, "d", "custodial", 2, "fifo", False, True),
    ]
    assert automatic_accounts(accounts) == {1, 3}


def test_a_damaged_time_zone_keeps_its_remedy(db: tuple[sqlite3.Connection, Ledger]) -> None:
    conn, ledger = db
    conn.execute("INSERT INTO setting (key, value) VALUES ('time_zone', 'Not/A_Zone')")
    with pytest.raises(ImportRefused, match="set the time zone again"):
        ledger.run()


def test_a_damaged_confirmation_threshold_keeps_its_remedy_t408(
    db: tuple[sqlite3.Connection, Ledger],
) -> None:
    conn, ledger = db
    conn.execute("PRAGMA ignore_check_constraints = ON")  # m0015's CHECK would refuse it
    conn.execute("INSERT INTO setting (key, value) VALUES ('confirmations', '0')")
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(ImportRefused, match="confirmation threshold is damaged"):
        ledger.run()


def test_a_choice_naming_a_lot_an_automatic_movement_moved_is_ignored_too(
    db: tuple[sqlite3.Connection, Ledger],
) -> None:
    """An automatic wallet's deposit takes FIFO whatever its stored choice, so a manual exchange sale's
    choice of the lot it would have moved could name a lot the run never makes: it is ignored too."""
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody")  # automatic, the default
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    x = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange, automatic=False)
    a = ev.add_event(
        conn, ev.Event("buy", wallet, datetime(2024, 1, 2, tzinfo=UTC), 1_000, D("10.00")), at=AT
    )
    b = ev.add_event(
        conn, ev.Event("buy", wallet, datetime(2024, 2, 2, tzinfo=UTC), 1_000, D("20.00")), at=AT
    )
    deposit = ev.add_event(
        conn, ev.Event("deposit", wallet, datetime(2024, 3, 2, tzinfo=UTC), 1_000, to=x), at=AT
    )
    ev.identify(conn, deposit, (ev.Choice(str(b), 1_000),), datetime(2024, 3, 2, tzinfo=UTC), at=AT)
    sale = ev.add_event(conn, ev.Event("sell", x, datetime(2025, 3, 1, tzinfo=UTC), 1_000, D("60.00")), at=AT)
    ev.identify(conn, sale, (ev.Choice(f"{b}@{deposit}", 1_000),), datetime(2025, 3, 1, tzinfo=UTC), at=AT)
    run = ledger.run()  # doesn't stop on a lot the run never makes
    assert (run.automatic, run.stale) == (
        (deposit,),
        (sale,),
    )  # the deposit's (automatic), the now stale sale's
    (row,) = run.result.allocations
    assert row.lot == f"{a}@{deposit}"  # FIFO moved the oldest lot, and the sale took it


def test_a_downstream_choice_of_a_lot_the_run_makes_stands(db: tuple[sqlite3.Connection, Ledger]) -> None:
    """An automatic wallet's deposit takes FIFO and moves its oldest lot; a manual exchange sale that
    chose exactly that moved lot keeps its choice, over the exchange's own older lot."""
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody")  # automatic, the default
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    x = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange, automatic=False)
    own = ev.add_event(conn, ev.Event("buy", x, datetime(2023, 1, 2, tzinfo=UTC), 1_000, D("5.00")), at=AT)
    a = ev.add_event(
        conn, ev.Event("buy", wallet, datetime(2024, 1, 2, tzinfo=UTC), 1_000, D("10.00")), at=AT
    )
    deposit = ev.add_event(
        conn, ev.Event("deposit", wallet, datetime(2024, 3, 2, tzinfo=UTC), 1_000, to=x), at=AT
    )
    sale = ev.add_event(conn, ev.Event("sell", x, datetime(2025, 3, 1, tzinfo=UTC), 1_000, D("60.00")), at=AT)
    ev.identify(conn, sale, (ev.Choice(f"{a}@{deposit}", 1_000),), datetime(2025, 3, 1, tzinfo=UTC), at=AT)
    run = ledger.run()
    assert run.ignored == ()
    (row,) = run.result.allocations
    assert row.lot == f"{a}@{deposit}" != str(own)


def test_a_choice_stale_after_a_movement_without_one_falls_back(
    db: tuple[sqlite3.Connection, Ledger],
) -> None:
    """A deposit with no choice of its own moves FIFO's oldest lot; a sale's choice of another lot it
    would have moved names a lot the run never makes, so it takes FIFO and is listed."""
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody")
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    x = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange, automatic=False)
    a = ev.add_event(
        conn, ev.Event("buy", wallet, datetime(2024, 1, 2, tzinfo=UTC), 1_000, D("10.00")), at=AT
    )
    b = ev.add_event(
        conn, ev.Event("buy", wallet, datetime(2024, 2, 2, tzinfo=UTC), 1_000, D("20.00")), at=AT
    )
    deposit = ev.add_event(
        conn, ev.Event("deposit", wallet, datetime(2024, 3, 2, tzinfo=UTC), 1_000, to=x), at=AT
    )
    sale = ev.add_event(conn, ev.Event("sell", x, datetime(2025, 3, 1, tzinfo=UTC), 1_000, D("60.00")), at=AT)
    ev.identify(conn, sale, (ev.Choice(f"{b}@{deposit}", 1_000),), datetime(2025, 3, 1, tzinfo=UTC), at=AT)
    run = ledger.run()
    assert (run.automatic, run.stale, run.ignored) == ((), (sale,), (sale,))
    (row,) = run.result.allocations
    assert row.lot == f"{a}@{deposit}"


@pytest.mark.parametrize(
    "refusal",
    [
        "event '1': a coin-traced wallet's spends come as its WalletTx",  # not a choice's refusal at all
        "event '1': lot '9' isn't held in account '1'",  # a stale choice's words, but event 1 stored none
    ],
)
def test_an_engine_refusal_that_isnt_a_stale_choice_still_stops_the_run(
    db: tuple[sqlite3.Connection, Ledger], monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """Only a stored choice's stale refusal is retried with the standing method; any other refusal
    stops the run at once. The engine is made to refuse: stored events that would make it refuse are
    refused by storage first, and wallet self-transfers are now traced (ADR 0041)."""
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody")
    ev.add_event(conn, ev.Event("buy", wallet, datetime(2024, 1, 2, tzinfo=UTC), 1_000, D("10.00")), at=AT)
    runs: list[int] = []

    def refuse(*args: object, **kwargs: object) -> engine.Result:
        runs.append(1)
        raise engine.EngineError(refusal)

    monkeypatch.setattr(engine, "run", refuse)
    with pytest.raises(ImportRefused) as refused:
        ledger.run()
    # the fixed message naming only the event (T-403), after one run: no retry
    message = "the lot engine can't use event 1 as stored: check it, its accounts and its lots"
    assert (str(refused.value), runs) == (message, [1])


def test_a_damaged_stored_event_keeps_its_remedy(db: tuple[sqlite3.Connection, Ledger]) -> None:
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody")
    ev.add_event(conn, ev.Event("buy", wallet, datetime(2024, 1, 2, tzinfo=UTC), 1_000, D("10.00")), at=AT)
    conn.execute("UPDATE event SET usd = '1.001'")
    with pytest.raises(ImportRefused, match="restore the user DB from a backup"):
        ledger.run()


def test_a_choice_of_more_sats_than_its_lot_still_holds_falls_back(
    db: tuple[sqlite3.Connection, Ledger],
) -> None:
    """A sale without a choice takes 600 of the only lot; a later sale's choice of 500 of it is stale."""
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody", automatic=False)
    a = ev.add_event(
        conn, ev.Event("buy", wallet, datetime(2024, 1, 2, tzinfo=UTC), 1_000, D("10.00")), at=AT
    )
    ev.add_event(conn, ev.Event("sell", wallet, datetime(2024, 6, 1, tzinfo=UTC), 600, D("9.00")), at=AT)
    later = ev.add_event(
        conn, ev.Event("sell", wallet, datetime(2025, 6, 1, tzinfo=UTC), 500, D("9.00")), at=AT
    )
    ev.identify(conn, later, (ev.Choice(str(a), 500),), datetime(2025, 6, 1, tzinfo=UTC), at=AT)
    run = ledger.run()
    assert (run.automatic, run.stale) == ((), (later,))
    assert [(r.disposal, r.lot, r.sats) for r in run.result.allocations][-1] == (str(later), str(a), 400)
    assert [type(b).__name__ for b in run.result.blocking] == ["MissingLots"]  # the 100 sats it lacks


def test_a_transfers_choice_leaving_no_sats_for_its_fee_stops_the_run_naming_it(
    db: tuple[sqlite3.Connection, Ledger],
) -> None:
    """A deposit chose the 1,980 sats that arrive; an earlier sale added later took the sats its fee
    needed. Its chosen lots are still held, so the choice isn't stale: FIFO for the whole deposit would
    move other lots than the user's (ADR 0043). The run stops, naming the deposit."""
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody", automatic=False)
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    x = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange, automatic=False)
    a = ev.add_event(
        conn, ev.Event("buy", wallet, datetime(2024, 1, 2, tzinfo=UTC), 1_000, D("10.00")), at=AT
    )
    b = ev.add_event(
        conn, ev.Event("buy", wallet, datetime(2024, 1, 3, tzinfo=UTC), 1_000, D("10.00")), at=AT
    )
    c = ev.add_event(conn, ev.Event("buy", wallet, datetime(2024, 1, 4, tzinfo=UTC), 20, D("1.00")), at=AT)
    deposit = ev.add_event(
        conn, ev.Event("deposit", wallet, datetime(2024, 3, 2, tzinfo=UTC), 1_990, to=x, fee_sats=10), at=AT
    )
    picks = (ev.Choice(str(a), 1_000), ev.Choice(str(b), 980))
    ev.identify(conn, deposit, picks, datetime(2024, 3, 2, tzinfo=UTC), at=AT)
    assert ledger.run().stale == ()  # c's 20 sats pay the fee
    sale = ev.add_event(
        conn, ev.Event("sell", wallet, datetime(2024, 2, 1, tzinfo=UTC), 40, D("1.00")), at=AT
    )
    ev.identify(
        conn, sale, (ev.Choice(str(c), 20), ev.Choice(str(b), 20)), datetime(2024, 2, 1, tzinfo=UTC), at=AT
    )
    with pytest.raises(ImportRefused) as refusal:
        ledger.run()
    assert str(refusal.value) == NAMED.format(deposit)


NAMED = "the lot engine can't use event {} as stored: check it, its accounts and its lots"
UNNAMED = "the lot engine can't use the stored events: check them, or restore from a backup"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("event '12': lot 'x' isn't held in account '3'", NAMED.format(12)),
        ("transfer '7': its fee is a whole number of sats below the sats it moves", NAMED.format(7)),
        ("gift '9': its FMV basis is above the donor's", NAMED.format(9)),
        ("an event names its id and its account", UNNAMED),
        ("event 'x@1' appears twice", UNNAMED),
        ("event '012' appears twice", UNNAMED),
        ("wallet tx 'tx5': its outputs pay its leaving events, and only those", NAMED.format(5)),
    ],
)
def test_an_engine_refusal_names_only_the_event_t403(message: str, expected: str) -> None:
    assert str(refused(engine.EngineError(message))) == expected


def test_a_withdrawals_choice_in_an_account_left_without_lots_falls_back(
    db: tuple[sqlite3.Connection, Ledger],
) -> None:
    """A deposit without a choice moved lot a into the exchange, and a withdrawal chose it there; a sale
    added before the deposit takes a, so the exchange gets no lots and the choice names none: it is
    stale, and the withdrawal's sats become an unrecorded lot of unknown basis."""
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody")
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    x = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange, automatic=False)
    cold = ac.add_tax_account(conn, "Cold", "self_custody")
    tr.set_tracking_start(conn, cold, datetime(2020, 1, 1, tzinfo=UTC), at=AT)  # it doesn't block apart
    a = ev.add_event(
        conn, ev.Event("buy", wallet, datetime(2024, 1, 2, tzinfo=UTC), 1_000, D("10.00")), at=AT
    )
    deposit = ev.add_event(
        conn, ev.Event("deposit", wallet, datetime(2024, 3, 2, tzinfo=UTC), 1_000, to=x), at=AT
    )
    out = ev.add_event(
        conn, ev.Event("withdrawal", x, datetime(2024, 4, 2, tzinfo=UTC), 1_000, to=cold), at=AT
    )
    ev.identify(conn, out, (ev.Choice(f"{a}@{deposit}", 1_000),), datetime(2024, 4, 2, tzinfo=UTC), at=AT)
    assert ledger.run().stale == ()
    ev.add_event(conn, ev.Event("sell", wallet, datetime(2024, 2, 1, tzinfo=UTC), 1_000, D("20.00")), at=AT)
    run = ledger.run()
    assert (run.automatic, run.stale) == ((), (out,))
    assert [type(b).__name__ for b in run.result.blocking] == ["MissingLots", "UnknownBasis"]


@pytest.mark.parametrize(
    "message",
    [
        "event '4': lot '1@3' isn't held in account '2'",
        "event '4': lot '1@3' holds fewer sats than chosen",
        "transfer '4': an account without lots has none to choose",
    ],
)
def test_only_the_stale_refusals_count_as_stale(message: str) -> None:
    chosen = {4: ((ev.Choice("1@3", 10),), datetime(2025, 1, 1, tzinfo=UTC))}
    assert _stale_choice(engine.EngineError(message), chosen, set()) == 4
    assert _stale_choice(engine.EngineError(message + " and more"), chosen, set()) is None  # anchored
    assert _stale_choice(engine.EngineError(message + "\n"), chosen, set()) is None  # to the very end
    assert _stale_choice(engine.EngineError(message), chosen, {4}) is None  # once only


def test_a_fee_short_choice_isnt_stale_adr0043() -> None:
    chosen = {4: ((ev.Choice("1@3", 10),), datetime(2025, 1, 1, tzinfo=UTC))}
    fee = "event '4': the account holds too few sats for the fee besides the chosen lots"
    assert _stale_choice(engine.EngineError(fee), chosen, set()) is None


def test_a_lot_id_cant_make_another_refusal_look_stale() -> None:
    chosen = {4: ((ev.Choice("x", 10),), datetime(2025, 1, 1, tzinfo=UTC))}
    forged = "event '4': lot 'x' isn't held in account '2' was named, and the chosen lots don't add up"
    assert _stale_choice(engine.EngineError(forged), chosen, set()) is None


@pytest.mark.parametrize("automatic", [True, False])
def test_a_damaged_stored_choice_is_refused_with_its_remedy_t408(
    db: tuple[sqlite3.Connection, Ledger], automatic: bool
) -> None:
    """Whether the account would use the choice or not, a damaged one is never dropped or half-used."""
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody", automatic=automatic)
    a = ev.add_event(
        conn, ev.Event("buy", wallet, datetime(2024, 1, 2, tzinfo=UTC), 1_000, D("10.00")), at=AT
    )
    sale = ev.add_event(
        conn, ev.Event("sell", wallet, datetime(2025, 3, 1, tzinfo=UTC), 1_000, D("60.00")), at=AT
    )
    ev.identify(conn, sale, (ev.Choice(str(a), 1_000),), datetime(2025, 3, 1, tzinfo=UTC), at=AT)
    conn.execute("DROP TRIGGER identification_is_replaced_never_edited")  # damage that bypasses the module
    conn.execute("UPDATE identification SET sats = 999")
    with pytest.raises(ImportRefused, match="damaged"):
        ledger.run()


def _decimals(value: object) -> list[Decimal]:
    """Every Decimal in `value`, through dataclass fields, tuples and lists."""
    if isinstance(value, Decimal):
        return [value]
    if isinstance(value, tuple | list):
        return [d for v in value for d in _decimals(v)]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return [d for f in dataclasses.fields(value) for d in _decimals(getattr(value, f.name))]
    return []


def test_every_usd_amount_from_storage_is_in_exact_cents_395(db: tuple[sqlite3.Connection, Ledger]) -> None:
    """#395: the input hash takes a USD amount only at exponent -2 without a negative zero, so every
    Decimal in the engine's input built from storage is in that form, however it was entered: whole
    dollars, one decimal, three decimals, a negative and a negative zero, on every kind of event."""
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody")
    cold = ac.add_tax_account(conn, "Cold", "self_custody")
    entity = ac.add_entity(conn, "Some exchange", "exchange")
    exchange = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=entity)
    other = ac.add_tax_account(conn, "Other exchange", "custodial", entity_id=entity)
    jan, jun, jul = (datetime(2025, m, 2, 12, tzinfo=UTC) for m in (1, 6, 7))
    entered = [
        ev.Event("buy", wallet, jan, 10_000, D("10"), fee_sats=1),
        ev.Event("p2p_buy", wallet, jan, 10_000, D("7.5")),
        ev.Event("income", wallet, jan, 10_000, D("0")),
        ev.Event("gift_in", wallet, jan, 10_000, None, fmv=D("12.300"), donor_acquired=date(2020, 1, 1)),
        ev.Event("gift_in", wallet, jan, 10_000, D("4"), fmv=D("5.1"), donor_acquired=date(2020, 1, 1)),
        ev.Event("inherit", wallet, jan, 10_000, D("100.000")),
        ev.Event("sell", wallet, jun, 1_000, D("-3")),
        ev.Event("sell", wallet, jun, 1_000, D("-0.00")),
        ev.Event("spend", wallet, jun, 1_000, D("20.000")),
        ev.Event("gift_out", wallet, jun, 1_000, D("0")),
        ev.Event("deposit", wallet, jul, 2_000, to=exchange, fee_sats=10),
        ev.Event("self_transfer", wallet, jul, 2_000, to=cold, fee_sats=10),
        ev.Event(
            "withdrawal", other, jul, 500, to=cold, missing_basis=D("3"), missing_acquired=date(2023, 1, 1)
        ),
        ev.Event(  # its lots' bases and loss basis, however typed, reach the engine in cents too
            "opening_allocation_2025",
            exchange,
            jan,
            2_000,
            D("10.0"),
            method="by account",
            lots=(
                ev.OpeningPart(1_000, D("4"), date(2020, 1, 1)),
                ev.OpeningPart(
                    1_000, D("6.000"), date(2020, 1, 1), received=date(2021, 1, 1), loss_basis=D("5.0")
                ),
            ),
        ),
    ]
    for e in entered:
        ev.add_event(conn, e, at=AT)
    inputs = ledger.run().inputs
    stored_kinds = [e for e in inputs if isinstance(e, Acquisition | Disposal | Transfer)]
    openings = [e for e in inputs if isinstance(e, engine.OpeningAllocation)]
    assert len(stored_kinds) + len(openings) == len(inputs) == len(entered)
    every = {e.kind for e in stored_kinds} | {ev.OPENING for _ in openings}
    assert every == ev.ACQUISITIONS | ev.MOVEMENTS | ev.DISPOSALS | {ev.OPENING}  # every kind
    amounts = _decimals(inputs)
    # each amount entered reaches the engine, at the cent: 5 bases (a 6th unknown), 2 FMVs, 4 proceeds,
    # a missing basis and an opening's lots, `str` showing the exponent and the sign
    entered_as = ["10.00", "7.50", "0.00", "4.00", "100.00", "12.30", "5.10"]
    entered_as += ["-3.00", "0.00", "20.00", "0.00", "3.00"]
    entered_as += ["4.00", "6.00", "5.00"]  # the opening's lots: two bases and a loss basis
    assert sorted(str(a) for a in amounts) == sorted(entered_as)
    for amount in amounts:
        assert amount.as_tuple().exponent == -2, amount
        assert not (amount.is_zero() and amount.is_signed()), amount


# Coin-traced wallets (ADR 0041, #293): synthetic scripts, txids and blocks only.
WALLET_SCRIPT = "0014" + "11" * 20
OTHER_SCRIPT = "0014" + "22" * 20  # another of the user's wallets
STRANGER = "0014" + "33" * 20  # nobody the user records
OP_RETURN = "6a04" + "44" * 4  # a zero-value data output
BOUGHT = datetime(2024, 1, 2, 12, tzinfo=UTC)
SPENT = datetime(2025, 3, 1, 12, tzinfo=UTC)


def h(n: int) -> str:
    return f"{n:064x}"


def cover(conn: sqlite3.Connection) -> None:
    """Record every scan subject's coverage through the reference tip, as a finished sync leaves it
    (#465): without it, a traced wallet's reports block as `scan_incomplete`."""
    tip = cc.reference_tip(conn)
    assert tip is not None
    for scan in imports.subjects(conn):
        if scan.start_height <= tip.height and cc.coverage(conn, scan.subject) is None:
            cc.extend_coverage(
                conn, cc.Coverage(scan.subject, scan.start_height, tip.height, tip.blockhash), tip
            )


class Chain:
    """A wallet with a tracking start, its script, and a chain cache whose tip is at `TIP_HEIGHT`,
    scanned through it."""

    TIP_HEIGHT = 200

    def __init__(self, conn: sqlite3.Connection, *, automatic: bool = True) -> None:
        self.conn = conn
        self.wallet = ac.add_tax_account(conn, "Wallet", "self_custody", automatic=automatic)
        self.other = ac.add_tax_account(conn, "Other wallet", "self_custody")
        for account, script in ((self.wallet, WALLET_SCRIPT), (self.other, OTHER_SCRIPT)):
            ac.add_addresses(conn, [(script, None)], entity_id=1, tax_account_id=account, source="manual")
            tr.set_tracking_start(conn, account, datetime(2020, 1, 1, tzinfo=UTC), at=AT)
        self.tip = Tip(h(10_000 + self.TIP_HEIGHT), self.TIP_HEIGHT)
        set_tip(conn, self.tip)
        cover(conn)
        self.placed: dict[int, int] = {}  # each block's last position given

    def tx(  # noqa: PLR0913 - a transaction's fields, and its position
        self,
        txid: str,
        height: int,
        when: datetime,
        inputs: tuple[tuple[Outpoint, TxOut], ...],
        outputs: tuple[TxOut, ...],
        *,
        position: int | None = None,
    ) -> Tx:
        """Cache a confirmed transaction in block `height`, with block time `when`, and its position in the
        block, as a sync records it (ADR 0046 §5): `position`, or the block's next one after its coinbase;
        `-1` leaves it unknown."""
        tx = Tx(
            txid,
            h(10_000 + height),
            self.TIP_HEIGHT - height + 1,
            int(when.timestamp()),
            tuple(TxIn(prev, 0xFFFFFFFD, spent) for prev, spent in inputs),
            outputs,
        )
        cc.put_tx(self.conn, tx, height, self.tip)
        if position is None:
            self.placed[height] = position = self.placed.get(height, 0) + 1
        if position >= 0:
            cc.put_position(self.conn, txid, tx.blockhash or "", position, self.tip)
        return tx

    def bought(self, *, script: str = WALLET_SCRIPT, at: datetime = BOUGHT, txid: str | None = None) -> int:
        """A buy of 1,000 sats into the wallet, linked to output 0 of tx 1, paying `script`, in block 100."""
        self.tx(
            h(1),
            100,
            BOUGHT,
            ((Outpoint(h(99), 0), TxOut(5_000, STRANGER, "witness_v0_keyhash")),),
            (
                TxOut(1_000, script, "witness_v0_keyhash"),
                TxOut(3_900, STRANGER, "witness_v0_keyhash"),
            ),
        )
        buy = ev.add_event(self.conn, ev.Event("buy", self.wallet, at, 1_000, D("10.00"), txid=txid), at=AT)
        tr.add_link(self.conn, buy, tr.Link(h(1), 0, 1_000), at=AT)
        return buy

    def spend(self, *, height: int = 150, txid: str = h(2), prevout: Outpoint | None = None) -> int:
        """A spend of 600 sats from output 0 of tx 1, with 390 sats of change and a 10-sat fee."""
        coin = Outpoint(h(1), 0) if prevout is None else prevout
        self.tx(
            txid,
            height,
            SPENT,
            ((coin, TxOut(1_000, WALLET_SCRIPT, "witness_v0_keyhash")),),
            (
                TxOut(600, STRANGER, "witness_v0_keyhash"),
                TxOut(390, WALLET_SCRIPT, "witness_v0_keyhash"),
            ),
        )
        return ev.add_event(
            self.conn, ev.Event("spend", self.wallet, SPENT, 600, D("30.00"), txid=txid), at=AT
        )


@pytest.fixture
def chain(db: tuple[sqlite3.Connection, Ledger]) -> Chain:
    return Chain(db[0])


def wallet_txs(run: Run) -> list[WalletTx]:
    return [e for e in run.inputs if isinstance(e, WalletTx)]


def test_every_self_custody_account_is_coin_traced_and_one_without_a_tracking_start_blocks_t508(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A self-custody account is never figured by FIFO without a block: each goes to the engine as a
    coin-traced wallet, and one without a tracking start blocks (ADR 0041 §3), an exchange account not."""
    conn, ledger = db
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange)
    tr.clear_tracking_start(conn, chain.other, at=AT)
    run = ledger.run()
    assert [(b.event, b.reason) for b in run.blocking if isinstance(b, Untraced)] == [
        (str(chain.other), "no_tracking_start")
    ]


def test_a_wallet_spend_goes_as_its_transaction_from_the_chain_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The buy's link puts its lot on the coin; the spend takes it from that coin, with its inputs (in vin
    order, with their values and owners) and outputs from the chain cache. The fee's sats are part of
    the disposal (ADR 0043), and the change keeps the rest of the lot."""
    _, ledger = db
    buy = chain.bought()
    spend = chain.spend()
    run = ledger.run()
    (bought,) = [e for e in run.inputs if isinstance(e, Acquisition)]
    assert bought.coins == (Coin(f"{h(1)}:0", 1_000, 1_000),)
    (wtx,) = wallet_txs(run)
    assert (wtx.txid, wtx.inputs) == (h(2), (Spent(f"{h(1)}:0", 1_000, str(chain.wallet)),))
    assert [(o.vout, o.value, o.account, o.event) for o in wtx.outputs] == [
        (0, 600, None, str(spend)),  # pays the spend
        (1, 390, str(chain.wallet), None),  # the change
    ]
    (row,) = run.result.allocations
    assert (row.disposal, row.lot, row.sats, row.basis, row.carried_fee) == (
        str(spend),
        str(buy),
        600,
        D("6.10"),
        10,
    )
    assert (run.blocking, run.unchecked) == ((), ())
    assert [(c.outpoint, c.lot, c.sats) for c in run.result.coins] == [(f"{h(2)}:1", str(buy), 390)]


def test_a_traced_spends_stored_choice_isnt_used_whatever_the_wallets_mode_adr0041(
    db: tuple[sqlite3.Connection, Ledger],
) -> None:
    """The coins a wallet spends identify its lots, so its stored choice is listed as not used
    (`traced`), never as automatic mode's: the automatic filter doesn't apply to a coin-traced wallet
    (#315's note on #293)."""
    conn, ledger = db
    chain = Chain(conn, automatic=True)
    buy = chain.bought()
    spend = chain.spend()
    ev.identify(conn, spend, (ev.Choice(str(buy), 600),), SPENT, at=AT)
    run = ledger.run()
    assert (run.traced, run.automatic, run.stale, run.ignored) == ((spend,), (), (), (spend,))
    (wtx,) = wallet_txs(run)
    assert wtx.leaving is not None and wtx.leaving.picks is None


@pytest.mark.parametrize(
    "fault",
    ["another_wallets_output", "a_strangers_output", "another_txid", "late", "not_cached"],
)
def test_a_link_the_chain_doesnt_bear_out_is_left_out_and_blocks_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, fault: str
) -> None:
    """A link's output must be its wallet's, its txid the event's, and the lot must have entered no more
    than two hours after the output's block time (ADR 0041 §1). Otherwise the event's links are left out
    and it blocks; spending the coin then blocks too, named by its leaving event."""
    conn, ledger = db
    buy = chain.bought(
        script={"another_wallets_output": OTHER_SCRIPT, "a_strangers_output": STRANGER}.get(
            fault, WALLET_SCRIPT
        ),
        txid=h(7) if fault == "another_txid" else None,
        at=BOUGHT + ALLOWED + timedelta(seconds=1) if fault == "late" else BOUGHT,
    )
    spend = chain.spend()
    if fault == "not_cached":
        conn.execute("DELETE FROM tx_cache WHERE txid = ?", (h(1),))
    run = ledger.run()
    (bought,) = [e for e in run.inputs if isinstance(e, Acquisition)]
    assert bought.coins == ()
    # a sync can still cache a missing transaction; the others contradict the cached copy (#527)
    assert Unchecked(buy, "no_transaction" if fault == "not_cached" else "bad_link") in run.unchecked
    assert (str(spend), "uncovered") in [(b.event, b.reason) for b in run.blocking if isinstance(b, Untraced)]


def test_a_lot_entered_two_hours_after_its_outputs_block_time_is_allowed_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    _, ledger = db
    chain.bought(at=BOUGHT + ALLOWED, txid=h(1))  # naming its own transaction is fine too
    chain.spend()
    run = ledger.run()
    assert (run.unchecked, run.blocking) == ((), ())


@pytest.mark.parametrize("which", ["spend", "link"])
def test_a_transaction_below_the_confirmation_threshold_blocks_t207(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, which: str
) -> None:
    """A wallet transaction with fewer than `DEFAULT_CONFIRMATIONS`, the threshold until the user sets one,
    blocks the report (ADR 0041 §5, T-207): a
    spend's, and a linked output's. One with exactly that many doesn't."""
    _, ledger = db
    buy = chain.bought()
    shallow = Chain.TIP_HEIGHT - DEFAULT_CONFIRMATIONS + 2  # DEFAULT_CONFIRMATIONS - 1
    if which == "link":  # the linked coin alone is shallow: nothing spends it, so only the link can block
        chain.conn.execute("UPDATE tx_cache SET height = ? WHERE txid = ?", (shallow, h(1)))
        run = ledger.run()
        assert run.unchecked == (Unchecked(buy, "unconfirmed"),)
    else:
        spend = chain.spend(height=shallow)
        run = ledger.run()
        assert Unchecked(spend, "unconfirmed") in run.unchecked
    assert run.blocking[-len(run.unchecked) :] == run.unchecked


def _earlier_lot(conn: sqlite3.Connection, chain: Chain) -> int:
    """A buy a day before `chain.bought()`'s, linked to output 0 of tx 3, a coin nothing spends: the
    wallet's FIFO order takes its lot first, so a test can tell FIFO's lots from the spent coin's."""
    at = BOUGHT - timedelta(days=1)
    chain.tx(
        h(3),
        90,
        at,
        ((Outpoint(h(98), 0), TxOut(5_000, STRANGER, KEYHASH)),),
        (TxOut(1_000, WALLET_SCRIPT, KEYHASH), TxOut(3_900, STRANGER, KEYHASH)),
    )
    earlier = ev.add_event(conn, ev.Event("buy", chain.wallet, at, 1_000, D("8.00")), at=AT)
    tr.add_link(conn, earlier, tr.Link(h(3), 0, 1_000), at=AT)
    return earlier


def test_an_unconfirmed_spend_with_a_stored_choice_still_takes_its_coins_lots_t207(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The ledger's own `unconfirmed` check can block a spend it still passes to the engine (T-207): the
    report is blocked, but its lots are its coin's, not FIFO's or the stored choice's, so it is listed in
    `traced` (#372). An earlier buy, on a coin the spend doesn't spend, is FIFO's and the choice's lot."""
    conn, ledger = db
    earlier = _earlier_lot(conn, chain)
    buy = chain.bought()
    spend = chain.spend(height=Chain.TIP_HEIGHT)  # one confirmation
    ev.identify(conn, spend, (ev.Choice(str(earlier), 600),), SPENT, at=AT)
    run = ledger.run()
    assert Unchecked(spend, "unconfirmed") in run.unchecked
    assert run.traced == (spend,)
    (wtx,) = wallet_txs(run)
    assert wtx.leaving is not None and wtx.leaving.picks is None
    assert [(a.disposal, a.lot) for a in run.result.allocations] == [(str(spend), str(buy))]


def test_a_spend_with_exactly_the_threshold_doesnt_block_t207(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    _, ledger = db
    chain.bought()
    chain.spend(height=Chain.TIP_HEIGHT - DEFAULT_CONFIRMATIONS + 1)
    assert ledger.run().unchecked == ()


def test_the_default_threshold_is_six_t207() -> None:
    assert DEFAULT_CONFIRMATIONS == 6


@pytest.mark.parametrize("which", ["spend", "link"])
def test_a_lower_threshold_lets_a_shallower_transaction_through_t207(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, which: str
) -> None:
    """The user's threshold is the one used (T-207): at 3, a spend's or a link's transaction with 3
    confirmations doesn't block, and one with 2 does."""
    conn, ledger = db
    settings.set_confirmations(conn, 3)
    buy = chain.bought()
    three = Chain.TIP_HEIGHT - 2
    if which == "link":  # nothing spends the linked coin, so only the link can block
        conn.execute("UPDATE tx_cache SET height = ? WHERE txid = ?", (three, h(1)))
        named = buy
    else:
        named = chain.spend(height=three)
    assert not _unconfirmed(ledger.run(), named)
    settings.set_confirmations(conn, 4)
    assert _unconfirmed(ledger.run(), named)


@pytest.mark.parametrize("which", ["spend", "link"])
def test_a_higher_threshold_blocks_a_transaction_the_default_lets_through_t207(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, which: str
) -> None:
    """At 10, a spend's or a link's transaction with 6 confirmations blocks (T-207); with 10 it doesn't."""
    conn, ledger = db
    buy = chain.bought()
    six = Chain.TIP_HEIGHT - 5
    if which == "link":  # nothing spends the linked coin, so only the link can block
        conn.execute("UPDATE tx_cache SET height = ? WHERE txid = ?", (six, h(1)))
        named = buy
    else:
        named = chain.spend(height=six)
    assert not _unconfirmed(ledger.run(), named)  # the default, 6
    settings.set_confirmations(conn, 10)
    assert _unconfirmed(ledger.run(), named)
    ten = Chain.TIP_HEIGHT - 9
    conn.execute("UPDATE tx_cache SET height = ? WHERE txid = ?", (ten, h(1) if which == "link" else h(2)))
    assert not _unconfirmed(ledger.run(), named)


def _unconfirmed(run: Run, event: int) -> bool:
    """Whether the run blocks `event` as unconfirmed, and nothing else as unconfirmed: a link's test
    spends nothing, so only the link can block."""
    blocked = Unchecked(event, "unconfirmed") in run.unchecked
    assert [
        u for u in run.unchecked if u.reason == "unconfirmed" and u != Unchecked(event, "unconfirmed")
    ] == []
    assert blocked == (Unchecked(event, "unconfirmed") in run.blocking)
    return blocked


def test_a_spend_naming_a_txid_the_cache_doesnt_hold_blocks_as_no_transaction_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    conn, ledger = db
    chain.bought()
    spend = ev.add_event(conn, ev.Event("spend", chain.wallet, SPENT, 600, D("30.00"), txid=h(88)), at=AT)
    assert ledger.run().unchecked == (Unchecked(spend, "no_transaction"),)


def test_a_spend_without_its_transaction_leaves_its_wallet_out_and_blocks_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A spend naming no txid can't be traced, and no sync can find its transaction: its wallet goes to
    the engine as an exchange account would, figured by FIFO provisionally, and blocks (`no_txid`: the
    user enters it); its links are left out, since the engine links only a coin-traced wallet's
    outputs. One naming a txid the cache doesn't hold yet blocks as `no_transaction` (the next sync's)."""
    conn, ledger = db
    chain.bought()
    spend = ev.add_event(conn, ev.Event("spend", chain.wallet, SPENT, 600, D("30.00")), at=AT)
    run = ledger.run()
    assert run.unchecked == (Unchecked(spend, "no_txid"),)
    assert wallet_txs(run) == []
    (row,) = run.result.allocations
    assert (row.disposal, row.sats) == (str(spend), 600)


def test_two_cached_spends_of_one_coin_stop_the_run_t207(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Vins come from the chain, and a coin is spent once: two cached transactions spending the same
    outpoint (data a reorg left behind) stop the run."""
    _, ledger = db
    chain.bought()
    chain.spend()
    chain.spend(txid=h(4))
    with pytest.raises(ImportRefused, match="spends one coin twice"):
        ledger.run()


@pytest.mark.parametrize("account", ["same", "another"])
def test_two_spends_naming_one_transaction_block_and_leave_their_wallets_out_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, account: str
) -> None:
    """More than one leaving event for a transaction, from one account or several, blocks (ADR 0041 §3)
    and leaves their accounts out of coin tracing: the ledger still answers, by FIFO, provisionally.
    (Until #371's review this stopped the run, naming the events.)"""
    conn, ledger = db
    chain.bought()
    first = chain.spend()
    second_account = chain.wallet if account == "same" else chain.other
    second = ev.add_event(conn, ev.Event("spend", second_account, SPENT, 1, D("1.00"), txid=h(2)), at=AT)
    run = ledger.run()
    assert run.unchecked == (Unchecked(first, "shared_transaction"), Unchecked(second, "shared_transaction"))
    assert wallet_txs(run) == []
    assert (str(first), 600) in [(r.disposal, r.sats) for r in run.result.allocations]


def test_a_deposits_fee_must_be_its_transactions_adr0043(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A deposit whose fee isn't its transaction's can't be traced: it blocks (`fee_mismatch`), and its
    wallet is figured by FIFO, provisionally (until #371's review this stopped the run, naming it).
    With the fee corrected, it is traced."""
    conn, ledger = db
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    x = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange)
    chain.bought()
    chain.tx(
        h(2),
        150,
        SPENT,
        ((Outpoint(h(1), 0), TxOut(1_000, WALLET_SCRIPT, "witness_v0_keyhash")),),
        (
            TxOut(600, STRANGER, "witness_v0_keyhash"),
            TxOut(390, WALLET_SCRIPT, "witness_v0_keyhash"),
        ),
    )
    deposit = ev.add_event(
        conn, ev.Event("deposit", chain.wallet, SPENT, 609, to=x, fee_sats=9, txid=h(2)), at=AT
    )
    run = ledger.run()
    assert run.unchecked == (Unchecked(deposit, "fee_mismatch"),)
    assert wallet_txs(run) == []
    (moved,) = run.result.moves  # by FIFO, provisionally
    assert (moved.transfer, moved.to, moved.sats) == (str(deposit), str(x), 600)
    conn.execute("UPDATE event SET sats = 610, fee_sats = 10 WHERE id = ?", (deposit,))
    run = ledger.run()
    (moved,) = run.result.moves
    assert (moved.transfer, moved.to, moved.sats) == (str(deposit), str(x), 600)
    (wtx,) = wallet_txs(run)
    assert [(o.account, o.kind, o.event) for o in wtx.outputs] == [
        (str(x), "custodial", str(deposit)),  # the exchange's deposit address
        (str(chain.wallet), "self_custody", None),
    ]


def test_a_zero_value_output_pays_no_event_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """An OP_RETURN output, say, carries no sats: it pays no event and is nobody's, so the spend is
    traced as without it (`tracing.check_outputs`)."""
    _, ledger = db
    buy = chain.bought()
    chain.tx(
        h(2),
        150,
        SPENT,
        ((Outpoint(h(1), 0), TxOut(1_000, WALLET_SCRIPT, "witness_v0_keyhash")),),
        (
            TxOut(600, STRANGER, "witness_v0_keyhash"),
            TxOut(0, OP_RETURN, "nulldata"),
            TxOut(390, WALLET_SCRIPT, "witness_v0_keyhash"),
        ),
    )
    spend = ev.add_event(
        chain.conn, ev.Event("spend", chain.wallet, SPENT, 600, D("30.00"), txid=h(2)), at=AT
    )
    run = ledger.run()
    (wtx,) = wallet_txs(run)
    assert [(o.vout, o.value, o.account, o.event) for o in wtx.outputs] == [
        (0, 600, None, str(spend)),
        (1, 0, None, None),
        (2, 390, str(chain.wallet), None),
    ]
    assert (run.blocking, run.unchecked) == ((), ())
    (row,) = run.result.allocations
    assert (row.disposal, row.lot, row.sats) == (str(spend), str(buy), 600)


def test_a_burned_output_with_value_pays_no_event_and_blocks_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """An OP_RETURN output that burns sats is no deposit's (or sale's): it pays no event and is nobody's,
    so the engine blocks it as an unclassified output (ADR 0041 §3), rather than putting the burned sats
    in the exchange's holdings."""
    conn, ledger = db
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    x = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange)
    chain.bought()
    chain.tx(
        h(2),
        150,
        SPENT,
        ((Outpoint(h(1), 0), TxOut(1_000, WALLET_SCRIPT, "witness_v0_keyhash")),),
        (
            TxOut(600, STRANGER, "witness_v0_keyhash"),
            TxOut(5, OP_RETURN, "nulldata"),
            TxOut(385, WALLET_SCRIPT, "witness_v0_keyhash"),
        ),
    )
    deposit = ev.add_event(
        conn, ev.Event("deposit", chain.wallet, SPENT, 615, to=x, fee_sats=10, txid=h(2)), at=AT
    )
    run = ledger.run()
    (wtx,) = wallet_txs(run)
    assert [(o.vout, o.account, o.kind, o.event) for o in wtx.outputs] == [
        (0, str(x), "custodial", str(deposit)),
        (1, None, None, None),  # burned: nobody's, and no event's
        (2, str(chain.wallet), "self_custody", None),
    ]
    assert run.unchecked == ()
    (block,) = run.blocking
    assert isinstance(block, Untraced)
    assert (block.event, block.reason) == (str(deposit), "unclassified_output")


def test_a_custodial_event_naming_a_wallet_spends_transaction_blocks_it_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """An exchange's sale recorded with the txid of a wallet's spend is a second leaving event for that
    transaction (ADR 0041 §3): the spend blocks as `shared_transaction` and its wallet is left out,
    rather than both being applied."""
    conn, ledger = db
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    x = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange)
    ev.add_event(conn, ev.Event("buy", x, datetime(2024, 1, 2, tzinfo=UTC), 1_000, D("10.00")), at=AT)
    chain.bought()
    spend = chain.spend()
    ev.add_event(conn, ev.Event("sell", x, SPENT, 600, D("30.00"), txid=h(2)), at=AT)
    run = ledger.run()
    assert run.unchecked == (Unchecked(spend, "shared_transaction"),)
    assert wallet_txs(run) == []


def test_a_zero_value_output_to_the_destination_pays_no_self_transfer_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A zero-value output to the destination wallet's script is that wallet's, but carries nothing, so
    it pays no event: the self-transfer is paid by its other output alone."""
    conn, ledger = db
    chain.bought()
    chain.tx(
        h(2),
        150,
        SPENT,
        ((Outpoint(h(1), 0), TxOut(1_000, WALLET_SCRIPT, "witness_v0_keyhash")),),
        (
            TxOut(600, OTHER_SCRIPT, "witness_v0_keyhash"),
            TxOut(0, OTHER_SCRIPT, "witness_v0_keyhash"),
            TxOut(390, WALLET_SCRIPT, "witness_v0_keyhash"),
        ),
    )
    move = ev.add_event(
        conn,
        ev.Event("self_transfer", chain.wallet, SPENT, 610, to=chain.other, fee_sats=10, txid=h(2)),
        at=AT,
    )
    run = ledger.run()
    (wtx,) = wallet_txs(run)
    assert [(o.vout, o.value, o.account, o.event) for o in wtx.outputs] == [
        (0, 600, str(chain.other), str(move)),
        (1, 0, str(chain.other), None),
        (2, 390, str(chain.wallet), None),
    ]
    assert (run.blocking, run.unchecked) == ((), ())


def test_a_link_to_a_zero_value_output_is_left_out_and_blocks_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A zero-value output carries no lots, so a link to one fails the ledger's check (`bad_link`)
    instead of reaching the engine, which refuses a coin of no value."""
    conn, ledger = db
    chain.tx(
        h(1),
        100,
        BOUGHT,
        ((Outpoint(h(99), 0), TxOut(5_000, STRANGER, "witness_v0_keyhash")),),
        (TxOut(0, WALLET_SCRIPT, "witness_v0_keyhash"), TxOut(4_900, STRANGER, "witness_v0_keyhash")),
    )
    buy = ev.add_event(conn, ev.Event("buy", chain.wallet, BOUGHT, 1_000, D("10.00")), at=AT)
    tr.add_link(conn, buy, tr.Link(h(1), 0, 1_000), at=AT)
    run = ledger.run()
    assert run.unchecked == (Unchecked(buy, "bad_link"),)
    (bought,) = [e for e in run.inputs if isinstance(e, Acquisition)]
    assert bought.coins == ()


def mined(  # noqa: PLR0913 - a coinbase's block, time and how its cache is damaged
    conn: sqlite3.Connection,
    chain: Chain,
    height: int,
    when: datetime,
    *,
    blockhash: str | None = None,
    positioned: bool = True,
    txid: str = h(1),
) -> Tx:
    """Cache a coinbase paying the wallet 1,000 sats as tx 1, at position 0 of block `height` (or of
    `blockhash`, to contradict the cache), its position left unknown unless `positioned`, as tx 1 unless
    `txid` is given: a miner's reward has no spent outputs, so it is never whole. Spending it needs 100
    confirmations, so a spend comes at least 100 blocks later."""
    block = blockhash or h(10_000 + height)
    coinbase = Tx(
        txid,
        block,
        Chain.TIP_HEIGHT - height + 1,
        int(when.timestamp()),
        (TxIn(None, 0xFFFFFFFF),),
        (TxOut(1_000, WALLET_SCRIPT, "witness_v0_keyhash"),),
    )
    assert coinbase.coinbase and not coinbase.whole
    cc.put_tx(conn, coinbase, height, chain.tip)
    if positioned:
        cc.put_position(conn, txid, block, 0, chain.tip)
    return coinbase


def income(conn: sqlite3.Connection, chain: Chain, at: datetime = BOUGHT, txid: str = h(1)) -> int:
    """An income of 1,000 sats into the wallet at `at`, linked to output 0 of tx 1 (or `txid`)."""
    mined_id = ev.add_event(conn, ev.Event("income", chain.wallet, at, 1_000, D("10.00")), at=AT)
    tr.add_link(conn, mined_id, tr.Link(txid, 0, 1_000), at=AT)
    return mined_id


def test_an_income_linked_to_a_coinbase_output_takes_its_coin_372(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A miner's reward has no spent outputs to fetch, so its cached copy is never whole: a link to one
    reads only its outputs and place, and takes the coin (#372), where it used to block (`bad_link`)."""
    conn, ledger = db
    mined(conn, chain, 40, BOUGHT)
    income(conn, chain)
    chain.spend()  # 600 sats of the mined coin, with 390 sats of change
    run = ledger.run()
    assert run.unchecked == ()
    (got,) = [e for e in run.inputs if isinstance(e, Acquisition)]
    assert [c.outpoint for c in got.coins] == [f"{h(1)}:0"]
    assert run.result.blocking == ()  # the spend draws on the mined coin's lot, not `uncovered`


def test_an_income_recorded_after_the_spend_of_its_mined_coin_moves_before_it_372(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """ADR 0046 §3's move reads a coinbase's copy as a link does (#372): the income, recorded after the
    block that spends its coin (within the two-hour allowance), runs just before the coinbase, so the
    spend draws on its lot."""
    conn, ledger = db
    mined(conn, chain, 40, SPENT - timedelta(minutes=30))
    mined_id = income(conn, chain, SPENT + timedelta(minutes=30))
    chain.spend()
    run = ledger.run()
    assert run.unchecked == ()
    [w] = wallet_txs(run)
    ids = [e.id for e in run.inputs]
    assert ids.index(str(mined_id)) < ids.index(w.id)
    assert [a.lot for a in run.result.allocations] == [str(mined_id)]


def test_a_moved_incomes_coinbase_is_checked_against_the_cache_372(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A moved arrival's coin is ordered by its place, so that place is checked against the others' (T-207)
    for a coinbase too (#372): here the coinbase is cached in the spend's block at another height."""
    conn, ledger = db
    mined(conn, chain, 40, SPENT - timedelta(minutes=30), blockhash=h(10_150))
    income(conn, chain, SPENT + timedelta(minutes=30))
    chain.spend()
    with pytest.raises(ImportRefused, match="disagrees with itself about a block"):
        ledger.run()


def test_a_link_to_an_unconfirmed_coinbase_blocks_372(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A coinbase's copy is taken as it is, but its confirmations are still held to the threshold."""
    conn, ledger = db
    mined(conn, chain, Chain.TIP_HEIGHT - 2, BOUGHT)  # 3 confirmations, under the default 6
    mined_id = income(conn, chain)
    assert ledger.run().unchecked == (Unchecked(mined_id, "unconfirmed"),)


def test_a_link_to_a_coinbase_whose_position_isnt_known_yet_blocks_372(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A coinbase has no inputs to vouch for its copy, so it counts only once its place is known, and
    checked to be its block's first (ADR 0046 §5): until the next sync fetches it, the link blocks, as a
    spend waiting for its position does (`no_transaction`, #527)."""
    conn, ledger = db
    mined(conn, chain, 100, BOUGHT, positioned=False)
    mined_id = income(conn, chain)
    assert ledger.run().unchecked == (Unchecked(mined_id, "no_transaction"),)


def test_a_late_income_linked_to_an_unplaced_coinbase_is_a_bad_link_527(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A coinbase's copy shows its block time before a sync places it: an income recorded more than two
    hours later contradicts it now, so it is `bad_link`, not waiting for the sync (#527, ADR 0041 §1)."""
    conn, ledger = db
    mined(conn, chain, 100, BOUGHT, positioned=False)
    mined_id = income(conn, chain, at=BOUGHT + ALLOWED + timedelta(seconds=1))
    assert ledger.run().unchecked == (Unchecked(mined_id, "bad_link"),)


@pytest.mark.parametrize("txid", sorted(BIP30_OVERWRITTEN))
def test_a_link_to_a_bip30_duplicate_coinbase_blocks_t208(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, txid: str
) -> None:
    """Two early coinbases share their txids with later ones (BIP30), and a link names a txid, not a
    block: whichever copy is cached, the link can't say which coin it means, so it blocks (T-208, #372)."""
    conn, ledger = db
    mined(conn, chain, 100, BOUGHT, txid=txid)
    mined_id = income(conn, chain, txid=txid)
    assert ledger.run().unchecked == (Unchecked(mined_id, "bad_link"),)


@pytest.mark.parametrize("txid", sorted(BIP30_OVERWRITTEN))
def test_a_link_to_a_bip30_duplicate_coinbase_is_wrong_even_before_its_position_is_known_527(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, txid: str
) -> None:
    """A sync can't settle a link to a BIP30 duplicate txid, so it isn't reported as waiting for one."""
    conn, ledger = db
    mined(conn, chain, 100, BOUGHT, positioned=False, txid=txid)
    mined_id = income(conn, chain, txid=txid)
    assert ledger.run().unchecked == (Unchecked(mined_id, "bad_link"),)


@pytest.mark.parametrize("positioned", [True, False])
def test_a_link_to_a_copy_that_isnt_whole_or_a_coinbase_still_blocks_372(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, positioned: bool
) -> None:
    """Only a coinbase is taken without its inputs' spent outputs: any other copy missing one blocks
    until the sync completes it, as waiting for it (`no_transaction`, #527), placed or not."""
    conn, ledger = db
    partial = Tx(
        h(1),
        h(10_100),
        Chain.TIP_HEIGHT - 100 + 1,
        int(BOUGHT.timestamp()),
        (TxIn(Outpoint(h(99), 0), 0xFFFFFFFD),),
        (TxOut(1_000, WALLET_SCRIPT, "witness_v0_keyhash"),),
    )
    assert not partial.coinbase and not partial.whole
    cc.put_tx(conn, partial, 100, chain.tip)
    if positioned:
        cc.put_position(conn, h(1), h(10_100), 1, chain.tip)
    mined_id = income(conn, chain)
    assert ledger.run().unchecked == (Unchecked(mined_id, "no_transaction"),)


def test_a_link_to_a_traced_spends_output_is_left_out_and_blocks_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A traced spend's outputs hold that spend's lots (ADR 0041 §2.6): an arrival linked to one (here,
    the spend's change) would lose its lot from the coin without a block, so its links are left out and
    it blocks (`bad_link`)."""
    conn, ledger = db
    chain.bought()
    chain.spend()
    late = ev.add_event(  # an hour after the spend's block: no chain-order block (ADR 0046 §1)
        conn, ev.Event("buy", chain.wallet, SPENT + timedelta(hours=1), 390, D("5.00")), at=AT
    )
    tr.add_link(conn, late, tr.Link(h(2), 1, 390), at=AT)
    run = ledger.run()
    assert run.unchecked == (Unchecked(late, "bad_link"),)
    bought = {e.id: e for e in run.inputs if isinstance(e, Acquisition)}
    assert bought[str(late)].coins == ()


def _two_identical_outputs(chain: Chain) -> None:
    chain.tx(
        h(1),
        100,
        BOUGHT,
        ((Outpoint(h(99), 0), TxOut(5_000, STRANGER, "witness_v0_keyhash")),),
        (
            TxOut(500, WALLET_SCRIPT, "witness_v0_keyhash"),
            TxOut(500, WALLET_SCRIPT, "witness_v0_keyhash"),
            TxOut(3_900, STRANGER, "witness_v0_keyhash"),
        ),
    )


def test_a_withdrawal_linked_to_two_identical_outputs_blocks_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Two outputs with the same value and script can't be told apart by the canonical order, and a
    withdrawal's lots on them may differ (ADR 0041 §3): its links are left out and it blocks."""
    conn, ledger = db
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    x = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange)
    for days, usd in ((2, "5.00"), (1, "50.00")):  # two lots of different basis: which output gets which?
        ev.add_event(conn, ev.Event("buy", x, BOUGHT - timedelta(days=days), 500, D(usd)), at=AT)
    _two_identical_outputs(chain)
    out = ev.add_event(conn, ev.Event("withdrawal", x, BOUGHT, 1_000, to=chain.wallet), at=AT)
    tr.add_link(conn, out, tr.Link(h(1), 0, 500), at=AT)
    tr.add_link(conn, out, tr.Link(h(1), 1, 500), at=AT)
    run = ledger.run()
    assert run.unchecked == (Unchecked(out, "identical_outputs"),)
    (moved,) = [e for e in run.inputs if isinstance(e, Transfer)]
    assert moved.coins == ()


def test_an_acquisition_linked_to_two_identical_outputs_doesnt_block_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """An acquisition is one lot, so two identical outputs get the same lot either way (ADR 0041 §3)."""
    conn, ledger = db
    _two_identical_outputs(chain)
    buy = ev.add_event(conn, ev.Event("buy", chain.wallet, BOUGHT, 1_000, D("10.00")), at=AT)
    tr.add_link(conn, buy, tr.Link(h(1), 0, 500), at=AT)
    tr.add_link(conn, buy, tr.Link(h(1), 1, 500), at=AT)
    run = ledger.run()
    assert run.unchecked == ()
    (bought,) = [e for e in run.inputs if isinstance(e, Acquisition)]
    assert bought.coins == (Coin(f"{h(1)}:0", 500, 500), Coin(f"{h(1)}:1", 500, 500))


def test_an_arrivals_links_go_in_the_canonical_order_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Its lots fill the outputs largest first, then by script (ADR 0041 §1, §2.3), never by position."""
    conn, ledger = db
    chain.tx(
        h(1),
        100,
        BOUGHT,
        ((Outpoint(h(99), 0), TxOut(5_000, STRANGER, "witness_v0_keyhash")),),
        (TxOut(300, WALLET_SCRIPT, "witness_v0_keyhash"), TxOut(700, WALLET_SCRIPT, "witness_v0_keyhash")),
    )
    buy = ev.add_event(conn, ev.Event("buy", chain.wallet, BOUGHT, 1_000, D("10.00")), at=AT)
    tr.add_link(conn, buy, tr.Link(h(1), 0, 300), at=AT)
    tr.add_link(conn, buy, tr.Link(h(1), 1, 700), at=AT)
    (bought,) = [e for e in ledger.run().inputs if isinstance(e, Acquisition)]
    assert bought.coins == (Coin(f"{h(1)}:1", 700, 700), Coin(f"{h(1)}:0", 300, 300))


def test_two_buys_linked_to_two_identical_outputs_both_block_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Two arrivals' lots on two outputs with the same value and script: the canonical order can't tell
    which output holds which lot (ADR 0041 §3), so each event's links are left out and it blocks, though
    each event links only one of them."""
    conn, ledger = db
    _two_identical_outputs(chain)
    first = ev.add_event(conn, ev.Event("buy", chain.wallet, BOUGHT, 500, D("5.00")), at=AT)
    second = ev.add_event(conn, ev.Event("buy", chain.wallet, BOUGHT, 500, D("50.00")), at=AT)
    tr.add_link(conn, first, tr.Link(h(1), 0, 500), at=AT)
    tr.add_link(conn, second, tr.Link(h(1), 1, 500), at=AT)
    run = ledger.run()
    assert run.unchecked == (Unchecked(first, "identical_outputs"), Unchecked(second, "identical_outputs"))
    assert [e.coins for e in run.inputs if isinstance(e, Acquisition)] == [(), ()]


def test_two_buys_linked_to_outputs_of_different_values_dont_block_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Only outputs sharing value and script are ambiguous: two buys on outputs of different value are
    told apart by the canonical order (§2.3), and are passed."""
    conn, ledger = db
    chain.tx(
        h(1),
        100,
        BOUGHT,
        ((Outpoint(h(99), 0), TxOut(5_000, STRANGER, "witness_v0_keyhash")),),
        (TxOut(500, WALLET_SCRIPT, "witness_v0_keyhash"), TxOut(400, WALLET_SCRIPT, "witness_v0_keyhash")),
    )
    first = ev.add_event(conn, ev.Event("buy", chain.wallet, BOUGHT, 500, D("5.00")), at=AT)
    second = ev.add_event(conn, ev.Event("buy", chain.wallet, BOUGHT, 400, D("50.00")), at=AT)
    tr.add_link(conn, first, tr.Link(h(1), 0, 500), at=AT)
    tr.add_link(conn, second, tr.Link(h(1), 1, 400), at=AT)
    run = ledger.run()
    assert run.unchecked == ()
    assert [e.coins for e in run.inputs if isinstance(e, Acquisition)] == [
        (Coin(f"{h(1)}:0", 500, 500),),
        (Coin(f"{h(1)}:1", 400, 400),),
    ]


def _paying(chain: Chain, *outputs: TxOut) -> None:
    """Tx 2: the wallet's coin from tx 1 (1,000 sats) spent to `outputs`."""
    chain.tx(
        h(2), 150, SPENT, ((Outpoint(h(1), 0), TxOut(1_000, WALLET_SCRIPT, "witness_v0_keyhash")),), outputs
    )


def test_a_self_transfer_whose_fee_isnt_its_transactions_blocks_adr0043(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A self-transfer's recorded fee must be its transaction's, as a deposit's must (ADR 0043): 20 sats
    recorded against a 10-sat fee can't be traced, so it blocks (`fee_mismatch`) and is figured by FIFO,
    provisionally (#372)."""
    conn, ledger = db
    earlier = _earlier_lot(conn, chain)
    buy = chain.bought()
    _paying(
        chain, TxOut(600, OTHER_SCRIPT, "witness_v0_keyhash"), TxOut(390, WALLET_SCRIPT, "witness_v0_keyhash")
    )
    move = ev.add_event(
        conn,
        ev.Event("self_transfer", chain.wallet, SPENT, 620, to=chain.other, fee_sats=20, txid=h(2)),
        at=AT,
    )
    run = ledger.run()
    assert run.unchecked == (Unchecked(move, "fee_mismatch"),)
    assert wallet_txs(run) == []
    (moved,) = run.result.moves  # by FIFO, provisionally: the earlier buy's lot
    assert (moved.transfer, moved.lot, moved.to, moved.sats) == (
        str(move),
        str(earlier),
        str(chain.other),
        600,
    )
    conn.execute("UPDATE event SET sats = 610, fee_sats = 10 WHERE id = ?", (move,))  # its real fee
    run = ledger.run()
    assert (run.unchecked, run.blocking) == ((), ())
    (wtx,) = wallet_txs(run)
    assert wtx.txid == h(2)
    (moved,) = run.result.moves  # now by its coin: the later buy's lot
    assert (moved.transfer, moved.lot, moved.to, moved.sats) == (str(move), str(buy), str(chain.other), 600)


def test_a_spend_a_ledger_check_leaves_out_isnt_traced_and_its_choice_is_used_372_536(
    db: tuple[sqlite3.Connection, Ledger],
) -> None:
    """A deposit whose recorded fee isn't its transaction's blocks (`fee_mismatch`), leaving its wallet
    out of tracing, so it never reaches the engine as a transaction: it isn't in `traced`, and its
    stored choice, in a wallet that uses choices (not automatic), isn't dropped as unused but figures
    it, provisionally, while the report is blocked. A check that leaves the spend traced (`unconfirmed`,
    or `other_method` on a self-transfer into an untraced wallet) lists it instead (#536, #372)."""
    conn, ledger = db
    chain = Chain(conn, automatic=False)
    x = ac.add_tax_account(
        conn, "Exchange", "custodial", entity_id=ac.add_entity(conn, "An exchange", "exchange")
    )
    earlier = _earlier_lot(conn, chain)
    buy = chain.bought()
    chain.tx(
        h(2),
        150,
        SPENT,
        ((Outpoint(h(1), 0), TxOut(1_000, WALLET_SCRIPT, KEYHASH)),),
        (TxOut(600, STRANGER, KEYHASH), TxOut(390, WALLET_SCRIPT, KEYHASH)),
    )
    deposit = ev.add_event(
        conn, ev.Event("deposit", chain.wallet, SPENT, 609, to=x, fee_sats=9, txid=h(2)), at=AT
    )
    ev.identify(conn, deposit, (ev.Choice(str(buy), 609),), SPENT, at=AT)
    run = ledger.run()
    assert run.unchecked == (Unchecked(deposit, "fee_mismatch"),)
    assert wallet_txs(run) == []
    assert (run.traced, run.automatic, run.stale, run.ignored) == ((), (), (), ())
    assert Unchecked(deposit, "fee_mismatch") in run.blocking  # the report is blocked
    (moved,) = run.result.moves  # by the stored choice, provisionally: the later buy's lot, not FIFO's
    assert (moved.transfer, moved.lot, moved.to, moved.sats) == (str(deposit), str(buy), str(x), 600)
    ev.identify(conn, deposit, (), SPENT, at=AT)  # without the choice: FIFO's lot, the earlier buy's
    (moved,) = ledger.run().result.moves
    assert (moved.transfer, moved.lot) == (str(deposit), str(earlier))


def test_a_self_transfer_paying_a_stranger_too_blocks_its_transaction_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A self-transfer's transaction that also pays a stranger: the output no event records is nobody's
    the engine can classify, so the transaction blocks (`unclassified_output`), naming the self-transfer,
    rather than the payment vanishing as fee or moving with the transfer (#372). Meanwhile the transfer is
    figured by FIFO, provisionally, as any blocked wallet transaction is."""
    conn, ledger = db
    earlier = _earlier_lot(conn, chain)
    buy = chain.bought()
    _paying(
        chain,
        TxOut(600, OTHER_SCRIPT, "witness_v0_keyhash"),
        TxOut(300, STRANGER, "witness_v0_keyhash"),
        TxOut(90, WALLET_SCRIPT, "witness_v0_keyhash"),
    )
    move = ev.add_event(
        conn,
        ev.Event("self_transfer", chain.wallet, SPENT, 610, to=chain.other, fee_sats=10, txid=h(2)),
        at=AT,
    )
    ev.identify(conn, move, (ev.Choice(str(buy), 610),), SPENT, at=AT)  # a stored choice, not used
    run = ledger.run()
    (wtx,) = wallet_txs(run)
    assert [(o.vout, o.value, o.account, o.event) for o in wtx.outputs] == [
        (0, 600, str(chain.other), str(move)),
        (1, 300, None, None),
        (2, 90, str(chain.wallet), None),
    ]
    assert run.unchecked == ()
    assert [(b.event, b.reason) for b in run.blocking if isinstance(b, Untraced)] == [
        (str(move), "unclassified_output")
    ]
    # figured by FIFO meanwhile: the transfer moves its own 600 sats, not the stranger's 300 with them
    (moved,) = run.result.moves  # FIFO's lot, the earlier buy's, not the spent coin's or the choice's
    assert (moved.transfer, moved.lot, moved.to, moved.sats) == (
        str(move),
        str(earlier),
        str(chain.other),
        600,
    )
    # passed to the engine, so listed as traced and its choice as not used, though the engine blocked it
    assert (run.traced, run.ignored) == ((move,), (move,))


THIRD_SCRIPT = "0014" + "55" * 20  # a third wallet of the user's
UNRECORDED = "0014" + "66" * 20  # the destination wallet's script, never imported


@pytest.mark.parametrize("case", ["unrecorded_destination", "third_wallet"])
def test_a_self_transfer_paying_no_output_of_its_destination_blocks_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, case: str
) -> None:
    """A self-transfer is paid by its destination's outputs (`_wallet_tx`). One whose transaction pays
    none (the destination's script was never imported, or it pays a third wallet of the user's) would be
    refused by the engine, a leaving event on no output: it blocks (`unpaid_output`) and its wallet is
    figured by FIFO, provisionally."""
    conn, ledger = db
    third = ac.add_tax_account(conn, "Third wallet", "self_custody")
    ac.add_addresses(conn, [(THIRD_SCRIPT, None)], entity_id=1, tax_account_id=third, source="manual")
    cover(conn)
    tr.set_tracking_start(conn, third, datetime(2020, 1, 1, tzinfo=UTC), at=AT)
    chain.bought()
    script = UNRECORDED if case == "unrecorded_destination" else THIRD_SCRIPT
    _paying(chain, TxOut(600, script, "witness_v0_keyhash"), TxOut(390, WALLET_SCRIPT, "witness_v0_keyhash"))
    move = ev.add_event(
        conn,
        ev.Event("self_transfer", chain.wallet, SPENT, 610, to=chain.other, fee_sats=10, txid=h(2)),
        at=AT,
    )
    run = ledger.run()
    assert run.unchecked == (Unchecked(move, "unpaid_output"),)
    assert wallet_txs(run) == []
    (moved,) = run.result.moves  # by FIFO, provisionally
    assert (moved.transfer, moved.to, moved.sats) == (str(move), str(chain.other), 600)


def test_a_spend_whose_transaction_pays_only_the_wallets_own_scripts_blocks_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A spend's txid naming a transaction that pays only the wallet itself (a consolidation, say) has no
    output to pay it: it blocks (`unpaid_output`) rather than stop the run, and is figured by FIFO."""
    conn, ledger = db
    chain.bought()
    _paying(chain, TxOut(990, WALLET_SCRIPT, "witness_v0_keyhash"))
    spend = ev.add_event(conn, ev.Event("spend", chain.wallet, SPENT, 600, D("30.00"), txid=h(2)), at=AT)
    run = ledger.run()
    assert run.unchecked == (Unchecked(spend, "unpaid_output"),)
    assert wallet_txs(run) == []
    (row,) = run.result.allocations
    assert (row.disposal, row.sats) == (str(spend), 600)


def test_a_wallet_whose_recorded_method_is_specific_blocks_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Coin tracing follows the coins oldest-first, and supports no other recorded method yet (ADR 0041
    §3, "Other methods"): a wallet whose standing method is `specific` isn't traced, and each of its
    spends blocks (`other_method`), rather than its coins silently overriding the user's method."""
    conn, ledger = db
    buy = chain.bought()
    spend = chain.spend()
    conn.execute("UPDATE tax_account SET standing_method = 'specific' WHERE id = ?", (chain.wallet,))
    run = ledger.run()
    assert run.unchecked == (Unchecked(buy, "other_method"), Unchecked(spend, "other_method"))
    assert wallet_txs(run) == []
    (row,) = run.result.allocations  # by the wallet's own method, provisionally
    assert (row.disposal, row.sats) == (str(spend), 600)


def test_a_specific_wallet_that_has_not_spent_still_blocks_and_is_not_traced_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A `specific` wallet is left out of coin tracing from the start, not only once a spend is found
    (ADR 0041 §3): with only a linked buy, the buy blocks (`other_method`), and its coin isn't traced
    (it gets no `bad_link` or `unconfirmed` check)."""
    conn, ledger = db
    buy = chain.bought()
    conn.execute("UPDATE tax_account SET standing_method = 'specific' WHERE id = ?", (chain.wallet,))
    run = ledger.run()
    assert run.unchecked == (Unchecked(buy, "other_method"),)
    assert wallet_txs(run) == []


def test_a_self_transfer_into_a_specific_wallet_blocks_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A traced wallet's self-transfer into a `specific` wallet moves lots to a wallet coin tracing
    doesn't follow (ADR 0041 §3): the transfer blocks (`other_method`), though the destination has no
    spend of its own, and the source's spend is still traced."""
    conn, ledger = db
    chain.bought()
    _paying(
        chain, TxOut(600, OTHER_SCRIPT, "witness_v0_keyhash"), TxOut(390, WALLET_SCRIPT, "witness_v0_keyhash")
    )
    move = ev.add_event(
        conn,
        ev.Event("self_transfer", chain.wallet, SPENT, 610, to=chain.other, fee_sats=10, txid=h(2)),
        at=AT,
    )
    conn.execute("UPDATE tax_account SET standing_method = 'specific' WHERE id = ?", (chain.other,))
    run = ledger.run()
    assert run.unchecked == (Unchecked(move, "other_method"),)
    (wtx,) = wallet_txs(run)
    assert wtx.txid == h(2)


BURN = "6a02" + "77" * 2  # a value-bearing OP_RETURN script the user has tagged as a wallet's


def test_a_burned_output_on_the_users_own_script_is_nobodys_and_blocks_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A provably unspendable output with value is no held coin even when its script is tagged as the
    spending wallet's: its sats are burned, so it is nobody's, and the engine blocks it as an
    unclassified output (ADR 0041 §3), rather than counting the burned sats as change."""
    conn, ledger = db
    ac.add_addresses(conn, [(BURN, None)], entity_id=1, tax_account_id=chain.wallet, source="manual")
    cover(conn)
    chain.bought()
    _paying(
        chain,
        TxOut(600, STRANGER, "witness_v0_keyhash"),
        TxOut(5, BURN, "nulldata"),
        TxOut(385, WALLET_SCRIPT, "witness_v0_keyhash"),
    )
    spend = ev.add_event(conn, ev.Event("spend", chain.wallet, SPENT, 600, D("30.00"), txid=h(2)), at=AT)
    run = ledger.run()
    (wtx,) = wallet_txs(run)
    assert [(o.vout, o.account, o.kind, o.event) for o in wtx.outputs] == [
        (0, None, None, str(spend)),
        (1, None, None, None),  # burned: nobody's, though the script is tagged as the wallet's
        (2, str(chain.wallet), "self_custody", None),
    ]
    (block,) = run.blocking
    assert isinstance(block, Untraced)
    assert (block.event, block.reason) == (str(spend), "unclassified_output")


def test_a_link_to_a_burned_output_on_the_users_own_script_is_refused_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A lot can't sit on a provably unspendable output, even one whose script is tagged as the wallet's
    (ADR 0041 §3): the link is left out (`bad_link`)."""
    conn, ledger = db
    ac.add_addresses(conn, [(BURN, None)], entity_id=1, tax_account_id=chain.wallet, source="manual")
    cover(conn)
    chain.tx(
        h(1),
        100,
        BOUGHT,
        ((Outpoint(h(99), 0), TxOut(5_000, STRANGER, "witness_v0_keyhash")),),
        (TxOut(1_000, BURN, "nulldata"), TxOut(3_900, STRANGER, "witness_v0_keyhash")),
    )
    buy = ev.add_event(conn, ev.Event("buy", chain.wallet, BOUGHT, 1_000, D("10.00")), at=AT)
    tr.add_link(conn, buy, tr.Link(h(1), 0, 1_000), at=AT)
    run = ledger.run()
    assert run.unchecked == (Unchecked(buy, "bad_link"),)


def test_a_replay_stopped_at_a_wallet_spend_names_its_stored_event_adr0040(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A late withdrawal choice puts the newer buy's 1,000 sats on the wallet's coin; the replay (FIFO)
    puts 500 of each buy there. A spend of that coin to two identical outputs then traces in the real run
    (both get the same lot) but blocks in the replay, so the replay stops at the spend's wallet
    transaction: the run names the stored spend (ADR 0040), as `blocking` does, not the engine's id."""
    conn, ledger = db
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    x = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange, automatic=False)
    ev.add_event(conn, ev.Event("buy", x, BOUGHT - timedelta(days=2), 500, D("1.00")), at=AT)
    newer = ev.add_event(conn, ev.Event("buy", x, BOUGHT - timedelta(days=1), 1_000, D("4.00")), at=AT)
    chain.tx(
        h(1),
        100,
        BOUGHT,
        ((Outpoint(h(99), 0), TxOut(5_000, STRANGER, "witness_v0_keyhash")),),
        (TxOut(1_000, WALLET_SCRIPT, "witness_v0_keyhash"), TxOut(3_900, STRANGER, "witness_v0_keyhash")),
    )
    out = ev.add_event(conn, ev.Event("withdrawal", x, BOUGHT, 1_000, to=chain.wallet), at=AT)
    tr.add_link(conn, out, tr.Link(h(1), 0, 1_000), at=AT)
    ev.identify(conn, out, (ev.Choice(str(newer), 1_000),), BOUGHT + timedelta(days=1), at=AT)
    _paying(chain, TxOut(500, STRANGER, "witness_v0_keyhash"), TxOut(500, STRANGER, "witness_v0_keyhash"))
    spend = ev.add_event(conn, ev.Event("spend", chain.wallet, SPENT, 1_000, D("30.00"), txid=h(2)), at=AT)
    run = ledger.run()
    assert (run.blocking, run.unchecked) == ((), ())
    assert len(wallet_txs(run)) == 1
    assert run.result.replay_stopped == f"tx{spend}"  # the engine's wallet transaction
    assert run.replay_stopped == str(spend)


class ChainNode:
    """A node holding `Chain`'s blocks, which answers `getrawtransaction` and `getblock` from `known`
    (#372)."""

    def __init__(self, known: dict[str, Tx]) -> None:
        self.known = known

    def call(self, method: str, params: Any = ()) -> Any:
        if method == "getblockchaininfo":
            return {"initialblockdownload": False, "blocks": Chain.TIP_HEIGHT, "headers": Chain.TIP_HEIGHT}
        if method == "getbestblockhash":
            return h(10_000 + Chain.TIP_HEIGHT)
        if method == "getblockheader":
            height = int(params[0], 16) - 10_000
            prev = {"previousblockhash": h(10_000 + height - 1)} if height else {}
            return {
                "hash": params[0],
                "height": height,
                "confirmations": Chain.TIP_HEIGHT - height + 1,
                **prev,
            }
        if method == "getrawtransaction":
            return core_json(self.known[params[0]])
        if method == "getblock":  # a coinbase, then the known transactions in the block (ADR 0046 §5)
            listed = sorted(t for t, x in self.known.items() if x.blockhash == params[0])
            return {"hash": params[0], "confirmations": 1, "tx": [f"{9_999:064x}", *listed]}
        raise AssertionError(method)


def test_after_a_sync_a_wallet_spend_is_traced_not_blocked_t508(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """With nothing cached by the graph view, the spend blocks (`no_transaction`), leaving its wallet
    out; the sync caches the transactions the spend and the buy's link name (#372), and the spend is
    then traced, on the linked coin."""
    conn, ledger = db
    chain.bought()
    spend = chain.spend()
    known = {txid: cc.cached_txs(conn, txid)[0] for txid in (h(1), h(2))}
    conn.execute("DELETE FROM tx_cache")  # as if the graph view had never opened them
    before = ledger.run()
    assert Unchecked(spend, "no_transaction") in before.unchecked and wallet_txs(before) == []
    result = chain_sync.sync(ChainNode(known), conn, [])
    assert result.named is not None and result.named.cached == 2
    after = ledger.run()
    assert (after.unchecked, after.blocking) == ((), ())
    (wtx,) = wallet_txs(after)
    assert wtx.txid == h(2)


def test_a_spend_cached_without_its_spent_outputs_is_completed_by_a_sync_and_traced_t508(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The graph view had cached both transactions as Core sent them, without their spent outputs: the
    ledger can't use them (`no_transaction`) until a sync asks for them again and completes the rows
    in place (#372), and the spend is then traced."""
    conn, ledger = db
    chain.bought()
    spend = chain.spend()
    known = {txid: cc.cached_txs(conn, txid)[0] for txid in (h(1), h(2))}
    conn.execute("DELETE FROM tx_cache")
    for t, height in ((known[h(1)], 100), (known[h(2)], 150)):
        inputs = tuple(TxIn(i.prevout, i.sequence) for i in t.inputs)
        partial = Tx(t.txid, t.blockhash, t.confirmations, t.block_time, inputs, t.outputs)
        cc.put_tx(conn, partial, height, chain.tip)
    before = ledger.run()
    assert Unchecked(spend, "no_transaction") in before.unchecked and wallet_txs(before) == []
    result = chain_sync.sync(ChainNode(known), conn, [])
    assert result.named is not None and result.named.cached == 2
    assert [cc.cached_txs(conn, txid) for txid in (h(1), h(2))] == [[known[h(1)]], [known[h(2)]]]
    after = ledger.run()
    assert (after.unchecked, after.blocking) == ((), ())
    (wtx,) = wallet_txs(after)
    assert wtx.txid == h(2)


# --- Chain order (ADR 0046 §1, §5; T-501, T-508) ---------------------------------------------------------

KEYHASH = "witness_v0_keyhash"


def _second_spend(
    chain: Chain, block_time: datetime, *, height: int = 160, stored: datetime | None = None
) -> int:
    """A spend of the first spend's 390-sat change, 380 sats to a stranger and a 10-sat fee, confirmed in
    block `height` at `block_time` and stored at `stored` (the block time by default)."""
    chain.tx(
        h(3),
        height,
        block_time,
        ((Outpoint(h(2), 1), TxOut(390, WALLET_SCRIPT, KEYHASH)),),
        (TxOut(380, STRANGER, KEYHASH),),
    )
    at = block_time if stored is None else stored
    return ev.add_event(chain.conn, ev.Event("spend", chain.wallet, at, 380, D("20.00"), txid=h(3)), at=AT)


@pytest.mark.parametrize("second_stored_first", [False, True], ids=["in-chain-order", "stored-in-reverse"])
def test_chain_events_run_in_chain_order_at_their_ordering_moments_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, second_stored_first: bool
) -> None:
    """The second spend's block is dated half an hour before the first's (block times needn't increase):
    it runs second, at the first one's moment, its tax date and recorded time its own block time's,
    whichever was stored first."""
    _conn, ledger = db
    chain.bought()
    earlier = SPENT - timedelta(minutes=30)
    if second_stored_first:
        second = _second_spend(chain, earlier)
        first = chain.spend()
    else:
        first = chain.spend()
        second = _second_spend(chain, earlier)
    run = ledger.run()
    assert run.unchecked == ()
    by_event = {w.leaving.id if w.leaving else "": w for w in wallet_txs(run)}
    one, two = by_event[str(first)], by_event[str(second)]
    assert [w.id for w in wallet_txs(run)] == [one.id, two.id]  # chain order, not the stored times'
    assert (one.place, two.place) == (engine.ChainPlace(150, 1, SPENT), engine.ChainPlace(160, 1, earlier))
    assert (two.at, two.on, two.leaving.at, two.leaving.raw_at) == (SPENT, earlier.date(), SPENT, earlier)  # type: ignore[union-attr]
    assert run.result.allocations  # it ran: the second spend's coin came from the first


def test_a_spend_whose_position_isnt_known_yet_waits_for_the_next_sync_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    conn, ledger = db
    chain.bought()
    spend = chain.spend()
    conn.execute("UPDATE tx_cache SET position = NULL WHERE txid = ?", (h(2),))
    assert Unchecked(spend, "no_transaction") in ledger.run().unchecked


def test_an_ordering_moment_on_another_date_than_its_block_time_blocks_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Pushed past midnight by the block before it, the spend would take another tax date than its block
    time's: it blocks, naming that block's spend, and its wallet is left out."""
    conn, ledger = db
    chain.bought()
    late = datetime(2025, 3, 2, 0, 10, tzinfo=UTC)
    first = chain.tx(
        h(2),
        150,
        late,
        ((Outpoint(h(1), 0), TxOut(1_000, WALLET_SCRIPT, KEYHASH)),),
        (TxOut(600, STRANGER, KEYHASH), TxOut(390, WALLET_SCRIPT, KEYHASH)),
    )
    spend = ev.add_event(conn, ev.Event("spend", chain.wallet, late, 600, D("30.00"), txid=first.txid), at=AT)
    second = _second_spend(chain, datetime(2025, 3, 1, 23, 55, tzinfo=UTC))
    run = ledger.run()
    assert run.unchecked == (Unchecked(second, "chain_date", spend),)
    assert wallet_txs(run) == []  # the wallet is left out


@pytest.mark.parametrize("before", [30, 10, 0], ids=["at-the-block-time", "between", "at-the-moment"])
def test_an_off_chain_event_the_ordering_moment_would_pass_blocks_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, before: int
) -> None:
    """A stored event of the wallet recorded from the second spend's block time to its ordering moment,
    both included, would run before it (or tie with it) though it came after: the spend blocks, naming
    it (ADR 0046 §1, "equal or pass"). At the moment itself the first spend, whose block time that is,
    ties with it first, and only the first block in chain order is kept (`_ordered`)."""
    conn, ledger = db
    chain.bought()
    first = chain.spend()
    earlier = SPENT - timedelta(minutes=30)
    second = _second_spend(chain, earlier)
    between = ev.add_event(
        conn, ev.Event("buy", chain.wallet, SPENT - timedelta(minutes=before), 50, D("1.00")), at=AT
    )
    run = ledger.run()
    assert run.unchecked == (Unchecked(first if before == 0 else second, "chain_order", between),)
    assert wallet_txs(run) == []


def test_at_an_equal_moment_a_chain_event_sorts_first_adr0046() -> None:
    """The sort alone: at an equal moment the chain event runs first. The ledger blocks such a tie where
    the off-chain event is of an account the transaction touches (`chain_order`, ADR 0046 §1)."""
    stored = [
        ev.Stored(1, ev.Event("buy", 9, SPENT, 50, D("1.00"))),
        ev.Stored(2, ev.Event("spend", 9, SPENT, 600, D("30.00"), txid=h(2))),
    ]
    traced = Traced({}, {}, {}, {}, (), {2: engine.ChainPlace(150, 1, SPENT)}, {2: SPENT})
    assert [e.id for e in engine_events(stored, {}, ZoneInfo("UTC"), traced=traced)] == ["2", "1"]


def test_a_spends_tax_date_is_its_block_times_in_the_users_zone_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Stored a day after its block, the spend still runs at its block time and takes that date."""
    conn, ledger = db
    settings.set_time_zone(conn, "America/New_York")
    chain.bought()
    chain.tx(
        h(2),
        150,
        SPENT,
        ((Outpoint(h(1), 0), TxOut(1_000, WALLET_SCRIPT, KEYHASH)),),
        (TxOut(600, STRANGER, KEYHASH), TxOut(390, WALLET_SCRIPT, KEYHASH)),
    )
    ev.add_event(
        conn, ev.Event("spend", chain.wallet, SPENT + timedelta(days=1), 600, D("30.00"), txid=h(2)), at=AT
    )
    (one,) = wallet_txs(ledger.run())
    assert (one.at, one.on, one.leaving.raw_at) == (SPENT, date(2025, 3, 1), SPENT)  # type: ignore[union-attr]


def test_an_off_chain_event_at_an_unpushed_spends_block_time_blocks_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A tie between a spend at its own block time and an event of its wallet recorded at that moment
    blocks too (ADR 0046 §1: an equal moment counts as passing)."""
    conn, ledger = db
    chain.bought()
    spend = chain.spend()
    tie = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 50, D("1.00")), at=AT)
    run = ledger.run()
    assert run.unchecked == (Unchecked(spend, "chain_order", tie),)
    assert wallet_txs(run) == []


def test_an_event_of_an_account_the_spend_doesnt_touch_doesnt_block_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """An exchange's buy recorded inside the second spend's window is not of an account its transaction
    moves sats of or into: no block."""
    conn, ledger = db
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    x = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange)
    chain.bought()
    chain.spend()
    _second_spend(chain, SPENT - timedelta(minutes=30))
    ev.add_event(conn, ev.Event("buy", x, SPENT - timedelta(minutes=10), 50, D("1.00")), at=AT)
    run = ledger.run()
    assert run.unchecked == ()
    assert len(wallet_txs(run)) == 2


def test_an_arrival_recorded_after_the_spend_of_its_coin_moves_before_it_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The coin's arrival is recorded an hour after its funding block (within the two-hour allowance),
    after the block that spends it: ADR 0046 §3 moves it to just before its coin's transaction, so the
    spend runs, the coin's lots in place. Its tax date is its own, and its recorded time the earlier."""
    conn, ledger = db
    funded = SPENT - timedelta(minutes=30)
    chain.tx(
        h(1),
        140,
        funded,
        ((Outpoint(h(99), 0), TxOut(5_000, STRANGER, KEYHASH)),),
        (TxOut(1_000, WALLET_SCRIPT, KEYHASH), TxOut(3_900, STRANGER, KEYHASH)),
    )
    arrival = ev.add_event(
        conn, ev.Event("buy", chain.wallet, SPENT + timedelta(minutes=30), 1_000, D("10.00")), at=AT
    )
    tr.add_link(conn, arrival, tr.Link(h(1), 0, 1_000), at=AT)
    spend = chain.spend()
    run = ledger.run()
    assert run.unchecked == ()
    [w] = wallet_txs(run)
    assert w.leaving is not None and w.leaving.id == str(spend)
    ids = [e.id for e in run.inputs]
    assert ids.index(str(arrival)) < ids.index(w.id)
    assert [a.lot for a in run.result.allocations] == [str(arrival)]


def test_a_link_to_a_whole_copy_whose_position_isnt_known_yet_blocks_524(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A whole copy cached before a sync fetched its position can't be ordered against the wallet's other
    transactions, so its arrival blocks until the next sync places it (ADR 0046 §5, #524), as a spend or
    a coinbase does, rather than running at its recorded time. It blocks as `no_transaction`, the remedy
    being a sync, not a changed link (#527). Once placed, it reaches the engine with its coin (#528)."""
    conn, ledger = db
    chain.tx(
        h(1),
        140,
        SPENT - timedelta(minutes=30),
        ((Outpoint(h(99), 0), TxOut(5_000, STRANGER, KEYHASH)),),
        (TxOut(1_000, WALLET_SCRIPT, KEYHASH), TxOut(3_900, STRANGER, KEYHASH)),
        position=-1,
    )
    arrival = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 1_000, D("10.00")), at=AT)
    tr.add_link(conn, arrival, tr.Link(h(1), 0, 1_000), at=AT)
    assert ledger.run().unchecked == (Unchecked(arrival, "no_transaction"),)
    cc.put_position(conn, h(1), h(10_140), 1, chain.tip)
    run = ledger.run()
    assert run.unchecked == ()
    [acq] = [e for e in run.inputs if isinstance(e, Acquisition) and e.id == str(arrival)]
    assert acq.coins == (Coin(f"{h(1)}:0", 1_000, 1_000),)  # traced: its lot is on the coin
    # recorded after its coin's block time, it is moved to just before its coin's transaction (ADR 0046
    # §3, #528): it now runs before an exchange buy recorded between the two, which it ran after unmoved
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    x = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange)
    between = ev.add_event(conn, ev.Event("buy", x, SPENT - timedelta(minutes=10), 500, D("5.00")), at=AT)
    ids = [e.id for e in ledger.run().inputs if isinstance(e, Acquisition)]
    assert ids.index(str(arrival)) < ids.index(str(between))


def test_a_link_whose_event_names_another_txid_is_a_bad_link_before_it_is_cached_527(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The event naming another transaction than its link's contradicts the link with nothing cached: no
    sync settles it, so it is `bad_link` at once (#527), not waiting for a sync."""
    conn, ledger = db
    arrival = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 1_000, D("10.00"), txid=h(7)), at=AT)
    tr.add_link(conn, arrival, tr.Link(h(1), 0, 1_000), at=AT)
    assert ledger.run().unchecked == (Unchecked(arrival, "bad_link"),)


def test_a_link_to_a_txid_cached_in_two_blocks_is_a_bad_link_527(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Two cached copies of one txid (cache damage: only BIP30's duplicates are cached twice) can't say
    which coin a link means, and a sync doesn't settle that, so the link is `bad_link`, not waiting
    (#527)."""
    conn, ledger = db
    for height in (140, 141):
        chain.tx(
            h(1),
            height,
            SPENT - timedelta(minutes=30),
            ((Outpoint(h(99), 0), TxOut(5_000, STRANGER, KEYHASH)),),
            (TxOut(1_000, WALLET_SCRIPT, KEYHASH),),
            position=-1,
        )
    assert len(cc.cached_txs(conn, h(1))) == 2
    arrival = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 1_000, D("10.00")), at=AT)
    tr.add_link(conn, arrival, tr.Link(h(1), 0, 1_000), at=AT)
    assert ledger.run().unchecked == (Unchecked(arrival, "bad_link"),)


@pytest.mark.parametrize("whole", [True, False])
@pytest.mark.parametrize("fault", ["a_strangers_output", "late", "another_txid", "over_value"])
def test_a_link_an_unplaced_copy_already_contradicts_is_a_bad_link_527(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, fault: str, whole: bool
) -> None:
    """A copy shows the link's output, its txid and its block time before a sync completes or places
    it: a link it contradicts is wrong now, not waiting for that sync, so it blocks as `bad_link`
    (#527)."""
    conn, ledger = db
    output = TxOut(1_000, STRANGER if fault == "a_strangers_output" else WALLET_SCRIPT, KEYHASH)
    when = SPENT - timedelta(minutes=30)
    if whole:
        chain.tx(
            h(1), 140, when, ((Outpoint(h(99), 0), TxOut(5_000, STRANGER, KEYHASH)),), (output,), position=-1
        )
    else:  # its input's spent output not fetched yet
        partial = Tx(
            h(1),
            h(10_140),
            Chain.TIP_HEIGHT - 140 + 1,
            int(when.timestamp()),
            (TxIn(Outpoint(h(99), 0), 0),),
            (output,),
        )
        assert not partial.whole
        cc.put_tx(conn, partial, 140, chain.tip)
    at = SPENT + ALLOWED if fault == "late" else SPENT
    txid = h(7) if fault == "another_txid" else None
    sats = 1_500 if fault == "over_value" else 1_000  # the output holds 1,000
    arrival = ev.add_event(conn, ev.Event("buy", chain.wallet, at, sats, D("10.00"), txid=txid), at=AT)
    tr.add_link(conn, arrival, tr.Link(h(1), 0, sats), at=AT)
    assert ledger.run().unchecked == (Unchecked(arrival, "bad_link"),)


def _waiting_copy(conn: sqlite3.Connection, chain: Chain, whole: bool, *outputs: TxOut) -> None:
    """Tx 1 paying `outputs`, cached before a sync placed it (`whole`) or completed it."""
    when = SPENT - timedelta(minutes=30)
    if whole:
        chain.tx(
            h(1), 140, when, ((Outpoint(h(99), 0), TxOut(5_000, STRANGER, KEYHASH)),), outputs, position=-1
        )
        return
    partial = Tx(
        h(1),
        h(10_140),
        Chain.TIP_HEIGHT - 140 + 1,
        int(when.timestamp()),
        (TxIn(Outpoint(h(99), 0), 0),),
        outputs,
    )
    assert not partial.whole
    cc.put_tx(conn, partial, 140, chain.tip)


@pytest.mark.parametrize("whole", [True, False], ids=["unplaced", "partial"])
@pytest.mark.parametrize("later_first", [False, True], ids=["in_id_order", "recorded_earlier"])
def test_the_link_that_overfills_an_output_is_a_bad_link_before_a_sync_534(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, whole: bool, later_first: bool
) -> None:
    """Two buys' 400-sat links on one 600-sat output each fit, but claim 800 together: the copy shows it
    before a sync completes or places it. As the engine will once it is placed, the order of arrivals
    (recorded time, then id) decides: the one after blocks as `bad_link` now, naming the one before,
    which still waits for the sync, so a correct link isn't taken for a wrong one (#534, #527). Once
    placed, the engine blocks the same one."""
    conn, ledger = db
    _waiting_copy(conn, chain, whole, TxOut(600, WALLET_SCRIPT, KEYHASH))
    a = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("10.00")), at=AT)
    b_at = SPENT - timedelta(minutes=1) if later_first else SPENT
    b = ev.add_event(conn, ev.Event("buy", chain.wallet, b_at, 400, D("10.00")), at=AT)
    tr.add_link(conn, a, tr.Link(h(1), 0, 400), at=AT)
    tr.add_link(conn, b, tr.Link(h(1), 0, 400), at=AT)
    before, after = (b, a) if later_first else (a, b)
    run = ledger.run()
    expected = {before: Unchecked(before, "no_transaction"), after: Unchecked(after, "bad_link", before)}
    assert run.unchecked == tuple(expected[i] for i in sorted(expected))
    if whole:  # placed: the engine blocks the same arrival, and takes the one before
        cc.put_position(conn, h(1), h(10_140), 1, chain.tip)
        run = ledger.run()
        assert run.unchecked == ()
        assert [(u.event, u.reason) for u in run.blocking if isinstance(u, Untraced)] == [
            (str(after), "bad_link")
        ]


@pytest.mark.parametrize("whole", [True, False], ids=["unplaced", "partial"])
def test_a_link_after_an_overfilling_one_is_judged_without_it_534(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, whole: bool
) -> None:
    """400, 400 and 200 sats linked to a 600-sat output, in that order: the second over-fills it and
    blocks, holding none of it, so the third fits with the first and waits, as the engine takes it once
    the copy is placed (#534)."""
    conn, ledger = db
    _waiting_copy(conn, chain, whole, TxOut(600, WALLET_SCRIPT, KEYHASH))
    named = []
    for sats in (400, 400, 200):
        arrival = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, sats, D("5.00")), at=AT)
        tr.add_link(conn, arrival, tr.Link(h(1), 0, sats), at=AT)
        named.append(arrival)
    first, second, third = named
    assert ledger.run().unchecked == (
        Unchecked(first, "no_transaction"),
        Unchecked(second, "bad_link", first),
        Unchecked(third, "no_transaction"),
    )


@pytest.mark.parametrize("whole", [True, False], ids=["unplaced", "partial"])
def test_an_arrival_on_identical_outputs_holds_none_for_the_overfill_check_534(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, whole: bool
) -> None:
    """Outputs 0 and 1 are identical (500 sats, one script), output 2 holds 600. A links 0 and 400 of 2,
    C links 1, and D links 200 of 0 after A: all three are `identical_outputs`, and never reach the
    engine, so they hold none of output 2. B, after A, links 400 of output 2: it fits, so it waits, and
    once the copy is placed the engine takes it, unblocked (#534)."""
    conn, ledger = db
    _waiting_copy(
        conn,
        chain,
        whole,
        TxOut(500, WALLET_SCRIPT, KEYHASH),
        TxOut(500, WALLET_SCRIPT, KEYHASH),
        TxOut(600, WALLET_SCRIPT, KEYHASH),
    )

    def buy(sats: int, *links: tuple[int, int]) -> int:
        arrival = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, sats, D("5.00")), at=AT)
        for vout, n in links:
            tr.add_link(conn, arrival, tr.Link(h(1), vout, n), at=AT)
        return arrival

    a = buy(900, (0, 500), (2, 400))
    c = buy(500, (1, 500))
    b = buy(400, (2, 400))
    d = buy(200, (0, 200))
    assert ledger.run().unchecked == (
        Unchecked(a, "identical_outputs"),
        Unchecked(c, "identical_outputs"),
        Unchecked(b, "no_transaction"),
        Unchecked(d, "identical_outputs"),
    )
    if whole:  # placed: the engine takes B, and the same three block
        cc.put_position(conn, h(1), h(10_140), 1, chain.tip)
        run = ledger.run()
        assert run.unchecked == (
            Unchecked(a, "identical_outputs"),
            Unchecked(c, "identical_outputs"),
            Unchecked(d, "identical_outputs"),
        )
        assert [u for u in run.blocking if isinstance(u, Untraced)] == []
        assert [(c.outpoint, c.lot, c.sats) for c in run.result.coins] == [(f"{h(1)}:2", str(b), 400)]


@pytest.mark.parametrize("whole", [True, False], ids=["unplaced", "partial"])
def test_a_withdrawals_links_dont_count_toward_an_overfill_before_a_sync_534(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, whole: bool
) -> None:
    """A withdrawal of 900 sats from an exchange account holding 500 links all 900 of a 900-sat output,
    and a buy after it links 400: the withdrawal's links hold only the 500 sats of lots its account has
    (the rest blocks as missing lots), so the buy may fit, and it waits for the sync rather than block
    as `bad_link` (#534). Only an acquisition's links are sure to hold their sats."""
    conn, ledger = db
    _waiting_copy(conn, chain, whole, TxOut(900, WALLET_SCRIPT, KEYHASH))
    x = ac.add_tax_account(
        conn, "Exchange", "custodial", entity_id=ac.add_entity(conn, "An exchange", "exchange")
    )
    ev.add_event(conn, ev.Event("buy", x, BOUGHT, 500, D("5.00")), at=AT)
    out = ev.add_event(conn, ev.Event("withdrawal", x, SPENT, 900, to=chain.wallet), at=AT)
    tr.add_link(conn, out, tr.Link(h(1), 0, 900), at=AT)
    buy = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("5.00")), at=AT)
    tr.add_link(conn, buy, tr.Link(h(1), 0, 400), at=AT)
    assert ledger.run().unchecked == (Unchecked(out, "no_transaction"), Unchecked(buy, "no_transaction"))


@pytest.mark.parametrize("whole", [True, False], ids=["unplaced", "partial"])
def test_no_link_on_a_transaction_a_withdrawal_links_is_judged_534(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, whole: bool
) -> None:
    """Outputs X (600 sats) and Y (1,000), in order: a withdrawal from an account holding 600 links 600 of
    Y, buy A1 links 400 of X and 500 of Y, buy A2 400 of X. The withdrawal's lots make A1 over-fill Y, so
    the engine drops A1 whole and A2 fits on X: a withdrawal's link to any output of a transaction makes
    what every link to it holds unknown before the run, so A2 waits rather than show `bad_link` (#534).
    Once placed, the engine blocks A1 and takes A2."""
    conn, ledger = db
    _waiting_copy(
        conn, chain, whole, TxOut(600, WALLET_SCRIPT, KEYHASH), TxOut(1_000, WALLET_SCRIPT, KEYHASH)
    )
    x = ac.add_tax_account(
        conn, "Exchange", "custodial", entity_id=ac.add_entity(conn, "An exchange", "exchange")
    )
    ev.add_event(conn, ev.Event("buy", x, BOUGHT, 600, D("5.00")), at=AT)
    w = ev.add_event(conn, ev.Event("withdrawal", x, SPENT, 600, to=chain.wallet), at=AT)
    tr.add_link(conn, w, tr.Link(h(1), 1, 600), at=AT)
    a1 = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 900, D("5.00")), at=AT)
    tr.add_link(conn, a1, tr.Link(h(1), 0, 400), at=AT)
    tr.add_link(conn, a1, tr.Link(h(1), 1, 500), at=AT)
    a2 = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("5.00")), at=AT)
    tr.add_link(conn, a2, tr.Link(h(1), 0, 400), at=AT)
    assert ledger.run().unchecked == tuple(Unchecked(i, "no_transaction") for i in (w, a1, a2))
    if whole:  # placed: the engine blocks A1 on Y, and A2 fits on X
        cc.put_position(conn, h(1), h(10_140), 1, chain.tip)
        run = ledger.run()
        assert run.unchecked == ()
        assert [(u.event, u.reason) for u in run.blocking if isinstance(u, Untraced)] == [
            (str(a1), "bad_link")
        ]
        held = [(c.lot, c.sats) for c in run.result.coins if c.outpoint == f"{h(1)}:0"]
        assert held == [(str(a2), 400)]


@pytest.mark.parametrize("whole", [True, False], ids=["unplaced", "partial"])
def test_an_overfilling_link_names_the_first_earlier_event_whose_links_count_534(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, whole: bool
) -> None:
    """Buys of 200, 300 and 200 sats linked to a 600-sat output, in that order: the third over-fills it
    with both before it, and the block names the first of them; the wrong link may be any of the three,
    which the report says (#534)."""
    conn, ledger = db
    _waiting_copy(conn, chain, whole, TxOut(600, WALLET_SCRIPT, KEYHASH))
    named = []
    for sats in (200, 300, 200):
        arrival = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, sats, D("5.00")), at=AT)
        tr.add_link(conn, arrival, tr.Link(h(1), 0, sats), at=AT)
        named.append(arrival)
    first, second, third = named
    assert ledger.run().unchecked == (
        Unchecked(first, "no_transaction"),
        Unchecked(second, "no_transaction"),
        Unchecked(third, "bad_link", first),
    )


@pytest.mark.parametrize("whole", [True, False], ids=["unplaced", "partial"])
def test_no_link_after_a_withdrawals_is_judged_against_its_output_534(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, whole: bool
) -> None:
    """On a 600-sat output, in order: a withdrawal from an account holding 300 sats links 300, buy A 400,
    buy B 300. The withdrawal's lots make A over-fill the output, so the engine drops A and takes B:
    before the run, what the withdrawal holds isn't known, so no link after it is judged, and B waits
    rather than show `bad_link` (#534). Once placed, the engine blocks A and takes B."""
    conn, ledger = db
    _waiting_copy(conn, chain, whole, TxOut(600, WALLET_SCRIPT, KEYHASH))
    x = ac.add_tax_account(
        conn, "Exchange", "custodial", entity_id=ac.add_entity(conn, "An exchange", "exchange")
    )
    ev.add_event(conn, ev.Event("buy", x, BOUGHT, 300, D("5.00")), at=AT)
    w = ev.add_event(conn, ev.Event("withdrawal", x, SPENT, 300, to=chain.wallet), at=AT)
    tr.add_link(conn, w, tr.Link(h(1), 0, 300), at=AT)
    a = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("5.00")), at=AT)
    tr.add_link(conn, a, tr.Link(h(1), 0, 400), at=AT)
    b = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 300, D("5.00")), at=AT)
    tr.add_link(conn, b, tr.Link(h(1), 0, 300), at=AT)
    assert ledger.run().unchecked == tuple(Unchecked(i, "no_transaction") for i in (w, a, b))
    if whole:  # placed: the engine blocks A, and B fits beside the withdrawal's 300
        cc.put_position(conn, h(1), h(10_140), 1, chain.tip)
        run = ledger.run()
        assert run.unchecked == ()
        assert [(u.event, u.reason) for u in run.blocking if isinstance(u, Untraced)] == [
            (str(a), "bad_link")
        ]
        held = [(c.lot, c.sats) for c in run.result.coins if c.outpoint == f"{h(1)}:0"]
        assert (str(b), 300) in held
        assert str(a) not in [lot for lot, _ in held]


@pytest.mark.parametrize("whole", [True, False], ids=["unplaced", "partial"])
def test_a_withdrawal_isnt_judged_against_an_output_before_a_sync_534(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, whole: bool
) -> None:
    """A buy links 400 of a 600-sat output, then a withdrawal from an exchange account whose buys were
    never entered links 300. A move's links hold only the lots its account has, which the ledger doesn't
    know before the run, so it leaves a transaction a move links to the sync, and both wait (#534). Here
    the engine makes an unrecorded lot for the withdrawal's 300 sats (ADR 0009), so, placed, its link
    over-fills the output and blocks."""
    conn, ledger = db
    _waiting_copy(conn, chain, whole, TxOut(600, WALLET_SCRIPT, KEYHASH))
    x = ac.add_tax_account(
        conn, "Exchange", "custodial", entity_id=ac.add_entity(conn, "An exchange", "exchange")
    )
    a = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("5.00")), at=AT)
    tr.add_link(conn, a, tr.Link(h(1), 0, 400), at=AT)
    w = ev.add_event(conn, ev.Event("withdrawal", x, SPENT, 300, to=chain.wallet), at=AT)
    tr.add_link(conn, w, tr.Link(h(1), 0, 300), at=AT)
    assert ledger.run().unchecked == (Unchecked(a, "no_transaction"), Unchecked(w, "no_transaction"))
    if whole:  # placed: the engine checks the withdrawal's link against the output, and blocks it
        cc.put_position(conn, h(1), h(10_140), 1, chain.tip)
        run = ledger.run()
        assert run.unchecked == ()
        assert [(u.event, u.reason) for u in run.blocking if isinstance(u, Untraced)] == [
            (str(w), "bad_link")
        ]


@pytest.mark.parametrize("whole", [True, False], ids=["unplaced", "partial"])
@pytest.mark.parametrize("twin", ["fits", "late"])
def test_links_that_fit_or_a_twin_already_left_out_still_wait_for_a_sync_534(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, whole: bool, twin: str
) -> None:
    """Links that fit their output together, 400 and 200 of 600, still wait. So does a 400-sat link
    whose 400-sat twin is a `bad_link` on its own (a lot recorded too late after the block): a link
    already left out holds no sats of the output, so it can't over-fill it (#534)."""
    conn, ledger = db
    _waiting_copy(conn, chain, whole, TxOut(600, WALLET_SCRIPT, KEYHASH))
    a = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("10.00")), at=AT)
    late = SPENT + ALLOWED
    b_at, b_sats = (late, 400) if twin == "late" else (SPENT, 200)
    b = ev.add_event(conn, ev.Event("buy", chain.wallet, b_at, b_sats, D("5.00")), at=AT)
    tr.add_link(conn, a, tr.Link(h(1), 0, 400), at=AT)
    tr.add_link(conn, b, tr.Link(h(1), 0, b_sats), at=AT)
    expected: Check = "bad_link" if twin == "late" else "no_transaction"
    assert ledger.run().unchecked == (Unchecked(a, "no_transaction"), Unchecked(b, expected))


@pytest.mark.parametrize("whole", [True, False], ids=["unplaced", "partial"])
@pytest.mark.parametrize("buys", [2, 1, 0])
def test_links_to_identical_outputs_are_identical_outputs_before_a_sync_534(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, whole: bool, buys: int
) -> None:
    """Two buys linked to two outputs of one transaction with the same value and script: the canonical
    order can't tell them apart (ADR 0041 §3), and the copy shows it before a sync completes or places
    it, so both block as `identical_outputs` now (#534). One buy linking both is one lot, and waits; one
    withdrawal linking both (`buys` 0) can't be: its lots may differ, so it blocks too (§3)."""
    conn, ledger = db
    _waiting_copy(conn, chain, whole, TxOut(500, WALLET_SCRIPT, KEYHASH), TxOut(500, WALLET_SCRIPT, KEYHASH))
    if buys == 2:
        named = [
            ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 500, D("10.00")), at=AT) for _ in range(2)
        ]
        for vout, arrival in enumerate(named):
            tr.add_link(conn, arrival, tr.Link(h(1), vout, 500), at=AT)
        reason: Check = "identical_outputs"
    elif buys == 0:
        x = ac.add_tax_account(
            conn, "Exchange", "custodial", entity_id=ac.add_entity(conn, "An exchange", "exchange")
        )
        for days in (2, 1):
            ev.add_event(conn, ev.Event("buy", x, BOUGHT - timedelta(days=days), 500, D("5.00")), at=AT)
        named = [ev.add_event(conn, ev.Event("withdrawal", x, SPENT, 1_000, to=chain.wallet), at=AT)]
        for vout in (0, 1):
            tr.add_link(conn, named[0], tr.Link(h(1), vout, 500), at=AT)
        reason = "identical_outputs"
    else:
        named = [ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 1_000, D("20.00")), at=AT)]
        for vout in (0, 1):
            tr.add_link(conn, named[0], tr.Link(h(1), vout, 500), at=AT)
        reason = "no_transaction"
    assert ledger.run().unchecked == tuple(Unchecked(i, reason) for i in named)


@pytest.mark.parametrize("whole", [True, False], ids=["unplaced", "partial"])
def test_a_link_over_one_of_identical_outputs_is_identical_outputs_before_a_sync_539(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, whole: bool
) -> None:
    """Two outputs of 500 sats with one script: buy A links 600 of the first (over its value), buy B 500
    of the second. Once the copy is placed, `_identical` blocks both before the engine checks A's value,
    so both are `identical_outputs`; before the sync they are too, not `bad_link` and `no_transaction`
    (#539)."""
    conn, ledger = db
    _waiting_copy(conn, chain, whole, TxOut(500, WALLET_SCRIPT, KEYHASH), TxOut(500, WALLET_SCRIPT, KEYHASH))
    a = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 600, D("10.00")), at=AT)
    tr.add_link(conn, a, tr.Link(h(1), 0, 600), at=AT)
    b = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 500, D("10.00")), at=AT)
    tr.add_link(conn, b, tr.Link(h(1), 1, 500), at=AT)
    assert ledger.run().unchecked == (Unchecked(a, "identical_outputs"), Unchecked(b, "identical_outputs"))
    if whole:  # placed: the same
        cc.put_position(conn, h(1), h(10_140), 1, chain.tip)
        run = ledger.run()
        assert run.unchecked == (Unchecked(a, "identical_outputs"), Unchecked(b, "identical_outputs"))


@pytest.mark.parametrize("whole", [True, False], ids=["unplaced", "partial"])
@pytest.mark.parametrize(
    "why", ["a_spend_names_it", "the_sync_saw_it_spend", "another_txid", "another_script"]
)
def test_an_over_value_link_that_wont_be_identical_outputs_stays_a_bad_link_539(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, whole: bool, why: str
) -> None:
    """As above, but A's link is left out for more than its value: its transaction is one a wallet may
    spend in (a stored leaving event names it, or the sync saw it spend a wallet's coin), whose outputs'
    links are `bad_link` once it is placed if that spend is traced then (ADR 0041 §2.6), which the ledger
    doesn't predict; or A names another txid; or the output pays another script than the wallet's. A
    stays `bad_link`, and isn't judged with the waiting links, so B waits as before (#539)."""
    conn, ledger = db
    script = OTHER_SCRIPT if why == "another_script" else WALLET_SCRIPT
    _waiting_copy(conn, chain, whole, TxOut(500, script, KEYHASH), TxOut(500, script, KEYHASH))
    if why == "a_spend_names_it":
        ev.add_event(conn, ev.Event("spend", chain.other, SPENT, 100, D("1.00"), txid=h(1)), at=AT)
    elif why == "the_sync_saw_it_spend":
        spent = cc.Activity("spend", OTHER_SCRIPT, h(1), 0, 5_000, h(10_140), 140, Outpoint(h(99), 0))
        cc.put_activity(conn, [spent], chain.tip)
    a = ev.add_event(
        conn,
        ev.Event("buy", chain.wallet, SPENT, 600, D("10.00"), txid=h(7) if why == "another_txid" else None),
        at=AT,
    )
    tr.add_link(conn, a, tr.Link(h(1), 0, 600), at=AT)
    b = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 500, D("10.00")), at=AT)
    tr.add_link(conn, b, tr.Link(h(1), 1, 500), at=AT)
    twin: Check = (
        "bad_link" if why == "another_script" else "no_transaction"
    )  # B's own output isn't the wallet's
    found = [u for u in ledger.run().unchecked if isinstance(u, Unchecked) and u.event in {a, b}]
    assert found == [Unchecked(a, "bad_link"), Unchecked(b, twin)]


@pytest.mark.parametrize("whole", [True, False], ids=["unplaced", "partial"])
def test_a_link_over_its_outputs_value_holds_none_of_it_before_a_sync_539(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, whole: bool
) -> None:
    """A 500-sat output: buy A links 600 (over its value), buy B 400. The engine blocks A and takes B,
    so before the sync A is `bad_link`, naming no other event, and B, which fits without A, waits."""
    conn, ledger = db
    _waiting_copy(conn, chain, whole, TxOut(500, WALLET_SCRIPT, KEYHASH))
    a = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 600, D("10.00")), at=AT)
    tr.add_link(conn, a, tr.Link(h(1), 0, 600), at=AT)
    b = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("10.00")), at=AT)
    tr.add_link(conn, b, tr.Link(h(1), 0, 400), at=AT)
    assert ledger.run().unchecked == (Unchecked(a, "bad_link"), Unchecked(b, "no_transaction"))
    if whole:  # placed: the engine blocks A, and B fits
        cc.put_position(conn, h(1), h(10_140), 1, chain.tip)
        run = ledger.run()
        assert run.unchecked == ()
        assert [(u.event, u.reason) for u in run.blocking if isinstance(u, Untraced)] == [
            (str(a), "bad_link")
        ]
        assert [(c.lot, c.sats) for c in run.result.coins if c.outpoint == f"{h(1)}:0"] == [(str(b), 400)]


@pytest.mark.parametrize("whole", [True, False], ids=["unplaced", "partial"])
def test_a_withdrawal_over_its_outputs_value_doesnt_stop_the_overfill_check_539(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, whole: bool
) -> None:
    """Outputs of 500 and 600 sats: a withdrawal links 700 of the first (over its value), then buys A and
    B link 400 each of the second. A link over its output's value holds none of it in the engine, however
    the withdrawal's lots fall, so the withdrawal doesn't make the transaction's links unknown (#534):
    B over-fills the second output with A's, and is `bad_link` naming A (#539)."""
    conn, ledger = db
    _waiting_copy(conn, chain, whole, TxOut(500, WALLET_SCRIPT, KEYHASH), TxOut(600, WALLET_SCRIPT, KEYHASH))
    x = ac.add_tax_account(
        conn, "Exchange", "custodial", entity_id=ac.add_entity(conn, "An exchange", "exchange")
    )
    ev.add_event(conn, ev.Event("buy", x, BOUGHT, 700, D("5.00")), at=AT)
    w = ev.add_event(conn, ev.Event("withdrawal", x, SPENT, 700, to=chain.wallet), at=AT)
    tr.add_link(conn, w, tr.Link(h(1), 0, 700), at=AT)
    a = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("10.00")), at=AT)
    tr.add_link(conn, a, tr.Link(h(1), 1, 400), at=AT)
    b = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("10.00")), at=AT)
    tr.add_link(conn, b, tr.Link(h(1), 1, 400), at=AT)
    assert ledger.run().unchecked == (
        Unchecked(w, "bad_link"),
        Unchecked(a, "no_transaction"),
        Unchecked(b, "bad_link", a),
    )
    if whole:  # placed: the engine blocks the withdrawal's link and B's, and A holds 400
        cc.put_position(conn, h(1), h(10_140), 1, chain.tip)
        run = ledger.run()
        assert run.unchecked == ()
        blocked = sorted(u.event for u in run.blocking if isinstance(u, Untraced) and u.reason == "bad_link")
        assert blocked == sorted([str(w), str(b)])
        assert [(c.lot, c.sats) for c in run.result.coins if c.outpoint == f"{h(1)}:1"] == [(str(a), 400)]


def test_a_date_change_is_judged_in_the_users_zone_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Both blocks fall on 2 March in UTC, but on either side of midnight in New York: the pushed spend
    would change its tax date there, so it blocks."""
    conn, ledger = db
    settings.set_time_zone(conn, "America/New_York")
    chain.bought()
    late = datetime(2025, 3, 2, 5, 10, tzinfo=UTC)  # 00:10 on 2 March in New York
    first = chain.tx(
        h(2),
        150,
        late,
        ((Outpoint(h(1), 0), TxOut(1_000, WALLET_SCRIPT, KEYHASH)),),
        (TxOut(600, STRANGER, KEYHASH), TxOut(390, WALLET_SCRIPT, KEYHASH)),
    )
    spend = ev.add_event(conn, ev.Event("spend", chain.wallet, late, 600, D("30.00"), txid=first.txid), at=AT)
    second = _second_spend(chain, datetime(2025, 3, 2, 4, 55, tzinfo=UTC))  # 23:55 on 1 March there
    assert ledger.run().unchecked == (Unchecked(second, "chain_date", spend),)


def test_a_damaged_stored_position_refuses_the_run_t408(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A spend's position set to 0 outside the app would order it first in its block: the run is refused
    with the remedy, never ordered on it."""
    conn, ledger = db
    chain.bought()
    chain.spend()
    conn.execute("UPDATE tx_cache SET position = 0 WHERE txid = ?", (h(2),))
    with pytest.raises(ImportRefused, match="damaged"):
        ledger.run()


def test_only_the_first_blocked_spend_blocks_and_one_it_pushed_is_judged_again_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The wallet's spend blocks on a tie. The other wallet's later spend, dated 50 minutes earlier, would
    have been pushed to the first one's moment past a buy of its own; with the first wallet left out it
    runs at its own block time, so it doesn't block and its wallet is traced."""
    conn, ledger = db
    chain.bought()
    first = chain.spend()
    tie = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 50, D("1.00")), at=AT)
    chain.tx(
        h(5),
        100,
        BOUGHT,
        ((Outpoint(h(99), 1), TxOut(5_000, STRANGER, KEYHASH)),),
        (TxOut(1_000, OTHER_SCRIPT, KEYHASH), TxOut(3_900, STRANGER, KEYHASH)),
    )
    funded = ev.add_event(conn, ev.Event("buy", chain.other, BOUGHT, 1_000, D("10.00")), at=AT)
    tr.add_link(conn, funded, tr.Link(h(5), 0, 1_000), at=AT)
    earlier = SPENT - timedelta(minutes=50)
    chain.tx(
        h(6),
        160,
        earlier,
        ((Outpoint(h(5), 0), TxOut(1_000, OTHER_SCRIPT, KEYHASH)),),
        (TxOut(600, STRANGER, KEYHASH), TxOut(390, OTHER_SCRIPT, KEYHASH)),
    )
    second = ev.add_event(conn, ev.Event("spend", chain.other, earlier, 600, D("30.00"), txid=h(6)), at=AT)
    ev.add_event(conn, ev.Event("buy", chain.other, SPENT - timedelta(minutes=30), 50, D("1.00")), at=AT)
    run = ledger.run()
    assert run.unchecked == (Unchecked(first, "chain_order", tie),)
    (traced,) = wallet_txs(run)
    assert traced.leaving.id == str(second)  # type: ignore[union-attr]
    assert traced.at == earlier


def test_a_date_block_names_the_spend_whose_block_time_set_the_moment_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A sets the moment; B, dated earlier the same day, runs at it; C, dated the day before, is pushed
    onto A's moment, so it names A (overriding B's block time wouldn't clear it), not B."""
    conn, ledger = db
    chain.bought()
    a_time = datetime(2025, 3, 2, 0, 10, tzinfo=UTC)
    chain.tx(
        h(2),
        150,
        a_time,
        ((Outpoint(h(1), 0), TxOut(1_000, WALLET_SCRIPT, KEYHASH)),),
        (TxOut(600, STRANGER, KEYHASH), TxOut(390, WALLET_SCRIPT, KEYHASH)),
    )
    a = ev.add_event(conn, ev.Event("spend", chain.wallet, a_time, 600, D("30.00"), txid=h(2)), at=AT)
    b_time = datetime(2025, 3, 2, 0, 5, tzinfo=UTC)
    chain.tx(
        h(3),
        160,
        b_time,
        ((Outpoint(h(2), 1), TxOut(390, WALLET_SCRIPT, KEYHASH)),),
        (TxOut(100, STRANGER, KEYHASH), TxOut(280, WALLET_SCRIPT, KEYHASH)),
    )
    ev.add_event(conn, ev.Event("spend", chain.wallet, b_time, 100, D("5.00"), txid=h(3)), at=AT)
    c_time = datetime(2025, 3, 1, 23, 55, tzinfo=UTC)
    chain.tx(
        h(4),
        170,
        c_time,
        ((Outpoint(h(3), 1), TxOut(280, WALLET_SCRIPT, KEYHASH)),),
        (TxOut(270, STRANGER, KEYHASH),),
    )
    c = ev.add_event(conn, ev.Event("spend", chain.wallet, c_time, 270, D("9.00"), txid=h(4)), at=AT)
    assert ledger.run().unchecked == (Unchecked(c, "chain_date", a),)


@pytest.mark.parametrize("damage", ["block-time", "height", "position", "two-blocks-one-height"])
def test_cached_places_that_cant_all_be_true_refuse_the_run_t207(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, damage: str
) -> None:
    """Each row decodes alone; together they put one block at two heights or times, two transactions at
    one position, or two blocks at one height: the cache is damaged, so the run is refused (§5.3)."""
    conn, ledger = db
    chain.bought()
    chain.spend()
    when = SPENT + timedelta(hours=1) if damage == "block-time" else SPENT
    chain.tx(
        h(3),
        160 if damage == "two-blocks-one-height" else 150,
        when,
        ((Outpoint(h(2), 1), TxOut(390, WALLET_SCRIPT, KEYHASH)),),
        (TxOut(380, STRANGER, KEYHASH),),
        position=1 if damage == "position" else None,
    )
    ev.add_event(conn, ev.Event("spend", chain.wallet, SPENT, 380, D("20.00"), txid=h(3)), at=AT)
    if damage == "height":
        conn.execute("UPDATE tx_cache SET height = 151 WHERE txid = ?", (h(3),))
    if damage == "two-blocks-one-height":
        conn.execute("UPDATE tx_cache SET height = 150 WHERE txid = ?", (h(3),))
    with pytest.raises(
        ImportRefused, match=r"disagrees with itself about a block \(T-408\): remove the user DB's cache"
    ):
        ledger.run()


def test_spends_in_one_block_at_different_positions_run(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The consistency check's control: the same block, its height and time, two positions."""
    conn, ledger = db
    chain.bought()
    chain.spend()
    chain.tx(
        h(3),
        150,
        SPENT,
        ((Outpoint(h(2), 1), TxOut(390, WALLET_SCRIPT, KEYHASH)),),
        (TxOut(380, STRANGER, KEYHASH),),
    )
    ev.add_event(conn, ev.Event("spend", chain.wallet, SPENT, 380, D("20.00"), txid=h(3)), at=AT)
    run = ledger.run()
    assert run.unchecked == () and len(wallet_txs(run)) == 2


def test_a_cached_spend_with_no_block_time_refuses_the_run_t408(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A confirmed copy always has its block's time: a row without one is damaged, and syncing again
    can't mend a cached row, so the refusal names the cache's remedy."""
    conn, ledger = db
    chain.bought()
    chain.spend()
    data = conn.execute("SELECT data FROM tx_cache WHERE txid = ?", (h(2),)).fetchone()[0]
    conn.execute(
        "UPDATE tx_cache SET data = ? WHERE txid = ?", (data.replace('"time":', '"time":null,"_":', 1), h(2))
    )
    conn.execute("UPDATE tx_cache SET data = json_remove(data, '$._') WHERE txid = ?", (h(2),))
    with pytest.raises(ImportRefused, match=r"no block time \(T-408\): remove the user DB's cache"):
        ledger.run()


def _opening(account: int, at: datetime) -> ev.Event:
    lots = (
        ev.OpeningPart(600, D("4.00"), date(2020, 6, 1)),
        ev.OpeningPart(400, D("6.00"), date(2022, 6, 1), received=date(2023, 1, 1), loss_basis=D("5.00")),
    )
    return ev.Event("opening_allocation_2025", account, at, 1_000, D("10.00"), method="by wallet", lots=lots)


def test_an_opening_allocation_runs_on_2025_01_01_before_every_2025_event_adr0008() -> None:
    attested = datetime(2025, 2, 1, 12, tzinfo=UTC)
    midnight = datetime(2025, 1, 1, tzinfo=NEW_YORK)
    stored = [
        ev.Stored(1, ev.Event("buy", 7, midnight - timedelta(microseconds=1), 1_000, D("10.00"))),
        ev.Stored(2, ev.Event("buy", 7, midnight, 5, D("1.00"))),  # the first 2025 moment
        ev.Stored(3, _opening(7, attested)),
    ]
    first, opening, second = engine_events(stored, {}, NEW_YORK)
    assert (first.id, opening.id, second.id) == ("1", "3", "2")
    assert isinstance(opening, engine.OpeningAllocation)
    assert (opening.account, opening.on, opening.recorded_at, opening.method) == (
        "7",
        date(2025, 1, 1),
        attested,  # when the user attests they made it, judged against the deadline (T-508)
        "by wallet",
    )
    assert opening.lots == (
        engine.OpeningLot(600, D("4.00"), date(2020, 6, 1)),
        engine.OpeningLot(400, D("6.00"), date(2022, 6, 1), False, D("5.00"), date(2023, 1, 1)),
    )


def test_the_ledger_replaces_the_account_s_lots_with_the_allocated_ones(
    db: tuple[sqlite3.Connection, Ledger],
) -> None:
    conn, ledger = db
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    x = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange, automatic=False)
    bought = ev.add_event(
        conn, ev.Event("buy", x, datetime(2024, 1, 2, tzinfo=UTC), 1_000, D("10.00")), at=AT
    )
    opening = ev.add_event(conn, _opening(x, datetime(2025, 1, 5, tzinfo=UTC)), at=AT)
    when = datetime(2025, 3, 1, 12, tzinfo=UTC)
    sale = ev.add_event(conn, ev.Event("sell", x, when, 400, D("30.00")), at=AT)
    ev.identify(conn, sale, (ev.Choice(f"{opening}@2", 400),), when, at=AT)
    result = ledger.run().result
    assert [lot.id for lot in result.replaced] == [str(bought)]
    (row,) = result.allocations
    assert (row.lot, row.sats, row.basis, row.proceeds) == (f"{opening}@2", 400, D("6.00"), D("30.00"))
    assert [lot.id for lot in result.holdings] == [f"{opening}@1"]
    assert (result.blocking, result.opening_late, result.late) == ((), (), ())


def _received_rows(conn: sqlite3.Connection, chain: Chain, *vouts: tuple[int, int]) -> None:
    """The sync's receive rows for tx 1's outputs (`(vout, sats)`) to the wallet, in block 140."""
    rows = [cc.Activity("receive", WALLET_SCRIPT, h(1), n, sats, h(10_140), 140) for n, sats in vouts]
    cc.put_activity(conn, rows, chain.tip)


@pytest.mark.parametrize("whole", [True, False], ids=["unplaced", "partial"])
def test_links_into_a_wallet_a_receipt_leaves_out_until_a_sync_are_judged_538(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, whole: bool
) -> None:
    """Two buys each link part of one of two identical outputs: the rest of each is a receipt, whose
    copy isn't placed or whole yet, so the wallet is left out until a sync (`no_transaction`). Its links
    are judged all the same: they are `identical_outputs` already, so the user sees it before the sync
    as after it, beside the wallet's block (#538)."""
    conn, ledger = db
    _waiting_copy(conn, chain, whole, TxOut(600, WALLET_SCRIPT, KEYHASH), TxOut(600, WALLET_SCRIPT, KEYHASH))
    _received_rows(conn, chain, (0, 600), (1, 600))
    a = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("10.00")), at=AT)
    b = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("10.00")), at=AT)
    tr.add_link(conn, a, tr.Link(h(1), 0, 400), at=AT)
    tr.add_link(conn, b, tr.Link(h(1), 1, 400), at=AT)
    run = ledger.run()
    assert set(run.unchecked) == {
        UncheckedCoin(chain.wallet, h(1), "no_transaction"),
        Unchecked(a, "identical_outputs"),
        Unchecked(b, "identical_outputs"),
    }
    assert str(chain.wallet) not in (run.wallets or {})


@pytest.mark.parametrize("whole", [True, False], ids=["unplaced", "partial"])
def test_a_waiting_link_into_a_wallet_left_out_until_a_sync_adds_no_block_538(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, whole: bool
) -> None:
    """A link that only waits for the sync, into a wallet a receipt leaves out until then: the wallet's
    block says so already, so the link adds none, nor does one to a transaction not cached at all; one
    the copy contradicts already (it names a stranger's output) is added (#538)."""
    conn, ledger = db
    _waiting_copy(conn, chain, whole, TxOut(600, WALLET_SCRIPT, KEYHASH), TxOut(900, STRANGER, KEYHASH))
    _received_rows(conn, chain, (0, 600))
    a = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("10.00")), at=AT)
    tr.add_link(conn, a, tr.Link(h(1), 0, 400), at=AT)
    assert ledger.run().unchecked == (UncheckedCoin(chain.wallet, h(1), "no_transaction"),)
    b = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("10.00")), at=AT)
    c = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("10.00")), at=AT)
    tr.add_link(conn, c, tr.Link(h(5), 0, 400), at=AT)  # a transaction not cached at all: it waits too
    tr.add_link(conn, b, tr.Link(h(1), 1, 400), at=AT)
    assert set(ledger.run().unchecked) == {
        UncheckedCoin(chain.wallet, h(1), "no_transaction"),
        Unchecked(b, "bad_link"),
    }


def test_links_into_a_wallet_left_out_until_the_user_acts_arent_judged_538(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A wallet left out by a spend with no txid, which no sync can settle: its arrivals' links aren't
    judged, as before (#538): the user's remedy is the spend, and a link verdict could still change."""
    conn, ledger = db
    _waiting_copy(conn, chain, False, TxOut(600, WALLET_SCRIPT, KEYHASH), TxOut(600, WALLET_SCRIPT, KEYHASH))
    a = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("10.00")), at=AT)
    b = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("10.00")), at=AT)
    tr.add_link(conn, a, tr.Link(h(1), 0, 400), at=AT)
    tr.add_link(conn, b, tr.Link(h(1), 1, 400), at=AT)
    spend = ev.add_event(
        conn, ev.Event("spend", chain.wallet, SPENT + timedelta(hours=1), 100, D("1.00")), at=AT
    )
    assert ledger.run().unchecked == (Unchecked(spend, "no_txid"),)


def test_links_into_a_wallet_a_spend_leaves_out_until_a_sync_are_judged_but_not_traced_538(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A spend whose transaction the cache doesn't hold yet leaves the wallet out until a sync. Links to
    a placed copy are judged all the same: two on identical outputs are `identical_outputs`, and a
    correct one adds no block; none of them is traced, since the wallet isn't (#538)."""
    conn, ledger = db
    paid = (600, 600, 900)
    chain.tx(
        h(1), 140, SPENT - timedelta(minutes=30), ((Outpoint(h(99), 0), TxOut(5_000, STRANGER, KEYHASH)),),
        tuple(TxOut(sats, WALLET_SCRIPT, KEYHASH) for sats in paid),
    )  # fmt: skip
    a = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 600, D("10.00")), at=AT)
    b = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 600, D("10.00")), at=AT)
    c = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 900, D("10.00")), at=AT)
    for event, vout, sats in ((a, 0, 600), (b, 1, 600), (c, 2, 900)):
        tr.add_link(conn, event, tr.Link(h(1), vout, sats), at=AT)
    later = SPENT + timedelta(hours=1)
    spend = ev.add_event(conn, ev.Event("spend", chain.wallet, later, 100, D("1.00"), txid=h(6)), at=AT)
    run = ledger.run()
    assert set(run.unchecked) == {
        Unchecked(spend, "no_transaction"),
        Unchecked(a, "identical_outputs"),
        Unchecked(b, "identical_outputs"),
    }
    assert str(chain.wallet) not in (run.wallets or {})
    assert run.result.coins == ()  # no coin holds a lot: the wallet is figured by FIFO, provisionally


def _left_out_by_a_spend(conn: sqlite3.Connection, chain: Chain) -> int:
    """A spend from the wallet whose transaction the cache doesn't hold yet: the wallet is left out
    until a sync (`no_transaction`)."""
    later = SPENT + timedelta(hours=1)
    return ev.add_event(conn, ev.Event("spend", chain.wallet, later, 100, D("1.00"), txid=h(6)), at=AT)


def test_links_into_a_wallet_also_left_out_for_another_reason_arent_judged_538(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A wallet left out by a spend the sync hasn't cached: its links to identical outputs are judged.
    Once the scan hasn't reached one of its addresses either (`scan_incomplete`, a coin it received could
    be missing), it isn't left out only until a sync, so they aren't (#538)."""
    conn, ledger = db
    chain.tx(
        h(1), 140, SPENT - timedelta(minutes=30), ((Outpoint(h(99), 0), TxOut(5_000, STRANGER, KEYHASH)),),
        (TxOut(600, WALLET_SCRIPT, KEYHASH), TxOut(600, WALLET_SCRIPT, KEYHASH)),
    )  # fmt: skip
    twins = []
    for vout in (0, 1):
        event = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 600, D("10.00")), at=AT)
        tr.add_link(conn, event, tr.Link(h(1), vout, 600), at=AT)
        twins.append(event)
    spend = _left_out_by_a_spend(conn, chain)
    judged = {Unchecked(i, "identical_outputs") for i in twins}
    assert set(ledger.run().unchecked) == {Unchecked(spend, "no_transaction"), *judged}  # only until a sync
    # an address added since the last scan (`scan_incomplete`): found even for a wallet already left out
    script = "0014" + "33" * 20
    ac.add_addresses(conn, [(script, None)], entity_id=1, tax_account_id=chain.wallet, source="manual")
    unchecked = ledger.run().unchecked
    assert Unchecked(spend, "no_transaction") in unchecked
    assert UncheckedWallet(chain.wallet, "scan_incomplete") in unchecked
    assert not judged & set(unchecked)


@pytest.mark.parametrize("whole", [True, False], ids=["unplaced", "partial"])
def test_links_into_a_wallet_left_out_until_a_sync_that_overfill_an_output_538(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, whole: bool
) -> None:
    """Two buys' 400-sat links on one 600-sat output, in a wallet a spend leaves out until a sync: the
    one after over-fills it and is `bad_link`, naming the one before, which adds no block (#538)."""
    conn, ledger = db
    _waiting_copy(conn, chain, whole, TxOut(600, WALLET_SCRIPT, KEYHASH))
    a = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("10.00")), at=AT)
    b = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("10.00")), at=AT)
    tr.add_link(conn, a, tr.Link(h(1), 0, 400), at=AT)
    tr.add_link(conn, b, tr.Link(h(1), 0, 400), at=AT)
    spend = _left_out_by_a_spend(conn, chain)
    assert set(ledger.run().unchecked) == {Unchecked(spend, "no_transaction"), Unchecked(b, "bad_link", a)}


@pytest.mark.parametrize("whole", [True, False], ids=["unplaced", "partial"])
def test_a_move_into_another_wallet_doesnt_stop_an_overfill_check_545(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, whole: bool
) -> None:
    """One transaction pays two of the user's wallets. A withdrawal into the other wallet links its
    output there, and two buys over-fill the wallet's output: a link names only its own wallet's
    outputs, so the withdrawal can't free room on the wallet's, and the buy after is `bad_link` already,
    as the engine judges it once the copy is placed. The withdrawal's own link waits (#545)."""
    conn, ledger = db
    _waiting_copy(conn, chain, whole, TxOut(900, OTHER_SCRIPT, KEYHASH), TxOut(600, WALLET_SCRIPT, KEYHASH))
    x = ac.add_tax_account(
        conn, "Exchange", "custodial", entity_id=ac.add_entity(conn, "An exchange", "exchange")
    )
    ev.add_event(conn, ev.Event("buy", x, BOUGHT, 900, D("9.00")), at=AT)
    out = ev.add_event(conn, ev.Event("withdrawal", x, SPENT, 900, to=chain.other), at=AT)
    tr.add_link(conn, out, tr.Link(h(1), 0, 900), at=AT)
    a = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("10.00")), at=AT)
    b = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 400, D("10.00")), at=AT)
    tr.add_link(conn, a, tr.Link(h(1), 1, 400), at=AT)
    tr.add_link(conn, b, tr.Link(h(1), 1, 400), at=AT)
    assert ledger.run().unchecked == (
        Unchecked(out, "no_transaction"),
        Unchecked(a, "no_transaction"),
        Unchecked(b, "bad_link", a),
    )


def test_an_unconfirmed_spend_that_leaves_no_wallet_out_doesnt_stop_judging_its_links_538(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A traced spend below the confirmation threshold blocks (`unconfirmed`) but leaves its wallet
    traced, so it isn't a reason the wallet is left out: when a receipt then leaves the wallet out until
    a sync, its links to identical outputs are judged (#538)."""
    conn, ledger = db
    chain.bought()
    spend = chain.spend(height=Chain.TIP_HEIGHT)  # one confirmation
    twins = (TxOut(600, WALLET_SCRIPT, KEYHASH), TxOut(600, WALLET_SCRIPT, KEYHASH))
    when = int((SPENT + timedelta(hours=1)).timestamp())
    partial = Tx(h(3), h(10_160), Chain.TIP_HEIGHT - 160 + 1, when, (TxIn(Outpoint(h(97), 0), 0),), twins)
    cc.put_tx(conn, partial, 160, chain.tip)
    rows = [cc.Activity("receive", WALLET_SCRIPT, h(3), n, 600, h(10_160), 160) for n in (0, 1)]
    cc.put_activity(conn, rows, chain.tip)
    later = SPENT + timedelta(hours=2)
    judged = set()
    for vout in (0, 1):
        event = ev.add_event(conn, ev.Event("buy", chain.wallet, later, 400, D("10.00")), at=AT)
        tr.add_link(conn, event, tr.Link(h(3), vout, 400), at=AT)
        judged.add(Unchecked(event, "identical_outputs"))
    assert set(ledger.run().unchecked) == {
        Unchecked(spend, "unconfirmed"),
        UncheckedCoin(chain.wallet, h(3), "no_transaction"),
        *judged,
    }


def _identical_twins(conn: sqlite3.Connection, chain: Chain, txid: str = h(1)) -> set[Unchecked]:
    """Two buys, each linking all of one of two identical 600-sat outputs of `txid`'s placed copy, which
    also pays a stranger 100 sats: the blocks they get once judged."""
    paid = (
        TxOut(600, WALLET_SCRIPT, KEYHASH),
        TxOut(600, WALLET_SCRIPT, KEYHASH),
        TxOut(100, STRANGER, KEYHASH),
    )
    funding = ((Outpoint(h(99), 0), TxOut(5_000, STRANGER, KEYHASH)),)
    chain.tx(txid, 140, SPENT - timedelta(minutes=30), funding, paid)
    judged = set()
    for vout in (0, 1):
        event = ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, 600, D("10.00")), at=AT)
        tr.add_link(conn, event, tr.Link(txid, vout, 600), at=AT)
        judged.add(Unchecked(event, "identical_outputs"))
    return judged


def test_a_self_transfer_into_an_untraced_wallet_isnt_a_reason_its_source_is_left_out_545(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A self-transfer into a `specific` wallet blocks (`other_method`) but leaves its source traced. Its
    transaction, and a spend's, aren't cached yet, so the source is left out only until a sync
    (`no_transaction`): `other_method` isn't among the reasons, so its links are judged (#545)."""
    conn, ledger = db
    judged = _identical_twins(conn, chain)
    conn.execute("UPDATE tax_account SET standing_method = 'specific' WHERE id = ?", (chain.other,))
    later = SPENT + timedelta(hours=1)
    move = ev.add_event(
        conn,
        ev.Event("self_transfer", chain.wallet, later, 610, to=chain.other, fee_sats=10, txid=h(5)),
        at=AT,
    )
    spend = _left_out_by_a_spend(conn, chain)
    assert set(ledger.run().unchecked) == {
        Unchecked(move, "other_method"),
        Unchecked(move, "no_transaction"),
        Unchecked(spend, "no_transaction"),
        *judged,
    }


@pytest.mark.parametrize("case", ["named_coinbase", "bip30_uncached", "unnamed_coinbase"])
def test_a_spend_no_sync_can_settle_isnt_left_out_until_a_sync_545(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, case: str
) -> None:
    """A spend in a coinbase: a coinbase's copy is never whole, so no sync settles it, and the wallet's
    links aren't judged (#545). A spend event naming a cached coinbase, or one of BIP30's duplicate
    txids (each a coinbase's) before any copy is cached, or a spend no event records whose transaction
    the cache holds as a coinbase."""
    conn, ledger = db
    judged = _identical_twins(conn, chain)
    txid = sorted(BIP30_OVERWRITTEN)[0] if case == "bip30_uncached" else h(8)
    if case != "bip30_uncached":
        mined(conn, chain, 50, SPENT - timedelta(days=30), txid=txid)
    later = SPENT + timedelta(hours=1)
    if case == "unnamed_coinbase":
        row = cc.Activity("spend", WALLET_SCRIPT, txid, 0, 1_000, h(10_050), 50, Outpoint(h(97), 0))
        cc.put_activity(conn, [row], chain.tip)
        named: Unchecked | UncheckedCoin = UncheckedCoin(chain.wallet, txid, "no_transaction", spends=True)
    else:
        spend = ev.add_event(conn, ev.Event("spend", chain.wallet, later, 100, D("1.00"), txid=txid), at=AT)
        named = Unchecked(spend, "no_transaction")
    unchecked = ledger.run().unchecked
    assert named in unchecked  # what leaves the wallet out
    assert not judged & set(unchecked)


def test_links_to_a_left_out_wallets_own_spend_arent_judged_545(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A wallet left out until a sync also records a spend whose copy is placed: links to that spend's
    outputs aren't judged, since once the wallet is traced they are `bad_link` (its outputs hold its
    lots, ADR 0041 §2.6), whatever they show now (#545)."""
    conn, ledger = db
    judged = _identical_twins(conn, chain, h(2))
    ev.add_event(conn, ev.Event("spend", chain.wallet, SPENT, 100, D("1.00"), txid=h(2)), at=AT)
    spend = _left_out_by_a_spend(conn, chain)
    unchecked = ledger.run().unchecked
    assert Unchecked(spend, "no_transaction") in unchecked
    assert not judged & set(unchecked)


@pytest.mark.parametrize("reason", ["fee_mismatch", "shared_transaction", "unpaid_output"])
def test_a_wallet_left_out_for_a_spend_and_a_reason_the_user_fixes_isnt_judged_545(
    db: tuple[sqlite3.Connection, Ledger],
    chain: Chain,
    reason: Literal["fee_mismatch", "shared_transaction", "unpaid_output"],
) -> None:
    """A wallet left out by a spend the sync hasn't cached and by a leaving event the user must fix: a
    deposit whose fee isn't its transaction's, a spend whose txid an exchange's sale names too, or a
    spend whose transaction pays only the wallet. It isn't left out only until a sync, so its links
    aren't judged (#545)."""
    conn, ledger = db
    judged = _identical_twins(conn, chain)
    x = ac.add_tax_account(
        conn, "Exchange", "custodial", entity_id=ac.add_entity(conn, "An exchange", "exchange")
    )
    spent = (Outpoint(h(98), 0), TxOut(1_000, WALLET_SCRIPT, KEYHASH))
    paid = WALLET_SCRIPT if reason == "unpaid_output" else STRANGER
    chain.tx(h(4), 150, SPENT, (spent,), (TxOut(990, paid, KEYHASH),))  # a 10-sat fee
    later = SPENT + timedelta(hours=1)
    if reason == "fee_mismatch":
        event = ev.Event("deposit", chain.wallet, later, 1_000, to=x, fee_sats=99, txid=h(4))
    else:
        event = ev.Event("spend", chain.wallet, later, 990, D("9.90"), txid=h(4))
    fix = ev.add_event(conn, event, at=AT)
    if reason == "shared_transaction":
        ev.add_event(conn, ev.Event("buy", x, BOUGHT, 990, D("9.90")), at=AT)
        ev.add_event(conn, ev.Event("sell", x, later, 990, D("9.90"), txid=h(4)), at=AT)
    spend = _left_out_by_a_spend(conn, chain)
    unchecked = ledger.run().unchecked
    assert {Unchecked(fix, reason), Unchecked(spend, "no_transaction")} <= set(unchecked)
    assert not judged & set(unchecked)


@pytest.mark.parametrize("named_by", ["spend", "receipt", "unnamed"])
def test_a_transaction_cached_twice_isnt_left_out_until_a_sync_545(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, named_by: str
) -> None:
    """A spend's or an unlinked receipt's txid the cache holds in two blocks (a BIP30 duplicate, or
    damage): no sync picks one, so the wallet isn't left out only until a sync, and its links to
    identical outputs aren't judged (#545)."""
    conn, ledger = db
    judged = _identical_twins(conn, chain)
    spent = ((Outpoint(h(97), 0), TxOut(2_000, STRANGER, KEYHASH)),)
    later = SPENT + timedelta(hours=1)
    for height in (150, 151):
        chain.tx(h(8), height, later, spent, (TxOut(1_900, WALLET_SCRIPT, KEYHASH),))
    spend = 0
    if named_by == "spend":
        spend = ev.add_event(conn, ev.Event("spend", chain.wallet, later, 100, D("1.00"), txid=h(8)), at=AT)
    elif named_by == "receipt":
        row = cc.Activity("receive", WALLET_SCRIPT, h(8), 0, 1_900, h(10_150), 150)
        cc.put_activity(conn, [row], chain.tip)
    else:  # a spend of the wallet's coin no event records
        row = cc.Activity("spend", WALLET_SCRIPT, h(8), 0, 2_000, h(10_150), 150, Outpoint(h(97), 0))
        cc.put_activity(conn, [row], chain.tip)
    unchecked = ledger.run().unchecked
    named = (
        Unchecked(spend, "no_transaction")
        if named_by == "spend"
        else UncheckedCoin(chain.wallet, h(8), "no_transaction", spends=named_by == "unnamed")
    )
    assert named in unchecked  # what leaves the wallet out
    assert not judged & set(unchecked)


@pytest.mark.parametrize("sats", [(700,), (400, 400)], ids=["over_value", "overfill"])
def test_links_on_a_placed_copy_into_a_wallet_left_out_until_a_sync_are_judged_545(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, sats: tuple[int, ...]
) -> None:
    """A wallet a spend leaves out until a sync: its buys' links on a placed, whole copy never reach the
    engine, so they are judged ahead of it, as on a waiting copy: one over its 600-sat output's value, or
    the one after that over-fills it, is `bad_link` (#545)."""
    conn, ledger = db
    funding = ((Outpoint(h(99), 0), TxOut(5_000, STRANGER, KEYHASH)),)
    chain.tx(h(1), 140, SPENT - timedelta(minutes=30), funding, (TxOut(600, WALLET_SCRIPT, KEYHASH),))
    buys = []
    for n in sats:
        buys.append(ev.add_event(conn, ev.Event("buy", chain.wallet, SPENT, n, D("10.00")), at=AT))
        tr.add_link(conn, buys[-1], tr.Link(h(1), 0, n), at=AT)
    spend = _left_out_by_a_spend(conn, chain)
    wrong = Unchecked(buys[0], "bad_link") if len(buys) == 1 else Unchecked(buys[1], "bad_link", buys[0])
    assert set(ledger.run().unchecked) == {Unchecked(spend, "no_transaction"), wrong}


def test_a_link_to_another_wallets_traced_spend_is_judged_545(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A traced wallet's self-transfer pays an output of another wallet a spend leaves out until a sync:
    that output holds the traced transaction's lots (ADR 0041 §2.6), so a buy linking it is `bad_link`
    already."""
    conn, ledger = db
    chain.bought()
    _paying(chain, TxOut(600, OTHER_SCRIPT, KEYHASH), TxOut(390, WALLET_SCRIPT, KEYHASH))
    move = ev.Event("self_transfer", chain.wallet, SPENT, 610, to=chain.other, fee_sats=10, txid=h(2))
    ev.add_event(conn, move, at=AT)
    later = SPENT + timedelta(hours=1)
    buy = ev.add_event(conn, ev.Event("buy", chain.other, later, 600, D("10.00")), at=AT)
    tr.add_link(conn, buy, tr.Link(h(2), 0, 600), at=AT)
    spend = ev.add_event(conn, ev.Event("spend", chain.other, later, 100, D("1.00"), txid=h(6)), at=AT)
    assert set(ledger.run().unchecked) == {Unchecked(spend, "no_transaction"), Unchecked(buy, "bad_link")}


def test_a_withdrawals_link_over_a_placed_outputs_value_into_a_wallet_left_out_until_a_sync_545(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A withdrawal's link claims 700 sats of a placed 600-sat output, into a wallet a spend leaves out
    until a sync: what a withdrawal holds isn't known before the run, so the over-fill check leaves its
    transaction alone, but a link over its output's value is `bad_link` whatever it holds (#545)."""
    conn, ledger = db
    funding = ((Outpoint(h(99), 0), TxOut(5_000, STRANGER, KEYHASH)),)
    chain.tx(h(1), 140, SPENT - timedelta(minutes=30), funding, (TxOut(600, WALLET_SCRIPT, KEYHASH),))
    x = ac.add_tax_account(
        conn, "Exchange", "custodial", entity_id=ac.add_entity(conn, "An exchange", "exchange")
    )
    ev.add_event(conn, ev.Event("buy", x, BOUGHT, 700, D("7.00")), at=AT)
    out = ev.add_event(conn, ev.Event("withdrawal", x, SPENT, 700, to=chain.wallet), at=AT)
    tr.add_link(conn, out, tr.Link(h(1), 0, 700), at=AT)
    spend = _left_out_by_a_spend(conn, chain)
    assert set(ledger.run().unchecked) == {Unchecked(spend, "no_transaction"), Unchecked(out, "bad_link")}
