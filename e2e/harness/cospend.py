"""A co-spend, on the harness's regtest chain, for the co-spend spec (#411). One transaction spends a
coin of the user's wallet together with a coin of an address the spec tags as an exchange's and one of
an address the app doesn't hold, so the graph suggests that last address as either owner's and warns
of a shared spend. Synthetic regtest data only.

The coins sit on anyone-can-spend P2WSH scripts (see `harness.deposit`, whose transaction builder this
uses), distinct from the deposit chain's:
- `OWNED` (`OP_5`): the spec's self-custody wallet imports its address.
- `TAGGED` (`OP_6`): the spec tags its address as an exchange's.
- `UNKNOWN` (`OP_7`): nobody records it; it is the co-spend suggestion.

Blocks:
- block 1 to `SPARE`, blocks 2 to 101 to the miner's address (as `node.mine` does);
- block 102: block 1's coinbase funds the three coins (`FUNDING` sats each, in that order: outputs 0, 1
  and 2), the rest to `SPARE`;
- block 103: the co-spend spends the three coins to `SPARE` (one output, so it doesn't look like a
  CoinJoin);
- blocks 104 to 109, so the co-spend has the app's default six confirmations and more.
Nothing here sets the node's clock: no spec reads these blocks' times.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from harness.deposit import (
    COINBASE_SATS,
    CONFIRMING_BLOCKS,
    OP_2,
    SPARE,
    _address,
    _mine_to_spare,
    _p2wsh,
    _send,
    spend_tx,
)
from harness.regtest import RegtestNode

OP_5: Final = bytes([0x55])
OP_6: Final = bytes([0x56])
OP_7: Final = bytes([0x57])
OWNED: Final = _p2wsh(OP_5)
TAGGED: Final = _p2wsh(OP_6)
UNKNOWN: Final = _p2wsh(OP_7)

FUNDING: Final = (100_000, 60_000, 40_000)  # OWNED's, TAGGED's and UNKNOWN's coins
FUNDING_FEE_SATS: Final = 1_000
COSPEND_FEE_SATS: Final = 1_000


@dataclass(frozen=True)
class CoSpendChain:
    funding_txid: str  # pays OWNED, TAGGED and UNKNOWN at outputs 0, 1 and 2
    cospend_txid: str  # spends all three
    owned_address: str
    tagged_address: str
    unknown_address: str


def mine_with_cospend(node: RegtestNode) -> CoSpendChain:
    """Mine the chain the module docstring describes, on a node with no blocks yet."""
    if node.admin("getblockcount") != 0:
        raise ValueError("the co-spend chain starts from the genesis block")
    (first,) = _mine_to_spare(node, 1)
    node.mine(100)  # blocks 2 to 101: block 1's coinbase is spendable from block 101 on
    coinbase = node.admin("getblock", [first, 1])["tx"][0]
    scripts = (OWNED, TAGGED, UNKNOWN)
    change = COINBASE_SATS - sum(FUNDING) - FUNDING_FEE_SATS
    outputs = [*zip(FUNDING, scripts, strict=True), (change, SPARE)]
    funding = _send(node, spend_tx([(coinbase, 0, OP_2)], outputs))
    (funded_block,) = _mine_to_spare(node, 1)
    inputs = [(funding, vout, ws) for vout, ws in enumerate((OP_5, OP_6, OP_7))]
    cospend = _send(node, spend_tx(inputs, [(sum(FUNDING) - COSPEND_FEE_SATS, SPARE)]))
    (cospend_block,) = _mine_to_spare(node, 1)
    _mine_to_spare(node, CONFIRMING_BLOCKS)
    for txid, block in ((funding, funded_block), (cospend, cospend_block)):
        if node.admin("getrawtransaction", [txid, 1]).get("blockhash") != block:
            raise RuntimeError(f"the harness's transaction {txid} isn't in its block")
    return CoSpendChain(
        funding, cospend, _address(node, OWNED), _address(node, TAGGED), _address(node, UNKNOWN)
    )
