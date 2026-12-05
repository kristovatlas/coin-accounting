"""The human's mainnet perf check (PLAN §1, M1) and the addresses for the mainnet smoke test.

Run by the human against their own node, never by an agent (AGENTS.md), **with the app stopped**:
Core runs one `scanblocks` at a time for every RPC user, so the app's scans and these would refuse
each other. It reads `config.toml` for the app's own read-only RPC user, connects through the app's
RPC client (loopback only, F2) and calls only methods on the app's allowlist. It writes nothing; it
prints a Markdown report to paste into PLAN, so it measures public scripts only:

- a published test key (BIP 32's test vector 1), never a descriptor of the human's: on mainnet
  `--descriptor` is refused, and a descriptor given elsewhere is never printed;
- the genesis address, as the high-volume script;
- addresses paid in one block. Pick a block you have no transaction in: `--pick-height` is required
  on mainnet (elsewhere the default is 1,000 blocks below the scan's stop height).

    PYTHONPATH=backend:e2e .toolchain/bin/python3 -m harness.mainnet_check --config <data>/config.toml \
        --pick-height <a block with none of your transactions>

It measures what PLAN §1 lists: the indexes' state (their sizes on disk need `du`, printed as a
command), `scanblocks` time per range for one script and for a ranged descriptor, candidate blocks
and false positives for several window sizes, `getdescriptoractivity` time per block, and a
high-volume public script. The ranged descriptor's largest range runs first, so only its row isn't
warmed by the check; later rows reuse what the node and the OS have cached, and the report says so.

When the check is interrupted (Ctrl-C, SIGTERM, SIGHUP) or loses the node while its own `scanblocks`
may be running, it aborts the node's running scan (T-212). Core's abort isn't tied to a caller, so
with the app running it could stop the app's scan instead: stop the app first. A node reply of the
wrong shape is a one-line error.
"""

from __future__ import annotations

import argparse
import signal
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from coinacct.chain.node_checks import NodeFacts, Problem, check_node
from coinacct.config import parse
from coinacct.domain.keys import has_private_material
from coinacct.rpc import RpcCallError, RpcClient, RpcError, RpcTransportError

# BIP 32 test vector 1's master public key: a published test key, not anyone's private wallet.
TEST_XPUB: Final = (
    "xpub661MyMwAqRbcFtXgS5sYJABqqG9YLmC4Q1Rdap9gSE8NqtwybGhePY2gZ29E"
    "SFjqJoCu1Rupje8YtGqsefD265TMg7usUDFdp6W1EGMcet8"
)
TEST_DESCRIPTOR: Final = f"wpkh({TEST_XPUB}/0/*)"
# The genesis block's coinbase address: thousands of senders have paid it dust, so its history is long.
BUSY_ADDRESS: Final = "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa"
# Below the tip, as the app scans (chain/scans.py): the newest blocks never go through scanblocks.
TIP_MARGIN: Final = 100
ACTIVITY_BLOCKS: Final = 200  # chain/scans.py's chunk size
MAX_ACTIVITY_BLOCKS: Final = 1_000  # chain/scans.py's activity budget
FILTER_INDEX: Final = "basic block filter index"
TIMEOUT: Final = 3_600.0
ABORT_TIMEOUT: Final = 10.0
SCAN_IN_PROGRESS: Final = -8  # Core's code when another scan is running (or the request is invalid)


class CheckError(RuntimeError):
    pass


@dataclass(frozen=True)
class Timed:
    seconds: float
    candidates: tuple[str, ...]


