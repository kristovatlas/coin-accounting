"""Wallet transactions no stored event names (ADR 0041 §2, §3; ADR 0046 §1; THREAT_MODEL T-508): the
ledger passes each to the engine as a `WalletTx` with no leaving event, which traces a consolidation
and blocks an unrecorded spend."""

from __future__ import annotations

import dataclasses
import functools
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Literal

import pytest

from coinacct.domain.chain import Outpoint, TxOut
from coinacct.services.ledger import UNNAMED, Ledger, Run, Unchecked, UncheckedCoin
from coinacct.storage import accounts as ac
from coinacct.storage import chain_cache as cc
from coinacct.storage import events as ev
from coinacct.storage import tracing as tr
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader
from coinacct.tax.engine import Untraced, WalletTx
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
MOVED = datetime(2024, 6, 1, 12, tzinfo=UTC)  # the unnamed transaction's block time
COIN = Outpoint(h(1), 0)  # the bought coin: 1,000 sats on the wallet's script (`Chain.bought`)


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


def unnamed(  # noqa: PLR0913 - the transaction, its block, and what the sync records
    chain: Chain,
    outputs: tuple[TxOut, ...],
    *,
    txid: str = h(60),
    height: int = 150,
    cached: bool = True,
    blockhash: str | None = None,
) -> str:
    """A transaction spending the bought coin, recorded by no event, as the chain sync records it: the
    spend's activity row, a receive row for each output paying one of the user's scripts, and
    (`cached`) its cached copy."""
    if cached:
        chain.tx(txid, height, MOVED, ((COIN, TxOut(1_000, WALLET_SCRIPT, KEYHASH)),), outputs)
    block = blockhash or h(10_000 + height)
    rows = [cc.Activity("spend", WALLET_SCRIPT, txid, 0, 1_000, block, height, COIN)]
    rows += [
        cc.Activity("receive", o.script_hex, txid, n, o.sats, block, height)
        for n, o in enumerate(outputs)
        if o.script_hex in {WALLET_SCRIPT, OTHER_SCRIPT}
    ]
    cc.put_activity(chain.conn, rows, chain.tip)
    return f"{UNNAMED}{txid}"


def passed(run: Run) -> list[WalletTx]:
    return [e for e in run.inputs if isinstance(e, WalletTx) and e.id.startswith(UNNAMED)]


def untraced(run: Run) -> list[tuple[str, str]]:
    return [(b.event, b.reason) for b in run.blocking if isinstance(b, Untraced)]


def test_a_consolidation_no_event_records_is_traced_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Every output back to the wallet: the coin's lot moves onto the new coin, less the fee, and a
    later spend of that coin takes it (§2)."""
    conn, ledger = db
    buy = chain.bought()
    key = unnamed(chain, (TxOut(990, WALLET_SCRIPT, KEYHASH),))
    run = ledger.run()
    assert run.unchecked == () and untraced(run) == []
    (tx,) = passed(run)
    assert (tx.id, tx.account, tx.txid, tx.leaving, tx.on, tx.at, tx.sats) == (
        key,
        str(chain.wallet),
        h(60),
        None,
        MOVED.date(),
        MOVED,
        1_000,
    )
    assert [o.account for o in tx.outputs] == [str(chain.wallet)]
    # the consolidated coin is spent later by a recorded spend: its lots are the buy's
    chain.tx(
        h(61),
        160,
        SPENT,
        ((Outpoint(h(60), 0), TxOut(990, WALLET_SCRIPT, KEYHASH)),),
        (TxOut(600, STRANGER, KEYHASH), TxOut(380, WALLET_SCRIPT, KEYHASH)),
    )
    event = ev.Event("spend", chain.wallet, SPENT, 600, D("30.00"), txid=h(61))
    spend = ev.add_event(conn, event, at=AT)
    later = ledger.run()
    assert later.unchecked == () and untraced(later) == []
    assert {a.lot for a in later.result.allocations if a.disposal == str(spend)} == {str(buy)}


def test_an_unrecorded_spend_to_someone_else_blocks_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """An output no event covers (§3): the engine blocks the transaction, named by its txid."""
    _conn, ledger = db
    chain.bought()
    key = unnamed(chain, (TxOut(600, STRANGER, KEYHASH), TxOut(390, WALLET_SCRIPT, KEYHASH)))
    run = ledger.run()
    assert untraced(run) == [(key, "unclassified_output")]


def test_an_unrecorded_move_to_another_wallet_blocks_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A self-transfer no event records: the coin's lots can't cross accounts silently."""
    _conn, ledger = db
    chain.bought()
    key = unnamed(chain, (TxOut(990, OTHER_SCRIPT, KEYHASH),))
    run = ledger.run()
    assert untraced(run) == [(key, "unclassified_output")]


