"""ADR 0046 §3's move: an allowed linked arrival recorded after its coin's block time runs just before
its coin's transaction, with its own tax date and the earlier of its two times as its recorded time;
it blocks where its tax date isn't its coin's start's (a later one, §3; an earlier one under a later
override across midnight, #486), or the move would reorder it against another event of its accounts
(THREAT_MODEL T-508, T-501)."""

from __future__ import annotations

import functools
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from coinacct.domain.chain import Outpoint, TxOut
from coinacct.services.imports import ImportRefused
from coinacct.services.ledger import RECEIVED, Ledger, Unchecked
from coinacct.storage import accounts as ac
from coinacct.storage import block_times as bt
from coinacct.storage import events as ev
from coinacct.storage import settings
from coinacct.storage import tracing as tr
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader
from coinacct.tax.engine import Transfer
from tests.unit.services.test_ledger import (
    AT,
    KEYHASH,
    OTHER_SCRIPT,
    SPENT,
    STRANGER,
    WALLET_SCRIPT,
    Chain,
    D,
    h,
    wallet_txs,
)
from tests.unit.services.test_ledger_received import receive

FUNDED = SPENT - timedelta(minutes=30)  # the coin's block time; the spend's block is SPENT


@pytest.fixture
def db(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, Ledger]]:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    conn = open_db(data)
    record_chain(conn, "regtest")
    yield conn, Ledger(functools.partial(open_reader, data))
    conn.close()


@pytest.fixture
def chain(db: tuple[sqlite3.Connection, Ledger]) -> Chain:
    return Chain(db[0])


def _funded(chain: Chain, when: datetime = FUNDED) -> None:
    """The coin: output 0 of tx 1, 1,000 sats to the wallet, in block 140 at `when`."""
    chain.tx(
        h(1),
        140,
        when,
        ((Outpoint(h(99), 0), TxOut(5_000, STRANGER, KEYHASH)),),
        (TxOut(1_000, WALLET_SCRIPT, KEYHASH), TxOut(3_900, STRANGER, KEYHASH)),
    )


def _withdrawal(chain: Chain, at: datetime) -> tuple[int, int, int]:
    """An exchange's buy, and its withdrawal of 1,000 sats to the wallet at `at`, linked to the coin."""
    exchange = ac.add_entity(chain.conn, "Some exchange", "exchange")
    x = ac.add_tax_account(chain.conn, "Exchange", "custodial", entity_id=exchange)
    ev.add_event(chain.conn, ev.Event("buy", x, FUNDED - timedelta(days=30), 1_000, D("10.00")), at=AT)
    out = ev.add_event(chain.conn, ev.Event("withdrawal", x, at, 1_000, to=chain.wallet), at=AT)
    tr.add_link(chain.conn, out, tr.Link(h(1), 0, 1_000), at=AT)
    return x, out, exchange


def test_a_withdrawal_recorded_after_its_coin_is_spent_moves_before_it_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Recorded at SPENT + 30 minutes, after the spend's block: it runs just before its coin's
    transaction, at the coin's block time, which is its recorded time too (§3, amending ADR 0008 §4)."""
    _, ledger = db
    _funded(chain)
    _, out, _ = _withdrawal(chain, SPENT + timedelta(minutes=30))
    spend = chain.spend()
    run = ledger.run()
    assert run.unchecked == ()
    (moved,) = [e for e in run.inputs if isinstance(e, Transfer) and e.id == str(out)]
    assert (moved.at, moved.raw_at, moved.on) == (FUNDED, FUNDED, (SPENT + timedelta(minutes=30)).date())
    [w] = wallet_txs(run)
    assert w.leaving is not None and w.leaving.id == str(spend)
    ids = [e.id for e in run.inputs]
    assert ids.index(str(out)) < ids.index(w.id)


