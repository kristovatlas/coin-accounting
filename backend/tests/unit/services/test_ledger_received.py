"""Coins received from outside the user's wallets (ADR 0041 §4, ADR 0046 §1, §2; THREAT_MODEL T-508,
T-509): the ledger passes each to the engine as `Received`, in chain order, where it draws from its
wallet's pool if it arrived before the tracking start, and blocks otherwise."""

from __future__ import annotations

import functools
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from coinacct.chain.mempool import MempoolView, PendingActivity
from coinacct.domain.chain import Outpoint, Tx, TxIn, TxOut
from coinacct.services import ledger as ledger_module
from coinacct.services.imports import ImportRefused
from coinacct.services.ledger import Ledger, Run, Unchecked, UncheckedCoin, UncheckedWallet, run_upto
from coinacct.storage import accounts as ac
from coinacct.storage import block_times
from coinacct.storage import chain_cache as cc
from coinacct.storage import events as ev
from coinacct.storage import tracing as tr
from coinacct.storage.chain_state import Tip, record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader
from coinacct.tax.engine import ChainPlace, CoinLot, Received, UnknownBasis, Untraced
from tests.unit.services.test_ledger import (
    AT,
    KEYHASH,
    OTHER_SCRIPT,
    SPENT,
    STRANGER,
    WALLET_SCRIPT,
    Chain,
    cover,
    h,
)

D = Decimal
ARRIVED = datetime(2024, 6, 1, 12, tzinfo=UTC)  # the coin's block time
START = datetime(2024, 7, 1, tzinfo=UTC)  # a tracking start after it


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


def receive(  # noqa: PLR0913 - the coin, its block, and how the transaction pays it
    chain: Chain,
    txid: str = h(50),
    height: int = 120,
    when: datetime = ARRIVED,
    sats: int = 2_000,
    *,
    script: str = WALLET_SCRIPT,
    spends: TxOut | None = None,
    outputs: tuple[TxOut, ...] | None = None,
    cached: bool = True,
) -> str:
    """A transaction from outside paying `sats` to `script` on output 0, as the chain sync records it:
    the scan's activity row, and (`cached`) its cached copy."""
    spent = spends or TxOut(9_000, STRANGER, KEYHASH)
    paid = outputs or (TxOut(sats, script, KEYHASH), TxOut(spent.sats - sats - 10, STRANGER, KEYHASH))
    if cached:
        chain.tx(txid, height, when, ((Outpoint(h(98), 0), spent),), paid)
    cc.put_activity(
        chain.conn,
        [
            cc.Activity("receive", script, txid, n, o.sats, h(10_000 + height), height)
            for n, o in enumerate(paid)
            if o.script_hex == script
        ],
        chain.tip,
    )
    return f"{txid}:0"


def received(run: Run) -> list[Received]:
    return [e for e in run.inputs if isinstance(e, Received)]


def pool(chain: Chain, sats: int = 5_000) -> int:
    """A buy into the wallet linked to no coin: its lots are in the wallet's pool."""
    return ev.add_event(
        chain.conn, ev.Event("buy", chain.wallet, ARRIVED - timedelta(days=30), sats, D("5.00")), at=AT
    )


def test_a_coin_received_before_the_tracking_start_draws_from_the_pool_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    buy = pool(chain)
    coin = receive(chain)
    run = ledger.run()
    assert run.unchecked == () and run.blocking == ()
    (r,) = received(run)
    assert (r.id, r.account, r.outpoint, r.value, r.on, r.at) == (
        f"rx{coin}",
        str(chain.wallet),
        coin,
        2_000,
        ARRIVED.date(),
        ARRIVED,
    )
    # its rank is its output's in the whole transaction's canonical order: the stranger's larger change first
    assert r.place is not None and (r.place.height, r.place.block_time, r.rank) == (120, ARRIVED, 1)
    assert [(d.received, d.lot, d.sats) for d in run.result.draws] == [(f"rx{coin}", str(buy), 2_000)]


def test_a_coin_received_after_the_tracking_start_with_no_link_blocks_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The fixture's tracking start is in 2020: the coin is an unrecorded receipt."""
    _conn, ledger = db
    coin = receive(chain)
    run = ledger.run()
    assert [(b.event, b.reason) for b in run.blocking if isinstance(b, Untraced)] == [
        (f"rx{coin}", "unrecorded_receipt")
    ]


