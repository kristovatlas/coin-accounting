"""The E2E harness's unconfirmed chain (`harness.unconfirmed`, #611) against a real regtest node: Bitcoin
Core accepts and confirms the funding, and accepts the co-spend into its mempool without mining it; the
co-spend spends exactly the two coins the module docstring names. Synthetic regtest data only."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from coinacct.doxx.cospend import looks_like_coinjoin
from harness import cluster as k
from harness import cospend as c
from harness import deposit as d
from harness import payment as p
from harness import unconfirmed as u
from harness.regtest import OP_TRUE_ADDRESS, RegtestNode, regtest_node

Chain = tuple[RegtestNode, u.UnconfirmedChain]


@pytest.fixture(scope="module")
def chain(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Chain]:
    with regtest_node(tmp_path_factory.mktemp("regtest-harness-unconfirmed")) as n:
        yield n, u.mine_with_unconfirmed(n)


def _block(node: RegtestNode, height: int) -> Any:
    return node.admin("getblock", [node.admin("getblockhash", [height]), 2])


def _sats(btc: float) -> int:
    return round(btc * 100_000_000)


def _outputs(tx: Any) -> list[tuple[int, str]]:
    return [(_sats(o["value"]), o["scriptPubKey"]["hex"]) for o in tx["vout"]]


def test_the_chain_ends_six_blocks_after_the_funding_611(chain: Chain) -> None:
    node, _ = chain
    assert node.admin("getblockcount") == 102 + d.CONFIRMING_BLOCKS


def test_the_funding_pays_the_wallet_and_the_unknown_coin_from_block_1s_coinbase_611(chain: Chain) -> None:
    node, ch = chain
    block = _block(node, 102)
    assert len(block["tx"]) == 2  # its coinbase and the funding
    funding = block["tx"][1]
    assert funding["txid"] == ch.funding_txid
    assert [(i["txid"], i["vout"]) for i in funding["vin"]] == [(_block(node, 1)["tx"][0]["txid"], 0)]
    rest = d.COINBASE_SATS - 2 * u.FUNDING - u.FEE_SATS
    assert _outputs(funding) == [
        (u.FUNDING, u.WALLET.hex()),
        (u.FUNDING, u.UNKNOWN.hex()),
        (rest, d.SPARE.hex()),
    ]
    assert [o["scriptPubKey"]["address"] for o in funding["vout"][:2]] == [
        ch.wallet_address,
        ch.unknown_address,
    ]


def test_the_cospend_is_only_in_the_mempool_and_spends_both_coins_611(chain: Chain) -> None:
    node, ch = chain
    assert node.admin("getrawmempool") == [ch.cospend_txid]
    cospend = node.admin("getrawtransaction", [ch.cospend_txid, 1])
    assert "blockhash" not in cospend
    assert [(i["txid"], i["vout"]) for i in cospend["vin"]] == [(ch.funding_txid, 0), (ch.funding_txid, 1)]
    outputs = _outputs(cospend)
    assert outputs == [(2 * u.FUNDING - u.FEE_SATS, d.SPARE.hex())]
    assert not looks_like_coinjoin([s for s, _ in outputs])  # withheld as unconfirmed, not as a likely mix
    for height in range(103, 102 + d.CONFIRMING_BLOCKS + 1):  # no block after the funding holds it
        assert len(_block(node, height)["tx"]) == 1, height


def test_no_coin_or_fee_after_block_101_reaches_the_miner_address_611(chain: Chain) -> None:
    node, _ = chain

    def paying(height: int) -> list[str]:  # the scripts of a coinbase's outputs with value
        outputs = _block(node, height)["tx"][0]["vout"]
        return [o["scriptPubKey"]["hex"] for o in outputs if _sats(o["value"]) > 0]

    for height in (1, *range(102, 102 + d.CONFIRMING_BLOCKS + 1)):
        assert paying(height) == [d.SPARE.hex()], height
    miner = node.admin("validateaddress", [OP_TRUE_ADDRESS])["scriptPubKey"]
    for height in range(2, 102):
        assert paying(height) == [miner], height


def test_the_scripts_differ_from_each_other_and_the_other_chains_611() -> None:
    mine = {u.WALLET, u.UNKNOWN}
    others = {
        k.A,
        k.B,
        k.D,
        k.EXCHANGE,
        k.FOREIGN,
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
    assert len(mine) == 2
    assert not mine & others


def test_a_node_with_blocks_is_refused_before_anything_is_mined_611(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    with regtest_node(tmp_path_factory.mktemp("regtest-harness-unconfirmed-used")) as n:
        n.mine(1)
        with pytest.raises(ValueError, match="genesis"):
            u.mine_with_unconfirmed(n)
        assert n.admin("getblockcount") == 1
