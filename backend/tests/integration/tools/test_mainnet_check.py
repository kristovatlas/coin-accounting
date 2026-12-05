"""The mainnet check's own logic against a scripted node: which scans it aborts (T-212), what it
refuses, and what it measures on mainnet, where only the human runs it. No node, no network."""

from __future__ import annotations

import signal
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from coinacct.rpc import RpcCallError, RpcTransportError
from harness.mainnet_check import BUSY_ADDRESS, TEST_DESCRIPTOR, CheckError, Scanner, main, report

INDEXES = {
    name: {"synced": True, "best_block_height": 2_000}
    for name in ("txindex", "basic block filter index", "txospenderindex")
}
BLOCK = {"tx": [{"vout": []}, {"vout": [{"scriptPubKey": {"address": "1Pub", "type": "pubkeyhash"}}]}]}


class Node:
    """A scripted node: each method's reply, or a callable given the params. Records every call."""

    def __init__(self, chain: str = "main", **replies: Any) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.replies: dict[str, Any] = {
            "getblockchaininfo": {"chain": chain, "blocks": 2_000, "pruned": False},
            "getnetworkinfo": {"version": 310_100, "subversion": "/Satoshi:31.1.0/"},
            "getblockcount": 2_000,
            "getdescriptorinfo": lambda p: {
                "descriptor": p[0] + "#chk",
                "isrange": "*" in p[0],
                "hasprivatekeys": "prv" in p[0],
            },
            "getindexinfo": INDEXES,
            "getblockhash": "hash",
            "getblock": BLOCK,
            "scanblocks": {"completed": True, "relevant_blocks": ["b1", "b2"]},
            "getdescriptoractivity": {"activity": [{"blockhash": "b1"}]},
        } | {k.replace("_", ""): v for k, v in replies.items()}

    def canary_refused(self) -> bool:
        return True  # the app's whitelist is active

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


def _indexes(**changed: Any) -> dict[str, Any]:
    return {k: v for k, v in (INDEXES | changed).items() if v is not None}


@pytest.mark.parametrize(
    ("replies", "problem"),
    [
        ({"get_network_info": {"version": 300_000, "subversion": "/Satoshi:30.0.0/"}}, "31.1 or newer"),
        ({"get_blockchain_info": {"chain": "main", "blocks": 2_000, "pruned": True}}, "pruned"),
        ({"get_index_info": _indexes(txospenderindex=None)}, "not enabled"),
    ],
)
def test_a_node_the_app_wouldnt_accept_is_refused_before_any_scan(
    replies: dict[str, Any], problem: str
) -> None:
    """ADR 0029's requirements, through the app's own checks (chain/node_checks.py)."""
    node = Node(**replies)
    with pytest.raises(CheckError, match=f"doesn't meet the app's requirements: .*{problem}"):
        _report(node)
    assert not [c for c in node.calls if c[0] == "scanblocks"]


@pytest.mark.parametrize("synced", [True, False])
def test_a_filter_index_short_of_the_stop_height_is_refused_before_any_scan(synced: bool) -> None:
    """The tip is 2,000, so the scans stop at 1,900: scanblocks would skip block 1,900 unread."""
    behind = {"synced": synced, "best_block_height": 1_899}
    node = Node(get_index_info=_indexes(**{"basic block filter index": behind}))
    with pytest.raises(CheckError, match="hasn't reached block 1900"):
        _report(node)
    assert not [c for c in node.calls if c[0] == "scanblocks"]


def test_indexes_still_syncing_past_the_stop_height_are_measured_and_named() -> None:
    """Core still catching up: the indexes are behind the tip (synced false) but past every scanned
    block, so the check runs, and the report says the timings include the sync's load."""
    syncing = {"synced": False, "best_block_height": 1_950}
    node = Node(
        get_index_info=_indexes(
            **{
                "basic block filter index": syncing,
                "txospenderindex": {**syncing, "best_block_height": 1_999},
            }
        )
    )
    out = "\n".join(_report(node))
    assert [c for c in node.calls if c[0] == "scanblocks"]
    assert (
        "**Indexes still syncing when the check started** (basic block filter index at 1950, tip at 2000; "
        "txospenderindex at 1999, tip at 2000)" in out
    )


def test_a_synced_node_gets_no_syncing_note() -> None:
    assert "still syncing" not in "\n".join(_report(Node()))


def test_a_node_whose_whitelist_isnt_active_is_refused() -> None:
    node = Node()
    node.canary_refused = lambda: False  # type: ignore[method-assign]
    with pytest.raises(CheckError, match="rpcwhitelist isn't active"):
        _report(node)


def test_an_abort_reply_that_isnt_true_or_false_leaves_it_unknown_t212() -> None:
    aborts: list[bool | None] = []
    scanner = Scanner(Node(scanblocks=KeyboardInterrupt()), Node(scanblocks=None), lambda: 0.0, aborts)
    with pytest.raises(KeyboardInterrupt):
        scanner.scan("addr(x)", 0, 1)
    assert aborts == [None]