def test_a_pool_short_of_a_received_coin_leaves_a_placeholder_that_blocks_t509(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    pool(chain, 500)
    coin = receive(chain)
    run = ledger.run()
    assert UnknownBasis(f"rx{coin}@@placeholder") in run.blocking
    assert sum(d.sats for d in run.result.draws) == 500


def test_a_spend_of_a_coin_that_drew_from_the_pool_is_traced_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The received coin runs before the spend (an earlier block), so the spend takes the pool's lot."""
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    buy = pool(chain)
    coin = receive(chain, sats=1_000)
    chain.spend(prevout=Outpoint(h(50), 0))
    run = ledger.run()
    assert run.blocking == ()
    assert [a.lot for a in run.result.allocations] == [str(buy)]
    assert coin == f"{h(50)}:0"


def test_holdings_as_of_a_date_take_a_received_coins_draws_from_its_block_466(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """`run_upto`, which the holdings report runs: a cut-off before the coin's block leaves it out, with no
    draws; from its block's date on, it has drawn the pool's lot; once a spend of it has run, the lot holds
    what the spend left (the coin's 1,000 sats less the 600 spent and the 10-sat fee: the change's 390 on
    its coin, with the pool's other 4,000, in the same lot)."""
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    buy = pool(chain)
    coin = receive(chain, sats=1_000)
    chain.spend(prevout=Outpoint(h(50), 0))
    run = ledger.run()
    assert run.blocking == ()
    before = run_upto(run, ARRIVED.date() - timedelta(days=1))
    assert (received(run)[0].on, before.draws, before.coins) == (ARRIVED.date(), (), ())
    assert [(lot.id, lot.sats) for lot in before.holdings] == [(str(buy), 5_000)]
    drawn = [(f"rx{coin}", str(buy), 1_000)]
    day = timedelta(days=1)
    # from the coin's block until the day before the spend: drawn onto the coin, all still held
    for as_of in (ARRIVED.date(), ARRIVED.date() + day, SPENT.date() - day):
        held = run_upto(run, as_of)
        assert [(d.received, d.lot, d.sats) for d in held.draws] == drawn, as_of
        assert held.coins == (CoinLot(coin, str(buy), 1_000),), as_of
        assert [(lot.id, lot.sats) for lot in held.holdings] == [(str(buy), 5_000)], as_of
    # from the spend's date on: the draw stays recorded, the change holds 390 on the same lot, with
    # the pool's other 4,000
    for as_of in (SPENT.date(), SPENT.date() + day):
        after = run_upto(run, as_of)
        assert [(d.received, d.lot, d.sats) for d in after.draws] == drawn, as_of
        assert after.coins == (CoinLot(f"{h(2)}:1", str(buy), 390),), as_of
        assert [(lot.id, lot.sats) for lot in after.holdings] == [(str(buy), 4_390)], as_of
        assert (after.holdings, after.coins) == (run.result.holdings, run.result.coins), as_of


def test_coins_the_wallet_doesnt_receive_from_outside_arent_passed_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A linked coin (its link covers it), a traced spend's change (it holds that spend's lots, §2.6),
    and a coin from a transaction spending the user's own coin aren't received from outside."""
    _conn, ledger = db
    chain.bought()
    cc.put_activity(
        chain.conn, [cc.Activity("receive", WALLET_SCRIPT, h(1), 0, 1_000, h(10_100), 100)], chain.tip
    )
    chain.spend()
    cc.put_activity(
        chain.conn, [cc.Activity("receive", WALLET_SCRIPT, h(2), 1, 390, h(10_150), 150)], chain.tip
    )
    receive(chain, h(51), 160, SPENT + timedelta(hours=1), spends=TxOut(9_000, OTHER_SCRIPT, KEYHASH))
    run = ledger.run()
    assert received(run) == []
    assert run.unchecked == ()


def test_a_receipt_the_cache_doesnt_hold_yet_blocks_its_wallet_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The sync saw it, but its copy isn't cached (or positioned) yet: until it is, the wallet can't be
    traced whole, so it blocks and is left out."""
    _conn, ledger = db
    receive(chain, cached=False)
    run = ledger.run()
    assert run.unchecked == (UncheckedCoin(chain.wallet, h(50), "no_transaction"),)
    assert str(chain.wallet) not in (run.wallets or {})


def test_a_receipt_below_the_confirmation_threshold_blocks_its_wallet_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """It touches a wallet coin, so the report can't count as complete without it (ADR 0041 §5, T-207)."""
    _conn, ledger = db
    receive(chain, height=Chain.TIP_HEIGHT)  # one confirmation
    run = ledger.run()
    assert received(run) == []
    assert run.unchecked == (UncheckedCoin(chain.wallet, h(50), "unconfirmed"),)


@pytest.mark.parametrize("output", ["zero", "unspendable"])
def test_an_unconfirmed_transaction_paying_the_wallet_no_coin_doesnt_block(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, output: str
) -> None:
    """A zero-value or provably unspendable output on its script is no coin (§3): with nothing to trace,
    its confirmations don't matter."""
    conn, ledger = db
    script = WALLET_SCRIPT
    if output == "unspendable":  # the wallet's script is an OP_RETURN one: its outputs are burned
        script = "6a" + "00" * 20
        conn.execute("UPDATE address SET script_hex = ? WHERE script_hex = ?", (script, WALLET_SCRIPT))
    paid = TxOut(0 if output == "zero" else 500, script, KEYHASH if output == "zero" else "nulldata")
    receive(chain, height=Chain.TIP_HEIGHT, script=script, outputs=(paid, TxOut(8_000, STRANGER, KEYHASH)))
    assert not [u for u in ledger.run().unchecked if isinstance(u, UncheckedCoin)]


def test_a_receipt_at_the_confirmation_threshold_runs(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    pool(chain)
    receive(chain, height=Chain.TIP_HEIGHT - 5)  # six confirmations, the default threshold
    run = ledger.run()
    assert run.unchecked == () and len(received(run)) == 1


@pytest.mark.parametrize("second", ["other-block", "other-output"])
def test_activity_rows_the_cached_copy_doesnt_bear_out_block_its_wallet_t207(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, second: str
) -> None:
    """A stale row for the output from another block, or the wallet's row moved onto an output that
    pays someone else: the sync's record can't be trusted. (Two rows for one output in one block can't
    be stored: the activity table's key holds the block.)"""
    conn, ledger = db
    receive(chain)
    if second == "other-block":
        row = cc.Activity("receive", WALLET_SCRIPT, h(50), 0, 2_000, h(77), 125)
        cc.put_activity(conn, [row], chain.tip)
    else:
        conn.execute("UPDATE activity SET n = 1 WHERE txid = ? AND n = 0", (h(50),))
    assert ledger.run().unchecked == (UncheckedCoin(chain.wallet, h(50), "cache_mismatch"),)


def test_two_identical_outputs_to_the_wallet_block_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The canonical order can't tell which of two equal coins draws which lots (§2.3)."""
    _conn, ledger = db
    same = TxOut(2_000, WALLET_SCRIPT, KEYHASH)
    receive(chain, outputs=(same, same, TxOut(4_990, STRANGER, KEYHASH)))
    assert ledger.run().unchecked == (UncheckedCoin(chain.wallet, h(50), "identical_outputs"),)


def test_coins_one_transaction_pays_run_in_their_canonical_rank_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Largest first, whatever the output order."""
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    pool(chain)
    receive(
        chain,
        outputs=(
            TxOut(1_000, WALLET_SCRIPT, KEYHASH),
            TxOut(3_000, OTHER_SCRIPT, KEYHASH),
            TxOut(2_000, WALLET_SCRIPT, KEYHASH),
        ),
    )
    assert [(r.outpoint, r.rank) for r in received(ledger.run())] == [(f"{h(50)}:2", 1), (f"{h(50)}:0", 2)]


def test_a_receipt_whose_moment_would_reach_an_event_of_its_wallet_blocks_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The coin's block is dated half an hour before the block before it: pushed to that block's
    moment, it would pass a buy of its wallet recorded in between, so it blocks naming the buy."""
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    pool(chain)
    receive(chain, h(50), 120, ARRIVED)
    receive(chain, h(51), 130, ARRIVED - timedelta(minutes=30))
    between = ev.add_event(
        conn, ev.Event("buy", chain.wallet, ARRIVED - timedelta(minutes=10), 50, D("1.00")), at=AT
    )
    run = ledger.run()
    assert run.unchecked == (UncheckedCoin(chain.wallet, h(51), "chain_order", between),)
    assert received(run) == []


def test_a_wallet_without_a_tracking_start_passes_no_receipts(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """It blocks already (`no_tracking_start`); its coins aren't passed."""
    conn, ledger = db
    tr.clear_tracking_start(conn, chain.wallet, at=AT)
    receive(chain)
    run = ledger.run()
    assert received(run) == []
    assert [(b.event, b.reason) for b in run.blocking if isinstance(b, Untraced)] == [
        (str(chain.wallet), "no_tracking_start")
    ]
    assert not [u for u in run.unchecked if not isinstance(u, Unchecked)]


@pytest.mark.parametrize("damage", ["block", "height", "sats", "script"])
def test_a_receipt_the_cached_copy_doesnt_bear_out_blocks_its_wallet_t207(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, damage: str
) -> None:
    """The sync recorded the coin in another block than the cached copy's (a reorg the cache hasn't
    caught up with), or the copy doesn't pay the account what the sync recorded: a cached copy never
    changes, so no sync mends it (`cache_mismatch`, T-408)."""
    conn, ledger = db
    receive(chain)
    column = {
        "block": "blockhash = ?",
        "height": "height = ?",
        "sats": "sats = ?",
        "script": "script_hex = ?",
    }[damage]
    value: object = {"block": h(77), "height": 121, "sats": 1_999, "script": OTHER_SCRIPT}[damage]
    conn.execute(f"UPDATE activity SET {column} WHERE txid = ?", (value, h(50)))  # noqa: S608 - a fixed column
    blocked = chain.other if damage == "script" else chain.wallet  # the row now names the other wallet's
    assert ledger.run().unchecked == (UncheckedCoin(blocked, h(50), "cache_mismatch"),)


def test_a_receipt_pushed_onto_another_date_blocks_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    pool(chain)
    receive(chain, h(50), 120, datetime(2024, 6, 2, 0, 5, tzinfo=UTC))
    receive(chain, h(51), 130, datetime(2024, 6, 1, 23, 55, tzinfo=UTC))
    assert ledger.run().unchecked == (UncheckedCoin(chain.wallet, h(51), "chain_date", other_txid=h(50)),)


def test_a_receipt_dated_otherwise_than_its_blocks_other_rows_refuses_the_run_t207(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A receipt and a spend in one block with two block times: the cache is damaged (§5.3)."""
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    chain.bought()
    chain.spend()
    receive(chain, h(50), 150, ARRIVED)  # block 150's time is SPENT, not ARRIVED
    with pytest.raises(
        ImportRefused, match=r"disagrees with itself about a block \(T-408\): remove the user DB's cache"
    ):
        ledger.run()


def test_a_spend_pushed_onto_another_date_by_a_receipt_blocks_naming_its_transaction_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A received coin's block time set the moment, and it is no stored event: the block names its
    transaction instead (ADR 0046 §1: a date block names both)."""
    conn, ledger = db
    chain.bought()
    receive(chain, h(50), 120, datetime(2025, 3, 2, 0, 10, tzinfo=UTC))
    late = datetime(2025, 3, 1, 23, 55, tzinfo=UTC)
    chain.tx(
        h(2),
        150,
        late,
        ((Outpoint(h(1), 0), TxOut(1_000, WALLET_SCRIPT, KEYHASH)),),
        (TxOut(600, STRANGER, KEYHASH), TxOut(390, WALLET_SCRIPT, KEYHASH)),
    )
    spend = ev.add_event(conn, ev.Event("spend", chain.wallet, late, 600, D("30.00"), txid=h(2)), at=AT)
    assert ledger.run().unchecked == (Unchecked(spend, "chain_date", other_txid=h(50)),)


def test_one_transaction_paying_two_traced_wallets_passes_each_its_coin_in_rank_order_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    conn, ledger = db
    for wallet in (chain.wallet, chain.other):
        tr.set_tracking_start(conn, wallet, START, at=AT)
        ev.add_event(conn, ev.Event("buy", wallet, ARRIVED - timedelta(days=30), 5_000, D("5.00")), at=AT)
    paid = (
        TxOut(1_000, WALLET_SCRIPT, KEYHASH),
        TxOut(3_000, OTHER_SCRIPT, KEYHASH),
        TxOut(4_990, STRANGER, KEYHASH),
    )
    chain.tx(h(50), 120, ARRIVED, ((Outpoint(h(98), 0), TxOut(9_000, STRANGER, KEYHASH)),), paid)
    cc.put_activity(
        conn,
        [
            cc.Activity("receive", WALLET_SCRIPT, h(50), 0, 1_000, h(10_120), 120),
            cc.Activity("receive", OTHER_SCRIPT, h(50), 1, 3_000, h(10_120), 120),
        ],
        chain.tip,
    )
    run = ledger.run()
    assert run.unchecked == ()
    assert [(r.account, r.outpoint, r.rank) for r in received(run)] == [
        (str(chain.other), f"{h(50)}:1", 1),
        (str(chain.wallet), f"{h(50)}:0", 2),
    ]


def test_a_transaction_blocking_one_wallet_still_passes_the_others_coin_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The wallet with no tracking start before the coin blocks as an unrecorded receipt in the engine;
    the ledger still passes the other wallet's coin, which draws from its pool."""
    conn, ledger = db
    tr.set_tracking_start(conn, chain.other, START, at=AT)
    ev.add_event(conn, ev.Event("buy", chain.other, ARRIVED - timedelta(days=30), 5_000, D("5.00")), at=AT)
    same = TxOut(1_000, WALLET_SCRIPT, KEYHASH)
    paid = (same, same, TxOut(3_000, OTHER_SCRIPT, KEYHASH), TxOut(3_990, STRANGER, KEYHASH))
    chain.tx(h(50), 120, ARRIVED, ((Outpoint(h(98), 0), TxOut(9_000, STRANGER, KEYHASH)),), paid)
    cc.put_activity(
        conn,
        [
            cc.Activity("receive", WALLET_SCRIPT, h(50), 0, 1_000, h(10_120), 120),
            cc.Activity("receive", WALLET_SCRIPT, h(50), 1, 1_000, h(10_120), 120),
            cc.Activity("receive", OTHER_SCRIPT, h(50), 2, 3_000, h(10_120), 120),
        ],
        chain.tip,
    )
    run = ledger.run()
    assert run.unchecked == (UncheckedCoin(chain.wallet, h(50), "identical_outputs"),)
    assert [(r.account, r.outpoint) for r in received(run)] == [(str(chain.other), f"{h(50)}:2")]
    assert [d.received for d in run.result.draws] == [f"rx{h(50)}:2"]


def test_a_coinbase_paying_a_wallet_is_received_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A miner's reward has no spent outputs to fetch, so its copy is never whole: it is taken as it is."""
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    pool(chain)
    tx = Tx(
        h(60),
        h(10_120),
        Chain.TIP_HEIGHT - 120 + 1,
        int(ARRIVED.timestamp()),
        (TxIn(None, 0xFFFFFFFF),),
        (TxOut(2_000, WALLET_SCRIPT, KEYHASH),),
    )
    cc.put_tx(conn, tx, 120, chain.tip)
    cc.put_position(conn, h(60), h(10_120), 0, chain.tip)
    cc.put_activity(conn, [cc.Activity("receive", WALLET_SCRIPT, h(60), 0, 2_000, h(10_120), 120)], chain.tip)
    run = ledger.run()
    assert run.unchecked == ()
    assert [(r.outpoint, r.place) for r in received(run)] == [(f"{h(60)}:0", ChainPlace(120, 0, ARRIVED))]


def test_a_receipt_into_a_wallet_with_an_unsupported_method_blocks_it_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Even with no spend or linked arrival of its own to block on (ADR 0041 §3)."""
    conn, ledger = db
    conn.execute("UPDATE tax_account SET standing_method = 'specific' WHERE id = ?", (chain.wallet,))
    receive(chain)
    assert UncheckedCoin(chain.wallet, h(50), "other_method") in ledger.run().unchecked


def test_a_receipt_into_a_wallet_with_an_unsupported_method_blocks_it_without_a_tracking_start_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The method, not the tracking start, decides it (§3)."""
    conn, ledger = db
    conn.execute("UPDATE tax_account SET standing_method = 'specific' WHERE id = ?", (chain.wallet,))
    tr.clear_tracking_start(conn, chain.wallet, at=AT)
    receive(chain)
    assert UncheckedCoin(chain.wallet, h(50), "other_method") in ledger.run().unchecked


@pytest.mark.parametrize("how", ["self-transfer", "linked"])
def test_a_receipt_into_a_wallet_with_an_unsupported_method_that_isnt_from_outside_doesnt_block_on_it(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, how: str
) -> None:
    """A self-transfer's output (its leaving event's checks cover it), or a coin linked to an arrival
    (the arrival blocks as `other_method` already): no `UncheckedCoin` for it."""
    conn, ledger = db
    conn.execute("UPDATE tax_account SET standing_method = 'specific' WHERE id = ?", (chain.wallet,))
    if how == "self-transfer":
        receive(chain, spends=TxOut(9_000, OTHER_SCRIPT, KEYHASH))
    else:
        coin = receive(chain)
        buy = ev.add_event(conn, ev.Event("buy", chain.wallet, ARRIVED, 2_000, D("5.00")), at=AT)
        tr.add_link(conn, buy, tr.Link(h(50), 0, 2_000), at=AT)
        assert coin == f"{h(50)}:0"
    assert not [u for u in ledger.run().unchecked if isinstance(u, UncheckedCoin)]


def test_a_provably_unspendable_output_isnt_a_received_coin_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """An OP_RETURN output with value is burned (§3): no coin, so it neither draws nor blocks."""
    conn, ledger = db
    burned = "6a" + "00" * 20
    conn.execute("UPDATE address SET script_hex = ? WHERE script_hex = ?", (burned, WALLET_SCRIPT))
    cover(conn)
    receive(chain, script=burned, outputs=(TxOut(2_000, burned, "nulldata"), TxOut(6_990, STRANGER, KEYHASH)))
    run = ledger.run()
    assert received(run) == [] and run.unchecked == ()
    assert not [b for b in run.blocking if isinstance(b, Untraced) and b.event.startswith("rx")]


def test_a_receipt_isnt_blocked_by_another_wallets_event_its_transaction_also_pays_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A received coin touches its own wallet only: an event of the other wallet the same transaction
    pays, within the coin's pushed window, doesn't block it."""
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    pool(chain)
    receive(chain, h(50), 120, ARRIVED)
    paid = (
        TxOut(1_000, WALLET_SCRIPT, KEYHASH),
        TxOut(1_000, OTHER_SCRIPT, KEYHASH),
        TxOut(6_990, STRANGER, KEYHASH),
    )
    chain.tx(
        h(51),
        130,
        ARRIVED - timedelta(minutes=30),
        ((Outpoint(h(97), 0), TxOut(9_000, STRANGER, KEYHASH)),),
        paid,
    )
    cc.put_activity(conn, [cc.Activity("receive", WALLET_SCRIPT, h(51), 0, 1_000, h(10_130), 130)], chain.tip)
    ev.add_event(conn, ev.Event("buy", chain.other, ARRIVED - timedelta(minutes=10), 50, D("1.00")), at=AT)
    run = ledger.run()
    assert run.unchecked == ()
    assert [r.outpoint for r in received(run)] == [f"{h(50)}:0", f"{h(51)}:0"]


def test_an_output_paying_the_wallet_that_no_row_records_blocks_t207(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Two outputs pay the wallet, but the scan recorded one (its other script was added since, say):
    the other coin would neither draw from the pool nor block, so the transaction blocks, as a scan
    gap the next sync or an earlier start height mends, not as cache damage."""
    conn, ledger = db
    second = "0014" + "55" * 20
    receive(chain, outputs=(TxOut(2_000, WALLET_SCRIPT, KEYHASH), TxOut(3_000, second, KEYHASH)))
    ac.add_addresses(conn, [(second, None)], entity_id=1, tax_account_id=chain.wallet, source="manual")
    cover(conn)
    assert ledger.run().unchecked == (UncheckedCoin(chain.wallet, h(50), "unscanned_output"),)


def test_a_row_naming_another_script_of_the_same_wallet_blocks_as_cache_damage_t207(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Ownership alone isn't enough: the row's script is the output's (T-207)."""
    conn, ledger = db
    second = "0014" + "55" * 20
    ac.add_addresses(conn, [(second, None)], entity_id=1, tax_account_id=chain.wallet, source="manual")
    cover(conn)
    receive(chain)
    conn.execute("UPDATE activity SET script_hex = ? WHERE txid = ?", (second, h(50)))
    assert ledger.run().unchecked == (UncheckedCoin(chain.wallet, h(50), "cache_mismatch"),)


def test_a_zero_value_output_doesnt_block_while_its_transaction_isnt_cached(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """It is no coin (§3), so there's nothing to wait for."""
    _conn, ledger = db
    receive(chain, outputs=(TxOut(0, WALLET_SCRIPT, KEYHASH), TxOut(8_990, STRANGER, KEYHASH)), cached=False)
    assert ledger.run().unchecked == ()


def test_a_reorged_out_receipt_blocks_every_report_t506(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Its pool draw can't be told any more (ADR 0041 §5): the queue marks it as the wallet's (m0019)."""
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    pool(chain)
    receive(chain)
    cc.invalidate_above(conn, cc_tip(119))
    assert ledger.run().reorged_txids == (h(50),)


def test_a_reorged_transaction_the_run_doesnt_depend_on_doesnt_block_t506(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """One only cached (the graph view's), and a received coin's funding transaction: not the wallet's."""
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    pool(chain)
    chain.tx(
        h(55),
        130,
        ARRIVED,
        ((Outpoint(h(98), 0), TxOut(9_000, STRANGER, KEYHASH)),),
        (TxOut(8_990, STRANGER, KEYHASH),),
    )
    cc.invalidate_above(conn, cc_tip(125))
    assert h(55) in cc.pending_review(conn)
    assert ledger.run().reorged_txids == ()


def test_a_reorged_out_links_transaction_blocks_every_report_t506(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A link names a coin whose transaction a reorg removed: no wallet activity marks it, but the run
    depends on it (ADR 0041 §5)."""
    conn, ledger = db
    buy = ev.add_event(conn, ev.Event("buy", chain.wallet, ARRIVED, 2_000, D("5.00")), at=AT)
    tr.add_link(conn, buy, tr.Link(h(56), 0, 2_000), at=AT)
    conn.execute("INSERT INTO review_queue (txid) VALUES (?)", (h(56),))  # unmarked, as a cached-only copy
    assert ledger.run().reorged_txids == (h(56),)


def test_a_linked_output_isnt_checked_as_a_receipt_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Its link accounts for the coin (§4): an output the scan hasn't recorded (no row at all) doesn't
    block the wallet as a receipt when a link covers it; the other, unlinked coin is checked as one."""
    conn, ledger = db
    second = "0014" + "55" * 20
    ac.add_addresses(conn, [(second, None)], entity_id=1, tax_account_id=chain.wallet, source="manual")
    cover(conn)
    receive(chain, outputs=(TxOut(2_000, WALLET_SCRIPT, KEYHASH), TxOut(3_000, second, KEYHASH)))
    bought = ARRIVED - timedelta(minutes=1)  # before its coin's block, so it doesn't cross it (ADR 0046)
    buy = ev.add_event(conn, ev.Event("buy", chain.wallet, bought, 3_000, D("5.00")), at=AT)
    tr.add_link(conn, buy, tr.Link(h(50), 1, 3_000), at=AT)
    assert not [u for u in ledger.run().unchecked if isinstance(u, UncheckedCoin)]


def test_a_receipt_queued_before_m0019_still_blocks_t506(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Queued unmarked (before m0019), then mined again and recorded again: the run draws on it, so it
    blocks."""
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    pool(chain)
    receive(chain)
    conn.execute("INSERT INTO review_queue (txid) VALUES (?)", (h(50),))
    assert ledger.run().reorged_txids == (h(50),)


def test_a_self_spends_output_the_scan_hasnt_recorded_isnt_a_receipt_gap_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """It spends another of the user's wallets' coins: no receipt from outside, and the spend's outputs
    come from the transaction, so an output the scan hasn't recorded misses no coin."""
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    second = "0014" + "55" * 20
    ac.add_addresses(conn, [(second, None)], entity_id=1, tax_account_id=chain.wallet, source="manual")
    cover(conn)
    receive(
        chain,
        spends=TxOut(9_000, OTHER_SCRIPT, KEYHASH),
        outputs=(TxOut(2_000, WALLET_SCRIPT, KEYHASH), TxOut(3_000, second, KEYHASH)),
    )
    assert not [u for u in ledger.run().unchecked if isinstance(u, UncheckedCoin) and u.txid == h(50)]


def test_a_burned_output_the_scan_hasnt_recorded_isnt_a_receipt_gap_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A provably unspendable output on one of the wallet's scripts is never a coin (§3): no row needs
    to record it."""
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    burn = "6a" + "55" * 20
    ac.add_addresses(conn, [(burn, None)], entity_id=1, tax_account_id=chain.wallet, source="manual")
    cover(conn)
    pool(chain)
    receive(chain, outputs=(TxOut(2_000, WALLET_SCRIPT, KEYHASH), TxOut(3_000, burn, "nulldata")))
    assert not [u for u in ledger.run().unchecked if isinstance(u, UncheckedCoin)]


def cc_tip(height: int) -> Tip:
    """The block at `height` on the cached chain, as a fork point."""
    return Tip(h(10_000 + height), height)


def test_a_receipt_both_pending_and_cached_shallow_blocks_once_t207(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A pass from the tip before the one the snapshot holds can still list a transaction the cache has
    since taken at one confirmation: it blocks once, as the first block leaves the wallet out of the
    receipts' checks (ADR 0041 §5)."""
    receive(chain, height=Chain.TIP_HEIGHT)  # one confirmation
    view = MempoolView((PendingActivity("receive", WALLET_SCRIPT, h(50), 0, 2_000),), None, h(1))
    run = Ledger(db[1]._open_reader, lambda: view).run()
    assert run.unchecked.count(UncheckedCoin(chain.wallet, h(50), "unconfirmed")) == 1


def test_an_override_sets_a_received_coins_tax_date_not_its_tracking_test_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """ADR 0046 §6: the override sets the coin's tax date and moment; whether it came before the
    tracking start is still judged by its block time (§2)."""
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    pool(chain)
    receive(chain)
    override = ARRIVED + timedelta(hours=2)
    block_times.set_block_time(conn, h(50), override, made_at=AT)
    run = ledger.run()
    assert run.unchecked == ()
    (r,) = received(run)
    assert (r.on, r.at, r.place) == (override.date(), override, ChainPlace(120, 1, ARRIVED, override))


def test_the_run_carries_coin_tracings_change_log_from_its_snapshot_t503(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """ADR 0041 §5: a link added and removed again leaves no link, but its two log rows are in the run,
    for the report's input hash."""
    conn, ledger = db
    before = ledger.run().tracing_log
    receive(chain, sats=3_000)
    buy = ev.add_event(
        conn, ev.Event("buy", chain.wallet, ARRIVED - timedelta(minutes=1), 2_000, D("4.00")), at=AT
    )
    tr.add_link(conn, buy, tr.Link(h(50), 0, 2_000), at=AT)
    tr.remove_link(conn, buy, h(50), 0, at=AT)
    after = ledger.run().tracing_log
    assert after[: len(before)] == before
    assert [(r.kind, r.subject.startswith(f"{buy}:")) for r in after[len(before) :]] == [
        ("lot_link", True),
        ("lot_link", True),
    ]
    assert after[-1].after == "null"


def test_the_part_of_a_coin_its_link_doesnt_cover_draws_from_the_pool_before_the_tracking_start_293(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A coin of 3,000 sats whose link covers 2,000: the arrival brings its 2,000, and the other 1,000
    draws from the pool, as an unlinked coin's sats do (ADR 0041 §4)."""
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    pooled = pool(chain)
    coin = receive(chain, sats=3_000)
    bought = ARRIVED - timedelta(minutes=1)  # before its coin's block, so it doesn't cross it (ADR 0046)
    buy = ev.add_event(conn, ev.Event("buy", chain.wallet, bought, 2_000, D("4.00")), at=AT)
    tr.add_link(conn, buy, tr.Link(h(50), 0, 2_000), at=AT)
    run = ledger.run()
    assert run.unchecked == () and run.blocking == ()
    assert [(r.outpoint, r.value) for r in received(run)] == [(coin, 3_000)]
    assert [(d.received, d.lot, d.sats) for d in run.result.draws] == [(f"rx{coin}", str(pooled), 1_000)]


def test_the_part_of_a_coin_its_link_doesnt_cover_blocks_after_the_tracking_start_293(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """After the tracking start (the fixture's, in 2020) the uncovered 1,000 sats are an unrecorded
    receipt, which blocks: before, they held no lot at all until spent (ADR 0041 §3, §4)."""
    conn, ledger = db
    coin = receive(chain, sats=3_000)
    bought = ARRIVED - timedelta(minutes=1)
    buy = ev.add_event(conn, ev.Event("buy", chain.wallet, bought, 2_000, D("4.00")), at=AT)
    tr.add_link(conn, buy, tr.Link(h(50), 0, 2_000), at=AT)
    run = ledger.run()
    assert run.unchecked == ()
    assert [(b.event, b.reason, b.detail) for b in run.blocking if isinstance(b, Untraced)] == [
        (
            f"rx{coin}",
            "unrecorded_receipt",
            f"1000 sats of {coin} no link covers, received after the tracking start",
        )
    ]
    assert run.result.draws == ()


def test_a_coin_its_links_cover_whole_draws_nothing_and_blocks_nothing_293(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Two arrivals linked to one coin, 1,000 + 2,000 of its 3,000 sats: covered whole, so no receipt."""
    conn, ledger = db
    receive(chain, sats=3_000)
    bought = ARRIVED - timedelta(minutes=1)
    for sats in (1_000, 2_000):
        buy = ev.add_event(conn, ev.Event("buy", chain.wallet, bought, sats, D("4.00")), at=AT)
        tr.add_link(conn, buy, tr.Link(h(50), 0, sats), at=AT)
    run = ledger.run()
    assert run.unchecked == () and run.blocking == ()
    assert received(run) == []


def test_a_moved_arrival_covers_its_part_before_the_rest_draws_293(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The arrival is recorded half an hour after its coin's block: ADR 0046 §3's move runs it at the
    coin's start, before the coin is received, so only the uncovered 1,000 sats draw from the pool."""
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    pooled = pool(chain)
    coin = receive(chain, sats=3_000)
    buy = ev.add_event(
        conn, ev.Event("buy", chain.wallet, ARRIVED + timedelta(minutes=30), 2_000, D("4.00")), at=AT
    )
    tr.add_link(conn, buy, tr.Link(h(50), 0, 2_000), at=AT)
    run = ledger.run()
    assert run.unchecked == () and run.blocking == ()
    assert [(d.received, d.lot, d.sats) for d in run.result.draws] == [(f"rx{coin}", str(pooled), 1_000)]


def _bought(conn: sqlite3.Connection, chain: Chain, sats: int, link_sats: int, vout: int = 0) -> int:
    """A buy recorded a minute before its coin's block, linked to output `vout` for `link_sats`."""
    buy = ev.add_event(
        conn, ev.Event("buy", chain.wallet, ARRIVED - timedelta(minutes=1), sats, D("4.00")), at=AT
    )
    tr.add_link(conn, buy, tr.Link(h(50), vout, link_sats), at=AT)
    return buy


def test_a_pool_short_of_a_coins_uncovered_part_leaves_a_placeholder_of_that_part_t509(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The pool holds 400 of the 1,000 uncovered sats: the placeholder is the other 600, never the coin's
    whole value."""
    conn, ledger = db
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    pool(chain, 400)
    coin = receive(chain, sats=3_000)
    _bought(conn, chain, 2_000, 2_000)
    run = ledger.run()
    assert sum(d.sats for d in run.result.draws) == 400
    assert UnknownBasis(f"rx{coin}@@placeholder") in run.blocking
    assert [p.sats for p in run.result.placeholders] == [600]


def test_a_partly_linked_coin_below_the_confirmation_threshold_blocks_its_wallet_293(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """As a receipt now, its transaction's checks apply to it (ADR 0041 §5, T-207)."""
    conn, ledger = db
    receive(chain, height=Chain.TIP_HEIGHT, sats=3_000)
    _bought(conn, chain, 2_000, 2_000)
    run = ledger.run()
    assert UncheckedCoin(chain.wallet, h(50), "unconfirmed") in run.unchecked
    assert received(run) == []


def test_a_partly_linked_output_the_scan_didnt_record_blocks_as_unscanned_293(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Judged by its cached value: the scan recorded output 0 but not output 1, which a link covers only
    in part. It blocks rather than hold no lot. A script added after the scan passed that block blocks
    its wallet first, as not scanned through the tip (ADR 0048, #465); with its coverage recorded and the
    row still missing, the transaction blocks as `unscanned_output`."""
    conn, ledger = db
    second = "0014" + "55" * 20
    ac.add_addresses(conn, [(second, None)], entity_id=1, tax_account_id=chain.wallet, source="manual")
    receive(chain, outputs=(TxOut(2_000, WALLET_SCRIPT, KEYHASH), TxOut(3_000, second, KEYHASH)))
    _bought(conn, chain, 1_000, 1_000, vout=1)
    assert ledger.run().unchecked == (UncheckedWallet(chain.wallet, "scan_incomplete"),)
    cover(conn)
    run = ledger.run()
    assert UncheckedCoin(chain.wallet, h(50), "unscanned_output") in run.unchecked


def test_links_over_a_coins_value_leave_it_to_its_arrivals_which_block_293(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Links of 2,000 + 2,000 on a 3,000-sat coin: covered (over), so no receipt; the links block."""
    conn, ledger = db
    receive(chain, sats=3_000)
    _bought(conn, chain, 2_000, 2_000)
    second = _bought(conn, chain, 2_000, 2_000)
    run = ledger.run()
    assert received(run) == []
    assert [(b.event, b.reason) for b in run.blocking if isinstance(b, Untraced)] == [
        (str(second), "bad_link")
    ]


def test_a_row_understating_a_partly_linked_output_blocks_as_a_cache_mismatch_293(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The cached output holds 3,000 sats, a damaged row says 2,000, and links cover 2,000: judged by the
    row, the coin would look covered and its other 1,000 sats would vanish. Judged by the cached value,
    it's a receipt, whose row the cache contradicts (T-408)."""
    conn, ledger = db
    chain.tx(
        h(50),
        120,
        ARRIVED,
        ((Outpoint(h(98), 0), TxOut(9_000, STRANGER, KEYHASH)),),
        (TxOut(3_000, WALLET_SCRIPT, KEYHASH), TxOut(5_990, STRANGER, KEYHASH)),
    )
    cc.put_activity(conn, [cc.Activity("receive", WALLET_SCRIPT, h(50), 0, 2_000, h(10_120), 120)], chain.tip)
    _bought(conn, chain, 2_000, 2_000)
    run = ledger.run()
    assert UncheckedCoin(chain.wallet, h(50), "cache_mismatch") in run.unchecked


def test_a_partly_linked_output_in_a_transaction_the_scan_recorded_nothing_of_blocks_293(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """No row for the transaction at all (the scan hasn't reached its block for this script), but it's
    cached and a link covers its output in part: the ledger can see the shortfall, so it blocks."""
    conn, ledger = db
    chain.tx(
        h(50),
        120,
        ARRIVED,
        ((Outpoint(h(98), 0), TxOut(9_000, STRANGER, KEYHASH)),),
        (TxOut(3_000, WALLET_SCRIPT, KEYHASH), TxOut(5_990, STRANGER, KEYHASH)),
    )
    _bought(conn, chain, 2_000, 2_000)
    run = ledger.run()
    assert UncheckedCoin(chain.wallet, h(50), "unscanned_output") in run.unchecked
    assert received(run) == []


def test_a_partly_linked_output_of_a_spend_of_the_users_own_coin_isnt_blocked_as_unscanned_293(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A transaction spending the user's own coin isn't a receipt from outside (the residual: its leaving
    event's checks cover it, or its wallet blocks already), so no row is missing for it."""
    conn, ledger = db
    chain.tx(
        h(50),
        120,
        ARRIVED,
        ((Outpoint(h(98), 0), TxOut(9_000, WALLET_SCRIPT, KEYHASH)),),
        (TxOut(3_000, WALLET_SCRIPT, KEYHASH), TxOut(5_990, STRANGER, KEYHASH)),
    )
    _bought(conn, chain, 2_000, 2_000)
    run = ledger.run()
    assert not [u for u in run.unchecked if isinstance(u, UncheckedCoin) and u.reason == "unscanned_output"]


def test_a_tracking_start_moved_past_a_received_coin_is_marked_in_the_run_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """ADR 0041 §5: moving the start past a coin that had already arrived reclassifies it (an unrecorded
    receipt becomes a pool draw), so the change is marked, naming the coin."""
    conn, ledger = db
    coin = receive(chain)
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    run = ledger.run()
    last = run.tracing_log[-1]
    assert last.kind == "tracking_start"
    assert [(m.kind, m.subject, m.txid, m.coin_at) for m in run.after_the_fact if m.log == last.id] == [
        ("tracking_start", str(chain.wallet), coin.split(":")[0], ARRIVED)
    ]


@pytest.mark.parametrize("where", ["history", "after_the_fact"])
def test_a_damaged_change_log_row_refuses_the_run_with_its_remedy_t408(
    db: tuple[sqlite3.Connection, Ledger], monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """T-408: coin tracing's change log, read for the input hash and the after-the-fact marks, refuses a
    damaged row with the fixed remedy, never a crash."""
    _conn, ledger = db

    def damaged(*_args: object) -> object:
        raise tr.TracingError(
            "a stored tracking record is damaged (T-408): restore the user DB from a backup"
        )

    target = tr if where == "history" else ledger_module
    monkeypatch.setattr(target, where, damaged)
    with pytest.raises(ImportRefused, match="restore the user DB from a backup"):
        ledger.run()


def test_a_coin_linked_whole_isnt_marked_by_a_tracking_start_moved_past_it_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """ADR 0041 §4, §5: a coin its links cover whole is its link's, so no start classifies it: moving the
    start past it marks nothing, judged by the current links (`Traced.covered`)."""
    conn, ledger = db
    coin = receive(chain)
    buy = ev.add_event(
        conn, ev.Event("buy", chain.wallet, ARRIVED - timedelta(minutes=1), 2_000, D("4.00")), at=AT
    )
    tr.add_link(conn, buy, tr.Link(coin.split(":")[0], 0, 2_000), at=AT)
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    run = ledger.run()
    assert [m for m in run.after_the_fact if m.kind == "tracking_start"] == []


def test_a_coin_linked_in_part_is_marked_by_a_tracking_start_moved_past_it_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """ADR 0041 §4, #293: the part its link doesn't cover is the start's to classify, so moving the start
    past the coin marks it (`_covered` leaves a coin linked in part out of `Traced.covered`)."""
    conn, ledger = db
    coin = receive(chain)
    buy = ev.add_event(
        conn, ev.Event("buy", chain.wallet, ARRIVED - timedelta(minutes=1), 1_000, D("2.00")), at=AT
    )
    tr.add_link(conn, buy, tr.Link(coin.split(":")[0], 0, 1_000), at=AT)
    tr.set_tracking_start(conn, chain.wallet, START, at=AT)
    run = ledger.run()
    last = run.tracing_log[-1]
    assert [(m.kind, m.txid) for m in run.after_the_fact if m.log == last.id] == [
        ("tracking_start", coin.split(":")[0])
    ]