def test_a_transaction_a_stored_event_names_isnt_passed_again(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    _conn, ledger = db
    chain.bought()
    unnamed(chain, (TxOut(600, STRANGER, KEYHASH), TxOut(390, WALLET_SCRIPT, KEYHASH)), txid=h(2))
    ev.add_event(chain.conn, ev.Event("spend", chain.wallet, MOVED, 600, D("30.00"), txid=h(2)), at=AT)
    run = ledger.run()
    assert passed(run) == [] and untraced(run) == []


def test_one_the_cache_doesnt_hold_yet_blocks_its_wallet_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    _conn, ledger = db
    chain.bought()
    unnamed(chain, (TxOut(990, WALLET_SCRIPT, KEYHASH),), cached=False)
    run = ledger.run()
    assert (
        run.unchecked == (UncheckedCoin(chain.wallet, h(60), "no_transaction", spends=True),)
        and passed(run) == []
    )


def test_one_the_cached_copy_contradicts_blocks_as_cache_damage_t408(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The sync recorded it in another block than the cached copy's: no sync mends that."""
    _conn, ledger = db
    chain.bought()
    unnamed(chain, (TxOut(990, WALLET_SCRIPT, KEYHASH),), blockhash=h(77))
    assert UncheckedCoin(chain.wallet, h(60), "cache_mismatch", spends=True) in ledger.run().unchecked


def test_one_whose_recorded_input_spends_no_coin_of_the_wallet_blocks_as_cache_damage_t408(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    conn, ledger = db
    chain.bought()
    unnamed(chain, (TxOut(990, WALLET_SCRIPT, KEYHASH),))
    conn.execute("UPDATE activity SET n = 3 WHERE kind = 'spend' AND txid = ?", (h(60),))
    assert UncheckedCoin(chain.wallet, h(60), "cache_mismatch", spends=True) in ledger.run().unchecked


def test_one_below_the_confirmation_threshold_blocks_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    _conn, ledger = db
    chain.bought()
    unnamed(chain, (TxOut(990, WALLET_SCRIPT, KEYHASH),), height=Chain.TIP_HEIGHT)
    run = ledger.run()
    assert (
        run.unchecked == (UncheckedCoin(chain.wallet, h(60), "unconfirmed", spends=True),)
        and passed(run) == []
    )


def test_one_from_a_wallet_with_an_unsupported_method_blocks_with_or_without_a_start_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    conn, ledger = db
    chain.bought()
    conn.execute("UPDATE tax_account SET standing_method = 'specific' WHERE id = ?", (chain.wallet,))
    tr.clear_tracking_start(conn, chain.wallet, at=AT)
    unnamed(chain, (TxOut(990, WALLET_SCRIPT, KEYHASH),))
    assert UncheckedCoin(chain.wallet, h(60), "other_method", spends=True) in ledger.run().unchecked


def test_a_wallet_without_a_tracking_start_passes_none(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """It blocks already (`no_tracking_start`)."""
    conn, ledger = db
    chain.bought()
    tr.clear_tracking_start(conn, chain.wallet, at=AT)
    unnamed(chain, (TxOut(990, WALLET_SCRIPT, KEYHASH),))
    run = ledger.run()
    assert passed(run) == []
    assert (str(chain.wallet), "no_tracking_start") in untraced(run)


def test_one_whose_moment_would_reach_an_event_of_its_wallet_blocks_adr0046(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A buy of its wallet recorded at its block time: the transaction can't run in chain order."""
    conn, ledger = db
    chain.bought()
    unnamed(chain, (TxOut(990, WALLET_SCRIPT, KEYHASH),))
    at = ev.add_event(conn, ev.Event("buy", chain.wallet, MOVED, 50, D("1.00")), at=AT)
    run = ledger.run()
    assert (
        run.unchecked == (UncheckedCoin(chain.wallet, h(60), "chain_order", at, spends=True),)
        and passed(run) == []
    )


def test_a_wallet_that_never_spent_unrecorded_is_unchanged(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """No spend rows, nothing passed: the slice adds nothing to a wallet whose spends are all recorded."""
    _conn, ledger = db
    chain.bought()
    chain.spend()
    run = ledger.run()
    assert passed(run) == [] and run.unchecked == ()


def test_one_recorded_at_another_height_blocks_as_cache_damage_t408(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Same block, but the sync's row says another height than the copy's place."""
    conn, ledger = db
    chain.bought()
    unnamed(chain, (TxOut(990, WALLET_SCRIPT, KEYHASH),))
    conn.execute("UPDATE activity SET height = 151 WHERE kind = 'spend' AND txid = ?", (h(60),))
    assert UncheckedCoin(chain.wallet, h(60), "cache_mismatch", spends=True) in ledger.run().unchecked


def test_a_burned_output_on_the_wallets_script_is_no_coin_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A provably unspendable output is never a coin (§3), even on one of the user's scripts."""
    _conn, ledger = db
    burn = "6a" + "55" * 20
    ac.add_addresses(chain.conn, [(burn, None)], entity_id=1, tax_account_id=chain.wallet, source="manual")
    cover(chain.conn)
    chain.bought()
    unnamed(chain, (TxOut(980, WALLET_SCRIPT, KEYHASH), TxOut(10, burn, "nulldata")))
    run = ledger.run()
    (tx,) = passed(run)
    assert [o.account for o in tx.outputs] == [str(chain.wallet), None]
    # burned sats with no event recording them: the engine blocks, as for any output no event covers
    assert untraced(run) == [(tx.id, "unclassified_output")]


def test_its_wallet_is_the_one_whose_coin_its_first_input_spends_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Inputs of two wallets, recorded out of vin order: the first input's wallet names it."""
    conn, ledger = db
    chain.bought()
    tr.set_tracking_start(conn, chain.other, datetime(2020, 1, 1, tzinfo=UTC), at=AT)
    block = h(10_000 + 150)
    cc.put_activity(
        conn,
        [
            cc.Activity("spend", WALLET_SCRIPT, h(60), 1, 1_000, block, 150, COIN),
            cc.Activity("spend", OTHER_SCRIPT, h(60), 0, 700, block, 150, Outpoint(h(5), 0)),
        ],
        chain.tip,
    )
    assert UncheckedCoin(chain.other, h(60), "no_transaction", spends=True) in ledger.run().unchecked


@pytest.mark.parametrize("kind", ["buy", "income"])
def test_an_acquisition_naming_it_doesnt_cover_an_unrecorded_spend_t508(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, kind: Literal["buy", "income"]
) -> None:
    """Recorded only as the receiving wallet's acquisition: the spending wallet's coin still leaves with
    no event, so the transaction is passed, and its move to another account blocks."""
    conn, ledger = db
    chain.bought()
    key = unnamed(chain, (TxOut(990, OTHER_SCRIPT, KEYHASH),))
    before = MOVED - timedelta(minutes=1)  # not crossing the block (ADR 0046 §1)
    ev.add_event(conn, ev.Event(kind, chain.other, before, 990, D("30.00"), txid=h(60)), at=AT)
    run = ledger.run()
    assert [k for k, _ in untraced(run)] == [key]


def test_a_custodial_accounts_event_naming_it_doesnt_cover_an_unrecorded_spend_t508(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """Only a self-custody account's leaving event covers a wallet's spend (as `_spends` decides)."""
    conn, ledger = db
    exchange = ac.add_entity(conn, "Exchange", "exchange")
    x = ac.add_tax_account(conn, "Exchange", "custodial", entity_id=exchange)
    chain.bought()
    key = unnamed(chain, (TxOut(600, STRANGER, KEYHASH), TxOut(390, WALLET_SCRIPT, KEYHASH)))
    ev.add_event(conn, ev.Event("buy", x, MOVED - timedelta(days=9), 600, D("20.00")), at=AT)
    ev.add_event(conn, ev.Event("sell", x, MOVED, 600, D("30.00"), txid=h(60)), at=AT)  # a leaving event
    assert untraced(ledger.run()) == [(key, "unclassified_output")]


def test_a_link_to_an_unnamed_transactions_output_is_refused_adr0041(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The consolidation's output holds the consolidated coin's lots (§2.6): a link there would give one
    coin lots from two sources."""
    conn, ledger = db
    chain.bought()
    unnamed(chain, (TxOut(990, WALLET_SCRIPT, KEYHASH),))
    before = MOVED - timedelta(minutes=1)
    buy = ev.add_event(conn, ev.Event("buy", chain.wallet, before, 990, D("9.00")), at=AT)
    tr.add_link(conn, buy, tr.Link(h(60), 0, 990), at=AT)
    assert Unchecked(buy, "bad_link") in ledger.run().unchecked


def test_one_whose_recorded_input_spends_another_coin_blocks_as_cache_damage_t408(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """The sync's row names another coin of the same script than the cached copy's input spends."""
    conn, ledger = db
    chain.bought()
    unnamed(chain, (TxOut(990, WALLET_SCRIPT, KEYHASH),))
    conn.execute("UPDATE activity SET prevout_vout = 7 WHERE kind = 'spend' AND txid = ?", (h(60),))
    assert UncheckedCoin(chain.wallet, h(60), "cache_mismatch", spends=True) in ledger.run().unchecked


@pytest.mark.parametrize("column", ["sats", "script_hex"])
def test_one_whose_recorded_coin_differs_from_the_cached_input_blocks_as_cache_damage_t408(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain, column: str
) -> None:
    """Same account, but the sync's row records another amount or script than the cached copy's input
    spends: the engine would trace the cached coin, not the one the scan saw."""
    conn, ledger = db
    second = "0014" + "55" * 20
    ac.add_addresses(conn, [(second, None)], entity_id=1, tax_account_id=chain.wallet, source="manual")
    cover(conn)
    chain.bought()
    unnamed(chain, (TxOut(990, WALLET_SCRIPT, KEYHASH),))
    rows = cc.activity_for(conn, WALLET_SCRIPT)
    [spent] = [r for r in rows if r.kind == "spend" and r.txid == h(60)]
    conn.execute("DELETE FROM activity WHERE kind = 'spend' AND txid = ?", (h(60),))
    other = (
        dataclasses.replace(spent, sats=999)
        if column == "sats"
        else dataclasses.replace(spent, script_hex=second)
    )
    cc.put_activity(conn, [other], chain.tip)
    assert UncheckedCoin(chain.wallet, h(60), "cache_mismatch", spends=True) in ledger.run().unchecked
