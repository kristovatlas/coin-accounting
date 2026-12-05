"""A price refresh as a job on the job worker (PLAN §6, ADR 0039; architecture §3; THREAT_MODEL T-301,
T-302, T-304, T-403, T-408). The cache is a fake: nothing here downloads anything. Synthetic data only."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from coinacct.prices import PriceError
from coinacct.prices.fetch import FetchError, Proxy, RateLimited
from coinacct.services import jobs, price_jobs
from coinacct.services.imports import Busy, ImportRefused
from coinacct.services.jobs import JobWorker
from coinacct.services.price_jobs import Outcome, PriceRefresh, RefreshRefused, failure_message

TOR = Proxy("127.0.0.1", 9050)


class Unchosen(Exception):
    pass


def wait_for(pred: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < deadline, "timed out"
        threading.Event().wait(0.005)


class Cache:
    """A fake `PriceCache`: each refresh waits for `go`, then does what `then` says."""

    def __init__(self) -> None:
        self.go = threading.Event()
        self.started = threading.Event()
        self.then: Callable[[threading.Event], int | None] = lambda cancelled: 7
        self.calls: list[Proxy | None] = []

    def refresh(self, proxy: Proxy | None, cancelled: threading.Event) -> int | None:
        self.calls.append(proxy)
        self.started.set()
        assert self.go.wait(5)
        return self.then(cancelled)


class World:
    def __init__(self) -> None:
        self.cache = Cache()
        self.proxy: Proxy | None = TOR
        self.chosen = True
        self.stopping = False
        self.worker = JobWorker()
        self.refresh = PriceRefresh(self.cache, self.read_proxy, lambda: self.stopping, Unchosen)

    def read_proxy(self) -> Proxy | None:
        if not self.chosen:
            raise Unchosen
        return self.proxy

    def shown(self) -> price_jobs.Route:
        """The route a view showing the current choice names."""
        return price_jobs.route(self.proxy)

    def start(self) -> None:
        self.worker.start()
        self.refresh.attach(self.worker)

    def finished(self) -> Outcome:
        wait_for(lambda: (o := self.refresh.latest()) is not None and o.state not in ("queued", "running"))
        out = self.refresh.latest()
        assert out is not None
        return out


@pytest.fixture
def world() -> Iterator[World]:
    w = World()
    w.start()
    yield w
    w.cache.go.set()
    w.worker.stop()


def test_a_refresh_runs_on_the_worker_with_the_chosen_proxy_and_reports_its_batch(world: World) -> None:
    assert world.refresh.latest() is None
    job = world.refresh.start(world.shown())
    world.cache.started.wait(5)
    assert world.refresh.latest() == Outcome(job, "running")
    world.cache.go.set()
    assert world.finished() == Outcome(job, "done", batch=7)
    assert world.cache.calls == [TOR]
    assert world.worker.job(job) is not None and world.worker.job(job).name == "prices"  # type: ignore[union-attr]


def test_direct_passes_no_proxy(world: World) -> None:
    world.proxy = None
    world.cache.go.set()
    job = world.refresh.start(world.shown())
    assert world.finished() == Outcome(job, "done", batch=7)
    assert world.cache.calls == [None]


def test_no_refresh_before_the_user_chooses_how_to_reach_the_sources_adr0039(world: World) -> None:
    world.chosen = False
    with pytest.raises(RefreshRefused) as refused:
        world.refresh.start(world.shown())
    assert (str(refused.value), refused.value.status) == ("Choose how to reach the price sources first", 409)
    assert world.cache.calls == [] and world.refresh.latest() is None


def test_one_refresh_at_a_time(world: World) -> None:
    first = world.refresh.start(world.shown())
    world.cache.started.wait(5)
    with pytest.raises(RefreshRefused) as refused:
        world.refresh.start(world.shown())
    assert (str(refused.value), refused.value.status) == (price_jobs.ALREADY, 409)
    world.cache.go.set()
    assert world.finished() == Outcome(first, "done", batch=7)
    second = world.refresh.start(world.shown())  # once it has finished, another may start
    assert second != first
    assert world.finished() == Outcome(second, "done", batch=7)


def test_a_refresh_reported_over_may_be_followed_at_once_and_only_queues_behind_it(world: World) -> None:
    """The job records its outcome just before the worker marks it finished: from then on the user sees
    it over, so a new refresh is accepted rather than refused as already running; it waits on the one
    worker thread, so the two never run at once."""
    recorded, hold = threading.Event(), threading.Event()
    record = world.refresh._record

    def record_then_hold(*args: Any, **kwargs: Any) -> None:
        record(*args, **kwargs)
        recorded.set()
        assert hold.wait(5)  # the window: outcome recorded, the worker's job still running

    world.refresh._record = record_then_hold  # type: ignore[method-assign]
    world.cache.go.set()
    first = world.refresh.start(world.shown())
    try:
        assert recorded.wait(5)
        assert world.refresh.latest() == Outcome(first, "done", batch=7)
        assert world.worker.pending("prices")
        second = world.refresh.start(world.shown())  # not refused with ALREADY
        assert second != first
        assert world.worker.job(first).state is jobs.State.RUNNING  # type: ignore[union-attr]
        assert world.worker.job(second).state is jobs.State.QUEUED  # type: ignore[union-attr]
        assert world.refresh.latest() == Outcome(second, "queued")
        assert world.cache.calls == [TOR]  # the second hasn't started
        with pytest.raises(RefreshRefused, match="already queued or running"):
            world.refresh.start(world.shown())  # the new one is queued: a third is refused
    finally:
        hold.set()
    assert world.finished() == Outcome(second, "done", batch=7)
    assert world.cache.calls == [TOR, TOR]


def test_a_queued_refresh_counts_too(world: World) -> None:
    block = threading.Event()
    world.worker.submit("sync", lambda cancelled: block.wait(5))  # a chain job holds the worker
    try:
        job = world.refresh.start(world.shown())
        assert world.refresh.latest() == Outcome(job, "queued")
        with pytest.raises(RefreshRefused, match="already queued or running"):
            world.refresh.start(world.shown())
    finally:
        block.set()
        world.cache.go.set()
    assert world.finished() == Outcome(job, "done", batch=7)


def test_a_refresh_runs_only_on_the_route_its_request_names_t302(world: World) -> None:
    """A view that still shows Tor (another window switched to direct) gets a fixed 409, and nothing
    is queued; it never names the routes."""
    world.proxy = None  # another window chose direct
    for shown in [price_jobs.route(TOR), ("127.0.0.1", 9051), ("::1", 9050)]:
        with pytest.raises(RefreshRefused) as refused:
            world.refresh.start(shown)
        assert (str(refused.value), refused.value.status) == (price_jobs.CHANGED, 409)
        assert "127.0.0.1" not in str(refused.value) and "9050" not in str(refused.value)
    world.proxy = TOR
    with pytest.raises(RefreshRefused, match="changed in another window"):
        world.refresh.start(None)  # and the other way: a view showing direct while Tor is chosen
    assert world.cache.calls == [] and world.refresh.latest() is None
    world.cache.go.set()
    job = world.refresh.start(price_jobs.route(TOR))
    assert world.finished() == Outcome(job, "done", batch=7)
    assert world.cache.calls == [TOR]


def test_a_queued_refresh_whose_choice_changed_fails_before_any_download_t302(world: World) -> None:
    """The job compares the stored choice with the requested route again when it starts running: a
    refresh queued behind a long chain sync never runs on a route its requester didn't see."""
    world.proxy = None  # direct when the refresh is asked for
    block = threading.Event()
    world.worker.submit("sync", lambda cancelled: block.wait(5))  # a long chain sync holds the worker
    try:
        job = world.refresh.start(None)
        assert world.refresh.latest() == Outcome(job, "queued")
        world.proxy = TOR  # the user switches to Tor meanwhile
    finally:
        block.set()
    world.cache.go.set()
    assert world.finished() == Outcome(job, "failed", error=price_jobs.CHANGED)
    assert world.cache.calls == []  # nothing was downloaded


