"""A payment and a receipt, on the harness's regtest chain, for the sell planner spec (#611). The
user's wallet pays an exchange's address and keeps the change, so the exchange can link the change
(the change of a payment to it, certain); then the exchange's own coin pays the wallet's third
address, a receipt no event records, which the planner offers as a suggestion. Synthetic regtest data
only.

The coins sit on anyone-can-spend P2WSH scripts (see `harness.deposit`, whose transaction builder this
uses), distinct from the deposit and co-spend chains':
- `PAYER` (`OP_8`): the wallet's coin that pays the exchange.
- `CHANGE` (`OP_9`): the wallet's change from that payment.
- `RECEIVED` (`OP_10`): the wallet's coin the exchange pays.
- `EXCHANGE` (`OP_11`): the exchange's address; the spec tags it as the exchange's.

Blocks:
- block 1 to `SPARE`, blocks 2 to 101 to the miner's address (as `node.mine` does);
- block 102: block 1's coinbase funds `PAYER` and `EXCHANGE` (`FUNDING` sats each, outputs 0 and 1),
  the rest to `SPARE`;
- block 103: the payment spends `PAYER`'s coin to `EXCHANGE` (`PAID` sats, output 0) and `CHANGE`
  (output 1);
- block 104: the receipt spends `EXCHANGE`'s funded coin to `RECEIVED` (one output);
- blocks 105 to 110, so both have the app's default six confirmations and more.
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

OP_8: Final = bytes([0x58])
OP_9: Final = bytes([0x59])
OP_10: Final = bytes([0x5A])
OP_11: Final = bytes([0x5B])
PAYER: Final = _p2wsh(OP_8)
CHANGE: Final = _p2wsh(OP_9)
RECEIVED: Final = _p2wsh(OP_10)
EXCHANGE: Final = _p2wsh(OP_11)

FUNDING: Final = 100_000  # PAYER's coin, and EXCHANGE's
PAID: Final = 40_000
FEE_SATS: Final = 1_000  # each transaction's


@dataclass(frozen=True)
class PaymentChain:
    funding_txid: str  # pays PAYER and EXCHANGE at outputs 0 and 1
    payment_txid: str  # PAYER's coin to EXCHANGE (output 0) and CHANGE (output 1)
    receipt_txid: str  # EXCHANGE's funded coin to RECEIVED (output 0)
    payer_address: str
    change_address: str
    received_address: str
    exchange_address: str


def mine_with_payment(node: RegtestNode) -> PaymentChain:
    """Mine the chain the module docstring describes, on a node with no blocks yet."""
    if node.admin("getblockcount") != 0:
        raise ValueError("the payment chain starts from the genesis block")
    (first,) = _mine_to_spare(node, 1)
    node.mine(100)  # blocks 2 to 101: block 1's coinbase is spendable from block 101 on
    coinbase = node.admin("getblock", [first, 1])["tx"][0]
    rest = COINBASE_SATS - 2 * FUNDING - FEE_SATS
    funding = _send(
        node, spend_tx([(coinbase, 0, OP_2)], [(FUNDING, PAYER), (FUNDING, EXCHANGE), (rest, SPARE)])
    )
    (funded_block,) = _mine_to_spare(node, 1)
    payment = _send(
        node, spend_tx([(funding, 0, OP_8)], [(PAID, EXCHANGE), (FUNDING - PAID - FEE_SATS, CHANGE)])
    )
    (paid_block,) = _mine_to_spare(node, 1)
    receipt = _send(node, spend_tx([(funding, 1, OP_11)], [(FUNDING - FEE_SATS, RECEIVED)]))
    (received_block,) = _mine_to_spare(node, 1)
    _mine_to_spare(node, CONFIRMING_BLOCKS)
    for txid, block in ((funding, funded_block), (payment, paid_block), (receipt, received_block)):
        if node.admin("getrawtransaction", [txid, 1]).get("blockhash") != block:
            raise RuntimeError(f"the harness's transaction {txid} isn't in its block")
    return PaymentChain(
        funding,
        payment,
        receipt,
        _address(node, PAYER),
        _address(node, CHANGE),
        _address(node, RECEIVED),
        _address(node, EXCHANGE),
    )
