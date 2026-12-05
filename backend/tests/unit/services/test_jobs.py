"""The job worker, the tip poller and their shutdown step (architecture §3, §8.4; THREAT_MODEL T-207,
T-212)."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from coinacct import launcher
from coinacct.chain import node_checks, scans
from coinacct.chain.mempool import UNKNOWN, MempoolView, PendingActivity
from coinacct.chain.scans import Scan
from coinacct.domain.secret import Secret
from coinacct.rpc import RpcTransportError
from coinacct.services import chain_sync, imports, jobs
from coinacct.services.discovery import Grown
from coinacct.services.jobs import JobWorker, LastMempool, State, TipPoller
from coinacct.services.lifecycle import DEADLINE_SECONDS
from coinacct.services.named_txs import NamedTxs
from coinacct.storage import chain_cache as cc
from coinacct.storage.chain_state import Tip, last_tip, record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db
from tests.unit.services.test_chain_sync import Node, bh

SUBJECT = Scan("s", ("addr(bcrt1qexample)",))


def wait_for(pred: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < deadline, "timed out"
        threading.Event().wait(0.005)


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    c = open_db(open_data_dir(str(d)))
    record_chain(c, "regtest")
    yield c
    c.close()


@pytest.fixture
def worker() -> Iterator[JobWorker]:
    w = JobWorker()
    w.start()
    yield w
    w.stop()


# --- The job worker ------------------------------------------------------------------------------


def test_jobs_run_one_at_a_time_in_order(worker: JobWorker) -> None:
    running = 0
    overlap: list[int] = []
    order: list[int] = []

    def job(n: int) -> Callable[[threading.Event], object]:
        def run(_cancelled: threading.Event) -> object:
            nonlocal running
            running += 1
            overlap.append(running)
            threading.Event().wait(0.01)
            order.append(n)
            running -= 1
            return n * 10

        return run

    ids = [worker.submit("j", job(n)) for n in range(5)]
    wait_for(lambda: all(worker.job(i).state is State.DONE for i in ids))  # type: ignore[union-attr]
    assert order == [0, 1, 2, 3, 4] and max(overlap) == 1  # Core runs one scan at a time (§3)
    assert [worker.job(i).result for i in ids] == [0, 10, 20, 30, 40]  # type: ignore[union-attr]


def test_a_failed_job_is_recorded_by_class_only_and_the_worker_goes_on(
    worker: JobWorker, caplog: pytest.LogCaptureFixture
) -> None:
    def fails(_cancelled: threading.Event) -> object:
        raise ValueError("addr(bcrt1qsecretscript) is broken")

    failed = worker.submit("bad", fails)
    after = worker.submit("good", lambda _c: "ok")
    wait_for(lambda: worker.job(after).state is State.DONE)  # type: ignore[union-attr]
    job = worker.job(failed)
    assert job is not None and job.state is State.FAILED and job.error == "ValueError"
    assert "bcrt1qsecretscript" not in caplog.text and "ValueError" in caplog.text  # T-201, T-403


def test_a_cancelled_queued_job_never_runs() -> None:
    w = JobWorker()  # not started: the job stays queued
    ran: list[int] = []
    job_id = w.submit("j", lambda _c: ran.append(1))
    assert w.pending("j")
    w.cancel(job_id)
    assert w.job(job_id).state is State.CANCELLED and not w.pending("j")  # type: ignore[union-attr]
    w.start()
    later = w.submit("k", lambda _c: "done")
    wait_for(lambda: w.job(later).state is State.DONE)  # type: ignore[union-attr]
    assert ran == []
    w.stop()


def test_a_running_job_is_asked_to_stop_and_ends_cancelled(worker: JobWorker) -> None:
    started = threading.Event()

    def long(cancelled: threading.Event) -> object:
        started.set()
        assert cancelled.wait(5)
        return "stopped early"

    job_id = worker.submit("long", long)
    assert started.wait(5) and worker.busy and worker.pending("long")
    worker.cancel(job_id)
    wait_for(lambda: worker.job(job_id).state is State.CANCELLED)  # type: ignore[union-attr]
    wait_for(lambda: not worker.busy)


def test_stop_cancels_everything_refuses_new_jobs_and_never_waits_long_on_a_stuck_job() -> None:
    w = JobWorker()
    w.start()
    release = threading.Event()
    started = threading.Event()

    def stuck(_cancelled: threading.Event) -> object:  # ignores the cancel request, like a slow node
        started.set()
        release.wait(5)
        return None

    w.submit("stuck", stuck)
    queued = w.submit("queued", lambda _c: "never")
    assert started.wait(5)
    t0 = time.monotonic()
    w.stop(timeout=0.2)
    assert time.monotonic() - t0 < 2  # bounded (§3): the shutdown deadline isn't spent here
    assert w.job(queued).state is State.CANCELLED  # type: ignore[union-attr]
    with pytest.raises(RuntimeError, match="stopping"):
        w.submit("late", lambda _c: None)
    release.set()


# --- The tip poller ------------------------------------------------------------------------------


def test_a_tip_change_queues_one_sync_and_an_unchanged_tip_none_t207(conn: sqlite3.Connection) -> None:
    node = Node(500, {10: 1})
    w = JobWorker()  # not started yet: the sync stays queued
    poller = TipPoller(node, conn, w, lambda: [SUBJECT], interval=3600)
    first = poller.poll()
    assert first is not None
    assert poller.poll() is None  # one sync is pending already
    node.tip = 501
    assert poller.poll() is None  # the tip moved, but the queued sync will catch up to it
    node.tip = 500
    w.start()
    wait_for(lambda: w.job(first).state is State.DONE)  # type: ignore[union-attr]
    assert last_tip(conn) == Tip(bh(500), 500) and cc.coverage(conn, "s") is not None
    assert poller.poll() is None  # the tip hasn't moved
    node.tip = 501
    again = poller.poll()
    assert again is not None
    wait_for(lambda: w.job(again).state is State.DONE)  # type: ignore[union-attr]
    assert last_tip(conn) == Tip(bh(501), 501)
    w.stop()


def test_an_unfinished_sync_is_queued_again_on_the_next_poll_t210(conn: sqlite3.Connection) -> None:
    node = Node(500, {10: 1})
    node.busy = True  # another RPC user holds the scan slot
    w = JobWorker()
    w.start()
    poller = TipPoller(node, conn, w, lambda: [SUBJECT], interval=3600)
    first = poller.poll()
    assert first is not None
    wait_for(lambda: w.job(first).state is State.DONE)  # type: ignore[union-attr]
    result = w.job(first).result  # type: ignore[union-attr]
    assert isinstance(result, chain_sync.SyncResult) and not result.complete
    node.busy = False
    again = poller.poll()  # same tip, but the catch-up isn't finished
    assert again is not None
    wait_for(lambda: w.job(again).state is State.DONE)  # type: ignore[union-attr]
    assert last_tip(conn) == Tip(bh(500), 500)
    w.stop()


def test_the_poller_keeps_polling_through_node_errors(
    conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    class Away(Node):
        def call(self, method: str, params: Any = ()) -> Any:
            if method == "getbestblockhash" and len([c for c in self.calls if c[0] == method]) < 2:
                self.calls.append((method, params))
                raise RpcTransportError("getbestblockhash: connection refused")
            return super().call(method, params)

    node = Away(500)
    w = JobWorker()
    w.start()
    poller = TipPoller(node, conn, w, lambda: [], interval=0.01)
    caplog.set_level(logging.WARNING)
    poller.start()
    wait_for(lambda: last_tip(conn) == Tip(bh(500), 500))  # the node came back: the sync ran
    poller.stop()
    w.stop()
    assert "RpcTransportError" in caplog.text and "connection refused" not in caplog.text


def test_a_cancelled_sync_does_nothing(conn: sqlite3.Connection) -> None:
    node = Node(500)
    w = JobWorker()
    poller = TipPoller(node, conn, w, lambda: [SUBJECT], interval=3600)
    job_id = poller.poll()
    assert job_id is not None
    job = w.job(job_id)
    assert job is not None
    job.cancel.set()
    assert job.run(job.cancel) is None and last_tip(conn) is None


# --- Shutdown and start ------------------------------------------------------------------------


def test_shutdown_aborts_the_nodes_scan_only_when_ours_may_be_running_t212(conn: sqlite3.Connection) -> None:
    node = Node(500)
    w = JobWorker()
    w.start()
    poller = TipPoller(node, conn, w, lambda: [], interval=3600)
    jobs.stop_chain_jobs(node, conn, poller, w)
    assert ("scanblocks", ["abort"]) not in node.calls

    cc.set_scan_marker(conn, "s")
    node.running = True
    w2 = JobWorker()
    w2.start()
    jobs.stop_chain_jobs(node, conn, TipPoller(node, conn, w2, lambda: [], interval=3600), w2)
    assert ("scanblocks", ["abort"]) in node.calls
    with pytest.raises(RuntimeError):
        w2.submit("late", lambda _c: None)


def test_a_node_gone_at_shutdown_is_logged_and_the_marker_kept_for_the_next_start_t212(
    conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    class Gone(Node):
        def call(self, method: str, params: Any = ()) -> Any:
            raise RpcTransportError(f"{method}: connection refused")

    cc.set_scan_marker(conn, "s")
    w = JobWorker()
    w.start()
    jobs.stop_chain_jobs(Gone(500), conn, TipPoller(Gone(500), conn, w, lambda: [], interval=3600), w)
    assert cc.scan_marker(conn) is not None  # the next start recovers it (§8.1)
    assert "RpcTransportError" in caplog.text


def test_start_chain_jobs_polls_at_once_and_stops_cleanly(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    node = Node(500)
    seen: list[tuple[str, int, str]] = []

    timeouts: list[tuple[float | None, float | None]] = []

    def connect(  # noqa: PLR0913 - node_checks.connect's signature
        host: str,
        port: int,
        user: str,
        password: Secret,
        *,
        timeout: float | None = None,
        scan_timeout: float | None = None,
    ) -> Node:
        seen.append((host, port, user))
        timeouts.append((timeout, scan_timeout))
        return node

    monkeypatch.setattr(node_checks, "connect", connect)
    running = jobs.start_chain_jobs("127.0.0.1", 18443, "ro-client", Secret("pw"), db=conn)
    assert seen == [("127.0.0.1", 18443, "ro-client")] * 2
    # The jobs' client waits SCAN_SECONDS for a scan alone (M1); the shutdown abort's has a short timeout.
    assert timeouts == [(None, scans.SCAN_SECONDS), (jobs.ABORT_SECONDS, None)]
    assert scans.SCAN_SECONDS == 900.0  # the owner's choice after M1's perf check (2026-12-04)
    wait_for(lambda: last_tip(conn) == Tip(bh(500), 500))  # the first poll caught up
    assert not running.stopped  # the launcher keeps the DB open until this is true
    running.stop()
    assert running.stopped
    assert not running.poller._thread.is_alive() and not running.worker._thread.is_alive()


class BlockingScan(Node):
    """`scanblocks start` blocks until `scanblocks abort`, which makes it return incomplete."""

    def __init__(self, tip: int) -> None:
        super().__init__(tip, {10: 1})
        self.aborted = threading.Event()
        self.started = threading.Event()
        self.starts = 0

    def call(self, method: str, params: Any = ()) -> Any:
        if method == "scanblocks" and params and params[0] == "start":
            self.calls.append((method, params))
            self.starts += 1
            self.started.set()
            self.running = True
            self.aborted.wait(5)
            self.running = False
            return {
                "from_height": params[2],
                "to_height": params[3],
                "relevant_blocks": [],
                "completed": False,
            }
        if method == "scanblocks" and params == ["abort"]:
            self.calls.append((method, params))
            was = self.running
            self.aborted.set()
            return was
        return super().call(method, params)


def test_shutdown_aborts_a_running_scan_and_no_scan_starts_after_it_t212(conn: sqlite3.Connection) -> None:
    node = BlockingScan(500)
    w = JobWorker()
    w.start()
    poller = TipPoller(node, conn, w, lambda: [SUBJECT, Scan("t", ("addr(bcrt1qother)",))], interval=3600)
    job_id = poller.poll()
    assert job_id is not None and node.started.wait(5)
    t0 = time.monotonic()
    jobs.stop_chain_jobs(node, conn, poller, w)
    assert time.monotonic() - t0 < jobs.SHUTDOWN_STEP_SECONDS + 1
    assert ("scanblocks", ["abort"]) in node.calls
    wait_for(lambda: w.stopped)
    assert node.starts == 1  # the aborted scan wasn't retried, and "t" never started (T-212)
    assert w.job(job_id).state is State.CANCELLED  # type: ignore[union-attr]


def test_the_shutdown_step_fits_well_inside_the_shutdown_deadline_t405() -> None:
    assert jobs.SHUTDOWN_STEP_SECONDS + launcher_server_stop() < DEADLINE_SECONDS


def launcher_server_stop() -> float:
    return launcher.SERVER_STOP_SECONDS


def test_a_sync_that_raises_is_queued_again_at_the_same_tip(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    node = Node(500)
    w = JobWorker()
    w.start()
    poller = TipPoller(node, conn, w, lambda: [], interval=3600)
    real = chain_sync.sync
    fails = [True]

    def flaky(*args: Any) -> Any:
        if fails.pop() if fails else False:
            raise RpcTransportError("getbestblockhash: connection reset")
        return real(*args)

    monkeypatch.setattr(chain_sync, "sync", flaky)
    first = poller.poll()
    assert first is not None
    wait_for(lambda: w.job(first).state is State.FAILED)  # type: ignore[union-attr]
    again = poller.poll()  # the tip hasn't moved, but the sync failed
    assert again is not None
    wait_for(lambda: w.job(again).state is State.DONE)  # type: ignore[union-attr]
    assert last_tip(conn) == Tip(bh(500), 500)
    w.stop()


def test_a_subject_over_its_budget_alone_waits_for_the_next_tip_t205(conn: sqlite3.Connection) -> None:
    node = Node(500, {h: h for h in range(1, 400)})  # far more candidate blocks than the budget
    w = JobWorker()
    w.start()
    poller = TipPoller(node, conn, w, lambda: [Scan("busy", ("addr(bcrt1qbusy)",), budget=10)], interval=3600)
    first = poller.poll()
    assert first is not None
    wait_for(lambda: w.job(first).state is State.DONE)  # type: ignore[union-attr]
    result = w.job(first).result  # type: ignore[union-attr]
    assert isinstance(result, chain_sync.SyncResult) and result.over_budget == ("busy",)
    assert poller.poll() is None  # no rescan of the refused range every 30 s
    node.tip = 501
    assert poller.poll() is not None  # the next tip tries again
    w.stop()


def test_only_a_bounded_number_of_finished_jobs_is_kept(worker: JobWorker) -> None:
    ids = [worker.submit("j", lambda _c: "x" * 10) for _ in range(jobs.KEEP_FINISHED + 20)]
    wait_for(lambda: worker.job(ids[-1]) is not None and worker.job(ids[-1]).state is State.DONE)  # type: ignore[union-attr]
    assert worker.job(ids[0]) is None and worker.job(ids[-1]) is not None


def test_a_range_started_as_the_cancel_was_set_is_aborted_after_the_join_t212(
    conn: sqlite3.Connection,
) -> None:
    aborts: list[int] = []

    class Abort:
        def call(self, method: str, params: Any = ()) -> Any:
            aborts.append(1)
            return True

    w = JobWorker()
    w.start()
    release = threading.Event()

    def late_range(cancelled: threading.Event) -> object:
        cancelled.wait(5)  # it checked its cancel just before shutdown set it ...
        threading.Event().wait(0.1)  # ... so it sets the marker after shutdown's first read
        cc.set_scan_marker(conn, "s")
        release.wait(5)  # and is now blocked in scanblocks
        return None

    w.submit("sync", late_range)
    wait_for(lambda: w.busy)
    poller = TipPoller(Node(500), conn, w, lambda: [], interval=3600)
    jobs.stop_chain_jobs(Abort(), conn, poller, w)
    assert aborts == [1]  # the second read saw the marker and aborted
    release.set()


def test_cancelled_queued_jobs_count_towards_the_history_bound() -> None:
    w = JobWorker()  # not started: everything stays queued
    ids = [w.submit("j", lambda _c: None) for _ in range(jobs.KEEP_FINISHED + 20)]
    for i in ids:
        w.cancel(i)
    w.start()  # skipping them prunes them; no job runs afterwards to do it instead
    wait_for(lambda: w.job(ids[0]) is None)
    w.stop()


def test_a_poll_stuck_on_the_node_doesnt_keep_the_db_open(conn: sqlite3.Connection) -> None:
    release = threading.Event()

    class Hung(Node):
        def call(self, method: str, params: Any = ()) -> Any:
            release.wait(5)  # getbestblockhash on a hung node
            return super().call(method, params)

    w = JobWorker()  # never started: stopped
    poller = TipPoller(Hung(500), conn, w, lambda: [], interval=3600)
    poller.start()
    running = jobs.ChainJobs(Node(500), conn, w, poller)
    assert not poller.stopped and running.stopped  # the poller never touches the DB
    release.set()
    poller.stop()


def test_a_hung_abort_doesnt_hold_up_the_shutdown_step_t405(conn: sqlite3.Connection) -> None:
    release = threading.Event()

    class Trickling:
        def call(self, method: str, params: Any = ()) -> Any:
            release.wait(5)  # a node that keeps the reply coming slowly
            return True

    cc.set_scan_marker(conn, "s")
    w = JobWorker()
    w.start()
    t0 = time.monotonic()
    jobs.stop_chain_jobs(Trickling(), conn, TipPoller(Node(500), conn, w, lambda: [], interval=3600), w)
    assert time.monotonic() - t0 < jobs.SHUTDOWN_STEP_SECONDS + 0.5
    release.set()


def test_an_over_budget_sync_remembers_the_tip_it_processed_t205(conn: sqlite3.Connection) -> None:
    node = Node(500, {h: h for h in range(1, 400)})
    w = JobWorker()  # not started: the sync runs after the tip moved
    poller = TipPoller(node, conn, w, lambda: [Scan("busy", ("addr(bcrt1qbusy)",), budget=10)], interval=3600)
    first = poller.poll()  # sees 500
    assert first is not None
    node.tip = 501  # a block arrives before the sync runs; it processes 501
    w.start()
    wait_for(lambda: w.job(first).state is State.DONE)  # type: ignore[union-attr]
    assert poller.poll() is None  # 501 was processed already: no rescan of the refused range
    w.stop()


def test_a_sync_can_be_requested_without_a_tip_change(conn: sqlite3.Connection) -> None:
    node = Node(500)
    w = JobWorker()
    w.start()
    poller = TipPoller(node, conn, w, lambda: [], interval=3600)
    jobs_ = jobs.ChainJobs(node, conn, w, poller)
    first = poller.poll()
    assert first is not None
    wait_for(lambda: w.job(first).state is State.DONE)  # type: ignore[union-attr]
    assert poller.poll() is None  # same tip: nothing to do
    jobs_.request_sync()  # an import arrived
    assert poller.poll() is not None
    w.stop()


def test_a_sync_requested_while_one_runs_is_queued_after_it(conn: sqlite3.Connection) -> None:
    node = Node(500)
    w = JobWorker()
    w.start()
    reading, release = threading.Event(), threading.Event()

    def subjects() -> list[Scan]:
        reading.set()
        release.wait(5)  # the running sync has read its subjects: the import comes after
        return []

    poller = TipPoller(node, conn, w, subjects, interval=3600)
    first = poller.poll()
    assert first is not None and reading.wait(5)
    poller.request_sync()  # an import, while the sync runs
    assert poller.poll() is None  # one is running: the request waits for it
    release.set()
    wait_for(lambda: w.job(first).state is State.DONE)  # type: ignore[union-attr]
    second = poller.poll()
    assert second is not None  # same tip, but the request is still there
    wait_for(lambda: w.job(second).state is State.DONE)  # type: ignore[union-attr]
    assert poller.poll() is None  # served: no further sync until the tip moves or another request
    w.stop()


def test_a_grown_window_is_scanned_at_the_next_poll(conn: sqlite3.Connection) -> None:
    node = Node(500)
    w = JobWorker()
    w.start()
    calls: list[list[str]] = []

    def discover(rpc: Any, db: Any, unfinished: Any, cancelled: Any) -> Grown:
        calls.append(sorted(unfinished))
        return Grown((1,) if len(calls) == 1 else ())  # the first sync grows a window; the second no more

    poller = TipPoller(node, conn, w, lambda: [], interval=3600, discover=discover)
    first = poller.poll()
    assert first is not None
    wait_for(lambda: w.job(first).state is State.DONE)  # type: ignore[union-attr]
    second = poller.poll()  # same tip: the wider window is what's new
    assert second is not None and calls == [[]]
    wait_for(lambda: w.job(second).state is State.DONE)  # type: ignore[union-attr]
    assert poller.poll() is None and len(calls) == 2
    w.stop()


def test_a_failed_window_growth_is_tried_again_at_the_next_poll(
    conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    node = Node(500)
    w = JobWorker()
    w.start()

    def discover(rpc: Any, db: Any, unfinished: Any, cancelled: Any) -> Grown:
        raise ValueError("descriptor 1: the node's new addresses can't be used")

    poller = TipPoller(node, conn, w, lambda: [], interval=3600, discover=discover)
    with caplog.at_level(logging.WARNING):
        first = poller.poll()
        assert first is not None
        wait_for(lambda: w.job(first).state is State.DONE)  # type: ignore[union-attr]
    assert "growing descriptor windows failed: ValueError" in caplog.text
    assert "descriptor 1" not in caplog.text  # the type only, as every chain-job log line
    assert poller.poll() is not None  # not done for this tip: the next poll syncs and grows again
    w.stop()


def test_discovery_gets_the_unfinished_subjects(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    pending = (PendingActivity("receive", "0014" + "aa" * 20, "11" * 32, 0, 5),)
    result = chain_sync.SyncResult(
        None, Tip("bb" * 32, 9), False, waiting=("desc:a",), over_budget=("desc:b",), pending=pending
    )
    monkeypatch.setattr(chain_sync, "sync", lambda *a: result)
    seen: list[tuple[Any, ...]] = []

    def discover(rpc: Any, db: Any, unfinished: Any, cancelled: Any) -> Grown:
        seen.append((set(unfinished), cancelled()))
        return Grown()

    poller = TipPoller(Node(500), conn, JobWorker(), lambda: [], interval=3600, discover=discover)
    assert poller._sync(threading.Event()) is result
    assert seen == [({"desc:a", "desc:b"}, False)]  # not the mempool's scripts: confirmed use only
    cancelled = threading.Event()
    cancelled.set()
    poller._sync(cancelled)  # cancelled before the sync: nothing runs
    assert len(seen) == 1


@pytest.mark.parametrize(
    ("named", "again"),
    [
        (NamedTxs(cached=1, left=1), True),  # the bound left some: sync again at the next poll
        (NamedTxs(not_found=1, left=1), False),  # no progress: wait for the next tip
        (NamedTxs(cached=1), False),
        (None, False),
    ],
)
def test_a_sync_that_left_named_transactions_uncached_is_queued_again_t205(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, named: NamedTxs | None, again: bool
) -> None:
    """More transactions events name than one sync caches (`services.named_txs`'s bound, #372): the next
    poll syncs again, tip moved or not, while each sync makes progress."""
    result = chain_sync.SyncResult(None, Tip(bh(500), 500), True, named=named)
    monkeypatch.setattr(chain_sync, "sync", lambda *a: result)
    w = JobWorker()
    w.start()
    poller = TipPoller(Node(500), conn, w, lambda: [], interval=3600)
    first = poller.poll()
    assert first is not None
    wait_for(lambda: w.job(first).state is State.DONE)  # type: ignore[union-attr]
    assert (poller.poll() is not None) is again
    w.stop()


def test_the_mempool_pass_is_kept_for_the_ledger_and_fails_closed_adr0041(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In memory only (PLAN §1): unknown from the poller's start until a pass finishes, with the
    scripts it covered and its tip; unknown again after a pass the tip moved under (None), and covering
    nothing when its subjects can't be mapped (ADR 0041 §5, T-207, T-205)."""
    pending = (PendingActivity("receive", "0014" + "aa" * 20, "11" * 32, 0, 5),)
    results = iter(
        [
            chain_sync.SyncResult(None, Tip(bh(500), 500), True, pending=pending),
            chain_sync.SyncResult(None, Tip(bh(501), 501), False, pending=None),
            chain_sync.SyncResult(None, Tip(bh(502), 502), True, pending=(), mempool_refused=("addrs:0:x",)),
        ]
    )
    monkeypatch.setattr(chain_sync, "sync", lambda *a: next(results))
    last = LastMempool()
    assert last.get() is None  # offline: no view at all
    poller = TipPoller(Node(500), conn, JobWorker(), lambda: [], interval=3600, mempool=last)
    assert last.get() == UNKNOWN
    poller._sync(threading.Event())
    assert last.get() == MempoolView(pending, frozenset(), bh(500))
    poller._sync(threading.Event())
    assert last.get() == UNKNOWN
    poller._sync(threading.Event())
    assert last.get() == MempoolView((), None, bh(502))  # the subject isn't among the scans the sync ran


def test_a_failed_sync_or_mapping_leaves_no_pass_holding_t207(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    last = LastMempool()
    poller = TipPoller(Node(500), conn, JobWorker(), lambda: [], interval=3600, mempool=last)
    last.set(MempoolView((), frozenset(), bh(500)))

    def broken(*a: object) -> chain_sync.SyncResult:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(chain_sync, "sync", broken)
    with pytest.raises(sqlite3.OperationalError):
        poller._sync(threading.Event())
    assert last.get() == UNKNOWN
    monkeypatch.setattr(
        chain_sync, "sync", lambda *a: chain_sync.SyncResult(None, Tip(bh(501), 501), True, pending=())
    )
    monkeypatch.setattr(imports, "covered_scripts", broken)
    poller._sync(threading.Event())
    assert last.get() == MempoolView((), None, bh(501))
    assert "mapping the mempool pass's refused subjects failed: OperationalError" in caplog.text


def test_coverage_is_read_before_the_windows_grow_t205(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A grown window's scripts weren't in the pass, so they mustn't count covered (ADR 0041 §5)."""
    order: list[str] = []
    monkeypatch.setattr(
        chain_sync, "sync", lambda *a: chain_sync.SyncResult(None, Tip(bh(500), 500), True, pending=())
    )

    def covered(*a: object) -> frozenset[str]:
        order.append("covered")
        return frozenset()

    def discover(*a: object) -> Grown:
        order.append("grown")
        return Grown()

    monkeypatch.setattr(imports, "covered_scripts", covered)
    poller = TipPoller(
        Node(500), conn, JobWorker(), lambda: [], interval=3600, discover=discover, mempool=LastMempool()
    )
    poller._sync(threading.Event())
    assert order == ["covered", "grown"]


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def test_a_pass_older_than_its_bound_covers_nothing_t207() -> None:
    """Only a node that stopped answering lets a pass age this far; what it saw still blocks."""
    clock = Clock()
    last = LastMempool(max_age=150, now=clock)
    assert (last.get(), last.age()) == (None, None)
    pending = (PendingActivity("receive", "0014" + "aa" * 20, "11" * 32, 0, 5),)
    last.set(MempoolView(pending, frozenset({"0014" + "aa" * 20}), bh(500)))
    clock.t += 150
    assert last.get() == MempoolView(pending, frozenset({"0014" + "aa" * 20}), bh(500))
    assert last.age() == 150
    clock.t += 1
    assert last.get() == MempoolView(pending, None, bh(500))


def test_an_unchanged_tip_refreshes_the_mempool_pass_once_a_poll_old_t207(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Transactions arrive between blocks (ADR 0041 §5): each poll on an unchanged tip queues a
    mempool pass alone once the last is a poll old, one at a time, at the cache's tip."""
    node = Node(500, {10: 1})
    w = JobWorker()
    clock = Clock()
    last = LastMempool(now=clock)
    poller = TipPoller(node, conn, w, lambda: [SUBJECT], interval=30, mempool=last)
    w.start()
    first = poller.poll()
    assert first is not None
    wait_for(lambda: w.job(first).state is State.DONE)  # type: ignore[union-attr]
    view = last.get()
    assert view is not None and (view.pending, view.tip) == ((), bh(500))
    assert poller.poll() is None  # a fresh pass: nothing to do
    pending = (PendingActivity("receive", "0014" + "aa" * 20, "11" * 32, 0, 5),)
    monkeypatch.setattr(
        chain_sync, "mempool_refresh", lambda *a: chain_sync.MempoolPass(pending, (), (), Tip(bh(500), 500))
    )
    clock.t += 15  # half a poll: every poll refreshes it, however long the pass took
    refresh = poller.poll()
    assert refresh is not None and w.job(refresh).name == "mempool"  # type: ignore[union-attr]
    wait_for(lambda: w.job(refresh).state is State.DONE)  # type: ignore[union-attr]
    view = last.get()
    assert view is not None and (view.pending, view.tip) == (pending, bh(500))
    assert view.covered is None  # `SUBJECT` holds an `addr()`: its scripts can't be told, none counts
    w.stop()


@pytest.mark.parametrize("outcome", ["moved", "no tip", "raises"])
def test_a_refresh_that_cant_finish_leaves_no_pass_holding_t207(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    last = LastMempool()
    poller = TipPoller(Node(500), conn, JobWorker(), lambda: [], interval=30, mempool=last)
    last.set(MempoolView((), frozenset(), bh(500)))

    def refresh(*a: object) -> object:
        if outcome == "raises":
            raise sqlite3.OperationalError("disk I/O error")
        return (
            chain_sync.MempoolPass(None, tip=Tip(bh(500), 500))
            if outcome == "moved"
            else chain_sync.MempoolPass(())
        )

    monkeypatch.setattr(chain_sync, "mempool_refresh", refresh)
    if outcome == "raises":
        with pytest.raises(sqlite3.OperationalError):
            poller._refresh(threading.Event())
    else:
        poller._refresh(threading.Event())
    assert last.get() == UNKNOWN


def test_a_pass_is_stamped_when_it_starts_t207(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow pass is as old as its start, so the age bound and the refresh count from there."""
    clock = Clock()
    last = LastMempool(now=clock)
    poller = TipPoller(Node(500), conn, JobWorker(), lambda: [], interval=30, mempool=last)

    def slow(*a: object) -> chain_sync.MempoolPass:
        clock.t += 20
        return chain_sync.MempoolPass((), (), (), Tip(bh(500), 500))

    def slow_sync(*a: object) -> chain_sync.SyncResult:
        clock.t += 40
        return chain_sync.SyncResult(None, Tip(bh(500), 500), True, pending=())

    monkeypatch.setattr(chain_sync, "mempool_refresh", slow)
    poller._refresh(threading.Event())
    assert last.age() == 20
    monkeypatch.setattr(chain_sync, "sync", slow_sync)
    poller._sync(threading.Event())
    assert last.age() == 40


def test_a_failed_subjects_read_requeues_the_sync_and_leaves_no_pass_t207(conn: sqlite3.Connection) -> None:
    last = LastMempool()
    calls = {"n": 0}

    def subjects() -> list[Scan]:
        calls["n"] += 1
        raise sqlite3.OperationalError("database is locked")

    node = Node(500)
    poller = TipPoller(node, conn, JobWorker(), subjects, interval=30, mempool=last)
    last.set(MempoolView((), frozenset(), bh(500)))
    poller._last = bh(500)
    with pytest.raises(sqlite3.OperationalError):
        poller._sync(threading.Event())
    assert poller._last is None and last.get() == UNKNOWN
    last.set(MempoolView((), frozenset(), bh(500)))
    with pytest.raises(sqlite3.OperationalError):
        poller._refresh(threading.Event())
    assert last.get() == UNKNOWN and calls["n"] == 2


def test_a_split_buckets_busy_scripts_are_left_uncovered_t205(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    quiet, loud = "0014" + "21" * 20, "0014" + "22" * 20
    bucket = Scan("addrs:0:b", (f"raw({quiet})", f"raw({loud})"))
    last = LastMempool()
    poller = TipPoller(Node(500), conn, JobWorker(), lambda: [bucket], interval=30, mempool=last)
    monkeypatch.setattr(
        chain_sync, "mempool_refresh", lambda *a: chain_sync.MempoolPass((), (), (loud,), Tip(bh(500), 500))
    )
    poller._refresh(threading.Event())
    assert last.get() == MempoolView((), frozenset({quiet}), bh(500))