def test_an_arrival_recorded_before_its_coins_block_isnt_moved(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    _, ledger = db
    _funded(chain)
    before = FUNDED - timedelta(minutes=5)
    _, out, _ = _withdrawal(chain, before)
    chain.spend()
    run = ledger.run()
    assert run.unchecked == ()
    (moved,) = [e for e in run.inputs if isinstance(e, Transfer) and e.id == str(out)]
    assert (moved.at, moved.raw_at) == (before, None)


def test_a_move_onto_another_date_blocks_adr0046(db: tuple[sqlite3.Connection, Ledger], chain: Chain) -> None:
    """The coin's block is dated before midnight, the withdrawal after: its tax date is later than its
    coin's, so it can't be moved (§3), and its wallet is left out."""
    _, ledger = db
    midnight = datetime(2025, 3, 2, tzinfo=UTC)
    _funded(chain, midnight - timedelta(minutes=20))
    _, out, _ = _withdrawal(chain, midnight + timedelta(minutes=10))
    run = ledger.run()
    assert Unchecked(out, "arrival_date") in run.unchecked
    assert wallet_txs(run) == []


def test_a_move_judges_the_date_in_the_users_zone_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Both times fall on 1 March in UTC, but either side of midnight in Tokyo (UTC+9)."""
    conn, ledger = db
    settings.set_time_zone(conn, "Asia/Tokyo")
    funded = datetime(2025, 3, 1, 14, 50, tzinfo=UTC)  # 23:50 in Tokyo
    _funded(chain, funded)
    _, out, _ = _withdrawal(chain, funded + timedelta(minutes=20))
    assert Unchecked(out, "arrival_date") in ledger.run().unchecked


@pytest.mark.parametrize("minutes", [0, 10, 30], ids=["at-the-coins-start", "between", "at-the-arrival"])
def test_a_move_that_would_reorder_another_event_of_its_accounts_blocks_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, minutes: int
) -> None:
    """A sale on the exchange recorded from the coin's block time to the withdrawal's time, both
    included: moving the withdrawal before it would change which lots the sale took (§3)."""
    conn, ledger = db
    _funded(chain)
    x, out, _ = _withdrawal(chain, FUNDED + timedelta(minutes=30))
    sale = ev.add_event(conn, ev.Event("sell", x, FUNDED + timedelta(minutes=minutes), 100, D("2.00")), at=AT)
    run = ledger.run()
    assert Unchecked(out, "arrival_order", sale) in run.unchecked


def test_an_event_of_another_account_doesnt_stop_a_move(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    conn, ledger = db
    _funded(chain)
    _withdrawal(chain, FUNDED + timedelta(minutes=30))
    exchange = ac.add_entity(conn, "Another exchange", "exchange")
    y = ac.add_tax_account(conn, "Other exchange", "custodial", entity_id=exchange)
    ev.add_event(conn, ev.Event("buy", y, FUNDED + timedelta(minutes=10), 100, D("2.00")), at=AT)
    assert ledger.run().unchecked == ()


def test_a_spend_in_a_block_dated_before_the_coins_still_blocks_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Block times needn't increase: the spend's block is dated before its coin's, and nothing pushes
    its moment, so even the moved withdrawal, at the coin's block time, would come after it."""
    _, ledger = db
    _funded(chain, SPENT + timedelta(minutes=30))
    _, out, _ = _withdrawal(chain, SPENT + timedelta(minutes=40))
    spend = chain.spend()
    assert Unchecked(spend, "chain_order", out) in ledger.run().unchecked


def _spend_at(chain: Chain, when: datetime) -> int:
    """A spend of the coin in block 150, dated `when`, 600 sats to a stranger."""
    chain.tx(
        h(2),
        150,
        when,
        ((Outpoint(h(1), 0), TxOut(1_000, WALLET_SCRIPT, KEYHASH)),),
        (TxOut(600, STRANGER, KEYHASH), TxOut(390, WALLET_SCRIPT, KEYHASH)),
    )
    return ev.add_event(chain.conn, ev.Event("spend", chain.wallet, when, 600, D("6.00"), txid=h(2)), at=AT)


def test_an_arrival_at_its_coins_block_time_runs_before_a_spend_at_the_same_moment_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Recorded at the coin's block time, and spent in a later block dated the same: moved, it runs
    just before its coin's transaction, so before the spend, though their moments are equal."""
    _, ledger = db
    _funded(chain)
    _, out, _ = _withdrawal(chain, FUNDED)
    spend = _spend_at(chain, FUNDED)
    run = ledger.run()
    assert run.unchecked == ()
    ids = [e.id for e in run.inputs]
    [w] = wallet_txs(run)
    assert w.leaving is not None and w.leaving.id == str(spend)
    assert ids.index(str(out)) < ids.index(w.id)


def test_an_unmoved_arrival_at_the_spends_moment_blocks_it_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Recorded before its coin's block time, so not moved, but the spend's block is dated at that same
    moment (block times needn't increase): at an equal moment the chain event runs first, so the coin
    would be spent before it arrived."""
    _, ledger = db
    _funded(chain, SPENT + timedelta(minutes=30))
    _, out, _ = _withdrawal(chain, SPENT)
    spend = _spend_at(chain, SPENT)
    assert Unchecked(spend, "chain_order", out) in ledger.run().unchecked


def test_an_arrival_whose_link_is_bad_isnt_moved(db: tuple[sqlite3.Connection, Ledger], chain: Chain) -> None:
    """Linked to the stranger's output: its links are left out (`bad_link`), and it keeps its time."""
    conn, ledger = db
    _funded(chain)
    at = FUNDED + timedelta(minutes=30)
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    x = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange)
    ev.add_event(conn, ev.Event("buy", x, FUNDED - timedelta(days=30), 1_000, D("10.00")), at=AT)
    out = ev.add_event(conn, ev.Event("withdrawal", x, at, 1_000, to=chain.wallet), at=AT)
    tr.add_link(conn, out, tr.Link(h(1), 1, 1_000), at=AT)
    run = ledger.run()
    assert Unchecked(out, "bad_link") in run.unchecked
    (kept,) = [e for e in run.inputs if isinstance(e, Transfer) and e.id == str(out)]
    assert (kept.at, kept.raw_at) == (at, None)


def _other_coin(chain: Chain) -> None:
    """The other wallet's coin: output 0 of tx 5, 1,000 sats, in block 100, linked to a buy."""
    chain.tx(
        h(5),
        100,
        FUNDED - timedelta(days=30),
        ((Outpoint(h(98), 0), TxOut(5_000, STRANGER, KEYHASH)),),
        (TxOut(1_000, OTHER_SCRIPT, KEYHASH), TxOut(3_900, STRANGER, KEYHASH)),
    )
    buy = ev.add_event(
        chain.conn, ev.Event("buy", chain.other, FUNDED - timedelta(days=30), 1_000, D("10.00")), at=AT
    )
    tr.add_link(chain.conn, buy, tr.Link(h(5), 0, 1_000), at=AT)


@pytest.mark.parametrize("minutes", [10, 60], ids=["between", "at-the-withdrawal"])
def test_a_move_past_a_chain_deposit_into_its_exchange_blocks_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, minutes: int
) -> None:
    """The other wallet deposits into the exchange in a later block than the coin's, dated between the
    coin's block and the withdrawal, or at the withdrawal's time (at a tie the chain event ran first):
    moving the withdrawal before the deposit would change which of the
    exchange's lots it takes (§3), so it blocks, naming the deposit."""
    _, ledger = db
    _funded(chain)
    _other_coin(chain)
    x, out, _ = _withdrawal(chain, SPENT + timedelta(minutes=30))
    when = FUNDED + timedelta(minutes=minutes)
    chain.tx(
        h(6),
        145,
        when,
        ((Outpoint(h(5), 0), TxOut(1_000, OTHER_SCRIPT, KEYHASH)),),
        (TxOut(990, STRANGER, KEYHASH),),
    )
    deposit = ev.add_event(
        chain.conn, ev.Event("deposit", chain.other, when, 990, to=x, fee_sats=10, txid=h(6)), at=AT
    )
    run = ledger.run()
    assert Unchecked(out, "arrival_order", deposit) in run.unchecked
    assert all(e.id != str(out) or e.raw_at is None for e in run.inputs if isinstance(e, Transfer))


