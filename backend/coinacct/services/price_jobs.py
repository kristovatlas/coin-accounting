"""A price refresh as a job on the job worker (PLAN §6, ADR 0039; architecture §3; THREAT_MODEL T-301,
T-302, T-304, T-403, T-408).

- **Started only by the user** (`start`, from the refresh route): never on a timer, and never from user
  records (T-301). It is refused, with a fixed message, while the user hasn't chosen how to reach the
  sources (`NotChosen`: ADR 0039's first-run choice), while a refresh is queued or running (one at a
  time; one whose outcome is already recorded counts as over, and the next queues behind it), and
  once shutdown has begun or before the worker runs.
- **Bound to the route its requester saw** (T-302): the request names the proxy choice the view
  shows (`start(expected)`), and a refresh is refused (`CHANGED`, a fixed message that never repeats
  a value) unless it is the stored one, so a view showing a SOCKS5 proxy never starts a direct
  refresh that another window chose meanwhile. The job compares them again when it starts running,
  before any network I/O, and fails with the same message on a mismatch: a refresh queued behind a
  long chain sync never runs on a route chosen after it was requested (a running one keeps the
  route it started with). `start` reads the stored choice first, so a missing choice is refused at
  once; one that is missing or damaged by the time the job runs fails the job with its fixed
  message.
- **Runs on the job worker** (§3): the same one thread as the chain jobs when the node is online, so
  jobs stay sequential, or a worker of its own when offline (`jobs.start_worker`). The job calls
  `PriceCache.refresh` with the stored proxy choice it compared.
- **Online, it holds up the chain jobs** while it runs (§3: one worker, one job at a time): chain
  syncs and mempool passes wait behind it. A refresh that runs longer than the ledger's mempool limit
  (`jobs.MEMPOOL_MAX_AGE`, 150 s) leaves the last mempool pass too old, so reports of traced wallets block
  until it has finished and the next pass has run (ADR 0041 §5). The Prices view says so while a
  refresh is queued or running. Whether a refresh should get a worker of its own is the owner's call;
  until then, the scheduling stays as §3 states it.
- **Its outcome is kept in memory** for the job and status routes, this run only: queued, running,
  done (with the batch's id), failed (with a fixed message) or cancelled. The last `KEPT` refresh jobs
  are kept by id, not just the latest, so a client polling a job that another refresh has since
  followed still learns how it ended (`outcome`). The worker keeps only an error's class
  name, so the job records the message itself: a refusal's own fixed message (`ImportRefused`, whose
  stored-data refusals name their remedy, T-408), a download failure's (`FetchError`: its message is
  composed of fixed text, the F3 host and an exception's class name, never a user value; one that
  doesn't look like that is replaced), and a fixed generic message for anything else: never `str()`
  of an arbitrary exception, which could carry a path (T-403). A cancel that arrives after the batch
  committed loses to it: such a job is reported done, with its batch (`price_cache`).
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Literal, Protocol

from coinacct.prices import PriceError
from coinacct.prices.fetch import HOSTS, FetchError, Proxy
from coinacct.services.imports import Busy, ImportRefused
from coinacct.services.jobs import JobWorker, State

__all__ = ["JOB_NAME", "KEPT", "Outcome", "PriceRefresh", "RefreshRefused", "Route", "route"]

JOB_NAME: Final = "prices"
KEPT: Final = 16  # how many refresh jobs' outcomes are kept, by id: the newest

NOT_CHOSEN: Final = "Choose how to reach the price sources first"
ALREADY: Final = "A price refresh is already queued or running"
STOPPING: Final = "The app is shutting down"
NOT_READY: Final = "Price refreshes aren't available yet; try again in a moment"
CHANGED: Final = (
    "The way to reach the price sources changed in another window: reload and check it before refreshing"
)
NOTHING_STORED: Final = "nothing was stored, and the cached prices are unchanged"
FAILED: Final = (
    f"The price refresh failed; {NOTHING_STORED}. Try again; if it keeps failing, the app's log names"
    " the error's type"
)
BAD_DATA: Final = (
    f"A price source sent data that fails the app's checks (T-304); {NOTHING_STORED}."
    " Try again later, or import a price file"
)
# A download failure's own message: fixed text, maybe after an F3 host, maybe naming an exception's
# class in brackets. Passed on only as: optionally an F3 host and ": ", then a letter followed by at
# most 160 letters, digits, spaces and , ; : ( ) ' - (the apostrophe is for "couldn't" and "isn't").
# So a message with a slash (a path or a URL), a dot after the host (an address or a host name), or
# one that starts with a quote or anything but a letter (a quoted host name) is replaced.
_HOST: Final = "|".join(re.escape(h) for h in sorted(HOSTS))
_FETCH_TEXT: Final = re.compile(rf"(?:(?:{_HOST}): )?[A-Za-z][A-Za-z0-9 ,;:()'-]{{0,160}}")


# The route a refresh takes, as compared with the one the request names: a SOCKS5 proxy's host and
# port, or None for direct.
Route = tuple[str, int] | None


def route(proxy: Proxy | None) -> Route:
    """The route a downloader's `Proxy` (None for direct) takes."""
    return None if proxy is None else (proxy.host, proxy.port)