def test_a_queued_refresh_whose_choice_held_uses_the_stored_proxy_t302(world: World) -> None:
    block = threading.Event()
    world.worker.submit("sync", lambda cancelled: block.wait(5))
    try:
        job = world.refresh.start(price_jobs.route(TOR))
        world.proxy = Proxy("127.0.0.1", 9050)  # stored again, the same route
    finally:
        block.set()
    world.cache.go.set()
    assert world.finished() == Outcome(job, "done", batch=7)
    assert world.cache.calls == [TOR]


def test_a_choice_gone_by_the_time_the_job_runs_fails_it_with_the_fixed_message(world: World) -> None:
    block = threading.Event()
    world.worker.submit("sync", lambda cancelled: block.wait(5))
    try:
        job = world.refresh.start(world.shown())
        world.chosen = False
    finally:
        block.set()
    assert world.finished() == Outcome(job, "failed", error=price_jobs.NOT_CHOSEN)
    assert world.cache.calls == []


def test_a_choice_damaged_by_the_time_the_job_runs_keeps_its_remedy_t408(world: World) -> None:
    damaged = "the stored choice of how to reach the price sources is damaged (T-408): choose it again"

    def read() -> Proxy | None:
        if block.is_set():
            raise ImportRefused(damaged)
        return TOR

    block = threading.Event()
    w = PriceRefresh(world.cache, read, lambda: False, Unchosen)
    w.attach(world.worker)
    world.worker.submit("sync", lambda cancelled: block.wait(5))
    job = w.start(price_jobs.route(TOR))
    block.set()
    wait_for(lambda: (o := w.latest()) is not None and o.state == "failed")
    assert w.latest() == Outcome(job, "failed", error=damaged)
    assert world.cache.calls == []


