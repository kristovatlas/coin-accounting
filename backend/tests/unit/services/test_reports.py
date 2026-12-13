"""The reports over the ledger's run (PLAN §8, M7; ADR 0011, ADR 0044; T-503, T-507): the sale facts each
disposal's account gives, the stale warnings, refusals, and the envelope (app version, settings, input
hash, unsupported list). Synthetic data only."""

from __future__ import annotations

import dataclasses
import functools
import logging
import re
import sqlite3
import tomllib
import types
import typing
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from coinacct.domain.version import APP_VERSION
from coinacct.services import reports as service
from coinacct.services.imports import ImportRefused
from coinacct.services.ledger import Ledger, Run, Unchecked, UncheckedCoin, UncheckedWallet, run_upto
from coinacct.services.reports import Holdings, Reports, Sale, Stale, sales
from coinacct.storage import accounts as ac
from coinacct.storage import events as ev
from coinacct.storage import tracing
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader
from coinacct.storage.settings import set_time_zone
from coinacct.tax import engine
from coinacct.tax import reports as builders
from coinacct.tax.rules import RULESET
from coinacct.tax.tracing import Output
from tests.paths import repo_root

AT = "2026-10-14T12:00:00+00:00"
D = Decimal


@pytest.fixture
def db(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Ledger]]:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    conn = open_db(data)
    record_chain(conn, "regtest")
    yield conn, Ledger(functools.partial(open_reader, data))
    conn.close()


def _sale(conn: sqlite3.Connection, account: int, year: int, kind: ev.EventKind = "sell") -> int:
    ev.add_event(conn, ev.Event("buy", account, datetime(year, 1, 2, tzinfo=UTC), 1_000, D("10.00")), at=AT)
    return ev.add_event(
        conn, ev.Event(kind, account, datetime(year, 6, 1, tzinfo=UTC), 1_000, D("20.00")), at=AT
    )


@pytest.mark.parametrize(
    ("kind", "issues_1099da", "disposal", "year", "expected"),
    [
        ("self_custody", False, "sell", 2025, Sale("onchain", reported=False)),  # I/L
        ("self_custody", False, "spend", 2024, Sale("onchain", reported=False)),  # C/F
        # ADR 0011: an exchange sale is H/K by default from 2025, whatever the flag says
        ("custodial", True, "sell", 2025, Sale("exchange", reported=True)),
        ("custodial", False, "sell", 2025, Sale("exchange", reported=True)),
        ("custodial", True, "sell", 2024, Sale("exchange", reported=False)),  # no 1099-DA before 2025: C/F
        # ADR 0043: a spend sent straight from an exchange is on-chain: I/L unless a 1099-DA reports it
        ("custodial", True, "spend", 2025, Sale("onchain", reported=True)),  # H/K
        ("custodial", False, "spend", 2025, Sale("onchain", reported=False)),  # I/L
        ("custodial", True, "spend", 2024, Sale("onchain", reported=False)),  # C/F
    ],
)
def test_a_disposals_sale_facts_come_from_its_account_t510(  # noqa: PLR0913, PLR0917 - the parametrized facts
    db: tuple[sqlite3.Connection, Ledger],
    kind: ac.AccountKind,
    issues_1099da: bool,
    disposal: ev.EventKind,
    year: int,
    expected: Sale,
) -> None:
    conn, ledger = db
    entity = ac.add_entity(conn, "Some exchange", "exchange") if kind == "custodial" else None
    account = ac.add_tax_account(conn, "Account", kind, entity_id=entity, issues_1099da=issues_1099da)
    sale = _sale(conn, account, year, disposal)
    run = ledger.run()
    assert sales(run, year) == {str(sale): expected}
    assert sales(run, year + 1) == {}  # only the tax year's disposals


def test_the_stale_warning_names_the_method_used_t508() -> None:
    assert Stale(4, standing_order=False).warning.endswith(": FIFO was used instead")
    assert Stale(4, standing_order=True).warning.endswith(
        ": the account's FIFO standing order was used instead"
    )
    assert Stale(4, standing_order=True).method == "fifo"


@pytest.mark.parametrize("year", [2012, 2027, True, "2025"])
def test_a_year_without_a_rule_set_is_refused(db: tuple[sqlite3.Connection, Ledger], year: object) -> None:
    reports = Reports(db[1])
    for build in (reports.form_8949, reports.income, reports.summary):
        with pytest.raises(ImportRefused, match=r"^a tax year is a whole number from 2013 to 2026$"):
            build(year)  # type: ignore[arg-type]


def test_holdings_are_as_of_a_date(db: tuple[sqlite3.Connection, Ledger]) -> None:
    with pytest.raises(ImportRefused, match=r"^holdings are as of a date$"):
        Reports(db[1]).holdings(datetime(2025, 1, 1, tzinfo=UTC))  # a datetime is a date, but not a tax date


@pytest.mark.parametrize(
    ("zone", "today", "long_term"),
    [("UTC", date(2025, 1, 2), False), ("Pacific/Kiritimati", date(2025, 1, 3), True)],
)
def test_holdings_today_take_the_date_in_the_tax_time_zone(
    db: tuple[sqlite3.Connection, Ledger], zone: str, today: date, long_term: bool
) -> None:
    """The sell planner's "today" is the clock's date in the zone tax dates are taken in, not UTC's or
    the browser's: at 20:00 UTC it is already the next day at UTC+14, a year and a day after the buy
    (dated 2024-01-02 in both zones), so long-term there and only exactly a year in UTC (PLAN §7)."""
    conn, ledger = db
    entity = ac.add_entity(conn, "Some exchange", "exchange")
    exchange = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=entity)
    bought = datetime(2024, 1, 2, 1, tzinfo=UTC)
    ev.add_event(conn, ev.Event("buy", exchange, bought, 1_000, D("10.00")), at=AT)
    set_time_zone(conn, zone)
    clock = datetime(2025, 1, 2, 20, tzinfo=UTC)
    out = Reports(ledger, now=lambda: clock).holdings_today()
    assert isinstance(out.report, Holdings), out.report
    assert out.report.as_of == today
    assert [(r.acquired, r.long_term) for r in out.report.rows] == [(date(2024, 1, 2), long_term)]


