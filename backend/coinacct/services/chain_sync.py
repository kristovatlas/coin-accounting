"""Keeping the chain cache in step with the node (architecture §8.1, §8.4; PLAN §1; THREAT_MODEL
T-207, T-210, T-212).

- `at_startup`, after the node checks pass (§8.1): abort a scan the app may have left running
  (`chain.scans.recover`), then the fork-point check against the reference tip (`chain.reorg`).
- `sync`, the tip-change job (§8.4): catch up (invalidating what a reorg removed), extend every
  subject's coverage to the new target, and only then make the target the last-seen tip. A subject
  that can't be extended right now (a stale or aborted range, a busy scan slot, a lagging filter
  index, a budget the user hasn't agreed to) leaves the catch-up unfinished, so the next tip check
  retries it. The chain moving under the sync stops it: the next one catches up first.
- What a reorg removed is kept in the user DB's review queue (`chain_cache.pending_review`) until
  the events built on it are flagged, so a crash or a failed sync never loses it (T-207, T-506).
  Every `SyncResult` reports the whole queue.
- Before the target becomes the last-seen tip, the mempool pass is rebuilt at that tip, one subject
  at a time (§8.4; `chain.mempool`), so one busy script over the limit only hides its own unconfirmed
  activity (T-205); `mempool_refused` names the subjects without a pass. The pass never holds up
  confirmed progress: a refused or failed one only leaves the ledger blocking the traced wallets it
  couldn't cover (`services.jobs.LastMempool`, ADR 0041 §5). Between blocks, `mempool_refresh` runs
  the pass alone. Only a tip that moved during it leaves
  the catch-up unfinished.
- Last, the transactions the stored events and lot links name are cached, up to a bound per sync
  (`services.named_txs`, #372), so the ledger can trace wallet spends and check links. Like the
  mempool pass it never holds up confirmed progress: what it can't cache now waits for the next sync.

The job runs on the one job worker (§3): Core runs one `scanblocks` at a time, so subjects are
scanned one after another. A stale range is retried a few times (§8.2) before the subject waits for
the next sync. Each sync starts with `recover`, so a scan a lost connection left running on the
node is aborted before anything scans again; transport errors themselves reach the caller (the job
fails, and the next sync recovers).
"""

from __future__ import annotations

import logging
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Final

from coinacct.chain import mempool, reorg, scans
from coinacct.chain.mempool import PendingActivity
from coinacct.chain.reorg import NodeSyncingError, TipChange, TipMovedError
from coinacct.chain.scans import (
    ActivityBudgetError,
    ChainMovedError,
    MalformedScanError,
    Scan,
    ScanAbortedError,
    ScanBusyError,
    ScanInFlightError,
    StaleScanError,
)
from coinacct.chain.txs import ChainRpc, NodeError
from coinacct.services import named_txs
from coinacct.services.named_txs import NamedTxs
from coinacct.storage.chain_cache import (
    StaleTipError,
    complete_scan_target,
    coverage,
    pending_review,
    reference_tip,
)
from coinacct.storage.chain_state import Tip
from coinacct.storage.db import Connection, DbError

log = logging.getLogger(__name__)

# §8.2: a range whose guard failed is retried, then the subject waits for the next sync.
RANGE_RETRIES: Final = 3
# A mempool pass splits an address bucket over the limit into this many calls at most (T-205)
SPLIT_LIMIT: Final = 64


@dataclass(frozen=True, slots=True)
class SyncResult:
    """What one sync did. `target` is the tip it worked towards; `complete` is whether everything is
    caught up to it. `waiting` names the subjects left for the next sync, and `over_budget` those
    that need the user to agree to a larger budget (T-205). `to_review` is the whole review queue:
    every txid a reorg removed whose events haven't been flagged yet (T-506)."""

    change: TipChange | None
    target: Tip | None
    complete: bool
    waiting: tuple[str, ...] = ()
    over_budget: tuple[str, ...] = ()
    to_review: frozenset[str] = field(default_factory=frozenset)
    # The rebuilt mempool pass at `target` (None: the tip moved during it), and the subjects it
    # couldn't cover (over the limit, or the node refused or garbled the pass).
    pending: tuple[PendingActivity, ...] | None = None
    mempool_refused: tuple[str, ...] = ()
    # The caching of the transactions events and links name (`services.named_txs`); None if it didn't
    # run (cancelled, or no tip yet).
    named: NamedTxs | None = None
    mempool_refused_scripts: tuple[str, ...] = ()  # busy scripts refused within a split bucket (T-205)


