"""The sell planner's doxx sets (PLAN §5, M4; ADR 0010; T-504, T-505, T-511): the engine's input from one
snapshot of the user DB and its chain cache. Synthetic regtest-style scripts and txids only."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path

import pytest

from coinacct.domain.chain import Outpoint, Tx, TxIn, TxOut
from coinacct.doxx import engine
from coinacct.services import doxx as service
from coinacct.services.doxx import Link, Plan, Planner
from coinacct.services.imports import Busy, ImportRefused
from coinacct.storage import accounts as ac
from coinacct.storage import chain_cache as cc
from coinacct.storage import events as ev
from coinacct.storage import tags
from coinacct.storage.accounts import ME
from coinacct.storage.chain_state import Tip, record_chain, set_tip
from coinacct.storage.datadir import DataDir, open_data_dir
from coinacct.storage.db import DbBusy, open_db, open_reader

TIP = Tip(f"{500:064x}", 500)
AT = "2026-11-29T12:00:00+00:00"
MINE = {
    name: "0014" + c * 20
    for name, c in zip("ABCDFGKLN", ("a1", "b1", "c1", "d1", "f1", "e1", "e2", "e3", "e4"), strict=True)
}
EMPLOYER = "0014" + "e5" * 20  # tagged to the employer
EXCHANGE = "0014" + "e6" * 20  # tagged to the exchange
THEIRS = "0014" + "e7" * 20  # nobody's the DB knows


def h(n: int) -> str:
    return f"{n:064x}"


def op(tx: int, n: int) -> Outpoint:
    return Outpoint(h(tx), n)


def receive(name: str, tx: int, n: int, height: int) -> cc.Activity:
    return cc.Activity("receive", MINE[name], h(tx), n, 10_000, h(height), height)


def spend(name: str, tx: int, n: int, height: int, prev: Outpoint) -> cc.Activity:
    return cc.Activity("spend", MINE[name], h(tx), n, 10_000, h(height), height, prev)


def out(script: str) -> TxOut:
    return TxOut(10_000, script, "witness_v0_keyhash")


def cached(tx: int, height: int, ins: list[tuple[Outpoint, str]], outs: list[str]) -> Tx:
    return Tx(
        h(tx),
        h(height),
        TIP.height - height + 1,
        1_700_000_000,
        tuple(TxIn(p, 0xFFFFFFFD, TxOut(100_000, s, "witness_v0_keyhash")) for p, s in ins),  # fee >= 0
        tuple(out(s) for s in outs),
    )


@dataclass
class World:
    conn: sqlite3.Connection
    planner: Planner
    exchange: int
    employer: int
    stranger: int  # an exchange that doesn't know the user's identity
    unmatched: int  # a withdrawal whose transaction isn't in the history


def build(data: DataDir, *, cache_payment: bool = True) -> World:
    """tx1 (uncached): a withdrawal from the exchange pays A. tx2 spends it, paying the employer, with
    change to B and D. tx3 (uncached) pays A twice more (reuse). tx5 (uncached) pays C twice and G; tx6
    co-spends A, C and G (a cluster). tx7, flagged mixing, spends D and pays F. tx10 pays N, untouched.
    tx11 spends the exchange's coin and pays K, with no event (a suggestion). tx13 is a withdrawal from
    an exchange that doesn't know the user, paying L."""
    conn = open_db(data)
    record_chain(conn, "regtest")
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody")
    exchange = ac.add_entity(conn, "Exchange X", "exchange")
    employer = ac.add_entity(conn, "Employer E", "employer")
    stranger = ac.add_entity(conn, "Exchange Y", "exchange", knows_identity=False)
    at_x = ac.add_tax_account(conn, "At X", "custodial", entity_id=exchange)
    at_y = ac.add_tax_account(conn, "At Y", "custodial", entity_id=stranger)
    ac.add_addresses(
        conn, [(s, None) for s in MINE.values()], entity_id=ME, tax_account_id=wallet, source="manual"
    )
    ac.add_addresses(conn, [(EMPLOYER, None)], entity_id=employer, tax_account_id=None, source="manual")
    ac.add_addresses(conn, [(EXCHANGE, None)], entity_id=exchange, tax_account_id=None, source="manual")
    set_tip(conn, TIP)
    cc.put_activity(
        conn,
        [
            receive("A", 1, 0, 100),
            spend("A", 2, 0, 110, op(1, 0)),
            receive("B", 2, 1, 110),
            receive("D", 2, 2, 110),
            receive("A", 3, 0, 120),
            receive("A", 3, 1, 120),
            receive("C", 5, 0, 130),
            receive("C", 5, 1, 130),
            receive("G", 5, 2, 130),
            spend("A", 6, 0, 140, op(3, 1)),
            spend("C", 6, 1, 140, op(5, 0)),
            spend("G", 6, 2, 140, op(5, 2)),
            spend("D", 7, 0, 150, op(2, 2)),
            receive("F", 7, 1, 150),
            receive("N", 10, 0, 160),
            receive("K", 11, 0, 170),
            receive("L", 13, 0, 180),
        ],
        TIP,
    )
    if cache_payment:
        cc.put_tx(conn, cached(2, 110, [(op(1, 0), MINE["A"])], [EMPLOYER, MINE["B"], MINE["D"]]), 110, TIP)
    spent6 = [(op(3, 1), MINE["A"]), (op(5, 0), MINE["C"]), (op(5, 2), MINE["G"])]
    cc.put_tx(conn, cached(6, 140, spent6, [THEIRS]), 140, TIP)
    cc.put_tx(
        conn, cached(7, 150, [(op(2, 2), MINE["D"]), (op(900, 0), THEIRS)], [THEIRS, MINE["F"]]), 150, TIP
    )
    cc.put_tx(conn, cached(11, 170, [(op(901, 0), EXCHANGE)], [MINE["K"]]), 170, TIP)
    tags.set_mixing(conn, h(7), True, at=AT)
    moment = datetime(2025, 1, 1, tzinfo=UTC)
    for account, txid in ((at_x, h(1)), (at_y, h(13))):
        ev.add_event(conn, ev.Event("withdrawal", account, moment, 10_000, to=wallet, txid=txid), at=AT)
    unmatched = ev.add_event(conn, ev.Event("withdrawal", at_x, moment, 10_000, to=wallet, txid=h(99)), at=AT)
    return World(conn, Planner(lambda: open_reader(data)), exchange, employer, stranger, unmatched)


