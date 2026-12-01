"""The E2E harness's deposit chain (`harness.deposit`, #494) against a real regtest node: Bitcoin Core
accepts and confirms the hand-built transactions at the fixed times, every coin goes where the module
says, and the app's own lookups see the wallet's coin spent by the deposit. Synthetic regtest data only."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from coinacct.chain.spenders import SpendState, spend_of
from coinacct.chain.txs import fetch_tx
from harness import deposit as d
from harness.regtest import OP_TRUE_ADDRESS, RegtestNode, regtest_node
from tests.integration.conftest import app_client

Chain = tuple[RegtestNode, d.Deposit]


@pytest.fixture(scope="module")
def chain(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Chain]:
    with regtest_node(tmp_path_factory.mktemp("regtest-harness-deposit")) as n:
        yield n, d.mine_with_deposit(n)


def _block(node: RegtestNode, height: int) -> Any:
    return node.admin("getblock", [node.admin("getblockhash", [height]), 2])


def _sats(btc: float) -> int:
    return round(btc * 100_000_000)


def test_the_chain_ends_six_blocks_after_the_deposit_494(chain: Chain) -> None:
    node, _ = chain
    assert node.admin("getblockcount") == 103 + d.CONFIRMING_BLOCKS


def test_the_funding_pays_the_wallet_from_block_1s_coinbase_at_its_time_494(chain: Chain) -> None:
    node, dep = chain
    block = _block(node, 102)
    assert block["time"] == int(d.FUNDED_AT.timestamp()) and dep.funded_at == d.FUNDED_AT
    funding = block["tx"][1]
    assert funding["txid"] == dep.funding_txid
    assert [(i["txid"], i["vout"]) for i in funding["vin"]] == [(dep.coinbase_txid, 0)]
    assert _block(node, 1)["tx"][0]["txid"] == dep.coinbase_txid
    assert [(_sats(o["value"]), o["scriptPubKey"]["hex"]) for o in funding["vout"]] == [
        (d.FUNDED_SATS, d.WALLET.hex()),
        (d.COINBASE_SATS - d.FUNDED_SATS - d.FUNDING_FEE_SATS, d.SPARE.hex()),
    ]
    assert funding["vout"][0]["scriptPubKey"]["address"] == dep.wallet_address


def test_the_deposit_pays_the_exchange_the_coin_less_its_fee_at_its_time_494(chain: Chain) -> None:
    node, dep = chain
    block = _block(node, 103)
    assert block["time"] == int(d.DEPOSITED_AT.timestamp()) and dep.deposited_at == d.DEPOSITED_AT
    deposit = block["tx"][1]
    assert deposit["txid"] == dep.deposit_txid
    assert [(i["txid"], i["vout"]) for i in deposit["vin"]] == [(dep.funding_txid, 0)]
    assert [(_sats(o["value"]), o["scriptPubKey"]["hex"]) for o in deposit["vout"]] == [
        (d.FUNDED_SATS - d.DEPOSIT_FEE_SATS, d.EXCHANGE.hex())
    ]
    assert deposit["vout"][0]["scriptPubKey"]["address"] == dep.exchange_address


def test_no_coin_or_fee_after_block_101_reaches_the_miner_address_494(chain: Chain) -> None:
    """Block 1 and every block after 101 pay the spare script, so the fees too: no spec imports it."""
    node, _ = chain

    def paying(height: int) -> list[str]:  # the scripts of a coinbase's outputs with value
        outputs = _block(node, height)["tx"][0]["vout"]
        return [o["scriptPubKey"]["hex"] for o in outputs if _sats(o["value"]) > 0]

    for height in (1, *range(102, 103 + d.CONFIRMING_BLOCKS + 1)):
        assert paying(height) == [d.SPARE.hex()], height
    miner = node.admin("validateaddress", [OP_TRUE_ADDRESS])["scriptPubKey"]
    for height in range(2, 102):
        assert paying(height) == [miner], height
    fees = {102: d.FUNDING_FEE_SATS, 103: d.DEPOSIT_FEE_SATS}
    for height, fee in fees.items():  # each fee is in its block's coinbase: nowhere else
        assert _sats(_block(node, height)["tx"][0]["vout"][0]["value"]) == d.COINBASE_SATS + fee


def test_the_confirming_blocks_are_at_or_just_after_the_deposit_494(chain: Chain) -> None:
    node, _ = chain
    deposited = int(d.DEPOSITED_AT.timestamp())
    for height in range(104, 103 + d.CONFIRMING_BLOCKS + 1):
        assert deposited <= _block(node, height)["time"] <= deposited + d.CONFIRMING_BLOCKS, height


def test_the_three_scripts_differ_494() -> None:
    assert len({d.SPARE, d.WALLET, d.EXCHANGE}) == 3


def test_the_apps_spender_lookup_finds_the_deposit_494(chain: Chain) -> None:
    node, dep = chain
    rpc = app_client(node)
    found = spend_of(rpc, fetch_tx(rpc, dep.funding_txid), 0)
    assert found.state is SpendState.SPENT
    assert found.spending_txid == dep.deposit_txid


def test_a_node_with_blocks_is_refused_before_anything_is_mined_494(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    with regtest_node(tmp_path_factory.mktemp("regtest-harness-deposit-used")) as n:
        n.mine(1)
        with pytest.raises(ValueError, match="genesis"):
            d.mine_with_deposit(n)
        assert n.admin("getblockcount") == 1
