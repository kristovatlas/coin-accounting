"""A common-input cluster and a likely mix, on the harness's regtest chain, for the sell planner spec
(#611). The wallet pays an exchange's address from its address A, so the exchange can link A's coins
(paid to it, and the other coin there by reuse); A's other coin is then spent together with a coin at
the wallet's address B, so B's remaining coin is linked too, but only as an inferred common-input
heuristic. Separately, a coin at the wallet's address C is spent with a coin nobody records into three
outputs of one value, one to the wallet's address D: the planner lists it as a likely mix, and the graph
withholds its co-spend suggestion. Synthetic regtest data only.

The coins sit on anyone-can-spend P2WSH scripts (see `harness.deposit`, whose transaction builder this
uses): each witness script pushes one non-zero byte, distinct from the other chains' scripts.
- `A`, `B`, `C`, `D`: the wallet's addresses; the spec imports all four.
- `EXCHANGE`: the exchange's address; the spec tags it as the exchange's.
- `FOREIGN`: a coin nobody records, spent in the mix.

Blocks:
- block 1 to `SPARE`, blocks 2 to 101 to the miner's address (as `node.mine` does);
- block 102: block 1's coinbase funds two coins at `A` (outputs 0 and 1), two at `B` (2 and 3), one at
  `C` (4) and one at `FOREIGN` (5), `FUNDING` sats each, the rest to `SPARE` (6);
- block 103: the payment spends `A`'s first coin to `EXCHANGE` (one output);
- block 104: the co-spend spends `A`'s second coin and `B`'s first to `SPARE` (one output);
- block 105: the mix spends `C`'s coin and `FOREIGN`'s into `MIXED` sats each to `D`, `SPARE` and
  `SPARE` (outputs 0, 1 and 2);
- blocks 106 to 111, so each has the app's default six confirmations and more.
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


WS_A: Final = _push(0x21)
WS_B: Final = _push(0x22)
WS_C: Final = _push(0x23)
WS_D: Final = _push(0x24)
WS_EXCHANGE: Final = _push(0x25)
WS_FOREIGN: Final = _push(0x26)
A: Final = _p2wsh(WS_A)
B: Final = _p2wsh(WS_B)
C: Final = _p2wsh(WS_C)
D: Final = _p2wsh(WS_D)
EXCHANGE: Final = _p2wsh(WS_EXCHANGE)
FOREIGN: Final = _p2wsh(WS_FOREIGN)

FUNDING: Final = 100_000  # each funded coin
FEE_SATS: Final = 1_000  # the funding's, the payment's and the co-spend's
MIXED: Final = 60_000  # each of the mix's three outputs
MIX_FEE_SATS: Final = 2 * FUNDING - 3 * MIXED


@dataclass(frozen=True)
class ClusterChain:
    funding_txid: str  # pays A (0, 1), B (2, 3), C (4) and FOREIGN (5)
    payment_txid: str  # A's first coin to EXCHANGE
    cospend_txid: str  # A's second coin and B's first, to SPARE
    mix_txid: str  # C's coin and FOREIGN's, to D, SPARE and SPARE in equal amounts
    a_address: str
    b_address: str
    c_address: str
    d_address: str
    exchange_address: str


def mine_with_cluster(node: RegtestNode) -> ClusterChain:
    """Mine the chain the module docstring describes, on a node with no blocks yet."""
    if node.admin("getblockcount") != 0:
        raise ValueError("the cluster chain starts from the genesis block")
    (first,) = _mine_to_spare(node, 1)
    node.mine(100)  # blocks 2 to 101: block 1's coinbase is spendable from block 101 on
    coinbase = node.admin("getblock", [first, 1])["tx"][0]
    funded = (A, A, B, B, C, FOREIGN)
    rest = COINBASE_SATS - len(funded) * FUNDING - FEE_SATS
    funding = _send(node, spend_tx([(coinbase, 0, OP_2)], [*((FUNDING, s) for s in funded), (rest, SPARE)]))
    (funded_block,) = _mine_to_spare(node, 1)
    payment = _send(node, spend_tx([(funding, 0, WS_A)], [(FUNDING - FEE_SATS, EXCHANGE)]))
    (paid_block,) = _mine_to_spare(node, 1)
    cospend = _send(
        node, spend_tx([(funding, 1, WS_A), (funding, 2, WS_B)], [(2 * FUNDING - FEE_SATS, SPARE)])
    )
    (cospend_block,) = _mine_to_spare(node, 1)
    mix = _send(
        node,
        spend_tx(
            [(funding, 4, WS_C), (funding, 5, WS_FOREIGN)], [(MIXED, D), (MIXED, SPARE), (MIXED, SPARE)]
        ),
    )
    (mix_block,) = _mine_to_spare(node, 1)
    _mine_to_spare(node, CONFIRMING_BLOCKS)
    for txid, block in (
        (funding, funded_block),
        (payment, paid_block),
        (cospend, cospend_block),
        (mix, mix_block),
    ):
        if node.admin("getrawtransaction", [txid, 1]).get("blockhash") != block:
            raise RuntimeError(f"the harness's transaction {txid} isn't in its block")
    return ClusterChain(
        funding,
        payment,
        cospend,
        mix,
        _address(node, A),
        _address(node, B),
        _address(node, C),
        _address(node, D),
        _address(node, EXCHANGE),
    )