def test_a_move_before_an_earlier_blocks_wallet_spend_dated_later_blocks_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Block times needn't increase: a wallet spend in block 130, dated after the coin's block 140,
    ran before the withdrawal at its recorded time; moved to the coin's block time it would run before
    that spend, against the chain's order in the wallet, so it blocks, naming the spend."""
    _, ledger = db
    _funded(chain)
    chain.tx(
        h(7),
        100,
        FUNDED - timedelta(days=30),
        ((Outpoint(h(97), 0), TxOut(5_000, STRANGER, KEYHASH)),),
        (TxOut(1_000, WALLET_SCRIPT, KEYHASH), TxOut(3_900, STRANGER, KEYHASH)),
    )
    buy = ev.add_event(
        chain.conn, ev.Event("buy", chain.wallet, FUNDED - timedelta(days=30), 1_000, D("10.00")), at=AT
    )
    tr.add_link(chain.conn, buy, tr.Link(h(7), 0, 1_000), at=AT)
    when = FUNDED + timedelta(minutes=10)
    chain.tx(
        h(8),
        130,
        when,
        ((Outpoint(h(7), 0), TxOut(1_000, WALLET_SCRIPT, KEYHASH)),),
        (TxOut(990, STRANGER, KEYHASH),),
    )
    spend = ev.add_event(chain.conn, ev.Event("spend", chain.wallet, when, 990, D("9.90"), txid=h(8)), at=AT)
    _, out, _ = _withdrawal(chain, FUNDED + timedelta(minutes=20))
    assert Unchecked(out, "arrival_order", spend) in ledger.run().unchecked


