"""The human's mainnet perf check (PLAN §1, M1) and the addresses for the mainnet smoke test.

Run by the human against their own node, never by an agent (AGENTS.md). It uses only public data:
the scripts it measures are a well-known public test key and public addresses taken from a block
the human picks. It reads `config.toml` for the app's own read-only RPC user, connects through the
app's RPC client (loopback only, F2) and calls only methods on the app's allowlist. It writes
nothing; it prints a Markdown report to paste into PLAN.

    PYTHONPATH=backend:e2e .toolchain/bin/python3 -m harness.mainnet_check --config <data>/config.toml

It measures what PLAN §1 lists: the indexes' state (their sizes on disk need `du`, printed as a
command), `scanblocks` time per range for one script and for a ranged descriptor, candidate block
counts (false positives) for several window sizes, `getdescriptoractivity` time per block, and a
high-volume public script. Core runs one `scanblocks` at a time for every user: an interrupted run
aborts its scan.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from coinacct.config import parse
from coinacct.rpc import RpcClient, RpcError

# BIP 32 test vector 1's master public key: public, and used by nobody as a wallet.
TEST_XPUB: Final = (
    "xpub661MyMwAqRbcFtXgS5sYJABqqG9YLmC4Q1Rdap9gSE8NqtwybGhePY2gZ29E"
    "SFjqJoCu1Rupje8YtGqsefD265TMg7usUDFdp6W1EGMcet8"
)
# The genesis block's coinbase address: thousands of senders have paid it dust, so its history is long.
BUSY_ADDRESS: Final = "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa"
# Below the tip, as the app scans (chain/scans.py): the newest blocks never go through scanblocks.
TIP_MARGIN: Final = 100
ACTIVITY_BLOCKS: Final = 200  # chain/scans.py's chunk size
MAX_ACTIVITY_BLOCKS: Final = 1_000  # chain/scans.py's activity budget
TIMEOUT: Final = 3_600.0


class CheckError(RuntimeError):
    pass


@dataclass(frozen=True)
class Timed:
    seconds: float
    candidates: tuple[str, ...]


def scan(rpc: Any, scanobject: object, start: int, stop: int, clock: Callable[[], float]) -> Timed:
    began = clock()
    result = rpc.call("scanblocks", ["start", [scanobject], start, stop, "basic"])
    seconds = clock() - began
    if not isinstance(result, dict) or result.get("completed") is not True:
        raise CheckError(f"scanblocks didn't complete for {start}-{stop}")
    blocks = result.get("relevant_blocks")
    if not isinstance(blocks, list) or not all(isinstance(b, str) for b in blocks):
        raise CheckError("scanblocks returned malformed block hashes")
    return Timed(seconds, tuple(blocks))


def activity(
    rpc: Any, scanobject: object, blocks: Sequence[str], clock: Callable[[], float]
) -> tuple[float, int]:
    """The time `getdescriptoractivity` takes for `blocks`, and how many of them really hold activity."""
    began, real = clock(), set[str]()
    for i in range(0, len(blocks), ACTIVITY_BLOCKS):
        reply = rpc.call(
            "getdescriptoractivity", [list(blocks[i : i + ACTIVITY_BLOCKS]), [scanobject], False]
        )
        if not isinstance(reply, dict) or not isinstance(reply.get("activity"), list):
            raise CheckError("getdescriptoractivity returned a malformed reply")
        real.update(a["blockhash"] for a in reply["activity"] if isinstance(a, dict) and "blockhash" in a)
    return clock() - began, len(real)


def pick_addresses(rpc: Any, height: int, count: int) -> list[str]:
    """`count` distinct addresses paid in block `height`, after its coinbase, varying their types."""
    block = rpc.call("getblock", [rpc.call("getblockhash", [height]), 2])
    by_type: dict[str, list[str]] = {}
    for tx in block["tx"][1:]:
        for out in tx["vout"]:
            spk = out["scriptPubKey"]
            if "address" in spk and spk["address"] not in by_type.setdefault(spk["type"], []):
                by_type[spk["type"]].append(spk["address"])
    picked: list[str] = []
    while len(picked) < count and any(by_type.values()):
        for kind in sorted(by_type):
            if by_type[kind] and len(picked) < count:
                address = by_type[kind].pop(0)
                if address not in picked:
                    picked.append(address)
    if len(picked) < count:
        raise CheckError(f"block {height} pays fewer than {count} addresses; pick another block")
    return picked


def ranges(stop: int, sizes: Sequence[int]) -> list[tuple[int, int]]:
    return [(max(0, stop - size + 1), stop) for size in sizes]


def report(  # noqa: PLR0913 - the client, the options and the clock
    rpc: Any,
    *,
    pick_height: int | None,
    pick_count: int,
    range_sizes: Sequence[int],
    windows: Sequence[int],
    descriptor: str | None,
    busy: bool | None,
    clock: Callable[[], float] = time.perf_counter,
) -> list[str]:
    """The report's lines. `descriptor` is the ranged descriptor to measure (`/*` inside); None uses
    BIP 32's test key on mainnet. `busy` None measures the busy address on mainnet only."""
    info = rpc.call("getblockchaininfo")
    chain, tip = info["chain"], int(info["blocks"])
    version = rpc.call("getnetworkinfo")["subversion"]
    stop = tip - TIP_MARGIN
    if stop < 0:
        raise CheckError(f"the chain has {tip} blocks; it needs more than {TIP_MARGIN}")
    if descriptor is None:
        if chain != "main":
            raise CheckError(
                "on a chain other than mainnet, pass --descriptor (BIP 32's test key is a mainnet xpub)"
            )
        descriptor = f"wpkh({TEST_XPUB}/0/*)"
    descriptor = rpc.call("getdescriptorinfo", [descriptor])["descriptor"]
    out = [f"## Mainnet check: {chain}, {version}, tip {tip}", "", "### Indexes", ""]
    for name, state in sorted(rpc.call("getindexinfo").items()):
        out.append(f"- `{name}`: synced {state['synced']}, best block {state['best_block_height']}")
    out += ["", "Sizes on disk: run `du -sh <bitcoin datadir>/indexes/*` and paste the result here.", ""]

    height = stop - 1_000 if pick_height is None else pick_height
    addresses = pick_addresses(rpc, height, pick_count)
    out += [f"### Smoke-test addresses (paid in block {height})", ""] + [f"- `{a}`" for a in addresses] + [""]

    one = f"addr({addresses[0]})"
    out += [
        "### `scanblocks`, one script",
        "",
        "| Blocks | Range | Seconds | Candidate blocks |",
        "|---|---|---|---|",
    ]
    for start, end in ranges(stop, range_sizes):
        t = scan(rpc, one, start, end, clock)
        out.append(f"| {end - start + 1} | {start}-{end} | {t.seconds:.1f} | {len(t.candidates)} |")

    start, end = ranges(stop, [max(range_sizes)])[0]
    out += [
        "",
        f"### `scanblocks`, ranged descriptor `{descriptor}`, blocks {start}-{end}",
        "",
        "| Window (indexes) | Seconds | Candidate blocks | Blocks with activity"
        " | `getdescriptoractivity` s/block |",
        "|---|---|---|---|---|",
    ]
    for window in windows:
        t = scan(rpc, {"desc": descriptor, "range": [0, window - 1]}, start, end, clock)
        read = t.candidates[:MAX_ACTIVITY_BLOCKS]
        seconds, real = (
            activity(rpc, {"desc": descriptor, "range": [0, window - 1]}, read, clock) if read else (0.0, 0)
        )
        per = f"{seconds / len(read):.3f}" if read else "-"
        out.append(
            f"| {window} | {t.seconds:.1f} | {len(t.candidates)} | {real} of {len(read)} read | {per} |"
        )

    if busy if busy is not None else chain == "main":
        busy_object = f"addr({BUSY_ADDRESS})"
        t = scan(rpc, busy_object, start, end, clock)
        read = t.candidates[:MAX_ACTIVITY_BLOCKS]
        seconds, real = activity(rpc, busy_object, read, clock) if read else (0.0, 0)
        out += [
            "",
            f"### High-volume script `{BUSY_ADDRESS}` (the genesis address), blocks {start}-{end}",
            "",
            f"- `scanblocks`: {t.seconds:.1f} s, {len(t.candidates)} candidate blocks",
            f"- `getdescriptoractivity` on the first {len(read)}: {seconds:.1f} s, {real} with activity",
        ]
    return out