@dataclass
class Scanner:
    """Runs `scanblocks`, and aborts the node's running scan when the check's own may still be running:
    an interrupt or a transport error during its `scanblocks` call (T-212). Core's abort isn't tied to
    a caller, so with the app running it could stop the app's scan instead: stop the app first.
    `abort_rpc` is a second client with a short timeout, since the first may be the one that failed."""

    rpc: Any
    abort_rpc: Any
    clock: Callable[[], float] = time.perf_counter
    aborted: list[bool | None] = field(default_factory=list)
    # PLAN §1's scan protocol, step 3: checked after every scan, since scanblocks skips a filter range
    # it can't read and still says it completed
    guard: Callable[[], None] = lambda: None

    def scan(self, scanobject: object, start: int, stop: int) -> Timed:
        began = self.clock()
        try:
            result = self.rpc.call("scanblocks", ["start", [scanobject], start, stop, "basic"])
        except RpcCallError as e:
            if e.code == SCAN_IN_PROGRESS:
                raise CheckError(
                    "the node refused the scan: another scan may be running (is the app running? stop it "
                    "first), or the descriptor isn't valid for it"
                ) from None
            raise
        except (KeyboardInterrupt, RpcTransportError):
            self._abort()
            raise
        seconds = self.clock() - began
        if not isinstance(result, dict) or result.get("completed") is not True:
            raise CheckError(f"scanblocks didn't complete for {start}-{stop}")
        blocks = result.get("relevant_blocks")
        if not isinstance(blocks, list) or not all(isinstance(b, str) for b in blocks):
            raise CheckError("scanblocks returned malformed block hashes")
        self.guard()
        return Timed(seconds, tuple(blocks))

    def _abort(self) -> None:
        # None until the node answers, so a failed or interrupted abort says its outcome is unknown;
        # Core answers false when no scan was running any more
        self.aborted.append(None)
        try:
            reply = self.abort_rpc.call("scanblocks", ["abort"])
            # only Core's true or false says what happened; anything else leaves it unknown
            self.aborted[-1] = reply if isinstance(reply, bool) else None
        except RpcError:
            pass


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
        asked = set(blocks[i : i + ACTIVITY_BLOCKS])
        for entry in reply["activity"]:
            # an entry that isn't for a block asked about would skew the false positives
            if not isinstance(entry, dict) or entry.get("blockhash") not in asked:
                raise CheckError("getdescriptoractivity returned a malformed reply")
            real.add(entry["blockhash"])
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
    """Each size's range, ending at `stop`, largest first (so the first scan is the cold one)."""
    return sorted({(max(0, stop - size + 1), stop) for size in sizes})  # deduplicated after clamping


def _descriptor(rpc: Any, chain: str, given: str | None) -> tuple[str, str]:
    """The ranged descriptor to measure, and how the report names it (never the descriptor itself
    unless it is the published test key)."""
    if given is None:
        if chain != "main":
            raise CheckError(
                "on a chain other than mainnet, pass --descriptor (the test key is a mainnet xpub)"
            )
        given, label = TEST_DESCRIPTOR, f"BIP 32's test key, `{TEST_DESCRIPTOR}`"
    elif chain == "main":
        raise CheckError("on mainnet the check measures only the published test key: leave out --descriptor")
    else:
        label = "the descriptor given (not shown)"
    if has_private_material(given):
        raise CheckError("the descriptor holds a private key: give its public form")
    info = rpc.call("getdescriptorinfo", [given])
    if info.get("hasprivatekeys") is not False:  # as chain/descriptors.py checks every import
        raise CheckError("the node says the descriptor holds private keys; give a public one")
    if info.get("isrange") is not True:
        raise CheckError("the descriptor isn't ranged: give one with /* in it")
    return str(info["descriptor"]), label


def _filter_index_reaches(rpc: Any, stop: int) -> list[str]:
    indexes = rpc.call("getindexinfo")
    state = indexes.get(FILTER_INDEX)
    # its height, not its synced flag, which stays false while Core catches up past `stop`
    if not isinstance(state, dict) or state.get("best_block_height", -1) < stop:
        # scanblocks skips a filter range it can't read and still says it completed (chain/scans.py)
        raise CheckError(f"the block filter index hasn't reached block {stop}: wait for it to sync")
    return [
        f"- `{name}`: synced {s['synced']}, best block {s['best_block_height']}"
        for name, s in sorted(indexes.items())
    ]


def _still_covered(rpc: Any, stop: int, stop_hash: str) -> None:
    state = rpc.call("getindexinfo").get(FILTER_INDEX)
    height = state.get("best_block_height", -1) if isinstance(state, dict) else -1
    if height < stop or rpc.call("getblockhash", [stop]) != stop_hash:
        raise CheckError(
            f"the chain or the block filter index changed during a scan (block {stop}): the "
            "measurement may have skipped blocks, so run the check again"
        )


def _accepted_node(rpc: Any) -> tuple[NodeFacts, list[str]]:
    """The app's own node checks (ADR 0029: Core 31.1 or newer, unpruned, the three indexes enabled,
    the whitelist active), so the measurements come from a node the app would accept once synced.
    An index behind the tip is allowed: the check scans only up to TIP_MARGIN blocks below it, and
    `_filter_index_reaches` and the scan guard refuse a filter index short of that. Returns the
    facts and the indexes still behind the tip, which the report names (their sync loads the node)."""
    checked = check_node(rpc, None, sync_attempts=1)
    problems = [f for f in checked.findings if f.problem is not Problem.INDEX_NOT_SYNCED]
    if checked.facts is None or problems:
        raise CheckError(
            "the node doesn't meet the app's requirements: " + "; ".join(str(f) for f in problems)
        )
    behind = [f.detail for f in checked.findings if f.problem is Problem.INDEX_NOT_SYNCED]
    return checked.facts, behind


