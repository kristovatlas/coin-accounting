"""The sell planner after a real sync (PLAN §5, M4; T-511): an imported address paid twice on a regtest
node. One payment is recorded as a withdrawal from an exchange, so its coin is doxxed to it, certainly,
and the other by address reuse. The other also spends a coin tagged to the exchange, once the graph has
cached it, and as a receipt that is only suggested.
The node's wallet is used only as the harness user, to make the payments. Synthetic regtest data only."""

from __future__ import annotations

import functools
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from coinacct.domain.chain import Outpoint
from coinacct.services import chain_sync, imports
from coinacct.services.doxx import Planner, Suggestion
from coinacct.services.graph import Graph
from coinacct.storage import accounts as ac
from coinacct.storage import events as ev
from coinacct.storage.accounts import ME
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import DataDir, open_data_dir
from coinacct.storage.db import open_db, open_reader
from harness.regtest import RegtestNode, regtest_node
from tests.integration.conftest import app_client

# A fixed regtest address no wallet here owns (the BIP173 test vector), so its outputs stay unspent.
OUTSIDE = "bcrt1qw508d6qejxtdg4y5r3zarvary0c5xw7kygt080"
AT = "2026-11-29T12:00:00+00:00"


@pytest.fixture(scope="module")
def node(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RegtestNode]:
    with regtest_node(tmp_path_factory.mktemp("regtest-doxx"), extra_args=["-fallbackfee=0.0001"]) as n:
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


def test_a_recorded_withdrawal_doxxes_its_coin_and_a_cached_receipt_is_suggested_t511(
    node: RegtestNode, conn: sqlite3.Connection, data: DataDir
) -> None:
    rpc = app_client(node)
    first = node.admin("sendtoaddress", [OUTSIDE, "0.3"])
    second = node.admin("sendtoaddress", [OUTSIDE, "0.2"])
    node.mine(1)
    block = node.admin("getbestblockhash")

    wallet = ac.add_tax_account(conn, "Cold storage", "self_custody")
    exchange = ac.add_entity(conn, "Some exchange", "exchange")
    at_exchange = ac.add_tax_account(conn, "At the exchange", "custodial", entity_id=exchange)
    imports.import_addresses(
        conn, imports.preview_addresses(conn, OUTSIDE), entity_id=ME, tax_account_id=wallet
    )
    chain_sync.at_startup(rpc, conn)
    assert chain_sync.sync(rpc, conn, imports.subjects(conn)).complete
    moment = datetime(2025, 1, 1, tzinfo=UTC)
    ev.add_event(conn, ev.Event("withdrawal", at_exchange, moment, 30_000_000, to=wallet, txid=first), at=AT)

    # The graph caches the second payment; its inputs are the harness's coins, tagged here as the exchange's.
    view = Graph(conn, functools.partial(open_reader, data), rpc).tx(second, block)
    spent = {i.script_hex for i in view.inputs if i.script_hex is not None}
    ac.add_addresses(
        conn, [(s, None) for s in spent], entity_id=exchange, tax_account_id=None, source="manual"
    )
    paid = next(o.n for o in view.outputs if o.address == OUTSIDE)

    plan = Planner(functools.partial(open_reader, data)).plan()
    sets = {(c.utxo.txid, c.utxo.sats): (g.entity_ids, c.links) for g in plan.groups for c in g.coins}
    doxxed, links = sets[(first, 30_000_000)]
    assert doxxed == (exchange,)
    assert [(link.confidence, link.reason) for link in links] == [("certain", "received_from")]
    # The second payment went to the same address: it is doxxed by reuse, from the first's coin, never by
    # the receipt no event records, which is only suggested.
    doxxed, links = sets[(second, 20_000_000)]
    assert doxxed == (exchange,)
    assert [(link.confidence, link.reason, link.txid) for link in links] == [
        ("certain", "address_reuse", first)
    ]
    assert plan.suggestions == (Suggestion(Outpoint(second, paid), exchange, second),)
    assert plan.uncached == (first,)  # the graph never expanded it