def _sizes(text: str) -> list[int]:
    values = [int(v) for v in text.split(",")]
    if not values or any(v < 1 for v in values):
        raise argparse.ArgumentTypeError("a comma-separated list of positive whole numbers")
    return values


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, required=True, help="the app's config.toml (its [rpc] user)")
    parser.add_argument("--pick-height", type=int, help="the block to take smoke-test addresses from")
    parser.add_argument("--pick", type=int, default=5, help="how many smoke-test addresses (default 5)")
    parser.add_argument(
        "--ranges", type=_sizes, default=[10_000, 50_000, 100_000], help="range sizes, in blocks"
    )
    parser.add_argument(
        "--windows", type=_sizes, default=[100, 1_000, 10_000], help="window sizes, in indexes"
    )
    parser.add_argument("--descriptor", help="a ranged descriptor to measure (default: BIP 32's test key)")
    parser.add_argument("--busy", action=argparse.BooleanOptionalAction, default=None)
    args = parser.parse_args(argv)
    rpc_config = parse(args.config.read_text(encoding="utf-8")).rpc
    rpc = RpcClient(rpc_config.host, rpc_config.port, rpc_config.user, rpc_config.password, timeout=TIMEOUT)
    try:
        lines = report(
            rpc,
            pick_height=args.pick_height,
            pick_count=args.pick,
            range_sizes=args.ranges,
            windows=args.windows,
            descriptor=args.descriptor,
            busy=args.busy,
        )
    except KeyboardInterrupt:
        rpc.call("scanblocks", ["abort"])
        sys.stderr.write("interrupted: the running scan was aborted\n")
        return 130
    except (CheckError, RpcError) as e:
        sys.stderr.write(f"mainnet check: {e}\n")
        return 1
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