@pytest.mark.parametrize("entry", [{"blockhash": "elsewhere"}, {"txid": "t"}, "b1"])
def test_an_activity_entry_for_a_block_not_asked_about_is_refused(entry: object) -> None:
    with pytest.raises(CheckError, match="getdescriptoractivity returned a malformed reply"):
        _report(Node(get_descriptor_activity={"activity": [entry]}))


def test_an_ignored_sighup_stays_ignored(tmp_path: Path, request: pytest.FixtureRequest) -> None:
    """As under nohup: a closed terminal doesn't stop the check."""
    original = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    request.addfinalizer(lambda: signal.signal(signal.SIGHUP, original))

    def hangup(_params: Any) -> Any:
        signal.raise_signal(signal.SIGHUP)
        return {"completed": True, "relevant_blocks": ["b1", "b2"]}

    connect = Connect(Node(scanblocks=hangup), Node())
    assert main(["--config", _config(tmp_path), "--pick-height", "1000", "--pick", "1"], connect=connect) == 0
    assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN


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
    node = Node(get_network_info={"version": 310_100, "subversion": "/Satoshi:31.1.0(my-node-name)/"})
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
    assert "--pick: a positive whole number" in capsys.readouterr().err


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


def _config(tmp_path: Path) -> str:
    config = tmp_path / "config.toml"
    config.write_text('[rpc]\nhost = "127.0.0.1"\nport = 8332\nuser = "u"\npassword = "p"\n')
    return str(config)


def test_an_interrupt_outside_its_scan_says_none_was_running_t212(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    abort = Node(scanblocks=True)
    connect = Connect(Node(get_descriptor_activity=KeyboardInterrupt()), abort)
    assert (
        main(["--config", _config(tmp_path), "--pick-height", "1000", "--pick", "1"], connect=connect) == 130
    )
    assert "interrupted: no scan of this check's was running" in capsys.readouterr().err
    assert abort.calls == []


def test_sigterm_during_its_scan_aborts_it_and_the_handlers_come_back_t212(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], request: pytest.FixtureRequest
) -> None:
    def mine(_signum: int, _frame: object) -> None:  # the caller's own handler
        raise AssertionError

    original = signal.signal(signal.SIGTERM, mine)
    request.addfinalizer(lambda: signal.signal(signal.SIGTERM, original))

    def terminated(_params: Any) -> Any:
        signal.raise_signal(signal.SIGTERM)  # as kill, or a closed terminal's SIGHUP, would

    abort = Node(scanblocks=True)
    connect = Connect(Node(scanblocks=terminated), abort)
    assert (
        main(["--config", _config(tmp_path), "--pick-height", "1000", "--pick", "1"], connect=connect) == 130
    )
    assert "interrupted: its scan was aborted" in capsys.readouterr().err
    assert abort.calls == [("scanblocks", ["abort"])]
    assert signal.getsignal(signal.SIGTERM) is mine


def test_a_reply_of_the_wrong_shape_is_a_one_line_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    connect = Connect(Node(get_block={}), Node())
    assert main(["--config", _config(tmp_path), "--pick-height", "1000", "--pick", "1"], connect=connect) == 1
    err = capsys.readouterr().err
    assert err == "mainnet check: a node reply wasn't of the expected shape\n"


def test_activity_is_read_in_chunks_and_the_busy_script_up_to_the_budget() -> None:
    hashes = [f"h{i}" for i in range(1_200)]

    def scan(params: Any) -> Any:
        found = hashes if params[1] == [f"addr({BUSY_ADDRESS})"] else hashes[:450]
        return {"completed": True, "relevant_blocks": found}

    node = Node(scanblocks=scan, get_descriptor_activity={"activity": []})
    text = "\n".join(_report(node))
    reads = [len(c[1][0]) for c in node.calls if c[0] == "getdescriptoractivity"]
    assert reads == [200, 200, 50] + [200] * 5  # the window's 450, then the busy script's first 1000
    assert "| 10 | 0.00 | 450 | 0 | 450 |" in text
    assert "on the first 1000 (the app's activity budget)" in text


def test_ranges_that_clamp_to_the_same_blocks_are_scanned_once() -> None:
    node = Node()
    _report(node, range_sizes=[5_000, 3_000], windows=[10])
    scans = [c for c in node.calls if c[0] == "scanblocks"]
    assert len(scans) == 1 + 1 + 1 + 1  # descriptor per range, one window, one script, busy


@pytest.mark.parametrize("change", ["reorg", "index"])
def test_a_scan_is_refused_when_the_chain_or_index_moves_under_it(change: str) -> None:
    """PLAN §1's scan protocol, step 3: rechecked after every scan."""
    scans = 0

    def scan(_params: Any) -> Any:
        nonlocal scans
        scans += 1
        return {"completed": True, "relevant_blocks": ["b1"]}

    def blockhash(_params: Any) -> str:
        return "other" if change == "reorg" and scans else "hash"

    def indexinfo(_params: Any) -> Any:
        height = 1_800 if change == "index" and scans else 2_000
        return _indexes(**{"basic block filter index": {"synced": True, "best_block_height": height}})

    node = Node(scanblocks=scan, get_block_hash=blockhash, get_index_info=indexinfo)
    with pytest.raises(CheckError, match="changed during a scan"):
        _report(node)
    assert scans == 1  # refused after the first scan