def test_a_builders_refusal_names_only_the_event_t403(
    db: tuple[sqlite3.Connection, Ledger], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> object:
        raise engine.EngineError("disposal '5': lot 'Cold wallet secret label' can't be used")

    monkeypatch.setattr(builders, "form_8949", refuse)
    with pytest.raises(ImportRefused) as e:
        Reports(db[1]).form_8949(2025)
    assert str(e.value) == "the lot engine can't use event 5 as stored: check it, its accounts and its lots"


def test_the_prefix_run_takes_the_same_methods_and_a_refusal_is_fixed_t403(
    db: tuple[sqlite3.Connection, Ledger], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody", standing_method="fifo")
    sale = _sale(conn, wallet, 2025)
    run = ledger.run()
    upto = run_upto(run, date(2025, 5, 31))
    assert [e.id for e in upto.events] == [e.id for e in run.inputs if e.id != str(sale)]
    assert run_upto(run, date(2025, 6, 1)).allocations == run.result.allocations

    def refuse(*args: object, **kwargs: object) -> engine.Result:
        raise engine.EngineError("lot 'secret' can't be used")

    monkeypatch.setattr(engine, "run", refuse)
    with pytest.raises(ImportRefused, match=r"^the lot engine can't use the stored events"):
        run_upto(run, date(2025, 5, 31))


def test_a_reorged_events_block_is_listed_with_the_engines(db: tuple[sqlite3.Connection, Ledger]) -> None:
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody")
    tracing.set_tracking_start(conn, wallet, datetime(2020, 1, 1, tzinfo=UTC), at=AT)  # else it blocks
    txid = "ef" * 32
    bought = ev.add_event(
        conn, ev.Event("buy", wallet, datetime(2025, 1, 2, tzinfo=UTC), 1_000, D("10.00"), txid=txid), at=AT
    )
    conn.execute("INSERT INTO review_queue (txid) VALUES (?)", (txid,))
    assert ledger.run().reorged == (bought,)
    out = Reports(ledger).summary(2025)
    assert out.report == service.Blocked((service.Reorged(bought),))
    assert (out.stale, out.automatic) == ((), ())
    # a queued txid no event names (a received coin's, or a link's) blocks too (ADR 0041 §5)
    conn.execute("INSERT INTO review_queue (txid) VALUES (?)", ("ab" * 32,))  # no wallet's: no block
    conn.execute("INSERT INTO review_queue (txid, wallet) VALUES (?, 1)", ("cd" * 32,))
    again = Reports(ledger).summary(2025)
    assert again.report == service.Blocked((service.Reorged(bought), service.ReorgedTx("cd" * 32)))


# --- the report envelope (PLAN §8; T-503, T-507) ---------------------------------------------------------

NOON = datetime(2025, 6, 1, 12, tzinfo=UTC)
CHOSEN_AT = datetime(2025, 6, 2, 9, tzinfo=UTC)
WALLET = ac.TaxAccount(1, "Wallet", "self_custody", None, "fifo", False, False)
EXCHANGE = ac.TaxAccount(2, "Exchange", "custodial", 7, None, True, True)


def _inputs() -> list[engine.Event]:
    """A buy in the wallet, a sale there of an identified part of it, and a withdrawal from the exchange
    with the basis the user gave its sats."""
    return [
        engine.Acquisition("1", "1", date(2025, 1, 2), "buy", 1_000, D("10.00")),
        engine.Disposal(
            "2", "1", date(2025, 6, 1), NOON, "sell", 500, D("20.00"), (engine.Pick("1", 500),), CHOSEN_AT
        ),
        engine.Transfer(
            "3",
            "2",
            "1",
            date(2025, 7, 1),
            NOON.replace(month=7),
            "withdrawal",
            300,
            10,
            None,
            None,
            D("3.00"),
            date(2023, 1, 1),
        ),
    ]


def _run(**changes: object) -> Run:
    inputs = changes.pop("inputs", _inputs())
    run = Run(
        inputs,  # type: ignore[arg-type]
        engine.run(_inputs(), {"1": "fifo"}),  # the hash never reads the result
        (),
        (),
        tax_accounts=(WALLET, EXCHANGE),
        chosen={2: ((ev.Choice("1", 500),), CHOSEN_AT)},
        txids={1: "ab" * 32},
        time_zone="America/New_York",
    )
    return dataclasses.replace(run, **changes)  # type: ignore[arg-type]


def _wallet_tx(**changes: object) -> engine.WalletTx:
    """A coin-traced wallet's spend: a synthetic coin of account 1 out to someone else's script."""
    tx = engine.WalletTx(
        "4",
        "1",
        date(2025, 8, 1),
        NOON.replace(month=8),
        "ef" * 32,
        (engine.Spent("cd" * 32 + ":0", 1_000, "1"),),
        (Output(0, 990, bytes.fromhex("0014" + "33" * 20), event="5"),),
        engine.Disposal("5", "1", date(2025, 8, 1), NOON.replace(month=8), "spend", 990, D("9.90")),
    )
    return dataclasses.replace(tx, **changes)  # type: ignore[arg-type]


def _event(i: int, **changes: object) -> list[engine.Event]:
    inputs = _inputs()
    inputs[i] = dataclasses.replace(inputs[i], **changes)  # type: ignore[arg-type]
    return inputs


# Pinned: the same input gives this digest in every process, on every machine. A change to what the hash
# covers or how it is serialized changes it: bump `_HASH_FORMAT` and pin the new digest.
PINNED = "c0f8c6f9263317c542ca8ef039305cc67f3f7ee275f86e3752444a8e32e5179b"


def test_the_input_hash_is_stable_across_runs_t503() -> None:
    assert service.input_hash(_run()) == service.input_hash(_run()) == PINNED
    # the order a mapping was built in doesn't matter: the hash sorts it
    chosen = {3: ((ev.Choice("1", 1),), CHOSEN_AT), 2: ((ev.Choice("1", 500),), CHOSEN_AT)}
    txids = {3: "cd" * 32, 1: "ab" * 32}
    assert service.input_hash(_run(chosen=chosen, txids=txids)) == service.input_hash(
        _run(chosen=dict(sorted(chosen.items())), txids=dict(sorted(txids.items())))
    )
    # a moment is taken in UTC, whatever offset it was given in
    eastern = NOON.astimezone(ZoneInfo("America/New_York"))
    assert service.input_hash(_run(inputs=_event(1, at=eastern))) == service.input_hash(_run())


@pytest.mark.parametrize(
    "changed",
    [
        # the engine's input: each field of each kind of event, and the events' order
        pytest.param({"inputs": _event(0, sats=1_001)}, id="sats"),
        pytest.param({"inputs": _event(0, basis=D("10.01"))}, id="basis"),
        pytest.param({"inputs": _event(0, basis=None)}, id="unknown-basis"),
        pytest.param({"inputs": _event(0, kind="income")}, id="acquisition-kind"),
        pytest.param({"inputs": _event(0, on=date(2025, 1, 3))}, id="tax-date"),
        pytest.param({"inputs": _event(0, account="2")}, id="account"),
        pytest.param({"inputs": _event(1, proceeds=D("20.01"))}, id="proceeds"),
        pytest.param({"inputs": _event(1, at=NOON.replace(minute=1))}, id="moment"),
        pytest.param({"inputs": _event(1, kind="spend")}, id="disposal-kind"),
        pytest.param({"inputs": _event(1, picks=(engine.Pick("1", 499),))}, id="picks"),
        pytest.param({"inputs": _event(1, picks=None, identified_at=None)}, id="standing-method"),
        pytest.param({"inputs": _event(1, identified_at=CHOSEN_AT.replace(hour=10))}, id="identified-at"),
        pytest.param(
            {"inputs": _event(1, raw_at=NOON.replace(minute=0, second=1) - timedelta(hours=1))},
            id="recorded-time",
        ),
        pytest.param({"inputs": _event(2, fee_sats=11)}, id="fee"),
        pytest.param({"inputs": _event(2, to="3")}, id="destination"),
        pytest.param({"inputs": _event(2, missing_basis=D("3.01"))}, id="missing-basis"),
        pytest.param({"inputs": _event(2, missing_acquired=date(2023, 1, 2))}, id="missing-acquired"),
        pytest.param({"inputs": _event(0, id="9")}, id="event-id"),
        pytest.param({"inputs": _inputs()[:2]}, id="event-removed"),
        pytest.param({"inputs": [_inputs()[i] for i in (0, 2, 1)]}, id="order"),
        # the tax-affecting settings, and so the standing methods
        pytest.param({"time_zone": "UTC"}, id="time-zone"),
        pytest.param({"confirmations": 1}, id="confirmations"),
        pytest.param(
            {"tax_accounts": (dataclasses.replace(WALLET, standing_method=None), EXCHANGE)},
            id="order-of-lots",
        ),
        pytest.param(
            {"tax_accounts": (dataclasses.replace(WALLET, automatic=True), EXCHANGE)}, id="automatic"
        ),
        pytest.param(
            {"tax_accounts": (WALLET, dataclasses.replace(EXCHANGE, issues_1099da=False))}, id="1099-da"
        ),
        pytest.param(
            {"tax_accounts": (WALLET, dataclasses.replace(EXCHANGE, kind="self_custody"))}, id="kind"
        ),
        pytest.param({"tax_accounts": (WALLET,)}, id="account-removed"),
        # the stored choices (a stale one's too), the txids and the review queue
        pytest.param({"chosen": {2: ((ev.Choice("1", 400),), CHOSEN_AT)}}, id="stored-choice"),
        pytest.param({"chosen": {2: ((ev.Choice("1", 500),), NOON)}}, id="stored-choice-time"),
        pytest.param({"chosen": {}}, id="no-stored-choice"),
        pytest.param({"txids": {1: "ac" * 32}}, id="txid"),
        pytest.param({"txids": {1: "ab" * 32, 2: "cd" * 32}}, id="txid-added"),
        pytest.param({"reorged": (1,)}, id="reorged"),
        pytest.param({"reorged_txids": ("cd" * 32,)}, id="reorged-txid"),
        # what the ledger's own chain checks block: the same engine input, blocked or not (T-207)
        pytest.param({"unchecked": (Unchecked(2, "unconfirmed"),)}, id="unconfirmed"),
        pytest.param({"unchecked": (Unchecked(2, "bad_link"),)}, id="bad-link"),
        # coin tracing's input (ADR 0041): a wallet transaction's chain data, and tracking starts
        pytest.param({"inputs": [*_inputs(), _wallet_tx()]}, id="wallet-tx"),
        pytest.param({"wallets": {"1": engine.Wallet(NOON)}}, id="tracking-start"),
        pytest.param({"wallets": {"1": engine.Wallet(None)}}, id="tracking-start-unset"),
    ],
)
def test_the_input_hash_changes_when_any_input_changes_t503(changed: dict[str, object]) -> None:
    assert service.input_hash(_run(**changed)) != service.input_hash(_run())


@pytest.mark.parametrize(
    "other",
    [
        UncheckedCoin(3, "cd" * 32, "no_transaction"),
        UncheckedCoin(2, "ce" * 32, "no_transaction"),
        UncheckedCoin(2, "cd" * 32, "identical_outputs"),
        UncheckedCoin(2, "cd" * 32, "chain_order", 5),
        UncheckedCoin(2, "cd" * 32, "no_transaction", other_txid="ef" * 32),
        UncheckedCoin(2, "cd" * 32, "no_transaction", spends=True),  # an unnamed spend's, not a receipt's
    ],
    ids=["account", "txid", "reason", "other", "other-txid", "spends"],
)
def test_the_input_hash_covers_a_received_coins_block_adr0041(other: UncheckedCoin) -> None:
    def hashed(u: UncheckedCoin) -> str:
        return service.input_hash(_run(unchecked=(u,)))

    assert hashed(other) != hashed(UncheckedCoin(2, "cd" * 32, "no_transaction"))


def test_the_input_hash_covers_an_unchecked_wallet_adr0041() -> None:
    """Which traced wallets the mempool pass couldn't check, or the chain sync hasn't scanned, is part of
    the input (T-503), in any order."""

    def hashed(*u: UncheckedWallet) -> str:
        return service.input_hash(_run(unchecked=u))

    one, two = UncheckedWallet(2), UncheckedWallet(3)
    assert len({hashed(), hashed(one), hashed(two), hashed(one, two)}) == 4
    assert hashed(one, two) == hashed(two, one)
    # and why: a wallet's unscanned script (ADR 0048, format 10) isn't its unchecked mempool, and a run
    # holding both reasons for one account is a third input (#518)
    scan = UncheckedWallet(2, "scan_incomplete")
    assert len({hashed(one), hashed(scan), hashed(one, scan)}) == 3
    assert hashed(one, scan) == hashed(scan, one)


def test_the_input_hash_sorts_blocks_that_differ_only_in_a_missing_other_event() -> None:
    """None and a number are never compared, which would raise past the hash's fixed refusal (T-403)."""
    blocks = (Unchecked(2, "chain_date", 3), Unchecked(2, "chain_date"))
    coins = (UncheckedCoin(2, "cd" * 32, "chain_date", 3), UncheckedCoin(2, "cd" * 32, "chain_date"))
    assert service.input_hash(_run(unchecked=blocks + coins)) == service.input_hash(
        _run(unchecked=tuple(reversed(blocks + coins)))
    )


def test_the_input_hash_covers_the_other_event_a_chain_order_block_names_adr0046() -> None:
    def hashed(other: int) -> str:
        return service.input_hash(_run(unchecked=(Unchecked(2, "chain_order", other),)))

    assert hashed(3) != hashed(4)


@pytest.mark.parametrize(
    "changed",
    [
        pytest.param({"txid": "ee" * 32}, id="txid"),
        pytest.param({"inputs": (engine.Spent("cd" * 32 + ":1", 1_000, "1"),)}, id="input-outpoint"),
        pytest.param({"inputs": (engine.Spent("cd" * 32 + ":0", 1_000, None),)}, id="input-owner"),
        pytest.param(
            {"outputs": (Output(0, 990, bytes.fromhex("0014" + "44" * 20), event="5"),)}, id="output-script"
        ),
        pytest.param({"outputs": (Output(0, 990, bytes.fromhex("0014" + "33" * 20)),)}, id="output-event"),
        pytest.param({"place": engine.ChainPlace(100, 2, NOON.replace(month=8))}, id="place"),
        pytest.param(
            {"place": engine.ChainPlace(100, 1, NOON.replace(month=8), NOON.replace(month=8, hour=11))},
            id="place-override",
        ),
    ],
)
def test_the_input_hash_covers_a_wallet_transactions_chain_data_adr0041(changed: dict[str, object]) -> None:
    base = service.input_hash(_run(inputs=[*_inputs(), _wallet_tx()]))
    assert service.input_hash(_run(inputs=[*_inputs(), _wallet_tx(**changed)])) != base


def test_the_input_hash_covers_each_wallets_tracking_start_adr0041() -> None:
    """The coins received before a wallet's tracking start draw from its pool; after it, they block."""
    hashes = {
        service.input_hash(_run(wallets=wallets))
        for wallets in (
            {"1": engine.Wallet(NOON)},
            {"1": engine.Wallet(NOON.replace(day=2))},
            {"1": engine.Wallet(None)},
            {"3": engine.Wallet(NOON)},
            {"1": engine.Wallet(NOON), "3": engine.Wallet(NOON)},
        )
    }
    assert len(hashes) == 5


def test_the_input_hash_leaves_out_what_isnt_tax_input() -> None:
    """An account's name and entity aren't tax treatment, and the run's derived lists (stale, automatic)
    follow from what the hash does cover."""
    renamed = (dataclasses.replace(WALLET, name="Renamed"), dataclasses.replace(EXCHANGE, entity_id=8))
    base = service.input_hash(_run())
    assert service.input_hash(_run(tax_accounts=renamed)) == base
    assert service.input_hash(_run(stale=(2,), automatic=(2,))) == base


@pytest.mark.parametrize(
    ("inputs", "match"),
    [
        (_event(0, basis=10.0), "can't take a float"),  # architecture §2: no floats in tax figures
        (_event(1, at=NOON.replace(tzinfo=None)), "timezone-aware moments only"),
        # #393: a USD amount is in exact cents at one exponent, as storage gives it; any other way of
        # writing an equal amount is refused rather than hashed apart from it
        (_event(0, basis=D("10")), "exact cents, written one way"),
        (_event(0, basis=D("10.0")), "exact cents, written one way"),
        (_event(0, basis=D("10.000")), "exact cents, written one way"),
        (_event(0, basis=D("1E+1")), "exact cents, written one way"),
        (_event(1, proceeds=D("-0.00")), "exact cents, written one way"),
        (_event(2, missing_basis=D("NaN")), "exact cents, written one way"),
        (_event(0, basis=object()), "can't take a object"),
    ],
)
def test_the_input_hash_refuses_a_value_it_cant_serialize_one_way(inputs: object, match: str) -> None:
    with pytest.raises(TypeError, match=match):
        service.input_hash(_run(inputs=inputs))


def test_storages_usd_amounts_hash_at_one_exponent_393(db: tuple[sqlite3.Connection, Ledger]) -> None:
    """`Decimal("10")` and `Decimal("10.00")` are stored alike, so the engine's input carries the same
    amount at exponent -2 either way and hashes alike; `D("10")` itself is refused (above)."""
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody")
    hashes = []
    for basis in (D("10"), D("10.00"), D("10.000")):
        bought = ev.add_event(
            conn, ev.Event("buy", wallet, datetime(2025, 1, 2, tzinfo=UTC), 1_000, basis), at=AT
        )
        run = ledger.run()
        (acquisition,) = run.inputs
        assert isinstance(acquisition, engine.Acquisition)
        assert acquisition.basis is not None and acquisition.basis.as_tuple().exponent == -2
        hashes.append(
            service.input_hash(dataclasses.replace(run, inputs=[dataclasses.replace(acquisition, id="1")]))
        )
        conn.execute("DELETE FROM event WHERE id = ?", (bought,))
    assert hashes[0] == hashes[1] == hashes[2]
    assert '{"decimal":"0.00"}' in service._payload(_run(inputs=_event(1, proceeds=D("0.00"))))  # a zero


def _exchange(conn: sqlite3.Connection) -> int:
    return ac.add_tax_account(
        conn, "Exchange", "custodial", entity_id=ac.add_entity(conn, "Exchange", "exchange")
    )


def _five(reports: Reports) -> list[Callable[[], service.Report[Any]]]:
    return [
        lambda: reports.form_8949(2025),
        lambda: reports.income(2025),
        lambda: reports.summary(2025),
        lambda: reports.holdings(date(2025, 12, 31)),
        lambda: reports.audit_trail(2025),
    ]


@pytest.mark.parametrize(("unhashable", "kind"), [(D("10"), "Decimal"), (10.0, "float")])
@pytest.mark.parametrize("where", ["time_zone", "chosen"])
def test_an_input_the_hash_cant_take_is_the_fixed_refusal_t403(  # noqa: PLR0913, PLR0917 - the parametrized facts
    db: tuple[sqlite3.Connection, Ledger],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    unhashable: object,
    kind: str,
    where: str,
) -> None:
    """#393, #395: an input only the hash reads, and can't take, is the hash's own fixed refusal on every
    report, never the type's or the value's text, and is logged by the value's type name only."""
    conn, ledger = db
    _sale(conn, _exchange(conn), 2025)  # an exchange: a wallet's sale needs its transaction (ADR 0041)
    run = ledger.run()
    assert run.stale == ()  # so no builder reads `run.chosen` (the audit trail reads only stale ones)
    # no builder reads the time zone, or a choice that isn't stale; the hash reads both
    if where == "time_zone":
        bad = dataclasses.replace(run, time_zone=unhashable)  # type: ignore[arg-type]
    else:
        bad = dataclasses.replace(run, chosen={99: ((ev.Choice("1", 1),), unhashable)})  # type: ignore[dict-item]
    monkeypatch.setattr(ledger, "run", lambda: bad)
    reports = Reports(ledger)
    with monkeypatch.context() as m:  # the builders alone succeed on that run
        m.setattr(service, "input_hash", lambda run: "0" * 64)
        for build in _five(reports):
            assert not isinstance(build().report, service.Blocked)
    with pytest.raises(TypeError):
        service.input_hash(bad)
    for build in _five(reports):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=service.__name__), pytest.raises(ImportRefused) as e:
            build()
        assert str(e.value) == service.HASH_REFUSED
        assert e.value.__cause__ is None and e.value.__suppress_context__
        assert [r.getMessage() for r in caplog.records] == [
            f"a report was refused: its input hash can't take a {kind}"
        ]
    assert service.HASH_REFUSED == (
        "this report's input can't be recorded in its input hash: please report this as a bug"
    )


def test_a_type_error_elsewhere_is_not_the_hashs_refusal_395(
    db: tuple[sqlite3.Connection, Ledger], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#395: only the hash's own refusal is turned into a fixed message; any other `TypeError` is a bug
    and propagates as itself."""
    conn, ledger = db
    _sale(conn, _exchange(conn), 2025)  # an exchange: a wallet's sale needs its transaction (ADR 0041)

    def broken(run: Run) -> service.Settings:
        raise TypeError("a bug")

    monkeypatch.setattr(service, "settings", broken)  # read inside `input_hash` too
    for build in _five(Reports(ledger)):
        with pytest.raises(TypeError, match=r"^a bug$") as e:
            build()
        assert type(e.value) is TypeError


@pytest.mark.parametrize(
    ("builder", "build"),
    [
        ("form_8949", lambda r: r.form_8949(2025)),
        ("income_summary", lambda r: r.income(2025)),
        ("year_summary", lambda r: r.summary(2025)),
        ("holdings", lambda r: r.holdings(date(2025, 12, 31))),
        ("audit_trail", lambda r: r.audit_trail(2025)),
    ],
)
def test_the_envelopes_rule_set_is_the_built_reports_395(
    db: tuple[sqlite3.Connection, Ledger],
    monkeypatch: pytest.MonkeyPatch,
    builder: str,
    build: Callable[[Reports], service.Report[Any]],
) -> None:
    """#395: an unblocked report's envelope names the rule set its builder figured it under, not a
    constant beside it."""
    conn, ledger = db
    _sale(conn, _exchange(conn), 2025)  # an exchange: a wallet's sale needs its transaction (ADR 0041)
    real = getattr(builders, builder)
    monkeypatch.setattr(
        builders, builder, lambda *a, **k: dataclasses.replace(real(*a, **k), ruleset="1999-01-01")
    )
    out = build(Reports(ledger))
    assert not isinstance(out.report, service.Blocked)
    assert out.ruleset == out.report.ruleset == "1999-01-01"


def _tuple_samples(args: tuple[object, ...]) -> list[object]:
    """`tuple[X, ...]`: empty, one of each sample of X, and two; a fixed-length tuple: each position's
    every sample, with the other positions' first."""
    if len(args) == 2 and args[1] is Ellipsis:
        return [(), *((s,) for s in _samples(args[0])), tuple(_samples(args[0])[:1] * 2)]
    firsts = [_samples(a)[0] for a in args]
    return [(*firsts[:i], s, *firsts[i + 1 :]) for i, a in enumerate(args) for s in _samples(a)] or [()]


def _samples(hint: object) -> list[object]:
    """A value of each shape `hint` allows: every member of a union, every literal, and a dataclass
    built from the first sample of each field."""
    if isinstance(hint, typing.TypeAliasType):
        return _samples(hint.__value__)
    origin, args = typing.get_origin(hint), typing.get_args(hint)
    if origin in (types.UnionType, typing.Union):
        return [s for a in args for s in _samples(a)]
    if origin is typing.Literal:
        return list(args)
    if origin is tuple:
        return _tuple_samples(args)
    samples: dict[object, list[object]] = {
        type(None): [None],
        bool: [True],
        int: [1],
        str: ["a"],
        bytes: [b"\x00\xff"],
        Decimal: [D("1.00"), D("0.00")],
        date: [date(2025, 1, 2)],
        datetime: [NOON],
    }
    if hint in samples:
        return samples[hint]
    assert isinstance(hint, type) and dataclasses.is_dataclass(hint), f"no sample for {hint!r}"
    hints = typing.get_type_hints(hint)
    return [hint(**{f.name: _samples(hints[f.name])[0] for f in dataclasses.fields(hint)})]


def _event_types() -> list[type]:
    """Every dataclass an engine event can hold, the events' own types first."""
    found: list[type] = []
    pending: list[object] = [engine.Event]
    while pending:
        hint = pending.pop(0)
        if isinstance(hint, typing.TypeAliasType):
            pending.append(hint.__value__)
        elif isinstance(hint, type) and dataclasses.is_dataclass(hint):
            if hint not in found:
                found.append(hint)
                pending.extend(typing.get_type_hints(hint).values())
        else:
            pending.extend(typing.get_args(hint))
    return found


def test_the_samples_take_each_shape_of_tuple_395() -> None:
    """#395: a fixed-length tuple is sampled position by position, `tuple[X, ...]` at any length."""
    assert _samples(tuple[int | None, str]) == [(1, "a"), (None, "a"), (1, "a")]
    assert _samples(tuple[int | None, ...]) == [(), (1,), (None,), (1, 1)]
    assert _samples(tuple[()]) == [()]


def test_the_hash_takes_every_field_of_every_engine_event_393() -> None:
    """Each field of each engine event dataclass, and of each dataclass they hold, takes every shape
    its annotation allows, so no event the ledger passes later is refused by the hash by surprise."""
    found = _event_types()
    names = {t.__name__ for t in found}
    assert {"Acquisition", "Disposal", "Transfer", "WalletTx", "Received", "OpeningAllocation"} <= names
    assert {"Pick", "Coin", "OpeningLot", "Output", "Spent"} <= names  # the walk reaches nested types
    for kind in found:
        hints = typing.get_type_hints(kind)
        base = {f.name: _samples(hints[f.name])[0] for f in dataclasses.fields(kind)}
        for f in dataclasses.fields(kind):
            for sample in _samples(hints[f.name]):
                value = kind(**(base | {f.name: sample}))
                canonical = service._canonical(value)
                assert isinstance(canonical, dict) and canonical["type"] == kind.__name__, (kind, f.name)


def test_every_report_carries_the_envelope_from_its_run_t507(db: tuple[sqlite3.Connection, Ledger]) -> None:
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody", standing_method="fifo", automatic=False)
    entity = ac.add_entity(conn, "Some exchange", "exchange")
    exchange = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=entity, issues_1099da=True)
    _sale(conn, exchange, 2025)  # on the exchange: a wallet's sale needs its transaction (ADR 0041)
    tracing.set_tracking_start(conn, wallet, datetime(2020, 1, 1, tzinfo=UTC), at=AT)  # else it blocks
    set_time_zone(conn, "Europe/Amsterdam")
    reports = Reports(ledger)
    run = ledger.run()
    assert run.time_zone == "Europe/Amsterdam"
    expected = service.Settings(
        "Europe/Amsterdam",
        6,
        (
            service.AccountSettings(wallet, "self_custody", "fifo", False, False),
            service.AccountSettings(exchange, "custodial", None, True, True),
        ),
    )
    for out in (
        reports.form_8949(2025),
        reports.income(2025),
        reports.summary(2025),
        reports.holdings(date(2025, 12, 31)),
        reports.audit_trail(2025),
    ):
        assert (out.app_version, out.settings, out.unsupported) == (
            APP_VERSION,
            expected,
            service.UNSUPPORTED,
        )
        assert out.input_hash == service.input_hash(run)
        assert out.input_hash_format == 11  # the format `PINNED` was pinned in
        assert not isinstance(out.report, service.Blocked)
        assert out.ruleset == out.report.ruleset == RULESET
    set_time_zone(conn, "UTC")
    assert reports.summary(2025).input_hash != service.input_hash(run)


def test_a_blocked_report_carries_the_whole_envelope_t507(db: tuple[sqlite3.Connection, Ledger]) -> None:
    """#393: the hash's format and the rule set, known before the run, are on a blocked report too."""
    conn, ledger = db
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody")
    ev.add_event(
        conn,
        ev.Event(
            "gift_in",
            wallet,
            datetime(2024, 1, 2, tzinfo=UTC),
            1_000,
            None,
            fmv=D("10.00"),
            donor_acquired=date(2020, 1, 1),
        ),
        at=AT,
    )
    reports = Reports(ledger)
    run = ledger.run()
    for out in (
        reports.form_8949(2025),
        reports.income(2025),
        reports.summary(2025),
        reports.holdings(date(2025, 12, 31)),
        reports.audit_trail(2025),
    ):
        assert isinstance(out.report, service.Blocked)
        assert (out.input_hash, out.input_hash_format, out.ruleset, out.app_version, out.unsupported) == (
            service.input_hash(run),
            11,
            RULESET,
            APP_VERSION,
            service.UNSUPPORTED,
        )


def test_the_input_hash_holds_no_path_t503(tmp_path: Path) -> None:
    """The same stored data in two data directories hashes the same: no path enters the hashed text."""
    hashes, texts = [], []
    names = ("datadir-alpha", "datadir-beta")
    for name in names:
        d = tmp_path / name
        d.mkdir(mode=0o700)
        data = open_data_dir(str(d))
        conn = open_db(data)
        record_chain(conn, "regtest")
        _sale(conn, ac.add_tax_account(conn, "Wallet", "self_custody"), 2025)
        conn.close()
        ledger = Ledger(functools.partial(open_reader, data))
        hashes.append(Reports(ledger).summary(2025).input_hash)
        texts.append(service._payload(ledger.run()))
    assert hashes[0] == hashes[1]
    assert texts[0] == texts[1]
    for text in texts:
        assert str(tmp_path) not in text
        assert not any(name in text for name in names)


def test_the_app_version_is_the_projects() -> None:
    pyproject = repo_root() / "pyproject.toml"
    assert APP_VERSION == tomllib.loads(pyproject.read_text())["project"]["version"]


# Each item of PLAN §7's out-of-scope list, as PLAN words it, and the `UNSUPPORTED` entry it is
PLAN_ITEMS = {
    "lost/stolen coins": "lost or stolen coins (PLAN §7)",
    "forks/airdrops": "forks and airdrops (PLAN §7)",
    "state taxes": "state taxes: only US federal tax is figured (PLAN §7)",
    "§1015(d) gift-tax basis adjustments": "gift-tax basis adjustments under §1015(d) (PLAN §7)",
}
_OUT_OF_SCOPE = re.compile(r"- \*\*Out of scope for v1\*\* \([^)]*\): (?P<items>[^.]+)\. ")


def test_the_unsupported_list_is_plans_out_of_scope_list_t507() -> None:
    """#393: both ways. Every item PLAN lists maps to exactly one entry, and every entry citing PLAN maps
    back to one of its items, so an item added to PLAN, or an entry added here, fails until mapped."""
    plan = (repo_root() / "PLAN.md").read_text()
    (line,) = [x for x in plan.splitlines() if x.startswith("- **Out of scope for v1**")]
    match = _OUT_OF_SCOPE.match(line)
    assert match is not None, line
    items = [i.strip() for i in match["items"].split(",")]
    assert len(items) == len(set(items)) == 4
    assert set(items) == set(PLAN_ITEMS)  # every PLAN item is mapped, and the table names no other
    assert len(set(PLAN_ITEMS.values())) == len(PLAN_ITEMS)  # one entry per item
    from_plan = [s for s in service.UNSUPPORTED if s.endswith("(PLAN §7)")]
    assert sorted(from_plan) == sorted(PLAN_ITEMS.values())  # every PLAN-sourced entry maps back
    others = [s for s in service.UNSUPPORTED if s not in from_plan]
    assert others == ["tax years outside 2013 to 2026, which have no rule set (tax/rules)"]
    assert len(service.UNSUPPORTED) == len(set(service.UNSUPPORTED))


def test_the_input_hash_covers_every_holding_overrides_record_adr0046() -> None:
    """T-503: an override, applied or stale, is in the hash with its id, block, time and when it was
    made, so withdrawing one and setting it again, or setting it against another block, changes it."""
    from coinacct.storage.block_times import BlockTime  # noqa: PLC0415 - this test only

    one = BlockTime(1, "ab" * 32, "cd" * 32, NOON, "2026-11-29T12:00:00+00:00", None)
    base = service.input_hash(_run(overrides=(one,)))
    assert base != service.input_hash(_run())
    for changed in (
        dataclasses.replace(one, id=2),
        dataclasses.replace(one, blockhash="ef" * 32),
        dataclasses.replace(one, at=NOON.replace(hour=11)),
        dataclasses.replace(one, made_at="2026-11-30T12:00:00+00:00"),
    ):
        assert service.input_hash(_run(overrides=(changed,))) != base


def test_the_input_hash_covers_coin_tracings_change_log_adr0041() -> None:
    """T-503, ADR 0041 §5: each logged set, replacement or removal of a tracking start or link is in the
    hash with its id, time, kind, subject, before, after and origin. So a link removed and added again,
    which leaves the current links the same, still changes it."""
    from coinacct.storage.tracing import Logged  # noqa: PLC0415 - this test only

    added = Logged(
        1, "2026-11-29T12:00:00+00:00", "lot_link", "3:" + "ab" * 32 + ":0", None, '{"sats": 1}', "user"
    )
    base = service.input_hash(_run(tracing_log=(added,)))
    assert base != service.input_hash(_run())
    removed = Logged(2, "2026-11-29T13:00:00+00:00", "lot_link", added.subject, added.after, "null", "user")
    assert service.input_hash(_run(tracing_log=(added, removed))) != base
    for changed in (
        dataclasses.replace(added, id=3),
        dataclasses.replace(added, at="2026-11-30T12:00:00+00:00"),
        dataclasses.replace(added, kind="tracking_start"),
        dataclasses.replace(added, subject="4:" + "ab" * 32 + ":0"),
        dataclasses.replace(added, before='{"sats": 2}'),
        dataclasses.replace(added, after='{"sats": 2}'),
        dataclasses.replace(added, origin="import"),
    ):
        assert service.input_hash(_run(tracing_log=(changed,))) != base


def test_the_input_hash_covers_the_after_the_fact_marks_adr0041() -> None:
    """T-503, ADR 0041 §5: each mark is in the hash, with its row, time, kind, subject, transaction and
    block time. A mark rests on chain data (a receipt's block time) a blocked run's other inputs may not
    carry, so two runs differing only there don't share a digest."""
    from coinacct.services.ledger import AfterTheFact  # noqa: PLC0415 - this test only

    mark = AfterTheFact(1, "2026-11-29T12:00:00+00:00", "tracking_start", "7", "ab" * 32, NOON)
    base = service.input_hash(_run(after_the_fact=(mark,)))
    assert base != service.input_hash(_run())
    for changed in (
        dataclasses.replace(mark, log=2),
        dataclasses.replace(mark, at="2026-11-30T12:00:00+00:00"),
        dataclasses.replace(mark, kind="link"),
        dataclasses.replace(mark, subject="8"),
        dataclasses.replace(mark, txid="cd" * 32),
        dataclasses.replace(mark, coin_at=NOON.replace(hour=11)),
    ):
        assert service.input_hash(_run(after_the_fact=(changed,))) != base


def _opening(lot: engine.OpeningLot) -> list[engine.Event]:
    return [engine.OpeningAllocation("9", "1", date(2025, 1, 1), (lot,), NOON, "fifo")]


def _received(on: date) -> list[engine.Event]:
    return [engine.Received("9", "1", on, NOON, "cd" * 32 + ":0", 1_000)]


_GIFT = {"kind": "gift_in", "fmv": D("12.00"), "donor_acquired": date(2014, 1, 1)}  # basis 10.00


@pytest.mark.parametrize(
    ("inputs", "expected"),
    [
        (_inputs(), ()),  # bought in 2025; the withdrawal's unrecorded sats from 2023
        (_event(0, on=date(2017, 8, 1)), (service.FORK_SUGGESTED,)),  # held at the Bitcoin Cash fork
        (_event(0, on=date(2017, 9, 1)), (service.FORK_SUGGESTED,)),  # after it, before Bitcoin Gold's
        (_event(0, on=date(2018, 3, 1)), (service.FORK_SUGGESTED,)),  # the snapshot's day east of UTC
        (_event(0, on=date(2018, 3, 2)), ()),  # the day after
        (_event(0, on=date(2016, 1, 1), kind="inherit"), (service.FORK_SUGGESTED,)),  # no gift: inherited
        (_event(2, missing_acquired=date(2016, 5, 1)), (service.FORK_SUGGESTED,)),
        (_event(2, missing_acquired=date(2018, 3, 2)), ()),
        (_received(date(2017, 1, 1)), (service.FORK_SUGGESTED,)),  # a coin from outside into a wallet
        (_received(date(2018, 3, 2)), ()),
        (
            _event(0, **_GIFT),
            (service.GIFT_SUGGESTED,),
        ),  # received in 2025; the donor's 2014 date isn't the user's
        (_event(0, on=date(2015, 1, 1), **_GIFT), (service.FORK_SUGGESTED, service.GIFT_SUGGESTED)),
        (_opening(engine.OpeningLot(1, D("1"), date(2017, 7, 1))), (service.FORK_SUGGESTED,)),
        (_opening(engine.OpeningLot(1, D("1"), date(2018, 3, 2))), ()),
        # a gift's opening lot: the donor bought it in 2016, the user got it in 2021
        (
            _opening(engine.OpeningLot(1, D("1"), date(2016, 1, 1), received=date(2021, 1, 1))),
            (service.GIFT_SUGGESTED,),
        ),
        # worth less than the donor's basis at the gift: §1015(d)(6) gives no increase
        (_event(0, **{**_GIFT, "fmv": D("10.00")}), ()),
        (_event(0, **{**_GIFT, "basis": None}), (service.GIFT_SUGGESTED,)),  # unknown basis: may apply
        (
            _opening(
                engine.OpeningLot(
                    1, D("1"), date(2020, 1, 1), loss_basis=D("0.50"), received=date(2021, 1, 1)
                )
            ),
            (),
        ),
    ],
)
def test_the_data_suggests_which_unsupported_situations_may_apply_t507(
    inputs: list[engine.Event], expected: tuple[str, ...]
) -> None:
    assert service.suggested(_run(inputs=inputs)) == expected


def test_every_report_carries_what_the_data_suggests_t507(db: tuple[sqlite3.Connection, Ledger]) -> None:
    conn, ledger = db
    exchange = _exchange(conn)
    ev.add_event(
        conn, ev.Event("buy", exchange, datetime(2017, 3, 1, 12, tzinfo=UTC), 1_000, D("10.00")), at=AT
    )
    for build in _five(Reports(ledger)):
        assert build().suggested == (service.FORK_SUGGESTED,)
