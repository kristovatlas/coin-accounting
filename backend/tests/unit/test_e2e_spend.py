"""The E2E harness's hand-built spend (`e2e/harness/spend.py`, #494): its byte layout, without a node.
`tests/integration/test_harness_spend_regtest.py` checks that Bitcoin Core accepts and confirms it."""

from __future__ import annotations

import hashlib

import pytest

from harness.regtest import OP_TRUE_ADDRESS
from harness.spend import SCRIPT_PUBKEY, WITNESS_SCRIPT, _compact, spend_tx

FUNDING = "00" * 31 + "01"  # a synthetic txid


def test_the_script_is_p2wsh_of_op_2_not_the_miners_op_true_494() -> None:
    assert WITNESS_SCRIPT == b"\x52"
    assert SCRIPT_PUBKEY == b"\x00\x20" + hashlib.sha256(b"\x52").digest()
    assert SCRIPT_PUBKEY != b"\x00\x20" + hashlib.sha256(b"\x51").digest()  # OP_TRUE_ADDRESS's script
    assert OP_TRUE_ADDRESS.startswith("bcrt1q")


def test_the_transaction_spends_the_outpoint_to_the_script_with_the_witness_494() -> None:
    tx = spend_tx(FUNDING, 3, 4_999_990_000)
    assert tx[:4] == (2).to_bytes(4, "little")  # version 2
    assert tx[4:6] == b"\x00\x01"  # segwit marker and flag
    assert tx[6] == 1  # one input
    assert tx[7:39] == bytes.fromhex(FUNDING)[::-1]  # txids are serialized byte-reversed
    assert tx[39:43] == (3).to_bytes(4, "little")
    assert tx[43] == 0  # an empty scriptSig: the witness carries the script
    assert tx[44:48] == b"\xff\xff\xff\xff"
    assert tx[48] == 1  # one output
    assert tx[49:57] == (4_999_990_000).to_bytes(8, "little")
    assert tx[57] == len(SCRIPT_PUBKEY)
    assert tx[58 : 58 + len(SCRIPT_PUBKEY)] == SCRIPT_PUBKEY
    rest = tx[58 + len(SCRIPT_PUBKEY) :]
    assert rest == b"\x01\x01\x52" + b"\x00\x00\x00\x00"  # one witness item, OP_2; locktime 0


@pytest.mark.parametrize("n", [-1, 0xFD, 0x10000])
def test_a_length_the_one_byte_encoding_cant_hold_is_refused_494(n: int) -> None:
    with pytest.raises(ValueError, match="multi-byte"):
        _compact(n)
