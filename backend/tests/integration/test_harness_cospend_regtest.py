"""The E2E harness's co-spend chain (`harness.cospend`, #411) against a real regtest node: Bitcoin Core
accepts and confirms the hand-built transactions, the funding pays each script its coin, and the
co-spend spends exactly those three coins in one transaction that doesn't look like a CoinJoin.
Synthetic regtest data only."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from coinacct.doxx.cospend import looks_like_coinjoin
from harness import cospend as c
from harness import deposit as d
from harness.regtest import RegtestNode, regtest_node

Chain = tuple[RegtestNode, c.CoSpendChain]


@pytest.fixture(scope="module")
def chain(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Chain]:
    with regtest_node(tmp_path_factory.mktemp("regtest-harness-cospend")) as n:
        yield n, c.mine_with_cospend(n)


def _block(node: RegtestNode, height: int) -> Any:
    return node.admin("getblock", [node.admin("getblockhash", [height]), 2])


def _sats(btc: float) -> int:
    return round(btc * 100_000_000)


def test_the_chain_ends_six_blocks_after_the_cospend_411(chain: Chain) -> None:
    node, _ = chain
    assert node.admin("getblockcount") == 103 + d.CONFIRMING_BLOCKS


def test_the_funding_pays_each_script_its_coin_from_block_1s_coinbase_411(chain: Chain) -> None:
    node, ch = chain
    funding = _block(node, 102)["tx"][1]
    assert funding["txid"] == ch.funding_txid
    coinbase = _block(node, 1)["tx"][0]["txid"]
    assert [(i["txid"], i["vout"]) for i in funding["vin"]] == [(coinbase, 0)]
    assert [(_sats(o["value"]), o["scriptPubKey"]["hex"]) for o in funding["vout"]] == [
        (c.FUNDING[0], c.OWNED.hex()),
        (c.FUNDING[1], c.TAGGED.hex()),
        (c.FUNDING[2], c.UNKNOWN.hex()),
        (d.COINBASE_SATS - sum(c.FUNDING) - c.FUNDING_FEE_SATS, d.SPARE.hex()),
    ]
    addresses = [o["scriptPubKey"]["address"] for o in funding["vout"][:3]]
    assert addresses == [ch.owned_address, ch.tagged_address, ch.unknown_address]


def test_the_cospend_spends_the_three_coins_together_to_one_output_411(chain: Chain) -> None:
    node, ch = chain
    cospend = _block(node, 103)["tx"][1]
    assert cospend["txid"] == ch.cospend_txid
    assert [(i["txid"], i["vout"]) for i in cospend["vin"]] == [(ch.funding_txid, n) for n in range(3)]
    outputs = [(_sats(o["value"]), o["scriptPubKey"]["hex"]) for o in cospend["vout"]]
    assert outputs == [(sum(c.FUNDING) - c.COSPEND_FEE_SATS, d.SPARE.hex())]
    assert not looks_like_coinjoin([s for s, _ in outputs])  # so its suggestions aren't withheld


def test_the_scripts_differ_from_each_other_and_the_deposit_chains_411() -> None:
    scripts = {c.OWNED, c.TAGGED, c.UNKNOWN, d.SPARE, d.WALLET, d.EXCHANGE}
    assert len(scripts) == 6


def test_a_node_with_blocks_is_refused_before_anything_is_mined_411(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    with regtest_node(tmp_path_factory.mktemp("regtest-harness-cospend-used")) as n:
        n.mine(1)
        with pytest.raises(ValueError, match="genesis"):
            c.mine_with_cospend(n)
        assert n.admin("getblockcount") == 1
