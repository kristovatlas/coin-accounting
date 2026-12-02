"""A co-spend a reorg removes while the app runs, on the harness's regtest chain, for the co-spend spec of
the graph's withheld message after a reorg (#611). A coin of the user's wallet and a coin nobody records
are funded, then spent together in one confirmed transaction. Once the app has cached it, the spec asks
the harness for a reorg (`reorg`): the co-spend's block is invalidated, so the transaction goes back to
the mempool, and a longer chain is mined that confirms it again in another block. The app's tip poller
sees the reorg, drops what it cached above the fork and queues the co-spend for review (T-207, T-506),
so the graph withholds its suggestion even though it is confirmed again (T-504). Synthetic regtest data
only.

The coins sit on anyone-can-spend P2WSH scripts (see `harness.deposit`, whose transaction builder this
uses): each witness script pushes one non-zero byte, distinct from the other chains' scripts.
- `WALLET`: the spec's self-custody wallet imports its address.
- `UNKNOWN`: nobody records it; the co-spend would suggest it.
- `RESPARE`: the reorg's blocks pay it; no spec imports it.

Blocks:
- block 1 to `SPARE`, blocks 2 to 101 to the miner's address (as `node.mine` does);
- block 102: block 1's coinbase funds `WALLET` and `UNKNOWN` (`FUNDING` sats each, outputs 0 and 1),
  the rest to `SPARE` (2);
- block 103: the co-spend spends both coins to `SPARE` (one output, so it doesn't look like a CoinJoin);
- blocks 104 to 109, so the co-spend has the app's default six confirmations and more.
On `reorg`: block 103 is invalidated (the tip falls back to block 102), and `REMINED_BLOCKS` blocks are
mined from there to `RESPARE`, the first of them confirming the co-spend again. (Mined to `SPARE`, the
first would be the invalidated block itself, byte for byte, which the node refuses: another payee makes
it another block.) Nothing here sets the
node's clock: no spec reads these blocks' times.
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
    _descriptor,
    _mine_to_spare,
    _p2wsh,
    _send,
    spend_tx,
)
from harness.regtest import RegtestNode


def _push(byte: int) -> bytes:
    """A witness script that pushes one non-zero byte: anyone can spend its coins."""
    return bytes([0x01, byte])


WS_WALLET: Final = _push(0x41)
WS_UNKNOWN: Final = _push(0x42)
WALLET: Final = _p2wsh(WS_WALLET)
UNKNOWN: Final = _p2wsh(WS_UNKNOWN)
RESPARE: Final = _p2wsh(_push(0x43))

FUNDING: Final = 100_000  # each funded coin
FEE_SATS: Final = 1_000  # the funding's and the co-spend's
REMINED_BLOCKS: Final = CONFIRMING_BLOCKS + 2  # after the reorg: a longer chain than the one it replaces
FORK_HEIGHT: Final = 102  # the funding's block: on both chains
COSPEND_HEIGHT: Final = FORK_HEIGHT + 1  # the co-spend's block, which the reorg replaces
TIP_BEFORE: Final = COSPEND_HEIGHT + CONFIRMING_BLOCKS
TIP_AFTER: Final = FORK_HEIGHT + REMINED_BLOCKS


@dataclass(frozen=True)
class ReorgChain:
    funding_txid: str  # pays WALLET (0) and UNKNOWN (1)
    cospend_txid: str  # spends both
    cospend_block: str  # the block that confirms it before the reorg
    wallet_address: str
    unknown_address: str


@dataclass(frozen=True)
class Reorged:
    tip_height: int
    cospend_block: str  # the block that confirms the co-spend again after the reorg


def mine_with_reorg(node: RegtestNode) -> ReorgChain:
    """Mine the chain the module docstring describes, before the reorg, on a node with no blocks yet."""
    if node.admin("getblockcount") != 0:
        raise ValueError("the reorg chain starts from the genesis block")
    (first,) = _mine_to_spare(node, 1)
    node.mine(100)  # blocks 2 to 101: block 1's coinbase is spendable from block 101 on
    coinbase = node.admin("getblock", [first, 1])["tx"][0]
    rest = COINBASE_SATS - 2 * FUNDING - FEE_SATS
    funding = _send(
        node, spend_tx([(coinbase, 0, OP_2)], [(FUNDING, WALLET), (FUNDING, UNKNOWN), (rest, SPARE)])
    )
    (funded_block,) = _mine_to_spare(node, 1)
    cospend = _send(
        node, spend_tx([(funding, 0, WS_WALLET), (funding, 1, WS_UNKNOWN)], [(2 * FUNDING - FEE_SATS, SPARE)])
    )
    (cospend_block,) = _mine_to_spare(node, 1)
    _mine_to_spare(node, CONFIRMING_BLOCKS)
    if node.admin("getblockcount") != TIP_BEFORE:
        raise RuntimeError("the reorg chain isn't the height its constants say")
    for txid, block in ((funding, funded_block), (cospend, cospend_block)):
        if node.admin("getrawtransaction", [txid, 1]).get("blockhash") != block:
            raise RuntimeError(f"the harness's transaction {txid} isn't in its block")
    return ReorgChain(funding, cospend, cospend_block, _address(node, WALLET), _address(node, UNKNOWN))


def reorg(node: RegtestNode, chain: ReorgChain) -> Reorged:
    """Replace the co-spend's block and those after it with a longer chain that confirms it again."""
    tip = node.admin("getblockcount")
    if tip != TIP_BEFORE or node.admin("getblockhash", [COSPEND_HEIGHT]) != chain.cospend_block:
        raise RuntimeError("the reorg runs once, on the chain `mine_with_reorg` made")
    node.admin("invalidateblock", [chain.cospend_block])
    if chain.cospend_txid not in node.admin("getrawmempool"):
        raise RuntimeError("the invalidated co-spend didn't go back to the mempool")
    (again, *_) = node.admin("generatetodescriptor", [REMINED_BLOCKS, _descriptor(node, RESPARE)])
    node.wait_for_indexes()
    if node.admin("getblockcount") != TIP_AFTER or again == chain.cospend_block:
        raise RuntimeError("the reorg's chain isn't the expected one")
    if node.admin("getrawtransaction", [chain.cospend_txid, 1]).get("blockhash") != again:
        raise RuntimeError("the reorg's first block doesn't confirm the co-spend again")
    return Reorged(TIP_AFTER, again)