def at_startup(rpc: ChainRpc, conn: Connection) -> str | None:
    """§8.1, once the node checks have passed: recover a scan the app left running, then the
    fork-point check (what it invalidates goes to the review queue). Returns a reason for offline
    mode, or None. Any failure here means offline mode, never a failed start (ADR 0004): the reason
    names only the error's class, never the node's message (T-201)."""
    try:
        if scans.recover(rpc, conn):
            log.warning("aborted a scan the app had left running on the node (T-212)")
        try:
            reorg.catch_up(rpc, conn)
        except (TipMovedError, StaleTipError):
            reorg.catch_up(rpc, conn)  # the tip moved once during start-up: try again
    except NodeSyncingError:
        return "the node is still syncing its chain; chain access waits for it"
    except (TipMovedError, StaleTipError):
        # The fork-point check didn't finish, and §8.1 says any failed node step means offline mode.
        return "the node's tip kept moving during the start-up catch-up"
    except (NodeError, MalformedScanError, reorg.MalformedHeaderError) as e:
        return f"the chain catch-up at start-up failed ({type(e).__name__})"  # only the class (T-201)
    except DbError as e:
        # The message is the app's own and says what to do (e.g. a damaged cache, T-408).
        log.error("the start-up catch-up stopped on the user DB: %s", e)
        return f"the user DB stopped the start-up catch-up: {e}"
    except Exception as e:  # a bug: offline mode, not a failed start, with its traceback in the log
        # The frames, not the message: a bug's message can carry a txid or a script (T-403).
        log.error(
            "the start-up catch-up failed (%s):\n%s",
            type(e).__name__,
            "".join(traceback.format_tb(e.__traceback__)),
        )
        return f"the chain catch-up at start-up failed ({type(e).__name__})"
    return None


def never() -> bool:
    return False


def sync(
    rpc: ChainRpc, conn: Connection, subjects: Sequence[Scan], cancelled: Callable[[], bool] = never
) -> SyncResult:
    """The tip-change job (§8.4). `subjects` are the scripts and descriptors whose history is kept.
    `cancelled` is checked before each subject's retries, right before each range's `scanblocks`
    (`chain.scans`) and before the mempool pass: a cancelled sync stops there, unfinished, and
    starts no range after the cancel (§3 step 2, T-212). Last, unless cancelled, the transactions the
    stored events and links name are cached (`services.named_txs`), checking `cancelled` before each."""
    scans.recover(rpc, conn)
    change = reorg.catch_up(rpc, conn)
    target = change.new if change is not None else reference_tip(conn)
    waiting: list[str] = []
    over_budget: list[str] = []
    for i, subject in enumerate(subjects):
        if _nothing_to_scan(conn, subject, target):
            continue
        outcome = _extend(rpc, conn, subject, cancelled)
        if outcome == "over budget":
            over_budget.append(subject.subject)
        elif outcome != "done":
            waiting.append(subject.subject)
            if outcome in ("chain moved", "cancelled"):
                waiting.extend(s.subject for s in subjects[i + 1 :] if not _nothing_to_scan(conn, s, target))
                break
    complete = not waiting and not over_budget
    pending: tuple[PendingActivity, ...] | None = None
    refused: list[str] = []
    busy: list[str] = []
    if cancelled():
        complete = False
    elif target is not None:
        pending, refused, busy = _mempool_pass(rpc, subjects, target)
        complete = complete and pending is not None
    if complete and change is not None:
        try:
            complete_scan_target(conn, change.new)
        except StaleTipError:
            complete = False  # another catch-up moved the target meanwhile: the next sync goes on
    named = None if cancelled() or target is None else named_txs.cache_named(rpc, conn, cancelled)
    return SyncResult(
        change,
        target,
        complete,
        tuple(waiting),
        tuple(over_budget),
        pending_review(conn),
        pending,
        tuple(refused),
        named,
        tuple(busy),
    )


def _nothing_to_scan(conn: Connection, subject: Scan, target: Tip | None) -> bool:
    """A new subject whose history starts above the tip: nothing to scan yet."""
    return (
        target is not None
        and coverage(conn, subject.subject) is None
        and subject.start_height > target.height
    )


@dataclass(frozen=True, slots=True)
class MempoolPass:
    """A mempool pass alone (`mempool_refresh`): the unconfirmed activity (None if the tip moved under
    it, or there is no tip yet), the subjects it refused, the busy scripts it refused within a split
    address bucket, and the tip it ran at."""

    pending: tuple[PendingActivity, ...] | None
    refused: tuple[str, ...] = ()
    refused_scripts: tuple[str, ...] = ()
    tip: Tip | None = None


