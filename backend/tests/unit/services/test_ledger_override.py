"""The user's block time overrides in the ledger (ADR 0046 §6; PLAN §7; THREAT_MODEL T-501, T-503,
T-508): an override sets a chain event's tax date and where its ordering moment starts; the factual
checks keep the block time; one that no longer holds for its transaction's cached block blocks."""

from __future__ import annotations

import functools
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from coinacct.domain.chain import Outpoint, TxOut
from coinacct.services.ledger import Ledger, Unchecked
from coinacct.storage import block_times as bt
from coinacct.storage import events as ev
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader
from coinacct.tax import engine
from tests.unit.services.test_ledger import (
    AT,
    KEYHASH,
    STRANGER,
    WALLET_SCRIPT,
    Chain,
    D,
    _second_spend,
    h,
    wallet_txs,
)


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


LATE = datetime(2025, 3, 2, 0, 10, tzinfo=UTC)  # the first spend's block: just past midnight
EARLY = datetime(2025, 3, 1, 23, 55, tzinfo=UTC)  # the second's, dated before it


def _first_spend(chain: Chain) -> int:
    return _first_spend_at(chain, LATE)


def test_an_override_is_the_remedy_for_a_spend_pushed_past_midnight_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Pushed past midnight by the block before it, the second spend blocks (`chain_date`); the user's
    override of its block time onto the other side of midnight sets its tax date there, and it runs.
    Its recorded time for the factual checks stays the block's (§2)."""
    conn, ledger = db
    chain.bought()
    _first_spend(chain)
    second = _second_spend(chain, EARLY)
    assert ledger.run().unchecked == (Unchecked(second, "chain_date", second - 1),)
    bt.set_block_time(conn, h(3), LATE, made_at=AT)
    run = ledger.run()
    assert run.unchecked == ()
    two = next(w for w in wallet_txs(run) if w.txid == h(3))
    assert two.place == engine.ChainPlace(160, 1, EARLY, LATE)
    assert (two.at, two.on, two.leaving.raw_at) == (LATE, LATE.date(), EARLY)  # type: ignore[union-attr]


def test_an_override_moves_the_tax_date_of_a_spend_with_no_crossing_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """An earlier override: the ordering moment starts there, the tax date is its date."""
    conn, ledger = db
    chain.bought()
    spend = chain.spend()
    block = datetime(2025, 3, 1, 12, tzinfo=UTC)
    override = block - timedelta(hours=2)
    bt.set_block_time(conn, h(2), override, made_at=AT)
    run = ledger.run()
    assert run.unchecked == ()
    [w] = wallet_txs(run)
    assert (w.leaving.id, w.at, w.place) == (str(spend), override, engine.ChainPlace(150, 1, block, override))  # type: ignore[union-attr]
    assert (w.on, w.leaving.raw_at) == (override.date(), block)  # type: ignore[union-attr]  # §6: the block's


def test_an_override_set_against_another_block_blocks_rather_than_go_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A reorg moved the transaction: the override isn't applied to the new block's time, nor dropped."""
    conn, ledger = db
    chain.bought()
    spend = chain.spend()
    conn.execute(
        "INSERT INTO block_time_override (txid, blockhash, at, made_at) VALUES (?, ?, ?, ?)",
        (h(2), h(4242), "2025-03-01T11:00:00+00:00", AT),
    )
    run = ledger.run()
    assert run.unchecked == (Unchecked(spend, "override_stale"),)
    assert wallet_txs(run) == []


def test_an_override_out_of_range_blocks_t408(db: tuple[sqlite3.Connection, Ledger], chain: Chain) -> None:
    """The write refuses it; a row that got past (the cached block time moved) is checked on every run."""
    conn, ledger = db
    chain.bought()
    spend = chain.spend()
    conn.execute(
        "INSERT INTO block_time_override (txid, blockhash, at, made_at) VALUES (?, ?, ?, ?)",
        (h(2), h(10_150), "2025-03-01T09:59:59+00:00", AT),
    )
    assert ledger.run().unchecked == (Unchecked(spend, "override_stale"),)


def test_a_withdrawn_override_no_longer_applies(db: tuple[sqlite3.Connection, Ledger], chain: Chain) -> None:
    conn, ledger = db
    chain.bought()
    chain.spend()
    held = bt.set_block_time(conn, h(2), datetime(2025, 3, 1, 11, tzinfo=UTC), made_at=AT)
    bt.withdraw_block_time(conn, held, at=AT)
    [w] = wallet_txs(ledger.run())
    assert w.place is not None and w.place.override is None


def _first_spend_at(chain: Chain, when: datetime) -> int:
    """`_first_spend`'s transaction, confirmed in block 150 at `when`."""
    first = chain.tx(
        h(2),
        150,
        when,
        ((Outpoint(h(1), 0), TxOut(1_000, WALLET_SCRIPT, KEYHASH)),),
        (TxOut(600, STRANGER, KEYHASH), TxOut(390, WALLET_SCRIPT, KEYHASH)),
    )
    return ev.add_event(
        chain.conn, ev.Event("spend", chain.wallet, when, 600, D("30.00"), txid=first.txid), at=AT
    )