def report(  # noqa: PLR0913 - the client, the options and the clock
    rpc: Any,
    *,
    pick_height: int | None,
    pick_count: int,
    range_sizes: Sequence[int],
    windows: Sequence[int],
    descriptor: str | None,
    busy: bool | None,
    abort_rpc: Any = None,
    aborts: list[bool | None] | None = None,
    clock: Callable[[], float] = time.perf_counter,
) -> list[str]:
    """The report's lines. `descriptor` is a ranged descriptor to measure off mainnet; on mainnet
    the published test key is measured. `busy` None measures the busy address on mainnet only.
    Each abort's result is appended to `aborts`."""
    scanner = Scanner(
        rpc, abort_rpc if abort_rpc is not None else rpc, clock, aborts if aborts is not None else []
    )
    facts, behind = _accepted_node(rpc)
    chain, tip = facts.chain, facts.block_count
    # the version number only: a node's -uacomment can add its own text to the subversion string
    version = f"Bitcoin Core {facts.version // 10_000}.{facts.version // 100 % 100}.{facts.version % 100}"
    stop = tip - TIP_MARGIN
    if stop < 0:
        raise CheckError(f"the chain has {tip} blocks; it needs more than {TIP_MARGIN}")
    if pick_height is None and chain == "main":
        raise CheckError("on mainnet, pass --pick-height: a block with none of your transactions")
    height = max(0, stop - 1_000) if pick_height is None else pick_height
    if not 0 <= height <= stop:
        raise CheckError(f"--pick-height must be from 0 to {stop} (the scan's stop height)")
    desc, label = _descriptor(rpc, chain, descriptor)
    out = [f"## Mainnet check: {chain}, {version}, tip {tip}", "", "### Indexes", ""]
    out += _filter_index_reaches(rpc, stop)
    if behind:
        out += [
            "",
            f"**Indexes still syncing when the check started** ({'; '.join(behind)}): Core was "
            "building them while it ran, so the timings include that load and overstate a synced "
            "node's. Every scan stayed below the filter index's height.",
        ]
    stop_hash = rpc.call("getblockhash", [stop])
    scanner.guard = lambda: _still_covered(rpc, stop, stop_hash)
    out += [
        "",
        "Sizes on disk: from inside the Bitcoin datadir, run `du -sh indexes/*` (so no path of yours is "
        "printed) and paste the result here.",
        "",
    ]

    addresses = pick_addresses(rpc, height, pick_count)
    out += [
        f"### Smoke-test addresses (paid in block {height})",
        "",
        "Check none of these is yours before pasting.",
        "",
    ]
    out += [f"- `{a}`" for a in addresses]
    out += [
        "",
        "Before pasting: confirm you have no transaction in this block; otherwise rerun with another "
        "`--pick-height`.",
        "",
        "Timings: each table's rows run in order. Only the row marked (first), and the first "
        "`getdescriptoractivity` row, aren't warmed by this check; what the node and the OS had cached "
        "before it is unknown. Later rows reuse what the check read, so they understate a first scan.",
        "",
    ]

    all_ranges = ranges(stop, range_sizes)
    widest = max(windows)
    ranged = {"desc": desc, "range": [0, widest - 1]}
    out += [
        f"### `scanblocks`, ranged descriptor ({label}, {widest} indexes), per range",
        "",
        "| Blocks | Range | Seconds | Candidate blocks |",
        "|---|---|---|---|",
    ]
    for i, (start, end) in enumerate(all_ranges):
        t = scanner.scan(ranged, start, end)
        cold = " (first)" if i == 0 else ""
        out.append(f"| {end - start + 1} | {start}-{end} | {t.seconds:.2f}{cold} | {len(t.candidates)} |")

    start, end = all_ranges[0]
    out += [
        "",
        f"### Ranged descriptor per window, blocks {start}-{end}",
        "",
        "| Window (indexes) | Seconds | Candidate blocks | With activity | False positives"
        " | `getdescriptoractivity` s/block |",
        "|---|---|---|---|---|---|",
    ]
    for window in windows:
        scanobject = {"desc": desc, "range": [0, window - 1]}
        t = scanner.scan(scanobject, start, end)
        # every candidate is read, so the false positives are counted exactly
        seconds, real = activity(rpc, scanobject, t.candidates, clock) if t.candidates else (0.0, 0)
        per = f"{seconds / len(t.candidates):.4f}" if t.candidates else "-"
        found = len(t.candidates)
        out.append(f"| {window} | {t.seconds:.2f} | {found} | {real} | {found - real} | {per} |")

    one = f"addr({addresses[0]})"
    out += [
        "",
        "### `scanblocks`, one script (the first smoke-test address), per range",
        "",
        "| Blocks | Range | Seconds | Candidate blocks (true matches included) |",
        "|---|---|---|---|",
    ]
    for start_one, end_one in all_ranges:
        t = scanner.scan(one, start_one, end_one)
        out.append(
            f"| {end_one - start_one + 1} | {start_one}-{end_one} | {t.seconds:.2f} | {len(t.candidates)} |"
        )

    if busy if busy is not None else chain == "main":
        busy_object = f"addr({BUSY_ADDRESS})"
        t = scanner.scan(busy_object, start, end)
        read = t.candidates[:MAX_ACTIVITY_BLOCKS]
        seconds, real = activity(rpc, busy_object, read, clock) if read else (0.0, 0)
        out += [
            "",
            f"### High-volume script `{BUSY_ADDRESS}` (the genesis address), blocks {start}-{end}",
            "",
            f"- `scanblocks`: {t.seconds:.2f} s, {len(t.candidates)} candidate blocks",
            f"- `getdescriptoractivity` on the first {len(read)} (the app's activity budget):"
            f" {seconds:.2f} s, {real} with activity",
        ]
    return out


