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
from coinacct.services.imports import Busy, ImportRefused, subjects
from coinacct.storage import accounts as ac
from coinacct.storage import chain_cache as cc
from coinacct.storage import events as ev
from coinacct.storage import tags
from coinacct.storage.accounts import ME
from coinacct.storage.chain_state import Tip, record_chain, set_tip
from coinacct.storage.datadir import DataDir, open_data_dir
from coinacct.storage.db import DbBusy, DbError, open_db, open_reader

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


def out(script: str, sats: int = 10_000) -> TxOut:
    return TxOut(sats, script, "witness_v0_keyhash")


def cached(tx: int, height: int, ins: list[tuple[Outpoint, str]], outs: list[str]) -> Tx:
    return Tx(
        h(tx),
        h(height),
        TIP.height - height + 1,
        1_700_000_000,
        tuple(TxIn(p, 0xFFFFFFFD, TxOut(100_000, s, "witness_v0_keyhash")) for p, s in ins),  # fee >= 0
        tuple(out(s, 10_000 + n) for n, s in enumerate(outs)),  # values differ: no CoinJoin look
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


def test_a_mixing_transaction_passes_its_inputs_sets_on_only_as_inferred(world: World) -> None:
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
    assert (plan.partial, plan.incomplete, plan.withdrawals_without_txid) == ((), (), ())
    assert (plan.as_of, plan.catching_up, plan.complete, plan.entities) == (None, False, False, {})


def test_an_engine_refusal_is_a_fixed_refusal_t403(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> engine.Doxx:
        raise engine.DoxxError(f"coin {h(2)}:1: its address differs")

    monkeypatch.setattr(engine, "doxx", refuse)
    with pytest.raises(ImportRefused) as refused:
        world.planner.plan()
    assert str(refused.value) == "the cached chain data doesn't form one history; sync again"


def test_a_busy_db_is_reported_as_busy_not_as_an_error(world: World) -> None:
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


AHEAD = Tip(h(600), 600)  # a newer tip a catch-up is working towards


def cover(conn: sqlite3.Connection, *, short: str | None = None) -> None:
    """Scan every subject through TIP, except the one holding `short`, scanned only to height 400."""
    for scan in subjects(conn):
        stop = 400 if short is not None and f"raw({short})" in scan.scanobjects else TIP.height
        cc.extend_coverage(conn, cc.Coverage(scan.subject, 0, stop, h(stop)), TIP)


def test_an_empty_script_is_an_address_like_any_other(world: World) -> None:
    """An empty scriptPubKey (valid on chain) in a cached transaction, and spent by another: the engine
    gets a non-empty key for it, so the plan still builds."""
    cc.put_activity(
        world.conn,
        [receive("N", 30, 1, 190), receive("L", 31, 0, 195)],
        TIP,
    )
    paying = Tx(
        h(30),
        h(190),
        TIP.height - 190 + 1,
        1_700_000_000,
        (TxIn(op(903, 0), 0xFFFFFFFD, TxOut(100_000, THEIRS, "witness_v0_keyhash")),),  # fee >= 0
        (TxOut(1_000, "", "nonstandard"), out(MINE["N"])),
    )
    cc.put_tx(world.conn, paying, 190, TIP)
    spending = Tx(
        h(31),
        h(195),
        TIP.height - 195 + 1,
        1_700_000_000,
        (TxIn(op(30, 0), 0xFFFFFFFD, TxOut(1_000, "", "nonstandard")),),
        (TxOut(900, MINE["L"], "witness_v0_keyhash"),),
    )
    cc.put_tx(world.conn, spending, 195, TIP)
    plan = world.planner.plan()
    assert by_coin(plan)[op(30, 1)] == ((), ()) and by_coin(plan)[op(31, 0)] == ((), ())
    assert h(30) not in plan.uncached and h(31) not in plan.uncached


def test_owned_scripts_not_scanned_through_as_of_are_listed_t511(world: World) -> None:
    """Nothing scanned yet: every owned script is incomplete, so are its coins, and so is the plan."""
    plan = world.planner.plan()
    assert plan.incomplete == tuple(sorted(MINE.values()))
    assert plan.complete is False and plan.catching_up is False
    assert {c.utxo.complete for g in plan.groups for c in g.coins} == {False}


def test_a_script_scanned_short_of_as_of_makes_the_plan_incomplete_t511(world: World) -> None:
    """One subject scanned only part way (a stopped scan, or one just imported at the same tip): its
    owned scripts are listed, though no catch-up is under way."""
    cover(world.conn, short=MINE["K"])
    plan = world.planner.plan()
    short = next(scan for scan in subjects(world.conn) if f"raw({MINE['K']})" in scan.scanobjects)
    owned = {f"raw({s})" for s in MINE.values()}
    assert plan.incomplete == tuple(sorted(o[4:-1] for o in short.scanobjects if o in owned))
    assert MINE["K"] in plan.incomplete and len(plan.incomplete) < len(MINE)
    assert (plan.complete, plan.catching_up) == (False, False)
    assert by_coin(plan)[op(11, 0)] == ((), ())
    assert next(c.utxo.complete for g in plan.groups for c in g.coins if c.utxo.txid == h(11)) is False


def test_with_every_script_scanned_through_as_of_the_plan_is_complete(world: World) -> None:
    cover(world.conn)
    plan = world.planner.plan()
    assert (plan.incomplete, plan.complete, plan.catching_up) == ((), True, False)
    assert {c.utxo.complete for g in plan.groups for c in g.coins} == {True}


def test_a_catch_up_under_way_makes_the_plan_incomplete(world: World) -> None:
    cover(world.conn)
    cc.set_scan_target(world.conn, AHEAD)
    plan = world.planner.plan()
    assert (plan.incomplete, plan.complete, plan.catching_up) == ((), False, True)


def test_a_cached_transaction_missing_a_spent_coin_is_listed_as_partial_t511(world: World) -> None:
    cc.put_activity(world.conn, [receive("N", 32, 0, 195)], TIP)
    tx = Tx(
        h(32),
        h(195),
        TIP.height - 195 + 1,
        1_700_000_000,
        (TxIn(op(904, 0), 0xFFFFFFFD, None),),  # the coin it spends isn't in the cache
        (out(MINE["N"]),),
    )
    cc.put_tx(world.conn, tx, 195, TIP)
    plan = world.planner.plan()
    assert plan.partial == (h(32),)
    assert h(32) not in plan.uncached


def test_a_world_whose_cached_transactions_are_whole_lists_none_as_partial(world: World) -> None:
    assert world.planner.plan().partial == ()


def test_activity_naming_another_script_than_the_cached_output_is_refused_t408(world: World) -> None:
    cc.put_activity(world.conn, [receive("N", 33, 0, 195)], TIP)
    cc.put_tx(world.conn, cached(33, 195, [(op(905, 0), THEIRS)], [THEIRS]), 195, TIP)
    with pytest.raises(ImportRefused) as refused:
        world.planner.plan()
    assert str(refused.value) == service.DAMAGED


def test_activity_naming_another_spend_than_the_cached_input_is_refused_t408(world: World) -> None:
    cc.put_activity(world.conn, [spend("N", 34, 0, 195, op(10, 0))], TIP)
    cc.put_tx(world.conn, cached(34, 195, [(op(906, 0), MINE["N"])], [THEIRS]), 195, TIP)
    with pytest.raises(ImportRefused) as refused:
        world.planner.plan()
    assert str(refused.value) == service.DAMAGED


def test_a_withdrawal_naming_no_transaction_is_listed_t511(world: World) -> None:
    accounts = {a.name: a.id for a in ac.tax_accounts(world.conn)}
    moment = datetime(2025, 1, 1, tzinfo=UTC)
    listed = ev.add_event(
        world.conn, ev.Event("withdrawal", accounts["At X"], moment, 10_000, to=accounts["Wallet"]), at=AT
    )
    ev.add_event(  # into another custodian's account: no owned output to link
        world.conn, ev.Event("withdrawal", accounts["At X"], moment, 10_000, to=accounts["At Y"]), at=AT
    )
    plan = world.planner.plan()
    assert plan.withdrawals_without_txid == (listed,)
    assert plan.unmatched == (world.unmatched,)


def test_a_payment_to_a_tagged_address_shows_in_an_uncached_transaction_t511(data: DataDir) -> None:
    """tx2 isn't cached, but the employer's tagged address is scanned too, so its receive there shows
    the payment: B gets the employer's paid-to link. A tagged address's activity in a transaction that
    touches none of the user's scripts adds nothing."""
    w = build(data, cache_payment=False)
    try:
        employer_receive = cc.Activity("receive", EMPLOYER, h(2), 0, 10_000, h(110), 110)
        elsewhere = cc.Activity("receive", EMPLOYER, h(40), 0, 10_000, h(190), 190)
        cc.put_activity(w.conn, [employer_receive, elsewhere], TIP)
        plan = w.planner.plan()
        assert by_coin(plan)[op(2, 1)][0] == tuple(sorted((w.exchange, w.employer)))
        assert (w.employer, "certain", "change_of") in {
            (link.entity_id, link.confidence, link.reason) for link in by_coin(plan)[op(2, 1)][1]
        }
        assert h(2) in plan.uncached and h(40) not in plan.uncached
    finally:
        w.conn.close()


def test_an_untagged_payees_activity_isnt_read(data: DataDir) -> None:
    """A script nobody tagged isn't the user DB's: its rows (if any) aren't read, so the payee stays
    hidden."""
    w = build(data, cache_payment=False)
    try:
        cc.put_activity(w.conn, [cc.Activity("receive", THEIRS, h(2), 0, 10_000, h(110), 110)], TIP)
        assert by_coin(w.planner.plan())[op(2, 1)][0] == (w.exchange,)
    finally:
        w.conn.close()


def test_a_withdrawal_between_custodians_is_never_unmatched(world: World) -> None:
    accounts = {a.name: a.id for a in ac.tax_accounts(world.conn)}
    moment = datetime(2025, 1, 1, tzinfo=UTC)
    event = ev.Event("withdrawal", accounts["At X"], moment, 10_000, to=accounts["At Y"], txid=h(98))
    ev.add_event(world.conn, event, at=AT)
    assert world.planner.plan().unmatched == (world.unmatched,)


def test_before_a_sync_has_finished_no_withdrawal_is_unmatched(data: DataDir) -> None:
    conn = open_db(data)
    try:
        record_chain(conn, "regtest")
        wallet = ac.add_tax_account(conn, "Wallet", "self_custody")
        exchange = ac.add_entity(conn, "Exchange X", "exchange")
        at_x = ac.add_tax_account(conn, "At X", "custodial", entity_id=exchange)
        moment = datetime(2025, 1, 1, tzinfo=UTC)
        ev.add_event(conn, ev.Event("withdrawal", at_x, moment, 10_000, to=wallet, txid=h(99)), at=AT)
        plan = Planner(lambda: open_reader(data)).plan()
        assert (plan.as_of, plan.unmatched) == (None, ())
    finally:
        conn.close()


def test_a_withdrawal_the_cache_shows_only_above_as_of_isnt_unmatched(world: World) -> None:
    """A catch-up has found tx41 above `as_of`: not settled yet, so not unmatched. A withdrawal whose
    transaction the cache doesn't show at all (no height known) stays listed."""
    cc.set_scan_target(world.conn, AHEAD)
    cc.put_activity(world.conn, [receive("N", 41, 0, 550)], AHEAD)
    accounts = {a.name: a.id for a in ac.tax_accounts(world.conn)}
    moment = datetime(2025, 1, 1, tzinfo=UTC)
    event = ev.Event("withdrawal", accounts["At X"], moment, 10_000, to=accounts["Wallet"], txid=h(41))
    ev.add_event(world.conn, event, at=AT)
    plan = world.planner.plan()
    assert plan.catching_up is True
    assert plan.unmatched == (world.unmatched,)


def test_events_the_db_cant_read_are_a_fixed_refusal_t408(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def damaged(conn: sqlite3.Connection) -> list[ev.Stored]:
        raise ev.EventError("a stored event is damaged (T-408)")

    monkeypatch.setattr(ev, "events", damaged)
    with pytest.raises(ImportRefused) as refused:
        world.planner.plan()
    assert str(refused.value) == "a stored event is damaged (T-408)"


def damage_cached_tx(conn: sqlite3.Connection, txid: str) -> None:
    """What only an edit outside the app could write: a cached transaction the decoder refuses."""
    conn.execute("UPDATE tx_cache SET data = '{}' WHERE txid = ?", (txid,))
    conn.commit()


def test_a_damaged_cached_transaction_is_a_fixed_refusal_t408(world: World) -> None:
    damage_cached_tx(world.conn, h(6))
    with pytest.raises(DbError):
        cc.get_tx(world.conn, h(6), h(140))
    with pytest.raises(ImportRefused) as refused:
        world.planner.plan()
    assert str(refused.value) == "the user DB can't be used right now; see the log"


def equal_payment(
    data: DataDir, *, theirs: bool = True, values: tuple[int, int, int] = (10_000,) * 3
) -> World:
    """The world, with tx2 (the payment to the employer, change to B and D) paying three outputs of
    `values`, and spending, besides A's coin, someone else's (`theirs`): with equal values, a CoinJoin's
    look."""
    w = build(data, cache_payment=False)
    ins = [(op(1, 0), MINE["A"])] + ([(op(905, 0), THEIRS)] if theirs else [])
    tx = cached(2, 110, ins, [EMPLOYER, MINE["B"], MINE["D"]])
    outs = tuple(out(o.script_hex, v) for o, v in zip(tx.outputs, values, strict=True))
    cc.put_tx(w.conn, Tx(tx.txid, tx.blockhash, tx.confirmations, tx.block_time, tx.inputs, outs), 110, TIP)
    return w


def _confidence(plan: Plan, entity: int) -> set[str]:
    return {link.confidence for link in by_coin(plan)[op(2, 1)][1] if link.entity_id == entity}


def test_an_unflagged_transaction_that_looks_like_a_coinjoin_is_only_suggested_t504(data: DataDir) -> None:
    """It is listed, and the plan doesn't count it as mixing: links through it keep their certainty
    until the user flags it (ADR 0010: heuristics only suggest)."""
    w = equal_payment(data)
    plan = w.planner.plan()
    assert plan.detected_mixes == (h(2),)
    assert _confidence(plan, w.exchange) == {"certain"}  # forward, as through any transaction
    assert plan.suggestions == (service.Suggestion(op(11, 0), w.exchange, h(11)),)  # nothing withheld
    w.conn.close()


def test_the_users_flag_settles_the_suggestion_either_way_t504(data: DataDir) -> None:
    w = equal_payment(data)
    tags.set_mixing(w.conn, h(2), False, at=AT)  # the user knows it isn't a mix
    plan = w.planner.plan()
    assert (plan.detected_mixes, _confidence(plan, w.exchange)) == ((), {"certain"})
    tags.set_mixing(w.conn, h(2), True, at=AT)  # flagged: now it counts as mixing, and isn't suggested
    plan = w.planner.plan()
    assert (plan.detected_mixes, _confidence(plan, w.exchange)) == ((), {"inferred"})
    w.conn.close()


def test_equal_outputs_spending_only_the_users_coins_dont_look_like_a_mix(data: DataDir) -> None:
    """A split into equal coins or a batched payment from the user's own coins is no multi-party mix."""
    w = equal_payment(data, theirs=False)
    assert w.planner.plan().detected_mixes == ()
    w.conn.close()


def test_two_outputs_of_one_value_dont_look_like_a_coinjoin(data: DataDir) -> None:
    w = equal_payment(data, values=(5_000, 10_000, 10_000))
    assert w.planner.plan().detected_mixes == ()
    w.conn.close()


def test_the_world_has_no_transaction_that_looks_like_a_mix(world: World) -> None:
    """tx7 looks like nothing (two outputs); the uncached ones' coins aren't known. A flagged likely mix
    isn't listed either: `test_the_users_flag_settles_the_suggestion_either_way_t504`."""
    assert world.planner.plan().detected_mixes == ()
