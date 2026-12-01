"""The E2E harness's spend (`harness.spend`, #494) against a real regtest node: Bitcoin Core accepts the
hand-built transaction, confirms it, and the app's spender lookup finds it. Synthetic regtest data only."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from coinacct.chain.spenders import SpendState, spend_of
from coinacct.chain.txs import fetch_tx
from harness.regtest import OP_TRUE_ADDRESS, RegtestNode, regtest_node
from harness.spend import COINBASE_SATS, FEE_SATS, SCRIPT_PUBKEY, Spend, mine_with_spend
from tests.integration.conftest import app_client


@pytest.fixture(scope="module")
def spent(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[RegtestNode, Spend]]:
    with regtest_node(tmp_path_factory.mktemp("regtest-harness-spend")) as n:
        yield n, mine_with_spend(n, 101)


def test_the_spend_is_confirmed_in_the_block_after_the_others_494(spent: tuple[RegtestNode, Spend]) -> None:
    node, spend = spent
    assert node.admin("getblockcount") == 102
    tx = node.admin("getrawtransaction", [spend.spending_txid, 1])
    assert tx["blockhash"] == node.admin("getblockhash", [102])
    assert [(i["txid"], i["vout"]) for i in tx["vin"]] == [(spend.funding_txid, spend.funding_vout)]
    assert len(tx["vout"]) == 1
    out = tx["vout"][0]
    assert out["scriptPubKey"]["hex"] == SCRIPT_PUBKEY.hex()
    assert round(out["value"] * 100_000_000) == COINBASE_SATS - FEE_SATS


def test_the_spent_coin_is_block_1s_coinbase_to_a_script_the_miner_address_isnt_494(
    spent: tuple[RegtestNode, Spend],
) -> None:
    node, spend = spent
    block1 = node.admin("getblock", [node.admin("getblockhash", [1]), 2])
    coinbase = block1["tx"][0]
    assert coinbase["txid"] == spend.funding_txid
    funded = coinbase["vout"][spend.funding_vout]["scriptPubKey"]
    assert funded["hex"] == SCRIPT_PUBKEY.hex()
    assert funded["address"] != OP_TRUE_ADDRESS  # the E2E "Miner" wallet imports that one


def test_the_apps_spender_lookup_finds_the_spend_494(spent: tuple[RegtestNode, Spend]) -> None:
    node, spend = spent
    rpc = app_client(node)
    found = spend_of(rpc, fetch_tx(rpc, spend.funding_txid), spend.funding_vout)
    assert found.state is SpendState.SPENT
    assert found.spending_txid == spend.spending_txid


def test_too_few_blocks_for_maturity_are_refused_494(tmp_path_factory: pytest.TempPathFactory) -> None:
    with regtest_node(tmp_path_factory.mktemp("regtest-harness-spend-short")) as n:
        with pytest.raises(ValueError, match="at least 101"):
            mine_with_spend(n, 100)
        assert n.admin("getblockcount") == 0