@pytest.fixture
def data(tmp_path: Path) -> DataDir:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    return open_data_dir(str(d))


@pytest.fixture
def world(data: DataDir) -> Iterator[World]:
    w = build(data)
    yield w
    w.conn.close()


def by_coin(plan: Plan) -> dict[Outpoint, tuple[tuple[int, ...], tuple[Link, ...]]]:
    return {Outpoint(c.utxo.txid, c.utxo.vout): (g.entity_ids, c.links) for g in plan.groups for c in g.coins}


def test_unspent_outputs_are_grouped_by_doxx_set(world: World) -> None:
    plan = world.planner.plan()
    both = tuple(sorted((world.exchange, world.employer)))
    assert [(g.entity_ids, [(c.utxo.txid, c.utxo.vout) for c in g.coins]) for g in plan.groups] == [
        ((), [(h(10), 0), (h(11), 0), (h(13), 0)]),
        (both, [(h(2), 1), (h(3), 0), (h(5), 1), (h(7), 1)]),
    ]
    assert plan.groups[1].sats == 40_000
    assert plan.entities == {
        world.exchange: "Exchange X",
        world.employer: "Employer E",
        world.stranger: "Exchange Y",
    }
    assert plan.as_of == TIP


def test_a_payment_and_a_receipt_doxx_the_change_certainly(world: World) -> None:
    _, links = by_coin(world.planner.plan())[op(2, 1)]
    assert set(links) == {
        Link(
            world.exchange, "certain", "change_of", h(2), op(1, 0), heuristic=False
        ),  # forward, from the receipt
        Link(world.employer, "certain", "change_of", h(2), None, heuristic=False),  # paid to the employer
    }


def test_address_reuse_is_certain_from_a_certain_source(world: World) -> None:
    _, links = by_coin(world.planner.plan())[op(3, 0)]
    assert {(link.confidence, link.reason, link.source, link.heuristic) for link in links} == {
        ("certain", "address_reuse", op(1, 0), False)
    }


def test_a_co_spend_doxxes_the_cluster_as_inferred_and_heuristic_t504(world: World) -> None:
    _, links = by_coin(world.planner.plan())[op(5, 1)]
    assert [
        (link.entity_id, link.confidence, link.reason, link.txid, link.source, link.heuristic)
        for link in links
    ] == [
        (k, "inferred", "cluster_backward", h(6), op(3, 1), True) for k in (world.exchange, world.employer)
    ]  # the co-spend tx6, from A's coin spent in it


def test_a_mixing_transaction_passes_its_inputs_sets_on_only_as_inferred(world: World, data: DataDir) -> None:
    _, links = by_coin(world.planner.plan())[op(7, 1)]
    assert {(link.confidence, link.reason, link.txid, link.heuristic) for link in links} == {
        ("inferred", "change_of", h(7), False)
    }
    tags.set_mixing(world.conn, h(7), False, at=AT)  # unflagged, the same spend passes them on certainly
    _, links = by_coin(world.planner.plan())[op(7, 1)]
    assert {link.confidence for link in links} == {"certain"}


