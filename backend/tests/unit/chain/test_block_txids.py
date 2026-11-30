"""A block's txids in order, for a transaction's position in its block (ADR 0046 §5; THREAT_MODEL
T-205, T-207). Against a fake node; synthetic hashes only."""

from __future__ import annotations

from typing import Any

import pytest

from coinacct.chain.txs import MAX_BLOCK_TXS, MalformedTxError, StaleBlockError, block_txids
from coinacct.rpc import RpcCallError

BLOCK = "bb" * 32
A, B, C = "aa" * 32, "11" * 32, "22" * 32


class Node:
    def __init__(self, reply: Any = None, error: RpcCallError | None = None) -> None:
        self.reply, self.error, self.calls = reply, error, list[tuple[str, Any]]()

    def call(self, method: str, params: Any = ()) -> Any:
        self.calls.append((method, params))
        if self.error is not None:
            raise self.error
        return self.reply


def block(**changes: Any) -> dict[str, Any]:
    reply: dict[str, Any] = {"hash": BLOCK, "confirmations": 3, "tx": [A, B, C], "height": 7}
    reply.update(changes)
    return reply


def test_the_txids_come_in_the_blocks_order_from_one_getblock() -> None:
    node = Node(block())
    assert block_txids(node, BLOCK) == (A, B, C)
    assert node.calls == [("getblock", [BLOCK, 1])]  # verbosity 1: txids only


@pytest.mark.parametrize(
    "error",
    [
        RpcCallError("getblock", -5, "Block not found"),
    ],
)
def test_a_block_the_node_doesnt_know_is_stale_t207(error: RpcCallError) -> None:
    with pytest.raises(StaleBlockError):
        block_txids(Node(error=error), BLOCK)


def test_a_block_off_the_active_chain_is_stale_t207() -> None:
    with pytest.raises(StaleBlockError):
        block_txids(Node(block(confirmations=-1)), BLOCK)


def test_another_rpc_error_is_raised_as_is() -> None:
    with pytest.raises(RpcCallError):
        block_txids(Node(error=RpcCallError("getblock", -8, "something else")), BLOCK)


@pytest.mark.parametrize(
    "reply",
    [
        None,
        [],
        block(hash="cc" * 32),  # another block
        block(confirmations=0),
        block(confirmations=-2),
        block(confirmations="3"),
        block(confirmations=True),
        block(confirmations=None),
        block(tx=[]),
        block(tx=None),
        block(tx=[A, A]),  # not distinct
        block(tx=[A, "AA" * 32]),
        block(tx=[A, {"txid": B}]),  # verbosity 2's shape
        block(tx=[A] + [f"{n:064x}" for n in range(MAX_BLOCK_TXS)]),  # over the bound (T-205)
    ],
)
def test_a_reply_of_the_wrong_shape_is_malformed(reply: Any) -> None:
    with pytest.raises(MalformedTxError):
        block_txids(Node(reply), BLOCK)


def test_a_malformed_block_hash_is_refused_before_any_call() -> None:
    node = Node(block())
    with pytest.raises(ValueError, match="block hash"):
        block_txids(node, "BB" * 32)
    assert node.calls == []
