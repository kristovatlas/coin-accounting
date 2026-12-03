"""An unconfirmed co-spend, on the harness's regtest chain, for the co-spend spec of the graph's
withheld message (#611). A coin of the user's wallet and a coin nobody records are funded and confirmed;
then one transaction spends both, and is sent to the node's mempool but never mined. Were it confirmed,
the graph would suggest the unrecorded coin's address as the user's (`harness.cospend`); unconfirmed, it
may be replaced or never confirm, so the graph withholds the suggestion (T-504, T-506). Synthetic regtest
data only.

The coins sit on anyone-can-spend P2WSH scripts (see `harness.deposit`, whose transaction builder this
uses): each witness script pushes one non-zero byte, distinct from the other chains' scripts.
- `WALLET`: the spec's self-custody wallet imports its address.
- `UNKNOWN`: nobody records it; confirmed, the co-spend would suggest it.

Blocks:
- block 1 to `SPARE`, blocks 2 to 101 to the miner's address (as `node.mine` does);
- block 102: block 1's coinbase funds `WALLET` and `UNKNOWN` (`FUNDING` sats each, outputs 0 and 1),
  the rest to `SPARE` (2);
- blocks 103 to 108, so the funding has the app's default six confirmations and more;
- then the co-spend (both coins to `SPARE`, one output) is sent to the mempool, and nothing more is
  mined: the app never mines, so it stays unconfirmed for the spec's whole run (the node isn't restarted
  during it, and keeps a mempool transaction for days).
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


def _push(byte: int) -> bytes:
    """A witness script that pushes one non-zero byte: anyone can spend its coins."""
    return bytes([0x01, byte])


WS_WALLET: Final = _push(0x31)
WS_UNKNOWN: Final = _push(0x32)
WALLET: Final = _p2wsh(WS_WALLET)
UNKNOWN: Final = _p2wsh(WS_UNKNOWN)

FUNDING: Final = 100_000  # each funded coin
FEE_SATS: Final = 1_000  # the funding's and the co-spend's


@dataclass(frozen=True)
class UnconfirmedChain:
    funding_txid: str  # pays WALLET (0) and UNKNOWN (1)
    cospend_txid: str  # spends both, in the mempool only
    wallet_address: str
    unknown_address: str


def mine_with_unconfirmed(node: RegtestNode) -> UnconfirmedChain:
    """Mine the chain the module docstring describes, on a node with no blocks yet, and leave the co-spend
    in the mempool."""
    if node.admin("getblockcount") != 0:
        raise ValueError("the unconfirmed chain starts from the genesis block")
    (first,) = _mine_to_spare(node, 1)
    node.mine(100)  # blocks 2 to 101: block 1's coinbase is spendable from block 101 on
    coinbase = node.admin("getblock", [first, 1])["tx"][0]
    rest = COINBASE_SATS - 2 * FUNDING - FEE_SATS
    funding = _send(
        node, spend_tx([(coinbase, 0, OP_2)], [(FUNDING, WALLET), (FUNDING, UNKNOWN), (rest, SPARE)])
    )
    (funded_block,) = _mine_to_spare(node, 1)
    _mine_to_spare(node, CONFIRMING_BLOCKS)
    if node.admin("getrawtransaction", [funding, 1]).get("blockhash") != funded_block:
        raise RuntimeError(f"the harness's transaction {funding} isn't in its block")
    cospend = _send(
        node, spend_tx([(funding, 0, WS_WALLET), (funding, 1, WS_UNKNOWN)], [(2 * FUNDING - FEE_SATS, SPARE)])
    )
    if cospend not in node.admin("getrawmempool"):
        raise RuntimeError(f"the harness's co-spend {cospend} isn't in the mempool")
    return UnconfirmedChain(funding, cospend, _address(node, WALLET), _address(node, UNKNOWN))