def test_a_receipt_no_event_records_is_only_suggested_t511(world: World) -> None:
    plan = world.planner.plan()
    assert by_coin(plan)[op(11, 0)] == ((), ())
    assert plan.suggestions == (service.Suggestion(op(11, 0), world.exchange, h(11)),)


def test_a_receipt_from_a_party_that_cant_identify_the_user_is_unresolved(world: World) -> None:
    plan = world.planner.plan()
    assert plan.unresolved == (service.Unresolved(op(13, 0), world.stranger, "not_identity"),)
    assert by_coin(plan)[op(13, 0)] == ((), ())


def test_a_withdrawal_whose_transaction_isnt_in_the_history_is_listed(world: World) -> None:
    assert world.planner.plan().unmatched == (world.unmatched,)


def test_transactions_the_cache_doesnt_hold_whole_are_listed_t511(world: World) -> None:
    assert world.planner.plan().uncached == (h(1), h(3), h(5), h(10), h(13))


def test_an_uncached_payment_hides_its_payee(tmp_path: Path) -> None:
    """Without tx2 in the cache, the employer it paid can't be seen: B keeps only the exchange's link,
    and tx2 is listed as uncached, so the planner says links may be missing."""
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    w = build(data, cache_payment=False)
    try:
        plan = w.planner.plan()
        assert by_coin(plan)[op(2, 1)][0] == (w.exchange,)
        assert h(2) in plan.uncached
    finally:
        w.conn.close()


def test_with_nothing_imported_the_plan_is_empty(data: DataDir) -> None:
    conn = open_db(data)
    record_chain(conn, "regtest")
    conn.close()
    plan = Planner(lambda: open_reader(data)).plan()
    assert (plan.groups, plan.suggestions, plan.unresolved, plan.uncached, plan.unmatched) == (
        (),
        (),
        (),
        (),
        (),
    )
    assert (plan.as_of, plan.catching_up, plan.entities) == (None, False, {})


def test_an_engine_refusal_is_a_fixed_refusal_t403(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> engine.Doxx:
        raise engine.DoxxError(f"coin {h(2)}:1: its address differs")

    monkeypatch.setattr(engine, "doxx", refuse)
    with pytest.raises(ImportRefused) as refused:
        world.planner.plan()
    assert str(refused.value) == "the cached chain data doesn't form one history; sync again"


def test_a_busy_db_is_busy(world: World) -> None:
    def busy() -> sqlite3.Connection:
        raise DbBusy("the user DB is busy")

    with pytest.raises(Busy):
        Planner(busy).plan()


def test_a_withdrawal_counts_only_the_outputs_paying_the_account_it_went_to(world: World) -> None:
    """A withdrawal recorded into another account than the one tx10's output pays is no receipt there."""
    accounts = {a.name: a.id for a in ac.tax_accounts(world.conn)}
    savings = ac.add_tax_account(world.conn, "Savings", "self_custody")
    moment = datetime(2025, 1, 1, tzinfo=UTC)
    event = ev.Event("withdrawal", accounts["At X"], moment, 10_000, to=savings, txid=h(10))
    later = ev.add_event(world.conn, event, at=AT)
    plan = world.planner.plan()
    assert by_coin(plan)[op(10, 0)] == ((), ())
    assert plan.unmatched == (world.unmatched, later)


def test_of_two_bip30_copies_the_later_block_is_the_one_read_t208(world: World) -> None:
    """Two coinbases with one txid (pre-BIP30): the later block's copy is the transaction in the graph."""
    early = cc.Activity("receive", MINE["N"], h(20), 0, 10_000, h(200), 200)
    late = cc.Activity("receive", MINE["N"], h(20), 0, 10_000, h(210), 210)
    cc.put_activity(world.conn, [early, late], TIP)
    cc.put_tx(world.conn, cached(20, 210, [(op(902, 0), THEIRS)], [MINE["N"]]), 210, TIP)
    assert h(20) not in world.planner.plan().uncached


def test_only_a_withdrawal_names_a_payer(world: World) -> None:
    """A buy at the exchange naming a transaction is no receipt, and nothing to match."""
    accounts = {a.name: a.id for a in ac.tax_accounts(world.conn)}
    moment = datetime(2025, 1, 1, tzinfo=UTC)
    ev.add_event(world.conn, ev.Event("buy", accounts["At X"], moment, 10_000, D("10.00"), txid=h(10)), at=AT)
    plan = world.planner.plan()
    assert plan.unmatched == (world.unmatched,)
    assert by_coin(plan)[op(10, 0)] == ((), ())
