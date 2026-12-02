"""Caching the transactions the stored events and lot links name, against a real regtest node, as the
app's whitelisted user (PLAN §7, M6; ENGINEERING §3.1; THREAT_MODEL T-205, T-207, T-508; #372,
#378): a receive to a self-custody wallet's address and a spend of it are mined, the cache is
cleared, and a chain sync through the real `RpcClient` caches both whole, so the ledger traces the
spend. The node's wallet is used only as the harness user, to make the transactions. Synthetic
regtest data only."""

from __future__ import annotations

import functools
import sqlite3
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from coinacct.services import chain_sync, imports
from coinacct.services.jobs import JobWorker, LastMempool, TipPoller
from coinacct.services.ledger import Ledger, Unchecked, UncheckedCoin, UncheckedWallet
from coinacct.services.named_txs import NamedTxs
from coinacct.storage import accounts as ac
from coinacct.storage import chain_cache as cc
from coinacct.storage import events as ev
from coinacct.storage import tracing as tr
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import DataDir, open_data_dir
from coinacct.storage.db import open_db, open_reader
from coinacct.tax.engine import WalletTx
from harness.regtest import RegtestNode, regtest_node
from tests.integration.conftest import app_client

AT = "2026-10-14T12:00:00+00:00"
# A fixed regtest address no wallet here owns (the BIP173 test vector): the spend pays it.
OUTSIDE = "bcrt1qw508d6qejxtdg4y5r3zarvary0c5xw7kygt080"
RECEIVED = 1_000_000  # sats paid to the wallet
PAID = 990_000  # sats the spend pays OUTSIDE, leaving a 10,000-sat fee


@pytest.fixture(scope="module")
def node(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RegtestNode]:
    with regtest_node(tmp_path_factory.mktemp("regtest-named"), extra_args=["-fallbackfee=0.0001"]) as n:
        n.admin("createwallet", ["harness"])
        n.mine(101, n.admin("getnewaddress"))
        yield n


@pytest.fixture
def data(tmp_path: Path) -> DataDir:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    return open_data_dir(str(d))


@pytest.fixture
def conn(data: DataDir) -> Iterator[sqlite3.Connection]:
    c = open_db(data)
    record_chain(c, "regtest")
    yield c
    c.close()


def block_time(node: RegtestNode, blockhash: str) -> datetime:
    return datetime.fromtimestamp(node.admin("getblockheader", [blockhash])["time"], UTC)


def test_a_sync_caches_a_wallet_spend_whole_and_the_ledger_traces_it_t508(
    node: RegtestNode, conn: sqlite3.Connection, data: DataDir
) -> None:
    rpc = app_client(node)
    own = node.admin("getnewaddress")
    received = node.admin("sendtoaddress", [own, "0.01"])
    [received_in] = node.mine(1)
    raw = node.admin("getrawtransaction", [received, True])
    n = next(o["n"] for o in raw["vout"] if o["scriptPubKey"].get("address") == own)
    unsigned = node.admin("createrawtransaction", [[{"txid": received, "vout": n}], [{OUTSIDE: "0.0099"}]])
    spend = node.admin("sendrawtransaction", [node.admin("signrawtransactionwithwallet", [unsigned])["hex"]])
    [spent_in] = node.mine(1)
    node.mine(10)  # past the confirmation threshold (T-207)

    wallet = ac.add_tax_account(conn, "Wallet", "self_custody")
    script = node.admin("getaddressinfo", [own])["scriptPubKey"]
    ac.add_addresses(conn, [(script, None)], entity_id=1, tax_account_id=wallet, source="manual")
    tr.set_tracking_start(conn, wallet, datetime(2020, 1, 1, tzinfo=UTC), at=AT)
    # recorded a minute before its block, as an exchange's withdrawal is: regtest mines both blocks within
    # a second or so, and an arrival recorded at the spend's block time would block it (ADR 0046 §1, §3)
    bought_at = block_time(node, received_in) - timedelta(minutes=1)
    buy = ev.add_event(conn, ev.Event("buy", wallet, bought_at, RECEIVED, Decimal("10.00")), at=AT)
    tr.add_link(conn, buy, tr.Link(received, n, RECEIVED), at=AT)
    leaving = ev.add_event(
        conn,
        ev.Event("spend", wallet, block_time(node, spent_in), PAID, Decimal("30.00"), txid=spend),
        at=AT,
    )

    assert chain_sync.at_startup(rpc, conn) is None
    first = chain_sync.sync(rpc, conn, [])  # the catch-up, then the named transactions
    assert first.complete and cc.cached_txs(conn, spend) != []
    conn.execute("DELETE FROM tx_cache")  # as if nothing had ever cached them

    ledger = Ledger(functools.partial(open_reader, data))
    before = ledger.run()
    assert Unchecked(leaving, "no_transaction") in before.unchecked

    assert UncheckedWallet(wallet, "scan_incomplete") in before.unchecked  # nothing scanned yet (#465)

    result = chain_sync.sync(rpc, conn, imports.subjects(conn))  # scans the wallet through the tip
    assert result.complete and result.named == NamedTxs(cached=2)
    [copy] = cc.cached_txs(conn, spend)
    assert copy.whole and copy.blockhash == spent_in
    assert copy.confirmations == node.admin("getrawtransaction", [spend, True])["confirmations"]
    [link] = cc.cached_txs(conn, received)
    assert link.whole and link.blockhash == received_in
    # each one's position is its index in Core's own list of the block (ADR 0046 §5)
    for txid, block in ((spend, spent_in), (received, received_in)):
        assert cc.position(conn, txid, block) == node.admin("getblock", [block, 1])["tx"].index(txid)

    after = ledger.run()
    assert (after.unchecked, after.blocking) == ((), ())
    [traced] = [e for e in after.inputs if isinstance(e, WalletTx)]
    assert traced.txid == spend


