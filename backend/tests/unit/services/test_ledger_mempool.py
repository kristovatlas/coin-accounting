"""Unconfirmed transactions only the mempool holds (ADR 0041 §5; THREAT_MODEL T-207, T-205): the last
mempool pass's activity on a traced wallet's script blocks that wallet, and so does a pass that
couldn't cover one of its scripts."""

from __future__ import annotations

import functools
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from coinacct.chain.mempool import MempoolView, PendingActivity
from coinacct.domain.chain import Outpoint
from coinacct.services.ledger import Ledger, Run, UncheckedCoin, UncheckedWallet
from coinacct.storage import accounts as ac
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader
from tests.unit.services.test_ledger import OTHER_SCRIPT, STRANGER, WALLET_SCRIPT, Chain, h

COIN = Outpoint(h(1), 0)  # the bought coin (`Chain.bought`)


Data = tuple[sqlite3.Connection, Callable[[], sqlite3.Connection]]


@pytest.fixture
def data(tmp_path: Path) -> Iterator[Data]:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    dd = open_data_dir(str(d))
    conn = open_db(dd)
    record_chain(conn, "regtest")
    yield conn, functools.partial(open_reader, dd)
    conn.close()


def run_with(data: Data, view: MempoolView | None) -> Run:
    return Ledger(data[1], lambda: view).run()


def receive(script: str, txid: str = h(70), n: int = 0) -> PendingActivity:
    return PendingActivity("receive", script, txid, n, 2_000)


def spend(txid: str = h(71)) -> PendingActivity:
    return PendingActivity("spend", WALLET_SCRIPT, txid, 0, 1_000, COIN)


def test_an_unconfirmed_receipt_into_a_traced_wallet_blocks_it_t207(data: Data) -> None:
    chain = Chain(data[0])
    chain.bought()
    run = run_with(data, MempoolView((receive(WALLET_SCRIPT),)))
    assert run.unchecked == (UncheckedCoin(chain.wallet, h(70), "unconfirmed"),)


def test_an_unconfirmed_spend_of_a_traced_wallet_blocks_it_as_a_spend_t207(data: Data) -> None:
    """A spend and its change back to the wallet are one block, a spend's."""
    chain = Chain(data[0])
    chain.bought()
    run = run_with(data, MempoolView((receive(WALLET_SCRIPT, h(71), 1), spend())))
    assert run.unchecked == (UncheckedCoin(chain.wallet, h(71), "unconfirmed", spends=True),)


def test_unconfirmed_activity_of_untraced_or_other_scripts_blocks_nothing(data: Data) -> None:
    """A stranger's script, and a wallet with no tracking start (its account's order applies)."""
    conn = data[0]
    chain = Chain(conn)
    untraced = ac.add_tax_account(conn, "Untraced", "self_custody")
    script = "0014" + "66" * 20
    ac.add_addresses(conn, [(script, None)], entity_id=1, tax_account_id=untraced, source="manual")
    chain.bought()
    run = run_with(data, MempoolView((receive(STRANGER), receive(script, h(72)))))
    assert run.unchecked == ()


def test_a_pass_that_couldnt_cover_a_traced_wallets_script_blocks_it_t205(data: Data) -> None:
    chain = Chain(data[0])
    chain.bought()
    run = run_with(data, MempoolView((), frozenset({OTHER_SCRIPT, STRANGER})))
    assert run.unchecked == (UncheckedWallet(chain.other),)


def test_a_pass_whose_gaps_couldnt_be_mapped_blocks_every_traced_wallet_t205(data: Data) -> None:
    chain = Chain(data[0])
    chain.bought()
    run = run_with(data, MempoolView((), None))
    assert run.unchecked == (UncheckedWallet(chain.wallet), UncheckedWallet(chain.other))


def test_no_pass_known_yet_blocks_nothing(data: Data) -> None:
    """Offline, or before the first sync finishes one: the cache is all the run can know."""
    chain = Chain(data[0])
    chain.bought()
    assert run_with(data, None).unchecked == ()