def test_an_arrival_recorded_between_an_earlier_override_and_the_block_time_isnt_moved_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The move is judged against the raw block time (§2, §6): an arrival recorded after the user's
    earlier override of the coin's block time, but before the block time, keeps its place."""
    conn, ledger = db
    _funded(chain)
    bt.set_block_time(conn, h(1), FUNDED - timedelta(hours=1), made_at=AT)
    at = FUNDED - timedelta(minutes=30)
    _, out, _ = _withdrawal(chain, at)
    run = ledger.run()
    assert run.unchecked == ()
    (kept,) = [e for e in run.inputs if isinstance(e, Transfer) and e.id == str(out)]
    assert (kept.at, kept.raw_at) == (at, None)


def test_a_move_onto_a_coin_with_an_earlier_override_is_recorded_at_the_block_time_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """With the coin's block time overridden an hour earlier, the moved withdrawal runs at the override,
    but is recorded at the earlier of its own time and the block time (§3), not at the override, so a
    choice made between the two isn't late (§6, #485); the engine allows it."""
    conn, ledger = db
    _funded(chain)
    override = FUNDED - timedelta(hours=1)
    bt.set_block_time(conn, h(1), override, made_at=AT)
    _, out, _ = _withdrawal(chain, SPENT + timedelta(minutes=30))
    chain.spend()
    run = ledger.run()
    assert run.unchecked == ()
    (moved,) = [e for e in run.inputs if isinstance(e, Transfer) and e.id == str(out)]
    assert (moved.at, moved.raw_at) == (override, FUNDED)


def test_a_received_coin_of_the_arrivals_own_transaction_doesnt_stop_the_move_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The coin's transaction also pays the wallet an unlinked output, a received coin at the same
    place: the moved withdrawal runs just before it, as the move intends, and nothing blocks."""
    _, ledger = db
    outputs = (
        TxOut(1_000, WALLET_SCRIPT, KEYHASH),
        TxOut(700, WALLET_SCRIPT, KEYHASH),
        TxOut(3_200, STRANGER, KEYHASH),
    )
    receive(chain, h(1), 140, FUNDED, spends=TxOut(5_000, STRANGER, KEYHASH), outputs=outputs)
    _, out, _ = _withdrawal(chain, FUNDED + timedelta(minutes=30))
    run = ledger.run()
    assert run.unchecked == ()
    ids = [e.id for e in run.inputs]
    assert ids.index(str(out)) < ids.index(f"{RECEIVED}{h(1)}:1")


def test_a_move_to_a_later_override_past_an_exchange_sale_blocks_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The user's override puts the coin's start an hour after its block time; the withdrawal, recorded
    20 minutes after the block, would move past a sale on the exchange recorded in between (§3, §6)."""
    conn, ledger = db
    _funded(chain)
    bt.set_block_time(conn, h(1), FUNDED + timedelta(hours=1), made_at=AT)
    x, out, _ = _withdrawal(chain, FUNDED + timedelta(minutes=20))
    sale = ev.add_event(conn, ev.Event("sell", x, FUNDED + timedelta(minutes=40), 100, D("1.00")), at=AT)
    assert Unchecked(out, "arrival_order", sale) in ledger.run().unchecked