def test_a_job_that_ended_without_an_outcome_is_failed_not_cancelled(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a cancel (or a job the worker forgot) is reported cancelled; a job the worker saw end, done
    or failed, with no outcome recorded is reported failed with the generic fixed message."""
    monkeypatch.setattr(world.refresh, "_record", lambda *a, **k: None)
    world.cache.go.set()
    done = world.refresh.start(world.shown())
    wait_for(lambda: (j := world.worker.job(done)) is not None and j.state is jobs.State.DONE)
    assert world.refresh.latest() == Outcome(done, "failed", error=price_jobs.FAILED)

    def crash(cancelled: threading.Event) -> int | None:
        raise ValueError("boom")

    world.cache.then = crash
    failed = world.refresh.start(world.shown())
    wait_for(lambda: (j := world.worker.job(failed)) is not None and j.state is jobs.State.FAILED)
    assert world.refresh.latest() == Outcome(failed, "failed", error=price_jobs.FAILED)


def test_a_refresh_is_refused_once_shutdown_has_begun(world: World) -> None:
    world.stopping = True
    with pytest.raises(RefreshRefused) as refused:
        world.refresh.start(world.shown())
    assert (str(refused.value), refused.value.status) == ("The app is shutting down", 503)
    assert world.cache.calls == []
    world.chosen = False  # shutdown answers first, before the setting is read
    with pytest.raises(RefreshRefused) as refused:
        world.refresh.start(world.shown())
    assert (str(refused.value), refused.value.status) == (price_jobs.STOPPING, 503)


def test_a_stopping_worker_refuses_it_too(world: World) -> None:
    world.worker.request_stop()
    with pytest.raises(RefreshRefused) as refused:
        world.refresh.start(world.shown())
    assert (str(refused.value), refused.value.status) == (price_jobs.STOPPING, 503)


def test_no_refresh_before_the_worker_runs() -> None:
    w = World()  # not started, nothing attached
    with pytest.raises(RefreshRefused) as refused:
        w.refresh.start(w.shown())
    assert (str(refused.value), refused.value.status) == (price_jobs.NOT_READY, 503)
    assert w.refresh.latest() is None


def test_a_cancel_before_the_commit_is_reported_cancelled(world: World) -> None:
    world.cache.then = lambda cancelled: None if cancelled.is_set() else 7
    job = world.refresh.start(world.shown())
    world.cache.started.wait(5)
    world.worker.cancel(job)
    world.cache.go.set()
    assert world.finished() == Outcome(job, "cancelled")


def test_a_cancel_after_the_commit_is_reported_done(world: World) -> None:
    """The batch committed before the cancel, so the job is done, with its batch (price_cache)."""
    job = world.refresh.start(world.shown())
    world.cache.started.wait(5)
    world.worker.cancel(job)  # the fake commits whatever the cancel says
    world.cache.go.set()
    assert world.finished() == Outcome(job, "done", batch=7)


def test_a_refresh_cancelled_while_queued_is_reported_cancelled(world: World) -> None:
    block = threading.Event()
    world.worker.submit("sync", lambda cancelled: block.wait(5))
    job = world.refresh.start(world.shown())
    world.worker.cancel(job)
    block.set()
    assert world.finished() == Outcome(job, "cancelled")
    assert world.cache.calls == []


def test_shutdown_cancels_a_queued_refresh(world: World) -> None:
    block = threading.Event()
    world.worker.submit("sync", lambda cancelled: block.wait(5))
    job = world.refresh.start(world.shown())
    world.worker.request_stop()
    block.set()
    assert world.finished() == Outcome(job, "cancelled")


def test_a_refusal_keeps_its_fixed_message_t408(world: World) -> None:
    def refuse(cancelled: threading.Event) -> int | None:
        raise ImportRefused("a stored price is damaged (T-408): restore the user DB from a backup")

    world.cache.then = refuse
    world.cache.go.set()
    job = world.refresh.start(world.shown())
    assert world.finished() == Outcome(
        job, "failed", error="a stored price is damaged (T-408): restore the user DB from a backup"
    )
    assert world.worker.job(job).error == "ImportRefused"  # type: ignore[union-attr]  # the class only


def test_any_other_error_is_a_fixed_message_never_its_text_t403(world: World) -> None:
    def crash(cancelled: threading.Event) -> int | None:
        raise OSError("/media/secret-volume/user.db: disk I/O error")

    world.cache.then = crash
    world.cache.go.set()
    job = world.refresh.start(world.shown())
    out = world.finished()
    assert out == Outcome(job, "failed", error=price_jobs.FAILED)
    assert "secret" not in (out.error or "")


def test_a_later_refresh_replaces_the_reported_one(world: World) -> None:
    def refuse(cancelled: threading.Event) -> int | None:
        raise FetchError("www.bitstamp.net: the download took too long")

    world.cache.then = refuse
    world.cache.go.set()
    first = world.refresh.start(world.shown())
    assert world.finished() == Outcome(
        first,
        "failed",
        error="A price source couldn't be used: www.bitstamp.net: the download took too long."
        " Nothing was stored, and the cached prices are unchanged",
    )
    world.cache.then = lambda cancelled: 9
    job = world.refresh.start(world.shown())
    assert world.finished() == Outcome(job, "done", batch=9)


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (
            ImportRefused("the price cache needs a timezone-aware time"),
            "the price cache needs a timezone-aware time",
        ),
        (Busy("the user DB is busy; try again in a moment"), "the user DB is busy; try again in a moment"),
        (
            FetchError("www.bitstamp.net: the download failed (ConnectionRefusedError)"),
            "A price source couldn't be used: www.bitstamp.net: the download failed"
            " (ConnectionRefusedError). Nothing was stored, and the cached prices are unchanged",
        ),
        (
            FetchError("the SOCKS5 proxy couldn't connect: host unreachable"),
            "A price source couldn't be used: the SOCKS5 proxy couldn't connect: host unreachable."
            " Nothing was stored, and the cached prices are unchanged",
        ),
        (
            RateLimited("community-api.coinmetrics.io", 30),
            "A price source couldn't be used: community-api.coinmetrics.io: HTTP 429 (rate-limited)."
            " Nothing was stored, and the cached prices are unchanged",
        ),
        # anything that doesn't look like the downloader's fixed text is replaced
        (FetchError("'evil.example' is not a price source (ADR 0039)"), price_jobs.FAILED),
        (FetchError("10.0.0.5: the download failed"), price_jobs.FAILED),
        (FetchError("the file /home/user/x failed"), price_jobs.FAILED),
        (FetchError("www.bitstamp.net: " + "x" * 200), price_jobs.FAILED),
        (PriceError("2025-01-02: unsupported currency 'XYZ'"), price_jobs.BAD_DATA),
        (ValueError("anything at all"), price_jobs.FAILED),
        (RuntimeError("/secret/path"), price_jobs.FAILED),
    ],
)
def test_the_failure_messages_are_fixed_t403(error: Exception, shown: str) -> None:
    assert failure_message(error) == shown


def test_the_offline_worker_starts_and_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    started = jobs.start_worker()
    try:
        assert not started.stopped
        ran = threading.Event()
        started.worker.submit("prices", lambda cancelled: ran.set())
        assert ran.wait(5)
        started.request_sync()  # offline: nothing to sync, and no error
    finally:
        started.stop()
    assert started.stopped


def test_the_offline_worker_cancels_a_running_refresh_at_shutdown() -> None:
    started = jobs.start_worker()
    seen: list[Any] = []

    def refresh(cancelled: threading.Event) -> None:
        seen.append("running")
        cancelled.wait(5)
        seen.append(cancelled.is_set())

    job = started.worker.submit("prices", refresh)
    wait_for(lambda: seen == ["running"])
    started.stop()
    assert started.stopped
    assert seen == ["running", True]
    assert started.worker.job(job).state.value == "cancelled"  # type: ignore[union-attr]
