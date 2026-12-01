"""A confirmed spend on the harness's regtest chain, so an E2E spec has a transaction edge to expand in
the graph (#494). Synthetic regtest data only.

Block 1's coinbase goes to an anyone-can-spend script no wallet imports (P2WSH of `OP_2`, which leaves
a true value on the stack), so the spend touches no account and changes no tax report. Once that coinbase
has matured, it is spent to the same script, and one more block confirms the spend. The transaction is
built here byte by byte, since the witness script needs no signature.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Final

from harness.regtest import RegtestNode

WITNESS_SCRIPT: Final = bytes([0x52])  # OP_2: any spender who reveals it leaves a true value
SCRIPT_PUBKEY: Final = bytes([0x00, 0x20]) + hashlib.sha256(WITNESS_SCRIPT).digest()  # P2WSH
COINBASE_SATS: Final = 50 * 100_000_000  # regtest's subsidy at height 1
FEE_SATS: Final = 10_000
MATURITY: Final = 100  # a coinbase output can be spent from 100 confirmations on


@dataclass(frozen=True)
class Spend:
    funding_txid: str  # block 1's coinbase
    funding_vout: int
    spending_txid: str


def _compact(n: int) -> bytes:
    """Bitcoin's CompactSize, for the only lengths this transaction has (below 0xFD: one byte)."""
    if not 0 <= n < 0xFD:
        raise ValueError(f"{n} needs a multi-byte CompactSize, which this transaction never has")
    return bytes([n])


def spend_tx(funding_txid: str, vout: int, sats: int) -> bytes:
    """A version-2 segwit transaction spending `funding_txid:vout` (P2WSH of OP_2) to the same script."""
    txin = bytes.fromhex(funding_txid)[::-1] + vout.to_bytes(4, "little") + _compact(0) + b"\xff\xff\xff\xff"
    txout = sats.to_bytes(8, "little") + _compact(len(SCRIPT_PUBKEY)) + SCRIPT_PUBKEY
    witness = _compact(1) + _compact(len(WITNESS_SCRIPT)) + WITNESS_SCRIPT
    return (
        (2).to_bytes(4, "little")
        + b"\x00\x01"  # segwit marker and flag
        + _compact(1)
        + txin
        + _compact(1)
        + txout
        + witness
        + (0).to_bytes(4, "little")  # locktime
    )


def descriptor(node: RegtestNode) -> str:
    raw = f"raw({SCRIPT_PUBKEY.hex()})"
    info = node.admin("getdescriptorinfo", [raw])
    return f"{raw}#{info['checksum']}"


def mine_with_spend(node: RegtestNode, blocks: int) -> Spend:
    """Mine `blocks` (at least MATURITY + 1) as `node.mine` would, the first to SCRIPT_PUBKEY; then spend
    that coinbase and confirm the spend in one more block. The chain ends at height `blocks + 1`."""
    if blocks < MATURITY + 1:
        raise ValueError(f"block 1's coinbase needs {MATURITY} confirmations: mine at least {MATURITY + 1}")
    (first,) = node.admin("generatetodescriptor", [1, descriptor(node)])
    node.mine(blocks - 1)
    coinbase = node.admin("getblock", [first, 1])["tx"][0]
    vout = 0  # the subsidy; a coinbase's witness commitment, if any, follows it
    txid = node.admin("sendrawtransaction", [spend_tx(coinbase, vout, COINBASE_SATS - FEE_SATS).hex()])
    node.mine(1)
    if node.admin("getrawtransaction", [txid, 1]).get("confirmations", 0) < 1:
        raise RuntimeError("the harness's spend didn't confirm")
    return Spend(coinbase, vout, txid)