def test_a_stale_override_on_a_moves_coin_blocks_rather_than_go_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The coin's transaction is fully linked, so it is no received coin and no chain event of its own:
    only the move uses its start, and an override set against another block (a reorg) blocks there."""
    conn, ledger = db
    _funded(chain)
    conn.execute(
        "INSERT INTO block_time_override (txid, blockhash, at, made_at) VALUES (?, ?, ?, ?)",
        (h(1), h(4242), (FUNDED - timedelta(hours=1)).isoformat(), AT),
    )
    _, out, _ = _withdrawal(chain, FUNDED + timedelta(minutes=30))
    run = ledger.run()
    assert Unchecked(out, "override_stale") in run.unchecked
    assert all(e.id != str(out) or e.raw_at is None for e in run.inputs if isinstance(e, Transfer))


def _second_coin(chain: Chain, when: datetime) -> None:
    """Another coin: output 0 of tx 3, 1,000 sats to the wallet, in block 145 at `when`."""
    chain.tx(
        h(3),
        145,
        when,
        ((Outpoint(h(96), 0), TxOut(5_000, STRANGER, KEYHASH)),),
        (TxOut(1_000, WALLET_SCRIPT, KEYHASH), TxOut(3_900, STRANGER, KEYHASH)),
    )


@pytest.mark.parametrize(
    ("swapped", "exchanges"), [(False, 1), (True, 1), (True, 2)], ids=["in-order", "swapped", "two-exchanges"]
)
def test_two_moves_from_one_exchange_block_only_where_they_reverse_their_order_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, swapped: bool, exchanges: int
) -> None:
    """Two withdrawals from one exchange, recorded at 10:30 and 10:40 past their coins' blocks (10:00 in
    block 140, 10:10 in block 145): each judged at its moved place, both keep their order; linked the
    other way round, the moves would reverse it, so the later-recorded one blocks, naming the other.
    From two exchanges, the wallet takes the coins in the chain's order: nothing blocks."""
    conn, ledger = db
    _funded(chain)
    _second_coin(chain, FUNDED + timedelta(minutes=10))
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    xs = [
        ac.add_tax_account(conn, f"Exchange {n}", "custodial", entity_id=exchange) for n in range(exchanges)
    ]
    for x in xs:
        ev.add_event(conn, ev.Event("buy", x, FUNDED - timedelta(days=30), 2_000, D("20.00")), at=AT)
    first, second = (
        ev.add_event(
            conn, ev.Event("withdrawal", x, FUNDED + timedelta(minutes=m), 1_000, to=chain.wallet), at=AT
        )
        for m, x in ((30, xs[0]), (40, xs[-1]))
    )
    coins = (h(3), h(1)) if swapped else (h(1), h(3))
    for event_id, txid in zip((first, second), coins, strict=True):
        tr.add_link(conn, event_id, tr.Link(txid, 0, 1_000), at=AT)
    unchecked = ledger.run().unchecked
    if swapped and exchanges == 1:
        assert Unchecked(second, "arrival_order", first) in unchecked
    else:
        assert unchecked == ()


