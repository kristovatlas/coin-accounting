"""The E2E harness's hand-built transactions (`e2e/harness/deposit.py`, #494): their byte layout, without
a node. `tests/integration/test_harness_deposit_regtest.py` checks that Bitcoin Core accepts them."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

import harness
from harness.deposit import EXCHANGE, OP_3, SPARE, WALLET, _compact, spend_tx

A = "00" * 31 + "01"  # synthetic txids
B = "ab" * 32


def test_each_script_is_p2wsh_of_its_opcode_494() -> None:
    for spk, opcode in ((SPARE, 0x52), (WALLET, 0x53), (EXCHANGE, 0x54)):
        assert spk == b"\x00\x20" + hashlib.sha256(bytes([opcode])).digest()


def test_one_input_one_output_494() -> None:
    tx = spend_tx([(A, 3, OP_3)], [(99_000, EXCHANGE)])
    assert tx[:4] == (2).to_bytes(4, "little")  # version 2
    assert tx[4:6] == b"\x00\x01"  # segwit marker and flag
    assert tx[6] == 1  # one input
    assert tx[7:39] == bytes.fromhex(A)[::-1]  # txids are serialized byte-reversed
    assert tx[39:43] == (3).to_bytes(4, "little")
    assert tx[43] == 0  # an empty scriptSig: the witness carries the script
    assert tx[44:48] == b"\xff\xff\xff\xff"
    assert tx[48] == 1  # one output
    assert tx[49:57] == (99_000).to_bytes(8, "little")
    assert tx[57:92] == b"\x22" + EXCHANGE
    assert tx[92:] == b"\x01\x01\x53" + b"\x00\x00\x00\x00"  # one witness item, OP_3; locktime 0
    assert len(tx) == 99


def test_inputs_and_outputs_keep_their_order_and_each_input_has_its_witness_494() -> None:
    tx = spend_tx([(A, 0, b"\x52"), (B, 1, b"\x53")], [(1, WALLET), (2, SPARE)])
    assert tx[6] == 2
    first, second = tx[7:48], tx[48:89]
    assert first[:36] == bytes.fromhex(A)[::-1] + (0).to_bytes(4, "little")
    assert second[:36] == bytes.fromhex(B)[::-1] + (1).to_bytes(4, "little")
    assert tx[89] == 2
    outputs = tx[90 : 90 + 2 * 43]
    one, two = (1).to_bytes(8, "little"), (2).to_bytes(8, "little")
    assert outputs == one + b"\x22" + WALLET + two + b"\x22" + SPARE
    assert tx[90 + 2 * 43 :] == b"\x01\x01\x52" + b"\x01\x01\x53" + b"\x00\x00\x00\x00"


@pytest.mark.parametrize(("n", "encoded"), [(0, b"\x00"), (0x22, b"\x22"), (0xFC, b"\xfc")])
def test_a_length_below_0xfd_is_one_byte_494(n: int, encoded: bytes) -> None:
    assert _compact(n) == encoded


@pytest.mark.parametrize("n", [-1, 0xFD, 0x10000])
def test_a_length_the_one_byte_encoding_cant_hold_is_refused_494(n: int) -> None:
    with pytest.raises(ValueError, match="multi-byte"):
        _compact(n)


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["workdir", "--with-spend"],
        ["workdir", "--with-deposit", "extra"],
        ["workdir", "--with-deposit", "--with-cospend"],  # one chain at most (#411)
        ["workdir", "--with-cospend", "--with-payment"],
        ["workdir", "--with-payment", "extra"],
        ["workdir", "--with-payment", "--with-cluster"],
        ["workdir", "--with-unconfirmed", "--with-cospend"],
        ["workdir", "--with-reorg", "reorg"],
    ],
)
def test_the_app_under_test_refuses_other_arguments_before_starting_anything_494(
    args: list[str], tmp_path: Path
) -> None:
    e2e = Path(harness.__file__).resolve().parents[1]
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(e2e)}
    result = subprocess.run(  # noqa: S603 - this interpreter, fixed arguments
        [sys.executable, "-m", "harness.app_under_test", *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 1
    assert result.stderr.strip() == (
        "usage: python -m harness.app_under_test <workdir> "
        "[--with-deposit | --with-cospend | --with-payment | --with-cluster | --with-unconfirmed"
        " | --with-reorg]"
    )
    assert list(tmp_path.iterdir()) == []  # no workdir, no node


def test_the_app_under_test_refuses_an_unknown_chain_before_starting_anything_411(tmp_path: Path) -> None:
    from harness.app_under_test import main  # noqa: PLC0415 - the module, not its __main__ check

    with pytest.raises(ValueError, match="unknown chain"):
        main(tmp_path / "work", chain="--with-cospent")
    assert list(tmp_path.iterdir()) == []  # no workdir, no node