def mempool_refresh(rpc: ChainRpc, conn: Connection, subjects: Sequence[Scan]) -> MempoolPass:
    """A mempool pass alone, at the cache's reference tip, between blocks (ADR 0041 §5, T-207). Nothing
    is stored."""
    target = reference_tip(conn)
    if target is None:
        return MempoolPass(None)
    pending, refused, scripts = _mempool_pass(rpc, subjects, target)
    return MempoolPass(pending, tuple(refused), tuple(scripts), target)


def _split(rpc: ChainRpc, subject: Scan, target: Tip, pending: list[PendingActivity]) -> list[str] | None:
    """An address bucket over the limit, one script at a time (T-205): a busy script refuses only its
    own pass, never its bucket's other scripts, which may be a wallet's. The busy scripts, or None for
    a subject that isn't a bucket of at most `SPLIT_LIMIT` raw scripts (refused whole)."""
    objects = subject.scanobjects
    raw = all(isinstance(o, str) and o.startswith("raw(") and o.endswith(")") for o in objects)
    if not raw or not 1 < len(objects) <= SPLIT_LIMIT:
        return None
    busy: list[str] = []
    for o in objects:
        try:
            pending.extend(mempool.pending_activity(rpc, [o], target))
        except ActivityBudgetError:
            busy.append(str(o)[4:-1])
    return busy


def _mempool_pass(
    rpc: ChainRpc, subjects: Sequence[Scan], target: Tip
) -> tuple[tuple[PendingActivity, ...] | None, list[str], list[str]]:
    """The mempool pass at `target`, one subject at a time: the activity (None if the tip moved during
    it), the refused subjects, and the busy scripts refused within split buckets."""
    pending: list[PendingActivity] = []
    refused: list[str] = []
    busy: list[str] = []
    for i, subject in enumerate(subjects):
        try:
            try:
                pending.extend(mempool.pending_activity(rpc, subject.scanobjects, target))
            except ActivityBudgetError:
                split = _split(rpc, subject, target, pending)
                if split is None:
                    refused.append(subject.subject)  # only this subject's pass is hidden (T-205)
                else:
                    busy.extend(split)
        except StaleScanError:
            return None, refused, busy  # the tip moved: the next sync catches up first
        except (MalformedScanError, NodeError) as e:
            # Never hold up confirmed progress: the ledger blocks the traced wallets of refused subjects
            # (ADR 0041 §5). Only the class: node text can name scripts.
            log.warning("the mempool pass failed (%s); its subjects are unchecked", type(e).__name__)
            refused.extend(s.subject for s in subjects[i:])
            break
    # Subjects can share scripts, so the same event can come back twice; across subjects the
    # mempool still never holds two spends of one output (`chain.mempool`'s per-call check).
    unique = list(dict.fromkeys(pending))
    spends = [p.prevout for p in unique if p.prevout is not None]
    events = {(p.kind, p.txid, p.n) for p in unique}
    if len(spends) != len(set(spends)) or len(events) != len(unique):
        # Two spends of one output, or one event reported two different ways: fail closed (T-205).
        log.warning("the mempool pass contradicted itself across subjects; every subject is unchecked")
        return (), [s.subject for s in subjects], []
    return tuple(unique), refused, busy


def _extend(  # noqa: PLR0911 - one outcome per way a range can end
    rpc: ChainRpc, conn: Connection, subject: Scan, cancelled: Callable[[], bool] = never
) -> str:
    """Extend one subject: "done", "over budget", or why it waits for the next sync."""
    for _ in range(RANGE_RETRIES):
        if cancelled():
            return "cancelled"
        try:
            scans.extend(rpc, conn, subject, cancelled)
        except scans.ScanCancelledError:
            return "cancelled"
        except scans.FilterIndexBehindError:
            return "filter index behind"
        except ChainMovedError:
            return "chain moved"
        except (StaleScanError, ScanAbortedError):
            # The chain moved under a range, or a client aborted it; after our own shutdown abort
            # the cancel check ends the loop, so no range starts after it (T-212).
            continue
        except ScanBusyError:
            return "scan slot busy"
        except ScanInFlightError:
            scans.recover(rpc, conn)
            continue
        except ActivityBudgetError:
            return "over budget"
        return "done"
    return "stale"
