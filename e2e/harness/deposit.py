"""A wallet's coin and its deposit to an exchange, on the harness's regtest chain, for the whole-flow
spec (#494): the graph expands along the deposit, the deposit's address is tagged as the exchange's, and
the sale draws on the deposited lot. Synthetic regtest data only.

Three anyone-can-spend P2WSH scripts (a witness script of one small-number opcode leaves a true value
on the stack, so no signature is needed and the transactions are built here byte by byte):
- `SPARE` (`OP_2`): block 1's coinbase, the funding's change, and every block after block 101. No spec
  imports it, so no wallet sees those coins or the fees.
- `WALLET` (`OP_3`): the spec's self-custody wallet imports its address. It receives `FUNDED_SATS`.
- `EXCHANGE` (`OP_4`): the exchange's deposit address, which the spec tags. Nobody imports it.

Block times are fixed (`setmocktime`), so the events the spec records have known dates:
- blocks 1 to 101 from about `MINED_FROM` (blocks 2 to 101 to the miner's address, as `node.mine` does);
- block 102 at `FUNDED_AT`: block 1's coinbase pays `FUNDED_SATS` to `WALLET`, the rest to `SPARE`;
- block 103 at `DEPOSITED_AT`: that coin pays the exchange `FUNDED_SATS - DEPOSIT_FEE_SATS`;
- blocks 104 to 109 at or just after `DEPOSITED_AT` (a block's time is at least the median of the last
  eleven blocks' plus a second), so the deposit has the app's default six confirmations and more.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from harness.regtest import RegtestNode


def _p2wsh(witness_script: bytes) -> bytes:
    return bytes([0x00, 0x20]) + hashlib.sha256(witness_script).digest()


OP_2: Final = bytes([0x52])
OP_3: Final = bytes([0x53])
OP_4: Final = bytes([0x54])
SPARE: Final = _p2wsh(OP_2)
WALLET: Final = _p2wsh(OP_3)
EXCHANGE: Final = _p2wsh(OP_4)

COINBASE_SATS: Final = 50 * 100_000_000  # regtest's subsidy at height 1
FUNDED_SATS: Final = 100_000  # 0.001 BTC
FUNDING_FEE_SATS: Final = 1_000
DEPOSIT_FEE_SATS: Final = 1_000
CONFIRMING_BLOCKS: Final = 6

MINED_FROM: Final = datetime(2024, 12, 1, tzinfo=UTC)
FUNDED_AT: Final = datetime(2025, 1, 1, 12, tzinfo=UTC)
DEPOSITED_AT: Final = datetime(2025, 2, 1, 12, tzinfo=UTC)


@dataclass(frozen=True)
class Deposit:
    coinbase_txid: str  # block 1's: the funding spends its output 0
    funding_txid: str  # pays the wallet at vout 0
    deposit_txid: str  # spends that coin; pays the exchange at vout 0
    funded_at: datetime  # block 102's time
    deposited_at: datetime  # block 103's time
    wallet_address: str
    exchange_address: str


def _compact(n: int) -> bytes:
    """Bitcoin's CompactSize, for the only lengths these transactions have (below 0xFD: one byte)."""
    if not 0 <= n < 0xFD:
        raise ValueError(f"{n} needs a multi-byte CompactSize, which these transactions never have")
    return bytes([n])


def spend_tx(inputs: list[tuple[str, int, bytes]], outputs: list[tuple[int, bytes]]) -> bytes:
    """A version-2 segwit transaction: each input `(txid, vout, witness script)` spends a P2WSH coin of
    that script, revealing it as the witness's only item; each output is `(sats, scriptPubKey)`."""
    txins = b"".join(
        bytes.fromhex(txid)[::-1] + vout.to_bytes(4, "little") + _compact(0) + b"\xff\xff\xff\xff"
        for txid, vout, _ in inputs
    )
    txouts = b"".join(sats.to_bytes(8, "little") + _compact(len(spk)) + spk for sats, spk in outputs)
    witnesses = b"".join(_compact(1) + _compact(len(script)) + script for _, _, script in inputs)
    return (
        (2).to_bytes(4, "little")
        + b"\x00\x01"  # segwit marker and flag
        + _compact(len(inputs))
        + txins
        + _compact(len(outputs))
        + txouts
        + witnesses
        + (0).to_bytes(4, "little")  # locktime
    )


def _descriptor(node: RegtestNode, spk: bytes) -> str:
    raw = f"raw({spk.hex()})"
    return f"{raw}#{node.admin('getdescriptorinfo', [raw])['checksum']}"


def _address(node: RegtestNode, spk: bytes) -> str:
    (address,) = node.admin("deriveaddresses", [_descriptor(node, spk)])
    return str(address)


def _mine_to_spare(node: RegtestNode, blocks: int) -> list[str]:
    hashes = node.admin("generatetodescriptor", [blocks, _descriptor(node, SPARE)])
    node.wait_for_indexes()
    return list(hashes)


def _at(node: RegtestNode, when: datetime) -> None:
    node.admin("setmocktime", [int(when.timestamp())])


def _block_time(node: RegtestNode, blockhash: str) -> datetime:
    return datetime.fromtimestamp(node.admin("getblockheader", [blockhash])["time"], UTC)


def _send(node: RegtestNode, tx: bytes) -> str:
    return str(node.admin("sendrawtransaction", [tx.hex()]))


def mine_with_deposit(node: RegtestNode) -> Deposit:
    """Mine the chain the module docstring describes, on a node with no blocks yet. The node's clock
    stays mocked at the deposit's time, so it doesn't see its tip as old."""
    if node.admin("getblockcount") != 0:
        raise ValueError("the deposit chain starts from the genesis block")
    _at(node, MINED_FROM)
    (first,) = _mine_to_spare(node, 1)
    node.mine(100)  # blocks 2 to 101: block 1's coinbase is spendable from block 101 on
    coinbase = node.admin("getblock", [first, 1])["tx"][0]
    change = COINBASE_SATS - FUNDED_SATS - FUNDING_FEE_SATS
    _at(node, FUNDED_AT)
    funding = _send(node, spend_tx([(coinbase, 0, OP_2)], [(FUNDED_SATS, WALLET), (change, SPARE)]))
    (funded_block,) = _mine_to_spare(node, 1)
    _at(node, DEPOSITED_AT)
    paid = FUNDED_SATS - DEPOSIT_FEE_SATS
    deposit = _send(node, spend_tx([(funding, 0, OP_3)], [(paid, EXCHANGE)]))
    (deposit_block,) = _mine_to_spare(node, 1)
    _mine_to_spare(node, CONFIRMING_BLOCKS)
    for txid, block in ((funding, funded_block), (deposit, deposit_block)):
        if node.admin("getrawtransaction", [txid, 1]).get("blockhash") != block:
            raise RuntimeError(f"the harness's transaction {txid} isn't in its block")
    return Deposit(
        coinbase,
        funding,
        deposit,
        _block_time(node, funded_block),
        _block_time(node, deposit_block),
        _address(node, WALLET),
        _address(node, EXCHANGE),
    )