def test_a_consolidation_no_event_records_is_cached_and_traced_adr0041(
    node: RegtestNode, conn: sqlite3.Connection, data: DataDir
) -> None:
    """The wallet moves its coin to another of its own addresses and nobody records it: the sync sees
    the spend on the wallet's script, caches the transaction, and the ledger traces it as a wallet
    transaction with no leaving event, the buy's lot moving onto the new coin (ADR 0041 §2)."""
    rpc = app_client(node)
    own, other = node.admin("getnewaddress"), node.admin("getnewaddress")
    received = node.admin("sendtoaddress", [own, "0.01"])
    [received_in] = node.mine(1)
    raw = node.admin("getrawtransaction", [received, True])
    n = next(o["n"] for o in raw["vout"] if o["scriptPubKey"].get("address") == own)
    unsigned = node.admin("createrawtransaction", [[{"txid": received, "vout": n}], [{other: "0.0099"}]])
    moved = node.admin("sendrawtransaction", [node.admin("signrawtransactionwithwallet", [unsigned])["hex"]])
    node.mine(11)  # past the confirmation threshold (T-207)

    wallet = ac.add_tax_account(conn, "Wallet", "self_custody")
    scripts = [node.admin("getaddressinfo", [a])["scriptPubKey"] for a in (own, other)]
    ac.add_addresses(conn, [(s, None) for s in scripts], entity_id=1, tax_account_id=wallet, source="manual")
    tr.set_tracking_start(conn, wallet, datetime(2020, 1, 1, tzinfo=UTC), at=AT)
    bought_at = block_time(node, received_in) - timedelta(minutes=1)  # before its coin's block (ADR 0046)
    buy = ev.add_event(conn, ev.Event("buy", wallet, bought_at, RECEIVED, Decimal("10.00")), at=AT)
    tr.add_link(conn, buy, tr.Link(received, n, RECEIVED), at=AT)

    assert chain_sync.at_startup(rpc, conn) is None
    # the scan records the wallet's activity; the named step then caches what it saw spend the coin
    assert chain_sync.sync(rpc, conn, imports.subjects(conn)).complete
    [copy] = cc.cached_txs(conn, moved)
    assert copy.whole

    run = Ledger(functools.partial(open_reader, data)).run()
    assert (run.unchecked, run.blocking) == ((), ())
    [traced] = [e for e in run.inputs if isinstance(e, WalletTx) and e.leaving is None]
    assert (traced.txid, traced.account) == (moved, str(wallet))


