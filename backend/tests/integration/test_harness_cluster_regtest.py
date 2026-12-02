"""The E2E harness's cluster chain (`harness.cluster`, #611) against a real regtest node: Bitcoin Core
accepts and confirms the hand-built transactions; the payment, the co-spend and the mix spend exactly
the coins the module docstring names; the co-spend doesn't look like a CoinJoin, and the mix does.
Synthetic regtest data only."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from coinacct.doxx.cospend import looks_like_coinjoin, looks_like_mix
from harness import cluster as k
from harness import cospend as c
from harness import deposit as d
from harness import payment as p
from harness.regtest import OP_TRUE_ADDRESS, RegtestNode, regtest_node

Chain = tuple[RegtestNode, k.ClusterChain]


@pytest.fixture(scope="module")
def chain(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Chain]:
    with regtest_node(tmp_path_factory.mktemp("regtest-harness-cluster")) as n:
        yield n, k.mine_with_cluster(n)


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


def _spent(tx: Any) -> list[tuple[str, int]]:
    return [(i["txid"], i["vout"]) for i in tx["vin"]]


def test_the_chain_ends_six_blocks_after_the_mix_611(chain: Chain) -> None:
    node, _ = chain
    assert node.admin("getblockcount") == 105 + d.CONFIRMING_BLOCKS


def test_the_funding_pays_each_address_its_coins_from_block_1s_coinbase_611(chain: Chain) -> None:
    node, ch = chain
    funding = _only_tx(node, 102)
    assert funding["txid"] == ch.funding_txid
    assert _spent(funding) == [(_block(node, 1)["tx"][0]["txid"], 0)]
    funded = [k.A, k.A, k.B, k.B, k.A, k.FOREIGN]
    rest = d.COINBASE_SATS - len(funded) * k.FUNDING - k.FEE_SATS
    assert _outputs(funding) == [*((k.FUNDING, s.hex()) for s in funded), (rest, d.SPARE.hex())]
    addresses = [o["scriptPubKey"]["address"] for o in funding["vout"]]
    assert addresses[0] == addresses[1] == addresses[4] == ch.a_address
    assert addresses[2] == addresses[3] == ch.b_address


def test_the_payment_spends_as_first_coin_to_the_exchange_611(chain: Chain) -> None:
    node, ch = chain
    payment = _only_tx(node, 103)
    assert payment["txid"] == ch.payment_txid
    assert _spent(payment) == [(ch.funding_txid, 0)]
    assert _outputs(payment) == [(k.FUNDING - k.FEE_SATS, k.EXCHANGE.hex())]
    assert payment["vout"][0]["scriptPubKey"]["address"] == ch.exchange_address


def test_the_cospend_spends_as_second_coin_with_bs_first_to_one_output_611(chain: Chain) -> None:
    node, ch = chain
    cospend = _only_tx(node, 104)
    assert cospend["txid"] == ch.cospend_txid
    assert _spent(cospend) == [(ch.funding_txid, 1), (ch.funding_txid, 2)]
    outputs = _outputs(cospend)
    assert outputs == [(2 * k.FUNDING - k.FEE_SATS, d.SPARE.hex())]
    assert not looks_like_coinjoin([s for s, _ in outputs])  # so the cluster rule follows it


def test_the_mix_spends_as_third_coin_with_a_foreign_one_into_three_equal_outputs_611(chain: Chain) -> None:
    node, ch = chain
    mix = _only_tx(node, 105)
    assert mix["txid"] == ch.mix_txid
    assert _spent(mix) == [(ch.funding_txid, 4), (ch.funding_txid, 5)]
    outputs = _outputs(mix)
    assert outputs == [(k.MIXED, k.D.hex()), (k.MIXED, d.SPARE.hex()), (k.MIXED, d.SPARE.hex())]
    assert mix["vout"][0]["scriptPubKey"]["address"] == ch.d_address
    funding = _only_tx(node, 102)["vout"]
    spent_scripts = [funding[vout]["scriptPubKey"]["hex"] for _, vout in _spent(mix)]
    owned = [s in {k.A.hex(), k.B.hex(), k.D.hex()} for s in spent_scripts]
    assert owned == [True, False]  # the wallet's coin at A, and the foreign one
    assert looks_like_mix([s for s, _ in outputs], owned)


def test_no_coin_or_fee_after_block_101_reaches_the_miner_address_611(chain: Chain) -> None:
    """Block 1 and every block after 101 pay the spare script, so the fees too: no spec imports it."""
    node, _ = chain

    def paying(height: int) -> list[str]:  # the scripts of a coinbase's outputs with value
        outputs = _block(node, height)["tx"][0]["vout"]
        return [o["scriptPubKey"]["hex"] for o in outputs if _sats(o["value"]) > 0]

    for height in (1, *range(102, 105 + d.CONFIRMING_BLOCKS + 1)):
        assert paying(height) == [d.SPARE.hex()], height
    miner = node.admin("validateaddress", [OP_TRUE_ADDRESS])["scriptPubKey"]
    for height in range(2, 102):
        assert paying(height) == [miner], height
    fees = {102: k.FEE_SATS, 103: k.FEE_SATS, 104: k.FEE_SATS, 105: k.MIX_FEE_SATS}
    for height, fee in fees.items():  # each fee is in its block's coinbase: nowhere else
        assert _sats(_block(node, height)["tx"][0]["vout"][0]["value"]) == d.COINBASE_SATS + fee


def test_the_scripts_differ_from_each_other_and_the_other_chains_611() -> None:
    mine = {k.A, k.B, k.D, k.EXCHANGE, k.FOREIGN}
    others = {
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
    assert len(mine) == 5
    assert not mine & others


def test_a_node_with_blocks_is_refused_before_anything_is_mined_611(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    with regtest_node(tmp_path_factory.mktemp("regtest-harness-cluster-used")) as n:
        n.mine(1)
        with pytest.raises(ValueError, match="genesis"):
            k.mine_with_cluster(n)
        assert n.admin("getblockcount") == 1
