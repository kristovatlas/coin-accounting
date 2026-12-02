"""The human's mainnet check (PLAN §1, M1), run against a regtest node as the app's whitelisted user.

The node's wallets are used only as the harness user, to make transactions to find. Synthetic
regtest data only: on mainnet the human runs it, with public scripts (AGENTS.md).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from harness.mainnet_check import CheckError, main, report
from harness.regtest import RegtestNode, regtest_node
from tests.integration.conftest import app_client


@pytest.fixture(scope="module")
def node(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RegtestNode]:
    with regtest_node(tmp_path_factory.mktemp("regtest-check"), extra_args=["-fallbackfee=0.0001"]) as n:
        n.admin("createwallet", ["harness"])
        n.mine(101, _new(n))
        yield n


def _new(node: RegtestNode, kind: str = "bech32") -> str:
    return str(node.admin("getnewaddress", ["", kind]))


def _receive_descriptor(node: RegtestNode) -> str:
    """The wallet's public wpkh receive descriptor (`/0/*`), as the user would import it."""
    found = [
        d["desc"]
        for d in node.admin("listdescriptors")["descriptors"]
        if d["desc"].startswith("wpkh(") and not d["internal"]
    ]
    assert len(found) == 1
    return str(found[0])


@pytest.fixture(scope="module")
def paid(node: RegtestNode) -> tuple[int, dict[str, str]]:
    """One block paying three addresses of three types, one of them on the measured descriptor, with more
    than the 100-block margin mined on top so the check scans it."""
    to = {
        "witness_v0_keyhash": _new(node),
        "pubkeyhash": _new(node, "legacy"),
        "scripthash": _new(node, "p2sh-segwit"),
    }
    node.admin("sendmany", ["", {a: "0.1" for a in to.values()}])
    node.mine(1, _new(node))
    height = int(node.admin("getblockcount"))
    node.mine(120, _new(node))
    return height, to


def test_the_report_lists_a_blocks_addresses_and_finds_the_descriptors_activity(
    node: RegtestNode, paid: tuple[int, dict[str, str]]
) -> None:
    height, to = paid
    lines = report(
        app_client(node),
        pick_height=height,
        pick_count=3,
        range_sizes=[50, 200],
        windows=[5, 50],
        descriptor=_receive_descriptor(node),
        busy=False,
    )
    text = "\n".join(lines)
    assert text.startswith("## Mainnet check: regtest")
    picked = re.findall(r"^- `([^`]+)`$", text, re.MULTILINE)
    # one address of each type, every one paid in the block (the change may stand in for the bech32 one)
    block = node.admin("getblock", [node.admin("getblockhash", [height]), 2])
    paid_there = {
        o["scriptPubKey"].get("address"): o["scriptPubKey"]["type"]
        for t in block["tx"][1:]
        for o in t["vout"]
    }
    assert len(picked) == 3
    assert sorted(paid_there[a] for a in picked) == sorted(to)
    assert {to["pubkeyhash"], to["scripthash"]} <= set(picked)
    # each table covers both ranges, largest first and cut at block 0; the descriptor's first row is
    # the one cold row, and both 200-block scans hold the blocks that paid the wallet
    stop = node.admin("getblockcount") - 100
    rows = re.findall(r"^\| (\d+) \| (\d+)-(\d+) \| [\d.]+( \(first\))? \| (\d+) \|$", text, re.MULTILINE)
    expected = [("0", str(stop)), (str(stop - 49), str(stop))]
    assert [(r[1], r[2]) for r in rows] == expected * 2
    assert [r[3] for r in rows] == [" (first)", "", "", ""]
    assert int(rows[0][4]) >= 1 and int(rows[2][4]) >= 1
    for window in (5, 50):
        row = re.search(
            rf"^\| {window} \| [\d.]+ \| (\d+) \| (\d+) \| (\d+) \| [\d.]+ \|$", text, re.MULTILINE
        )
        assert row is not None, text
        candidates, real, false_positives = (int(g) for g in row.groups())
        assert real >= 1 and false_positives == candidates - real
    assert "the descriptor given (not shown)" in text and "tpub" not in text  # never printed
    assert "High-volume" not in text  # not asked for off mainnet


def test_off_mainnet_it_needs_a_descriptor(node: RegtestNode, paid: tuple[int, dict[str, str]]) -> None:
    with pytest.raises(CheckError, match="pass --descriptor"):
        report(
            app_client(node),
            pick_height=paid[0],
            pick_count=1,
            range_sizes=[50],
            windows=[5],
            descriptor=None,
            busy=False,
        )


def test_the_command_reads_the_apps_config_and_prints_the_report(
    node: RegtestNode, paid: tuple[int, dict[str, str]], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        f'[rpc]\nhost = "127.0.0.1"\nport = {node.port}\n'
        f'user = "{node.app_user}"\npassword = "{node.app_password}"\n'
    )
    argv = ["--config", str(config), "--pick-height", str(paid[0]), "--pick", "2", "--ranges", "50"]
    argv += ["--windows", "5", "--descriptor", _receive_descriptor(node), "--no-busy"]
    assert main(argv) == 0
    out = capsys.readouterr()
    assert "## Mainnet check: regtest" in out.out
    assert node.app_password not in out.out + out.err  # the credentials stay in the config


def test_a_block_with_too_few_addresses_is_refused(
    node: RegtestNode, paid: tuple[int, dict[str, str]]
) -> None:
    with pytest.raises(CheckError, match="pick another block"):
        report(
            app_client(node),
            pick_height=paid[0] + 1,  # only a coinbase
            pick_count=1,
            range_sizes=[50],
            windows=[5],
            descriptor=_receive_descriptor(node),
            busy=False,
        )


def test_a_node_that_refuses_the_call_is_a_one_line_error(
    node: RegtestNode, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        f'[rpc]\nhost = "127.0.0.1"\nport = {node.port}\nuser = "{node.app_user}"\npassword = "wrong"\n'
    )
    assert main(["--config", str(config), "--descriptor", "addr(bcrt1qunused)", "--no-busy"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("mainnet check: ") and err.count("\n") == 1
