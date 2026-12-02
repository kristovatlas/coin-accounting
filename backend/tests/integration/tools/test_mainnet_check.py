"""The mainnet check's own logic against a scripted node: which scans it aborts (T-212), what it
refuses, and what it measures on mainnet, where only the human runs it. No node, no network."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from coinacct.rpc import RpcCallError, RpcTransportError
from harness.mainnet_check import BUSY_ADDRESS, TEST_DESCRIPTOR, CheckError, Scanner, main, report

BLOCK = {"tx": [{"vout": []}, {"vout": [{"scriptPubKey": {"address": "1Pub", "type": "pubkeyhash"}}]}]}


class Node:
    """A scripted node: each method's reply, or a callable given the params. Records every call."""

    def __init__(self, chain: str = "main", **replies: Any) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.replies: dict[str, Any] = {
            "getblockchaininfo": {"chain": chain, "blocks": 2_000},
            "getnetworkinfo": {"subversion": "/Satoshi:31.1.0/"},
            "getdescriptorinfo": lambda p: {
                "descriptor": p[0] + "#chk",
                "isrange": "*" in p[0],
                "hasprivatekeys": "prv" in p[0],
            },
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


def _report(
    node: Node, abort: Node | None = None, aborts: list[bool | None] | None = None, **kw: Any
) -> list[str]:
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
    aborts: list[bool | None] = []
    scanner = Scanner(Node(scanblocks=KeyboardInterrupt()), abort, lambda: 0.0, aborts)
    with pytest.raises(KeyboardInterrupt):
        scanner.scan("addr(x)", 0, 1)
    assert aborts == [None]


def test_a_pick_height_past_the_stop_height_is_refused() -> None:
    with pytest.raises(CheckError, match="from 0 to 1900"):
        _report(Node(), pick_height=1_950)


@pytest.mark.parametrize("failure", [KeyboardInterrupt(), RpcTransportError("scanblocks: timed out")])
def test_a_scan_of_its_own_that_fails_is_aborted_t212(failure: BaseException) -> None:
    node, abort, aborts = Node(scanblocks=failure), Node(scanblocks=True), list[bool | None]()
    with pytest.raises(type(failure)):
        _report(node, abort, aborts)
    assert abort.calls == [("scanblocks", ["abort"])]
    assert aborts == [True]


def test_an_interrupt_outside_its_scan_aborts_nothing_t212() -> None:
    node, abort, aborts = (
        Node(get_descriptor_activity=KeyboardInterrupt()),
        Node(scanblocks=True),
        list[bool | None](),
    )
    with pytest.raises(KeyboardInterrupt):
        _report(node, abort, aborts)
    assert abort.calls == []
    assert aborts == []


def test_an_abort_that_finds_no_scan_says_it_had_ended_t212() -> None:
    aborts: list[bool | None] = []
    scanner = Scanner(Node(scanblocks=KeyboardInterrupt()), Node(scanblocks=False), lambda: 0.0, aborts)
    with pytest.raises(KeyboardInterrupt):
        scanner.scan("addr(x)", 0, 1)
    assert aborts == [False]


def test_an_abort_the_node_refuses_is_recorded_as_unknown() -> None:
    abort = Node(scanblocks=RpcTransportError("scanblocks: unreachable"))
    aborts: list[bool | None] = []
    scanner = Scanner(Node(scanblocks=KeyboardInterrupt()), abort, lambda: 0.0, aborts)
    with pytest.raises(KeyboardInterrupt):
        scanner.scan("addr(x)", 0, 1)
    assert aborts == [None]


def test_a_scan_the_node_refuses_says_another_may_be_running() -> None:
    def busy(_params: Any) -> Any:
        raise RpcCallError("scanblocks", -8, "in progress")

    with pytest.raises(CheckError, match="is the app running"):
        _report(Node(scanblocks=busy))


def test_the_descriptor_is_scanned_once_per_range_at_the_widest_window() -> None:
    node = Node()
    _report(node, range_sizes=[100, 50], windows=[10, 20])
    ranged = [
        c[1][2:4]
        for c in node.calls
        if c[0] == "scanblocks" and c[1][1] == [{"desc": TEST_DESCRIPTOR + "#chk", "range": [0, 19]}]
    ]
    assert ranged == [[1_801, 1_900], [1_851, 1_900], [1_801, 1_900]]  # each range, then the window table's


def test_the_header_prints_only_the_nodes_version() -> None:
    node = Node(get_network_info={"subversion": "/Satoshi:31.1.0(my-node-name)/"})
    assert _report(node)[0] == "## Mainnet check: main, Bitcoin Core 31.1.0, tip 2000"


class Connect:
    """`main`'s connect: the scan client first, then the abort client."""

    def __init__(self, scan: Node, abort: Node) -> None:
        self.nodes = [scan, abort]

    def __call__(self, *_endpoint: Any, timeout: float) -> Node:
        return self.nodes.pop(0)


@pytest.mark.parametrize(
    "case",
    [
        (KeyboardInterrupt(), True, 130, "interrupted: its scan was aborted"),
        (KeyboardInterrupt(), False, 130, "interrupted: its scan had already ended"),
        (RpcTransportError("scanblocks: lost"), RpcTransportError("x"), 1, "its scan may still be running"),
    ],
)
def test_the_command_says_what_became_of_its_scan_t212(
    case: tuple[BaseException, Any, int, str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    failure, abort_reply, code, said = case
    config = tmp_path / "config.toml"
    config.write_text('[rpc]\nhost = "127.0.0.1"\nport = 8332\nuser = "u"\npassword = "p"\n')
    connect = Connect(Node(scanblocks=failure), Node(scanblocks=abort_reply))
    assert main(["--config", str(config), "--pick-height", "1000", "--pick", "1"], connect=connect) == code
    err = capsys.readouterr().err
    assert said in err and err.count("\n") == 1


def test_a_pick_count_below_one_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["--config", str(tmp_path / "c.toml"), "--pick", "0"])
    assert "positive whole number" in capsys.readouterr().err


def test_a_descriptor_the_node_says_is_private_is_refused() -> None:
    # past the local check (no key-shaped token), but Core says it holds a key
    with pytest.raises(CheckError, match="holds private keys"):
        _report(Node("regtest"), descriptor="wpkh(shortprv/0/*)")


def test_a_config_it_cant_read_is_refused_without_its_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "secret-volume-name" / "config.toml"
    assert main(["--config", str(missing), "--pick-height", "1"]) == 1
    err = capsys.readouterr().err
    assert "can't read the config file" in err and "secret-volume-name" not in err