def _sizes(text: str) -> list[int]:
    try:
        values = [int(v) for v in text.split(",")]
    except ValueError:
        raise argparse.ArgumentTypeError("a comma-separated list of positive whole numbers") from None
    if not values or any(v < 1 for v in values):
        raise argparse.ArgumentTypeError("a comma-separated list of positive whole numbers")
    return values


def _interrupt(_signum: int, _frame: object) -> None:
    raise KeyboardInterrupt


def _positive(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        value = 0
    if value < 1:
        raise argparse.ArgumentTypeError("a positive whole number")
    return value


def _aborted(aborts: list[bool | None]) -> str:
    if not aborts:
        return "no scan of this check's was running"
    if aborts[-1] is None:
        return (
            "its scan may still be running (the abort failed): check `scanblocks status`, and abort it "
            "only if no other program is scanning"
        )
    return "its scan was aborted" if aborts[-1] else "its scan had already ended"


def main(argv: Sequence[str] | None = None, connect: Callable[..., Any] = RpcClient) -> int:
    # closing the terminal, or kill, takes the same path as Ctrl-C, so a running scan is aborted;
    # the previous handlers come back on return
    # a signal already ignored (as nohup ignores SIGHUP) stays ignored
    previous = {
        sig: signal.signal(sig, _interrupt)
        for sig in (signal.SIGTERM, signal.SIGHUP)
        if signal.getsignal(sig) is not signal.SIG_IGN
    }
    try:
        return _main(argv, connect)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _main(argv: Sequence[str] | None, connect: Callable[..., Any]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, required=True, help="the app's config.toml (its [rpc] user)")
    parser.add_argument(
        "--pick-height",
        type=int,
        help="the block to take smoke-test addresses from: one you have no transaction in (required "
        "on mainnet)",
    )
    parser.add_argument("--pick", type=_positive, default=5, help="how many smoke-test addresses (default 5)")
    parser.add_argument(
        "--ranges", type=_sizes, default=[10_000, 50_000, 100_000], help="range sizes, in blocks"
    )
    parser.add_argument(
        "--windows", type=_sizes, default=[100, 1_000, 10_000], help="window sizes, in indexes"
    )
    parser.add_argument("--descriptor", help="off mainnet only: a public ranged descriptor to measure")
    parser.add_argument("--busy", action=argparse.BooleanOptionalAction, default=None)
    args = parser.parse_args(argv)
    args.windows = sorted(set(args.windows))
    aborts: list[bool | None] = []
    try:
        try:
            text = args.config.read_text(encoding="utf-8")
        except OSError:  # its message would print the path, which names the data volume
            raise CheckError("can't read the config file given") from None
        rpc_config = parse(text).rpc
        endpoint = (rpc_config.host, rpc_config.port, rpc_config.user, rpc_config.password)
        rpc, abort_rpc = connect(*endpoint, timeout=TIMEOUT), connect(*endpoint, timeout=ABORT_TIMEOUT)
        lines = report(
            rpc,
            pick_height=args.pick_height,
            pick_count=args.pick,
            range_sizes=args.ranges,
            windows=args.windows,
            descriptor=args.descriptor,
            busy=args.busy,
            abort_rpc=abort_rpc,
            aborts=aborts,
        )
    except KeyboardInterrupt:
        sys.stderr.write(f"interrupted: {_aborted(aborts)}\n")
        return 130
    except RpcTransportError as e:
        sys.stderr.write(f"mainnet check: {e}; {_aborted(aborts)}\n")
        return 1
    except (CheckError, RpcError, OSError, ValueError) as e:
        sys.stderr.write(f"mainnet check: {e}\n")
        return 1
    except (KeyError, TypeError, AttributeError, IndexError):
        sys.stderr.write("mainnet check: a node reply wasn't of the expected shape\n")
        return 1
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
