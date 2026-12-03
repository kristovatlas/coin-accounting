"""The E2E harness's reorg chain (`harness.reorg`, #611) against a real regtest node: Bitcoin Core
confirms the co-spend; the reorg invalidates its block, mines a longer chain from the block before it,
and confirms the co-spend again in that chain's first block; a second reorg is refused. Synthetic regtest
data only."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from coinacct.doxx.cospend import looks_like_coinjoin
from harness import cluster as k
from harness import cospend as c
from harness import deposit as d
from harness import payment as p
from harness import reorg as r
from harness import unconfirmed as u
from harness.regtest import RegtestNode, regtest_node


def _block(node: RegtestNode, height: int) -> Any:
    return node.admin("getblock", [node.admin("getblockhash", [height]), 2])


def _sats(btc: float) -> int:
    return round(btc * 100_000_000)


def _outputs(tx: Any) -> list[tuple[int, str]]:
    return [(_sats(o["value"]), o["scriptPubKey"]["hex"]) for o in tx["vout"]]


@pytest.fixture(scope="module")
def node(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RegtestNode]:
    with regtest_node(tmp_path_factory.mktemp("regtest-harness-reorg")) as n:
        yield n


def test_the_chain_then_the_reorg_611(node: RegtestNode) -> None:
    """One node for both stages, in order: the chain as mined, then the same chain after the reorg."""
    ch = r.mine_with_reorg(node)
    assert node.admin("getblockcount") == r.TIP_BEFORE == 103 + d.CONFIRMING_BLOCKS
    fork = _block(node, 102)
    funding = fork["tx"][1]
    assert funding["txid"] == ch.funding_txid
    rest = d.COINBASE_SATS - 2 * r.FUNDING - r.FEE_SATS
    assert _outputs(funding) == [
        (r.FUNDING, r.WALLET.hex()),
        (r.FUNDING, r.UNKNOWN.hex()),
        (rest, d.SPARE.hex()),
    ]
    assert [o["scriptPubKey"]["address"] for o in funding["vout"][:2]] == [
        ch.wallet_address,
        ch.unknown_address,
    ]
    block = _block(node, 103)
    assert block["hash"] == ch.cospend_block
    assert [t["txid"] for t in block["tx"][1:]] == [ch.cospend_txid]
    cospend = block["tx"][1]
    assert [(i["txid"], i["vout"]) for i in cospend["vin"]] == [(ch.funding_txid, 0), (ch.funding_txid, 1)]
    assert _outputs(cospend) == [(2 * r.FUNDING - r.FEE_SATS, d.SPARE.hex())]
    assert not looks_like_coinjoin([s for s, _ in _outputs(cospend)])  # withheld for the reorg alone
    replaced = [node.admin("getblockhash", [h]) for h in range(103, r.TIP_BEFORE + 1)]

    done = r.reorg(node, ch)
    assert done == r.Reorged(r.TIP_AFTER, node.admin("getblockhash", [103]))
    assert node.admin("getblockcount") == r.TIP_AFTER > r.TIP_BEFORE
    assert node.admin("getblockhash", [102]) == fork["hash"]  # the fork: block 102 stays
    for old in replaced:  # every block from the co-spend's on is off the active chain
        assert node.admin("getblock", [old, 1])["confirmations"] == -1
    again = _block(node, 103)
    assert again["hash"] == done.cospend_block != ch.cospend_block
    assert [t["txid"] for t in again["tx"][1:]] == [ch.cospend_txid]
    assert node.admin("getrawmempool") == []
    for height in range(103, r.TIP_AFTER + 1):  # the new blocks pay the reorg's spare script, fees included
        outputs = _block(node, height)["tx"][0]["vout"]
        assert [o["scriptPubKey"]["hex"] for o in outputs if _sats(o["value"]) > 0] == [r.RESPARE.hex()]

    with pytest.raises(RuntimeError, match="once"):
        r.reorg(node, ch)
    assert node.admin("getblockcount") == r.TIP_AFTER


def test_the_scripts_differ_from_each_other_and_the_other_chains_611() -> None:
    mine = {r.WALLET, r.UNKNOWN, r.RESPARE}
    others = {
        u.WALLET,
        u.UNKNOWN,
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
    assert len(mine) == 3
    assert not mine & others


def test_a_node_with_blocks_is_refused_before_anything_is_mined_611(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    with regtest_node(tmp_path_factory.mktemp("regtest-harness-reorg-used")) as n:
        n.mine(1)
        with pytest.raises(ValueError, match="genesis"):
            r.mine_with_reorg(n)
        assert n.admin("getblockcount") == 1