def test_a_moves_coin_in_the_same_slot_as_another_transaction_is_refused_t207(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The cache puts the move's coin and the spend's transaction at one position of one block: the run
    refuses the damaged cache rather than order by it."""
    _, ledger = db
    _funded(chain)  # position 1 of block 140
    chain.tx(
        h(7),
        100,
        FUNDED - timedelta(days=30),
        ((Outpoint(h(97), 0), TxOut(5_000, STRANGER, KEYHASH)),),
        (TxOut(1_000, WALLET_SCRIPT, KEYHASH), TxOut(3_900, STRANGER, KEYHASH)),
    )
    buy = ev.add_event(
        chain.conn, ev.Event("buy", chain.wallet, FUNDED - timedelta(days=30), 1_000, D("10.00")), at=AT
    )
    tr.add_link(chain.conn, buy, tr.Link(h(7), 0, 1_000), at=AT)
    chain.tx(
        h(8),
        140,
        FUNDED,
        ((Outpoint(h(7), 0), TxOut(1_000, WALLET_SCRIPT, KEYHASH)),),
        (TxOut(990, STRANGER, KEYHASH),),
        position=1,
    )
    ev.add_event(chain.conn, ev.Event("spend", chain.wallet, FUNDED, 990, D("9.90"), txid=h(8)), at=AT)
    _withdrawal(chain, FUNDED + timedelta(minutes=30))
    with pytest.raises(ImportRefused, match="disagrees with itself"):
        ledger.run()


def test_a_bad_link_across_midnight_blocks_as_a_bad_link_not_a_date(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Linked to the stranger's output and recorded past midnight: the link is what's wrong, so it isn't
    a move's candidate, and blocks as `bad_link`, whose remedy fits."""
    conn, ledger = db
    midnight = datetime(2025, 3, 2, tzinfo=UTC)
    _funded(chain, midnight - timedelta(minutes=20))
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    x = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange)
    ev.add_event(conn, ev.Event("buy", x, midnight - timedelta(days=30), 1_000, D("10.00")), at=AT)
    out = ev.add_event(
        conn, ev.Event("withdrawal", x, midnight + timedelta(minutes=10), 1_000, to=chain.wallet), at=AT
    )
    tr.add_link(conn, out, tr.Link(h(1), 1, 1_000), at=AT)
    unchecked = ledger.run().unchecked
    assert Unchecked(out, "bad_link") in unchecked
    assert Unchecked(out, "arrival_date") not in unchecked


@pytest.mark.parametrize("zone", ["UTC", "Asia/Tokyo"])
def test_an_arrival_dated_before_its_coins_overridden_start_blocks_486(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, zone: str
) -> None:
    """The coin's block is at 23:30 local, the user's override at 00:30 the next day, the withdrawal
    recorded at 23:45: moved to its coin's start it would run after another exchange's buy at 00:15, a
    date earlier, out of date order, which the engine refuses for the whole run. So it blocks as
    `arrival_date` (ADR 0046 §3 names the later date; #486 keeps the earlier one too), leaving only its
    wallet out: the other buy still runs."""
    conn, ledger = db
    settings.set_time_zone(conn, zone)
    block = datetime(2025, 3, 1, 23, 30, tzinfo=ZoneInfo(zone)).astimezone(UTC)
    _funded(chain, block)
    override = bt.set_block_time(conn, h(1), block + timedelta(hours=1), made_at=AT)
    _, out, _ = _withdrawal(chain, block + timedelta(minutes=15))
    other = ac.add_tax_account(conn, "Other", "custodial", entity_id=ac.add_entity(conn, "Other", "exchange"))
    buy = ev.add_event(conn, ev.Event("buy", other, block + timedelta(minutes=45), 1_000, D("10.00")), at=AT)
    run = ledger.run()
    assert run.unchecked == (Unchecked(out, "arrival_date"),)
    assert wallet_txs(run) == []
    assert str(buy) in {e.id for e in run.inputs}
    bt.withdraw_block_time(conn, override, at=AT)  # the text's remedy: the arrival moves, takes its coin
    run = ledger.run()
    assert (run.unchecked, run.blocking) == ((), ())
    (moved,) = [e for e in run.inputs if isinstance(e, Transfer) and e.id == str(out)]
    assert (moved.at, moved.raw_at) == (block, block)
    assert [c.outpoint for c in run.result.coins] == [f"{h(1)}:0"]
