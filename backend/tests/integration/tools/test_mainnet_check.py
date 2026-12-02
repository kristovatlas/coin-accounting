"""The mainnet check's own logic against a scripted node: which scans it aborts (T-212), what it
refuses, and what it measures on mainnet, where only the human runs it. No node, no network."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from coinacct.rpc import RpcCallError, RpcTransportError
from harness.mainnet_check import BUSY_ADDRESS, TEST_DESCRIPTOR, CheckError, Scanner, report

BLOCK = {"tx": [{"vout": []}, {"vout": [{"scriptPubKey": {"address": "1Pub", "type": "pubkeyhash"}}]}]}


class Node:
    """A scripted node: each method's reply, or a callable given the params. Records every call."""

    def __init__(self, chain: str = "main", **replies: Any) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.replies: dict[str, Any] = {
            "getblockchaininfo": {"chain": chain, "blocks": 2_000},
            "getnetworkinfo": {"subversion": "/Satoshi:31.1.0/"},
            "getdescriptorinfo": lambda p: {"descriptor": p[0] + "#chk", "isrange": "*" in p[0]},
            "getindexinfo": {"basic block filter index": {"synced": True, "best_block_height": 2_000}},
            "getblockhash": "hash",
            "getblock": BLOCK,
            "scanblocks": {"completed": True, "relevant_blocks": ["b1", "b2"]},
            "getdescriptoractivity": {"activity": [{"blockhash": "b1"}]},
        } | {k.replace("_", ""): v for k, v in replies.items()}

    def call(self, method: str, params: Sequence[Any] = ()) -> Any:
        self.calls.append((method, params))
        reply = self.replies[method]
        if isinstance(reply, BaseException):
            raise reply
        return reply(params) if callable(reply) else reply


def _report(node: Node, abort: Node | None = None, aborts: list[bool] | None = None, **kw: Any) -> list[str]:
    options: dict[str, Any] = {
        "pick_height": 1_000,
        "pick_count": 1,
        "range_sizes": [100],
        "windows": [10],
        "descriptor": None,
        "busy": None,
    } | kw
    return report(node, abort_rpc=abort, aborts=aborts, clock=lambda: 0.0, **options)


def test_on_mainnet_it_measures_the_test_key_and_the_busy_address() -> None:
    node = Node()
    text = "\n".join(_report(node))
    assert ("getdescriptorinfo", [TEST_DESCRIPTOR]) in node.calls
    assert f"BIP 32's test key, `{TEST_DESCRIPTOR}`" in text
    assert f"### High-volume script `{BUSY_ADDRESS}`" in text
    assert ("scanblocks", ["start", [f"addr({BUSY_ADDRESS})"], 1_801, 1_900, "basic"]) in node.calls
    # every candidate is read: 2 found, 1 with activity, 1 false positive
    assert "| 10 | 0.00 | 2 | 1 | 1 | 0.0000 |" in text


@pytest.mark.parametrize(
    ("chain", "descriptor", "refusal"),
    [
        ("main", "wpkh(xpub6Own/0/*)", "only the published test key"),
        ("regtest", None, "pass --descriptor"),
        ("regtest", "addr(bcrt1qnotranged)", "isn't ranged"),
    ],
)
def test_a_descriptor_it_wont_measure_is_refused(chain: str, descriptor: str | None, refusal: str) -> None:
    with pytest.raises(CheckError, match=refusal):
        _report(Node(chain), descriptor=descriptor)


def test_a_private_key_is_refused_before_it_reaches_the_node() -> None:
    node = Node("regtest")
    # synthetic: the prefix and base58 filler, the shape the check refuses (not a real key)
    xprv = "tprv" + "8ZgxMBicQKsPd" * 8
    with pytest.raises(CheckError, match="private key"):
        _report(node, descriptor=f"wpkh({xprv}/0/*)")
    assert not [c for c in node.calls if c[0] == "getdescriptorinfo"]


def test_a_filter_index_short_of_the_stop_height_is_refused() -> None:
    behind = {"basic block filter index": {"synced": False, "best_block_height": 1_500}}
    with pytest.raises(CheckError, match="hasn't reached block 1900"):
        _report(Node(get_index_info=behind))
    with pytest.raises(CheckError, match="hasn't reached"):
        _report(Node(get_index_info={}))
    # synced, as Core says while it catches up a new tip, but short of the stop height
    short = {"basic block filter index": {"synced": True, "best_block_height": 1_899}}
    with pytest.raises(CheckError, match="hasn't reached block 1900"):
        _report(Node(get_index_info=short))


def test_on_mainnet_the_human_picks_the_block() -> None:
    with pytest.raises(CheckError, match="pass --pick-height"):
        _report(Node(), pick_height=None)


def test_the_report_asks_the_human_to_check_the_addresses() -> None:
    assert "Check none of these is yours before pasting." in _report(Node())


def test_an_interrupt_during_the_abort_reports_the_scan_left_running_t212() -> None:
    abort = Node(scanblocks=KeyboardInterrupt())
    aborts: list[bool] = []
    scanner = Scanner(Node(scanblocks=KeyboardInterrupt()), abort, lambda: 0.0, aborts)
    with pytest.raises(KeyboardInterrupt):
        scanner.scan("addr(x)", 0, 1)
    assert aborts == [False]


def test_a_pick_height_past_the_stop_height_is_refused() -> None:
    with pytest.raises(CheckError, match="from 0 to 1900"):
        _report(Node(), pick_height=1_950)


@pytest.mark.parametrize("failure", [KeyboardInterrupt(), RpcTransportError("scanblocks: timed out")])
def test_a_scan_of_its_own_that_fails_is_aborted_t212(failure: BaseException) -> None:
    node, abort, aborts = Node(scanblocks=failure), Node(scanblocks=True), list[bool]()
    with pytest.raises(type(failure)):
        _report(node, abort, aborts)
    assert abort.calls == [("scanblocks", ["abort"])]
    assert aborts == [True]


def test_an_interrupt_outside_its_scan_aborts_nothing_t212() -> None:
    node, abort, aborts = (
        Node(get_descriptor_activity=KeyboardInterrupt()),
        Node(scanblocks=True),
        list[bool](),
    )
    with pytest.raises(KeyboardInterrupt):
        _report(node, abort, aborts)
    assert abort.calls == []
    assert aborts == []


def test_an_abort_the_node_refuses_is_recorded_as_not_done() -> None:
    abort = Node(scanblocks=RpcTransportError("scanblocks: unreachable"))
    aborts: list[bool] = []
    scanner = Scanner(Node(scanblocks=KeyboardInterrupt()), abort, lambda: 0.0, aborts)
    with pytest.raises(KeyboardInterrupt):
        scanner.scan("addr(x)", 0, 1)
    assert aborts == [False]


def test_a_scan_the_node_refuses_says_another_may_be_running() -> None:
    def busy(_params: Any) -> Any:
        raise RpcCallError("scanblocks", -8, "in progress")

    with pytest.raises(CheckError, match="is the app running"):
        _report(Node(scanblocks=busy))