def test_an_override_that_pushes_the_next_spend_past_midnight_blocks_it_naming_the_overridden_479(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """ADR 0046 §1, §6: the first spend's override (past midnight) sets its ordering moment, and the
    second spend, in the next block but dated before midnight, can't run before it: pushed onto the next
    day, it blocks (`chain_date`), naming the first spend, whose overridden moment set its own."""
    conn, ledger = db
    chain.bought()
    first = _first_spend_at(chain, datetime(2025, 3, 1, 23, 50, tzinfo=UTC))
    second = _second_spend(chain, datetime(2025, 3, 1, 23, 55, tzinfo=UTC))
    baseline = ledger.run()
    assert baseline.blocking == ()  # without the override, both run on 1 March, nothing blocks
    traced = {w.txid for w in wallet_txs(baseline)}
    assert traced == {h(2), h(3)}  # (#597) so the check that the wallet is left out means something
    bt.set_block_time(conn, h(2), datetime(2025, 3, 2, 0, 20, tzinfo=UTC), made_at=AT)
    run = ledger.run()
    assert run.blocking == (Unchecked(second, "chain_date", first),)
    assert wallet_txs(run) == []  # the wallet is left out
    # the remedy the block names is the first spend's override (#597). Replace it with one that keeps it
    # before midnight, and the block clears:
    bt.set_block_time(conn, h(2), datetime(2025, 3, 1, 23, 52, tzinfo=UTC), made_at=AT)
    run = ledger.run()
    assert (run.blocking, {w.txid for w in wallet_txs(run)}) == ((), traced)
    # or, the blocking override back again, withdraw it, and the block clears too
    again = bt.set_block_time(conn, h(2), datetime(2025, 3, 2, 0, 20, tzinfo=UTC), made_at=AT)
    assert ledger.run().blocking == (Unchecked(second, "chain_date", first),)
    bt.withdraw_block_time(conn, again, at=AT)
    run = ledger.run()
    assert (run.blocking, {w.txid for w in wallet_txs(run)}) == ((), traced)


def test_an_override_that_pushes_the_next_spend_past_an_off_chain_event_blocks_it_479(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """ADR 0046 §1: the second spend's window runs from its own block time to the moment the first
    spend's later override pushes it to; an off-chain event of its wallet inside it (a buy with no
    transaction, at 13:00) would run on the wrong side of it, so it blocks (`chain_order`, naming it).
    The same day: no `chain_date`. The buy is no crossing for the first spend, though between its block
    time and its override: its own window starts at the override (ADR 0046 §6)."""
    conn, ledger = db
    chain.bought()
    _first_spend_at(chain, datetime(2025, 3, 1, 12, tzinfo=UTC))
    second = _second_spend(chain, datetime(2025, 3, 1, 12, 10, tzinfo=UTC))
    buy = ev.add_event(
        conn, ev.Event("buy", chain.wallet, datetime(2025, 3, 1, 13, tzinfo=UTC), 500, D("5.00")), at=AT
    )
    baseline = ledger.run()
    assert baseline.blocking == ()  # the buy is after both: nothing crosses it, nothing blocks
    assert {w.txid for w in wallet_txs(baseline)} == {h(2), h(3)}  # (#597) traced, until the override
    bt.set_block_time(conn, h(2), datetime(2025, 3, 1, 13, 30, tzinfo=UTC), made_at=AT)
    run = ledger.run()
    assert run.blocking == (Unchecked(second, "chain_order", buy),)
    assert wallet_txs(run) == []  # the wallet is left out