def test_an_unconfirmed_payment_to_a_traced_wallet_blocks_it_until_mined_adr0041(
    node: RegtestNode, conn: sqlite3.Connection, data: DataDir
) -> None:
    """ADR 0041 §5, T-207: a payment to a traced wallet that only the mempool holds blocks the wallet
    through the chain jobs' kept mempool pass; once mined past the threshold and synced, it no longer
    does. Through the real poller, subjects and `RpcClient`."""
    rpc = app_client(node)
    own = node.admin("getnewaddress")
    wallet = ac.add_tax_account(conn, "Wallet", "self_custody")
    script = node.admin("getaddressinfo", [own])["scriptPubKey"]
    ac.add_addresses(conn, [(script, None)], entity_id=1, tax_account_id=wallet, source="manual")
    tr.set_tracking_start(conn, wallet, datetime(2020, 1, 1, tzinfo=UTC), at=AT)
    assert chain_sync.at_startup(rpc, conn) is None

    last = LastMempool()
    poller = TipPoller(rpc, conn, JobWorker(), lambda: imports.subjects(conn), mempool=last)
    ledger = Ledger(functools.partial(open_reader, data), last.get)
    poller._sync(threading.Event())
    assert last.get() is not None and ledger.run().unchecked == ()  # nothing pending yet

    paid = node.admin("sendtoaddress", [own, "0.01"])
    poller._sync(threading.Event())
    assert ledger.run().unchecked == (UncheckedCoin(wallet, paid, "unconfirmed"),)

    node.mine(11, OUTSIDE)  # past the confirmation threshold (T-207)
    poller._sync(threading.Event())
    assert ledger.run().unchecked == ()  # mined: the cache holds it, and the pass no longer does


def test_a_mined_reward_linked_as_income_is_cached_placed_and_traced_525_t508(
    node: RegtestNode, conn: sqlite3.Connection, data: DataDir
) -> None:
    """A block's reward paid to the wallet, matured by 100 more blocks and spent: an income linked to the
    coinbase output takes its coin once a sync caches the coinbase and fetches its place, which must be
    its block's first, and the spend draws on the income's lot (#372, #525; ADR 0046 §5; T-508). A
    coinbase has no spent outputs to fetch, so its cached copy is never whole."""
    rpc = app_client(node)
    own = node.admin("getnewaddress")
    [mined_in] = node.mine(1, own)
    coinbase = node.admin("getblock", [mined_in, 2])["tx"][0]
    [n] = [o["n"] for o in coinbase["vout"] if o["scriptPubKey"].get("address") == own]
    reward = int(Decimal(str(coinbase["vout"][n]["value"])) * 100_000_000)  # it halves every 150 blocks
    node.mine(100, OUTSIDE)  # a reward's spend must be mined at least 100 blocks after it
    paid = reward - 10_000  # a 10,000-sat fee
    btc = Decimal(paid) / 100_000_000
    unsigned = node.admin(
        "createrawtransaction", [[{"txid": coinbase["txid"], "vout": n}], [{OUTSIDE: str(btc)}]]
    )
    spend = node.admin("sendrawtransaction", [node.admin("signrawtransactionwithwallet", [unsigned])["hex"]])
    [spent_in] = node.mine(1, OUTSIDE)
    node.mine(10, OUTSIDE)  # past the confirmation threshold (T-207)

    wallet = ac.add_tax_account(conn, "Wallet", "self_custody")
    script = node.admin("getaddressinfo", [own])["scriptPubKey"]
    ac.add_addresses(conn, [(script, None)], entity_id=1, tax_account_id=wallet, source="manual")
    tr.set_tracking_start(conn, wallet, datetime(2020, 1, 1, tzinfo=UTC), at=AT)
    # recorded at its block's time, as a miner's books would, within the link's two hours (ADR 0041 §1)
    mined_at = block_time(node, mined_in)
    income = ev.add_event(conn, ev.Event("income", wallet, mined_at, reward, Decimal("10.00")), at=AT)
    tr.add_link(conn, income, tr.Link(coinbase["txid"], n, reward), at=AT)
    leaving = ev.add_event(
        conn, ev.Event("spend", wallet, block_time(node, spent_in), paid, Decimal("30.00"), txid=spend), at=AT
    )

    assert chain_sync.at_startup(rpc, conn) is None
    assert chain_sync.sync(rpc, conn, imports.subjects(conn)).complete
    [copy] = cc.cached_txs(conn, coinbase["txid"])
    assert copy.coinbase and not copy.whole and copy.blockhash == mined_in
    assert cc.position(conn, coinbase["txid"], mined_in) == 0

    run = Ledger(functools.partial(open_reader, data)).run()
    assert (run.unchecked, run.blocking) == ((), ())
    [traced] = [e for e in run.inputs if isinstance(e, WalletTx)]
    assert (traced.txid, traced.leaving and traced.leaving.id) == (spend, str(leaving))
    [sold] = run.result.allocations
    assert (sold.disposal, sold.lot, sold.sats) == (str(leaving), str(income), paid)
    # the whole reward's basis: the 10,000-sat fee's basis is carried into the sale (ADR 0043)
    assert (sold.basis, sold.proceeds, sold.carried_fee) == (Decimal("10.00"), Decimal("30.00"), 10_000)
