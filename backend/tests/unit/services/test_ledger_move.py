"""ADR 0046 §3's move: an allowed linked arrival recorded after its coin's block time runs just before
its coin's transaction, with its own tax date and the earlier of its two times as its recorded time;
it blocks where its tax date is later than its coin's, or the move would reorder it against another
event of its accounts (THREAT_MODEL T-508, T-501)."""

from __future__ import annotations

import functools
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from coinacct.domain.chain import Outpoint, TxOut
from coinacct.services.ledger import Ledger, Unchecked
from coinacct.storage import accounts as ac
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
    SPENT,
    STRANGER,
    WALLET_SCRIPT,
    Chain,
    D,
    h,
    wallet_txs,
)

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
