"""The E2E harness's payment chain (`harness.payment`, #611) against a real regtest node: Bitcoin Core
accepts and confirms the hand-built transactions, the funding pays the wallet's coin and the
exchange's, the payment pays the exchange with change to the wallet, and the receipt pays the
exchange's coin to the wallet. Synthetic regtest data only."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from harness import cospend as c
from harness import deposit as d
from harness import payment as p
from harness.regtest import OP_TRUE_ADDRESS, RegtestNode, regtest_node

Chain = tuple[RegtestNode, p.PaymentChain]


@pytest.fixture(scope="module")
def chain(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Chain]:
    with regtest_node(tmp_path_factory.mktemp("regtest-harness-payment")) as n:
        yield n, p.mine_with_payment(n)


def _block(node: RegtestNode, height: int) -> Any:
    return node.admin("getblock", [node.admin("getblockhash", [height]), 2])


def _sats(btc: float) -> int:
    return round(btc * 100_000_000)


def _only_tx(node: RegtestNode, height: int) -> Any:
    block = _block(node, height)
    assert len(block["tx"]) == 2  # its coinbase and the harness's transaction
    return block["tx"][1]


def _outputs(tx: Any) -> list[tuple[int, str]]:
    return [(_sats(o["value"]), o["scriptPubKey"]["hex"]) for o in tx["vout"]]


def test_the_chain_ends_six_blocks_after_the_receipt_611(chain: Chain) -> None:
    node, _ = chain
    assert node.admin("getblockcount") == 104 + d.CONFIRMING_BLOCKS


def test_the_funding_pays_the_payer_and_the_exchange_from_block_1s_coinbase_611(chain: Chain) -> None:
    node, ch = chain
    funding = _only_tx(node, 102)
    assert funding["txid"] == ch.funding_txid
    coinbase = _block(node, 1)["tx"][0]["txid"]
    assert [(i["txid"], i["vout"]) for i in funding["vin"]] == [(coinbase, 0)]
    assert _outputs(funding) == [
        (p.FUNDING, p.PAYER.hex()),
        (p.FUNDING, p.EXCHANGE.hex()),
        (d.COINBASE_SATS - 2 * p.FUNDING - p.FEE_SATS, d.SPARE.hex()),
    ]
    addresses = [o["scriptPubKey"]["address"] for o in funding["vout"][:2]]
    assert addresses == [ch.payer_address, ch.exchange_address]


def test_the_payment_pays_the_exchange_with_change_to_the_wallet_611(chain: Chain) -> None:
    node, ch = chain
    payment = _only_tx(node, 103)
    assert payment["txid"] == ch.payment_txid
    assert [(i["txid"], i["vout"]) for i in payment["vin"]] == [(ch.funding_txid, 0)]
    assert _outputs(payment) == [
        (p.PAID, p.EXCHANGE.hex()),
        (p.FUNDING - p.PAID - p.FEE_SATS, p.CHANGE.hex()),
    ]
    assert [o["scriptPubKey"]["address"] for o in payment["vout"]] == [ch.exchange_address, ch.change_address]


def test_the_receipt_pays_the_exchanges_funded_coin_to_the_wallet_611(chain: Chain) -> None:
    node, ch = chain
    receipt = _only_tx(node, 104)
    assert receipt["txid"] == ch.receipt_txid
    assert [(i["txid"], i["vout"]) for i in receipt["vin"]] == [(ch.funding_txid, 1)]
    assert _outputs(receipt) == [(p.FUNDING - p.FEE_SATS, p.RECEIVED.hex())]
    assert receipt["vout"][0]["scriptPubKey"]["address"] == ch.received_address


def test_no_coin_or_fee_after_block_101_reaches_the_miner_address_611(chain: Chain) -> None:
    """Block 1 and every block after 101 pay the spare script, so the fees too: no spec imports it."""
    node, _ = chain

    def paying(height: int) -> list[str]:  # the scripts of a coinbase's outputs with value
        outputs = _block(node, height)["tx"][0]["vout"]
        return [o["scriptPubKey"]["hex"] for o in outputs if _sats(o["value"]) > 0]

    for height in (1, *range(102, 104 + d.CONFIRMING_BLOCKS + 1)):
        assert paying(height) == [d.SPARE.hex()], height
    miner = node.admin("validateaddress", [OP_TRUE_ADDRESS])["scriptPubKey"]
    for height in range(2, 102):
        assert paying(height) == [miner], height
    for height in (102, 103, 104):  # each fee is in its block's coinbase: nowhere else
        assert _sats(_block(node, height)["tx"][0]["vout"][0]["value"]) == d.COINBASE_SATS + p.FEE_SATS


def test_the_scripts_differ_from_each_other_and_the_other_chains_611() -> None:
    scripts = {
        p.PAYER,
        p.CHANGE,
        p.RECEIVED,
        p.EXCHANGE,
        c.OWNED,
        c.TAGGED,
        c.UNKNOWN,
        d.SPARE,
        d.WALLET,
        d.EXCHANGE,
    }
    assert len(scripts) == 10


def test_a_node_with_blocks_is_refused_before_anything_is_mined_611(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    with regtest_node(tmp_path_factory.mktemp("regtest-harness-payment-used")) as n:
        n.mine(1)
        with pytest.raises(ValueError, match="genesis"):
            p.mine_with_payment(n)
        assert n.admin("getblockcount") == 1
