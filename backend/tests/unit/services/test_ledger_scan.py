"""#465: a coin-traced wallet's reports block until the chain sync has scanned its scripts through the
reference tip (`scan_incomplete`; ADR 0048, T-210), online or offline: a coin received in a range not
scanned yet would be missing from its holdings and pool draws."""

from __future__ import annotations

import functools
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from coinacct.services.ledger import Ledger, UncheckedWallet
from coinacct.storage import accounts as ac
from coinacct.storage import tracing as tr
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader
from tests.unit.services.test_ledger import AT, Chain, cover, wallet_txs

ADDED = "0014" + "55" * 20  # synthetic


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


def test_a_wallet_scanned_through_the_tip_doesnt_block(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    chain.bought()
    chain.spend()
    run = db[1].run()
    assert run.unchecked == () and len(wallet_txs(run)) == 1


def test_an_address_added_since_the_scan_blocks_its_wallet_until_scanned_t210(
    db: tuple[sqlite3.Connection, Ledger], chain: Chain
) -> None:
    """A new address renames its bucket, so none of the bucket's scripts count as scanned: the wallet
    blocks, offline too (the run reads the stored coverage), and is left out; a finished scan clears it."""
    conn, ledger = db
    chain.bought()
    chain.spend()
    ac.add_addresses(conn, [(ADDED, None)], entity_id=1, tax_account_id=chain.wallet, source="manual")
    run = ledger.run()
    assert run.unchecked == (UncheckedWallet(chain.wallet, "scan_incomplete"),)
    assert wallet_txs(run) == []
    cover(conn)
    assert ledger.run().unchecked == ()


def test_only_traced_wallets_block(db: tuple[sqlite3.Connection, Ledger], chain: Chain) -> None:
    """A wallet with no tracking start isn't traced (it blocks as such once it has activity); one whose
    method tracing doesn't support is checked, as for the mempool (ADR 0041 §5). (The added address
    shares the wallet's bucket, so the wallet blocks too.)"""
    conn, ledger = db
    untraced = ac.add_tax_account(conn, "Untraced wallet", "self_custody")
    ac.add_addresses(conn, [(ADDED, None)], entity_id=1, tax_account_id=untraced, source="manual")
    unchecked = ledger.run().unchecked
    assert UncheckedWallet(untraced, "scan_incomplete") not in unchecked
    assert UncheckedWallet(chain.wallet, "scan_incomplete") in unchecked  # the shared bucket (#518)
    conn.execute("UPDATE tax_account SET standing_method = 'specific' WHERE id = ?", (untraced,))
    unchecked = ledger.run().unchecked
    assert UncheckedWallet(untraced, "scan_incomplete") in unchecked
    assert UncheckedWallet(chain.wallet, "scan_incomplete") in unchecked  # the shared bucket (#518)


def test_a_wallet_with_no_scripts_doesnt_block(db: tuple[sqlite3.Connection, Ledger], chain: Chain) -> None:
    conn, ledger = db
    empty = ac.add_tax_account(conn, "Empty wallet", "self_custody")
    tr.set_tracking_start(conn, empty, datetime(2020, 1, 1, tzinfo=UTC), at=AT)
    assert ledger.run().unchecked == ()