class RefreshRefused(Exception):
    """A refresh that can't start now, with a fixed message and the HTTP status the API answers with."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


class Cache(Protocol):
    def refresh(self, proxy: Proxy | None, cancelled: threading.Event) -> int | None: ...


@dataclass(frozen=True, slots=True)
class Outcome:
    """A refresh job this run: its id, state, the fixed message of a failure, the batch it stored."""

    id: int
    state: Literal["queued", "running", "done", "failed", "cancelled"]
    error: str | None = None
    batch: int | None = None


def failure_message(error: BaseException) -> str:
    """The fixed message the user sees for a failed refresh (T-403)."""
    if isinstance(error, (ImportRefused, Busy, RefreshRefused)):
        return str(error)  # the services' fixed messages; a stored-data refusal names its remedy (T-408)
    if isinstance(error, FetchError):
        text = str(error)
        if _FETCH_TEXT.fullmatch(text):
            return f"A price source couldn't be used: {text}. {NOTHING_STORED[0].upper()}{NOTHING_STORED[1:]}"
        return FAILED
    if isinstance(error, PriceError):
        return BAD_DATA  # its message can repeat a value a source sent
    return FAILED


class PriceRefresh:
    """Starts price refreshes on the job worker and remembers the outcomes of the last `KEPT`."""

    def __init__(
        self,
        cache: Cache,
        proxy: Callable[[], Proxy | None],
        stopping: Callable[[], bool],
        not_chosen: type[Exception],
    ) -> None:
        """`proxy` reads the user's choice (raising `not_chosen` while there is none), `stopping` says
        whether shutdown has begun."""
        self._cache, self._proxy, self._stopping, self._not_chosen = cache, proxy, stopping, not_chosen
        self._lock = threading.Lock()
        self._worker: JobWorker | None = None
        self._latest: int | None = None
        self._kept: list[int] = []  # the last KEPT refresh jobs' ids, oldest first
        self._finished: dict[int, Outcome] = {}  # the outcomes they recorded

    def attach(self, worker: JobWorker | None) -> None:
        """The started job worker, once the launcher has started it (§3)."""
        with self._lock:
            self._worker = worker

    def start(self, expected: Route) -> int:
        """Queue a refresh on route `expected`, the choice the requester's view shows: its job id.
        `RefreshRefused` if one can't start now, or (`CHANGED`) if `expected` isn't the stored choice;
        a damaged stored proxy choice is the settings' T-408 refusal. The job compares the two again
        when it runs (`_run`), as the choice can change while it is queued."""
        if self._stopping():
            raise RefreshRefused(STOPPING, 503)
        self._check(expected)
        with self._lock:
            worker = self._worker
            if worker is None:
                raise RefreshRefused(NOT_READY, 503)
            # Queued or running. The job records its outcome just before the worker marks it finished:
            # once it has, the latest is over for the user, so a new one may start. The worker is one
            # thread, so the new job only queues behind the finishing one; two never run at once.
            latest_over = self._latest is not None and self._latest in self._finished
            if not latest_over and worker.pending(JOB_NAME):
                raise RefreshRefused(ALREADY, 409)
            if self._stopping():
                raise RefreshRefused(STOPPING, 503)
            ids: list[int] = []  # the job's id, set before `_record` can read it (it takes the lock)
            try:
                job_id = worker.submit(JOB_NAME, lambda cancelled: self._run(ids, expected, cancelled))
            except RuntimeError:  # the worker is stopping
                raise RefreshRefused(STOPPING, 503) from None
            ids.append(job_id)
            self._latest = job_id
            self._kept.append(job_id)
            for old in self._kept[:-KEPT]:  # only the newest KEPT are reported
                self._finished.pop(old, None)
            del self._kept[:-KEPT]
            return job_id

    def latest(self) -> Outcome | None:
        """The latest refresh job this run, or None if none was started."""
        with self._lock:
            if self._latest is None or self._worker is None:
                return None
            return self._state(self._worker, self._latest)

    def outcome(self, job_id: int) -> Outcome | None:
        """Refresh job `job_id`, if it is one of the last `KEPT` this run; None otherwise (another
        kind of job, an older refresh, or no such job)."""
        with self._lock:
            if job_id not in self._kept or self._worker is None:
                return None
            return self._state(self._worker, job_id)

    def _state(self, worker: JobWorker, job_id: int) -> Outcome:
        finished = self._finished.get(job_id)
        if finished is not None:
            return finished
        job = worker.job(job_id)
        if job is None or job.state is State.CANCELLED:
            # cancelled while queued (the job never ran, so recorded nothing), or forgotten by the worker
            return Outcome(job_id, "cancelled")
        if job.state in (State.DONE, State.FAILED):
            # ended without recording an outcome: not expected, so not reported as a success
            return Outcome(job_id, "failed", error=FAILED)
        return Outcome(job_id, "running" if job.state is State.RUNNING else "queued")

    def _check(self, expected: Route) -> Proxy | None:
        """The stored choice, if it is the route `expected`; `RefreshRefused` otherwise (T-302)."""
        try:
            proxy = self._proxy()
        except self._not_chosen:
            raise RefreshRefused(NOT_CHOSEN, 409) from None
        if route(proxy) != expected:
            raise RefreshRefused(CHANGED, 409)  # fixed: never either route's values (T-403)
        return proxy

    def _run(self, ids: list[int], expected: Route, cancelled: threading.Event) -> int | None:
        try:
            # the choice as it is now, before any network I/O: still the one the requester saw (T-302)
            proxy = self._check(expected)
            batch = self._cache.refresh(proxy, cancelled)
        except Exception as e:
            self._record(ids, "failed", error=failure_message(e))
            raise  # the worker logs its class name only
        # A batch that committed is done, even if a cancel came after the commit (price_cache).
        if batch is None:
            self._record(ids, "cancelled")
        else:
            self._record(ids, "done", batch=batch)
        return batch

    def _record(
        self,
        ids: list[int],
        state: Literal["done", "failed", "cancelled"],
        error: str | None = None,
        batch: int | None = None,
    ) -> None:
        with self._lock:  # `start` holds it until the id is in `ids`
            job_id = ids[0]
            if job_id in self._kept:
                self._finished[job_id] = Outcome(job_id, state, error, batch)
