"""Unconfirmed transactions only the mempool holds (ADR 0041 §5; THREAT_MODEL T-207, T-205): the last
mempool pass's activity on a traced wallet's script blocks that wallet, and so does a script the pass
didn't cover, or no pass holding at the snapshot's tip."""

from __future__ import annotations

import functools
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from coinacct.chain.mempool import UNKNOWN, MempoolView, PendingActivity
from coinacct.domain.chain import Outpoint
from coinacct.services.ledger import Ledger, Run, UncheckedCoin, UncheckedWallet
from coinacct.services.reports import input_hash
from coinacct.storage import accounts as ac
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader
from tests.unit.services.test_ledger import OTHER_SCRIPT, STRANGER, WALLET_SCRIPT, Chain, cover, h

COIN = Outpoint(h(1), 0)  # the bought coin (`Chain.bought`)
BOTH = frozenset({WALLET_SCRIPT, OTHER_SCRIPT})  # every script the traced wallets own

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


def at_tip(
    chain: Chain, pending: tuple[PendingActivity, ...] = (), covered: frozenset[str] | None = BOTH
) -> MempoolView:
    return MempoolView(pending, covered, chain.tip.blockhash)


def receive(script: str, txid: str = h(70), n: int = 0) -> PendingActivity:
    return PendingActivity("receive", script, txid, n, 2_000)


def spend(txid: str = h(71)) -> PendingActivity:
    return PendingActivity("spend", WALLET_SCRIPT, txid, 0, 1_000, COIN)


def test_a_pass_covering_every_script_with_nothing_pending_blocks_nothing(data: Data) -> None:
    chain = Chain(data[0])
    chain.bought()
    assert run_with(data, at_tip(chain)).unchecked == ()


def test_an_unconfirmed_receipt_into_a_traced_wallet_blocks_it_t207(data: Data) -> None:
    chain = Chain(data[0])
    chain.bought()
    run = run_with(data, at_tip(chain, (receive(WALLET_SCRIPT),)))
    assert run.unchecked == (UncheckedCoin(chain.wallet, h(70), "unconfirmed"),)


def test_an_unconfirmed_spend_of_a_traced_wallet_blocks_it_as_a_spend_t207(data: Data) -> None:
    """A spend and its change back to the wallet are one block, a spend's."""
    chain = Chain(data[0])
    chain.bought()
    run = run_with(data, at_tip(chain, (receive(WALLET_SCRIPT, h(71), 1), spend())))
    assert run.unchecked == (UncheckedCoin(chain.wallet, h(71), "unconfirmed", spends=True),)


def test_unconfirmed_activity_of_untraced_or_other_scripts_blocks_nothing(data: Data) -> None:
    """A stranger's script, and a wallet with no tracking start (its account's order applies), which
    needn't be covered either."""
    conn = data[0]
    chain = Chain(conn)
    untraced = ac.add_tax_account(conn, "Untraced", "self_custody")
    script = "0014" + "66" * 20
    ac.add_addresses(conn, [(script, None)], entity_id=1, tax_account_id=untraced, source="manual")
    cover(conn)
    chain.bought()
    run = run_with(data, at_tip(chain, (receive(STRANGER), receive(script, h(72)))))
    assert run.unchecked == ()


def test_a_wallet_whose_method_tracing_doesnt_support_is_checked_too_t207(data: Data) -> None:
    """With no tracking start: it blocks anyway, so its unconfirmed activity is named as well."""
    conn = data[0]
    chain = Chain(conn)
    manual = ac.add_tax_account(conn, "Manual", "self_custody", standing_method="specific")
    script = "0014" + "67" * 20
    ac.add_addresses(conn, [(script, None)], entity_id=1, tax_account_id=manual, source="manual")
    cover(conn)
    chain.bought()
    run = run_with(data, at_tip(chain, (receive(script, h(73)),)))
    assert UncheckedCoin(manual, h(73), "unconfirmed") in run.unchecked
    assert UncheckedWallet(manual) in run_with(data, at_tip(chain, covered=None)).unchecked


def test_a_script_the_pass_didnt_cover_blocks_its_wallet_t205(data: Data) -> None:
    """A subject it refused, or a script added since it ran (a grown window, a new import)."""
    chain = Chain(data[0])
    chain.bought()
    run = run_with(data, at_tip(chain, covered=frozenset({WALLET_SCRIPT, STRANGER})))
    assert run.unchecked == (UncheckedWallet(chain.other),)
    added = "0014" + "68" * 20
    ac.add_addresses(data[0], [(added, None)], entity_id=1, tax_account_id=chain.wallet, source="manual")
    cover(data[0])
    assert run_with(data, at_tip(chain)).unchecked == (UncheckedWallet(chain.wallet),)


@pytest.mark.parametrize(
    "view",
    [
        UNKNOWN,  # online since start-up with no pass finished, or the last sync failed
        MempoolView((), BOTH, h(99)),  # a pass at another tip than the snapshot's
        MempoolView((), BOTH, None),
    ],
)
def test_no_pass_holding_at_the_snapshots_tip_blocks_every_traced_wallet_t207(
    data: Data, view: MempoolView
) -> None:
    chain = Chain(data[0])
    chain.bought()
    assert run_with(data, view).unchecked == (UncheckedWallet(chain.wallet), UncheckedWallet(chain.other))


def test_offline_no_view_blocks_nothing(data: Data) -> None:
    """No chain jobs run: the cache is all the run can know (a stated residual)."""
    chain = Chain(data[0])
    chain.bought()
    assert run_with(data, None).unchecked == ()


def test_the_view_is_read_before_the_snapshot_t207(data: Data) -> None:
    """A pass newer than the snapshot could have dropped a transaction the snapshot doesn't hold yet."""
    conn, reader = data
    chain = Chain(conn)
    chain.bought()
    order: list[str] = []

    def opened() -> sqlite3.Connection:
        order.append("snapshot")
        return reader()

    def view() -> MempoolView:
        order.append("view")
        return at_tip(chain)

    Ledger(opened, view).run()
    assert order == ["view", "snapshot"]


def test_a_run_says_whether_unconfirmed_transactions_were_checked_475(data: Data) -> None:
    """T-207: offline (no chain jobs, so no view) nothing unconfirmed can block, and the run says the
    check was skipped; online it was made, even before a pass (`UNKNOWN` blocks every traced wallet). It
    changes no figure, so it isn't in the input hash (T-503)."""
    chain = Chain(data[0])
    chain.bought()
    offline, online, unknown = run_with(data, None), run_with(data, at_tip(chain)), run_with(data, UNKNOWN)
    assert (offline.mempool_checked, online.mempool_checked, unknown.mempool_checked) == (False, True, True)
    assert input_hash(offline) == input_hash(online)
