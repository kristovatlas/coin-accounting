"""The price proxy's setting and the refresh route (PLAN §6, ADR 0039; architecture §3; THREAT_MODEL
T-301, T-302, T-403, T-408). The cache is a fake: nothing here downloads anything. Synthetic data
only."""

from __future__ import annotations

import functools
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import pytest

from coinacct.api import runtime
from coinacct.api.app import create_app
from coinacct.api.session import Sessions
from coinacct.domain.secret import Secret
from coinacct.prices.fetch import FetchError, Proxy
from coinacct.services import jobs, price_cache, price_jobs
from coinacct.services import settings as settings_service
from coinacct.services.jobs import JobWorker
from coinacct.services.price_cache import PriceReader
from coinacct.services.price_jobs import PriceRefresh
from coinacct.services.settings import NotChosen, Settings
from coinacct.services.startup import NodeStatus
from coinacct.storage import prices as store
from coinacct.storage import settings
from coinacct.storage.chain_state import record_chain
from coinacct.storage.datadir import open_data_dir
from coinacct.storage.db import open_db, open_reader

from .asgi import PORT, Reply, call

TOKEN = "launch-token-for-tests"
DIRECT_BODY = {"proxy": {"mode": "direct"}}
OFFLINE = NodeStatus(online=False, chain="regtest", reasons=("the node didn't answer",))


def wait_for(pred: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < deadline, "timed out"
        threading.Event().wait(0.005)


class Cache:
    """A fake `PriceCache`: waits for `go`, then does what `then` says."""

    def __init__(self) -> None:
        self.go = threading.Event()
        self.started = threading.Event()
        self.then: Callable[[threading.Event], int | None] = lambda cancelled: 1
        self.calls: list[Proxy | None] = []

    def refresh(self, proxy: Proxy | None, cancelled: threading.Event) -> int | None:
        self.calls.append(proxy)
        self.started.set()
        assert self.go.wait(5)
        return self.then(cancelled)


class World:
    def __init__(self, tmp_path: Path) -> None:
        d = tmp_path / "data"
        d.mkdir(mode=0o700)
        data = open_data_dir(str(d))
        self.db = open_db(data)
        record_chain(self.db, "regtest")
        reader = functools.partial(open_reader, data)
        self.settings = Settings(self.db, reader)
        self.cache = Cache()
        self.stopping = False
        self.worker = JobWorker()
        self.worker.start()
        self.refresher = PriceRefresh(
            self.cache, self.settings.refresh_proxy, lambda: self.stopping, NotChosen
        )
        self.refresher.attach(self.worker)
        self.app = create_app(
            port=PORT,
            sessions=Sessions(TOKEN),
            status=lambda: OFFLINE,
            on_quit=lambda: None,
            settings=self.settings,
            prices=PriceReader(reader),
            price_refresh=self.refresher,
        )
        session = call(self.app, "POST", "/api/session", json_body={"bootstrap": TOKEN}).json()["session"]
        self.auth = {"Authorization": f"Bearer {session}"}

    def choose(self, body: Any) -> Reply:
        return call(self.app, "POST", "/api/settings/price-proxy", headers=self.auth, json_body=body)

    def chosen(self) -> Any:
        reply = call(self.app, "GET", "/api/settings", headers=self.auth)
        assert reply.status == 200
        return reply.json()["price_proxy"]

    def refresh(self, shown: Any = None) -> Reply:
        """Refresh as a view showing `shown` would; by default, the choice the settings read shows
        (direct while there is none)."""
        if shown is None:
            shown = self.chosen() or {"mode": "direct"}
        body = {"proxy": shown}
        return call(self.app, "POST", "/api/prices/refresh", headers=self.auth, json_body=body)

    def job(self) -> Any:
        reply = call(self.app, "GET", "/api/prices/status", headers=self.auth)
        assert reply.status == 200
        return reply.json()["refresh_job"]

    def finished(self) -> Any:
        wait_for(lambda: (j := self.job()) is not None and j["state"] not in ("queued", "running"))
        return self.job()


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    w = World(tmp_path)
    yield w
    w.cache.go.set()
    w.worker.stop()
    w.db.close()


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/api/prices/refresh"), ("POST", "/api/settings/price-proxy")],
)
def test_the_new_routes_need_a_session_t104(world: World, method: str, path: str) -> None:
    assert call(world.app, method, path, json_body={"mode": "direct"}).status == 401
    assert world.cache.calls == [] and world.chosen() is None


@pytest.mark.parametrize(
    ("body", "shown"),
    [
        ({"mode": "direct"}, {"mode": "direct"}),
        (
            {"mode": "socks5", "host": "127.0.0.1", "port": 9050},
            {"mode": "socks5", "host": "127.0.0.1", "port": 9050},
        ),
        ({"mode": "socks5", "host": "::1", "port": 9150}, {"mode": "socks5", "host": "::1", "port": 9150}),
    ],
)
def test_choosing_how_to_reach_the_sources_t302(world: World, body: Any, shown: Any) -> None:
    reply = world.choose(body)
    assert (reply.status, reply.json()) == (200, {"price_proxy": shown})
    assert world.chosen() == shown
    assert world.choose({"mode": "direct"}).status == 200  # and it can be changed
    assert world.chosen() == {"mode": "direct"}


@pytest.mark.parametrize("host", ["10.0.0.5", "192.0.2.1", "localhost", "tor.example", "0.0.0.0"])
def test_a_proxy_off_this_machine_is_a_422_that_never_repeats_it_t302_t403(world: World, host: str) -> None:
    world.choose({"mode": "direct"})
    reply = world.choose({"mode": "socks5", "host": host, "port": 9050})
    assert reply.status == 422
    assert reply.json() == {"error": settings.PROXY_RULE}
    assert host not in reply.json()["error"]
    assert world.chosen() == {"mode": "direct"}


@pytest.mark.parametrize(
    "body",
    [
        {"mode": "socks5", "host": "127.0.0.1"},
        {"mode": "socks5", "port": 9050},
        {"mode": "socks5", "host": "127.0.0.1", "port": "9050"},
        {"mode": "socks5", "host": "127.0.0.1", "port": 9050.0},
        {"mode": "socks5", "host": "127.0.0.1", "port": True},
        {"mode": "direct", "host": "127.0.0.1", "port": 9050},
        {"mode": "direct", "port": 9050},
        {"mode": "http", "host": "127.0.0.1", "port": 9050},
        {"mode": "socks5", "host": "", "port": 9050},
        {"mode": "socks5", "host": "1" * 46, "port": 9050},
        {"mode": "direct", "extra": 1},
        {},
        ["direct"],
    ],
)
def test_a_malformed_choice_is_refused_t403(world: World, body: Any) -> None:
    reply = world.choose(body)
    assert (reply.status, reply.json()) == (422, {"error": "invalid request"})
    assert world.chosen() is None


@pytest.mark.parametrize("port", [0, 65536, -1])
def test_a_port_out_of_range_is_refused_with_the_rule(world: World, port: int) -> None:
    reply = world.choose({"mode": "socks5", "host": "127.0.0.1", "port": port})
    assert (reply.status, reply.json()) == (422, {"error": settings.PROXY_RULE})
    assert world.chosen() is None


def test_the_downloaders_own_rule_checks_a_choice_too_t302(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The service checks a proxy with `prices.fetch.Proxy`, the rule the downloader enforces, as well
    as storage's; neither alone decides."""

    def refuse(host: str, port: int) -> Proxy:
        raise FetchError("the SOCKS5 proxy must be a loopback address, such as 127.0.0.1")

    monkeypatch.setattr(settings_service, "Proxy", refuse)
    reply = world.choose({"mode": "socks5", "host": "127.0.0.1", "port": 9050})
    assert (reply.status, reply.json()) == (422, {"error": settings.PROXY_RULE})
    assert world.chosen() is None
    assert world.choose({"mode": "direct"}).status == 200  # direct needs no proxy
    settings.set_price_proxy(world.db, settings.PriceProxy("socks5", "127.0.0.1", 9050))
    reply = world.refresh()  # and again when a refresh reads it
    assert (reply.status, reply.json()) == (422, {"error": settings.DAMAGED_PROXY})


def test_a_damaged_stored_choice_is_reported_with_its_remedy_t408(world: World) -> None:
    """The settings read still answers, with the other settings, and marks the damaged choice, so the
    view can offer the choice again; a refresh is refused with the remedy."""
    world.db.execute("INSERT INTO setting (key, value) VALUES ('price_proxy', 'socks5://10.0.0.5:9050')")
    read = call(world.app, "GET", "/api/settings", headers=world.auth)
    assert (read.status, read.json()) == (
        200,
        {
            "time_zone": "UTC",
            "confirmations": 6,
            "price_proxy": None,
            "price_proxy_error": settings.DAMAGED_PROXY,
        },
    )
    reply = world.refresh()
    assert (reply.status, reply.json()) == (422, {"error": settings.DAMAGED_PROXY})
    assert b"10.0.0.5" not in read.body and "10.0.0.5" not in reply.json()["error"]
    assert world.cache.calls == []
    assert world.choose({"mode": "direct"}).status == 200  # the remedy
    assert world.chosen() == {"mode": "direct"}
    after = call(world.app, "GET", "/api/settings", headers=world.auth).json()
    assert after["price_proxy_error"] is None


def test_no_refresh_until_the_user_chooses_adr0039(world: World) -> None:
    reply = world.refresh()
    assert (reply.status, reply.json()) == (409, {"error": "Choose how to reach the price sources first"})
    assert world.job() is None and world.cache.calls == []


def test_a_refresh_is_a_job_that_reports_its_batch(world: World) -> None:
    world.choose({"mode": "socks5", "host": "127.0.0.1", "port": 9050})
    reply = world.refresh()
    assert reply.status == 202
    job = reply.json()["job"]
    assert isinstance(job, int)
    world.cache.started.wait(5)
    assert world.job() == {"id": job, "state": "running", "error": None, "batch": None}
    world.cache.go.set()
    assert world.finished() == {"id": job, "state": "done", "error": None, "batch": 1}
    assert world.cache.calls == [Proxy("127.0.0.1", 9050)]


def test_direct_refreshes_with_no_proxy(world: World) -> None:
    world.choose({"mode": "direct"})
    world.cache.go.set()
    reply = world.refresh()
    assert reply.status == 202
    assert world.finished() == {"id": reply.json()["job"], "state": "done", "error": None, "batch": 1}
    assert world.cache.calls == [None]


def test_one_refresh_at_a_time(world: World) -> None:
    world.choose({"mode": "direct"})
    first = world.refresh().json()["job"]
    world.cache.started.wait(5)
    reply = world.refresh()
    assert (reply.status, reply.json()) == (409, {"error": "A price refresh is already queued or running"})
    world.cache.go.set()
    assert world.finished() == {"id": first, "state": "done", "error": None, "batch": 1}
    assert world.refresh().status == 202


def test_no_refresh_once_shutdown_has_begun(world: World) -> None:
    world.choose({"mode": "direct"})
    world.stopping = True
    reply = world.refresh()
    assert (reply.status, reply.json()) == (503, {"error": "The app is shutting down"})
    assert world.cache.calls == []


def test_a_failed_refresh_shows_its_fixed_message(world: World) -> None:
    def fail(cancelled: threading.Event) -> int | None:
        raise FetchError("www.bitstamp.net: the download failed (ConnectionRefusedError)")

    world.choose({"mode": "socks5", "host": "127.0.0.1", "port": 9050})
    world.cache.then = fail
    world.cache.go.set()
    job = world.refresh().json()["job"]
    out = world.finished()
    assert out["id"] == job and out["state"] == "failed" and out["batch"] is None
    assert out["error"] == (
        "A price source couldn't be used: www.bitstamp.net: the download failed (ConnectionRefusedError)."
        " Nothing was stored, and the cached prices are unchanged"
    )


def test_a_cancelled_refresh_is_reported_cancelled(world: World) -> None:
    world.choose({"mode": "direct"})
    world.cache.then = lambda cancelled: None
    job = world.refresh().json()["job"]
    world.cache.started.wait(5)
    world.worker.cancel(job)
    world.cache.go.set()
    assert world.finished() == {"id": job, "state": "cancelled", "error": None, "batch": None}


@pytest.mark.parametrize(
    "shown",
    [
        {"mode": "direct"},
        {"mode": "socks5", "host": "127.0.0.1", "port": 9051},
        {"mode": "socks5", "host": "::1", "port": 9050},
        {"mode": "socks5", "host": "10.0.0.5", "port": 9050},  # never valid, so never the stored one
    ],
)
def test_a_refresh_is_refused_unless_it_names_the_stored_choice_t302_t403(world: World, shown: Any) -> None:
    """Another window changed the choice: this view's Refresh never runs on a route it doesn't show,
    and the 409's fixed message repeats neither route."""
    world.choose({"mode": "socks5", "host": "127.0.0.1", "port": 9050})
    reply = world.refresh(shown)
    assert (reply.status, reply.json()) == (409, {"error": price_jobs.CHANGED})
    assert b"127.0.0.1" not in reply.body and b"9050" not in reply.body and b"10.0.0.5" not in reply.body
    assert world.job() is None and world.cache.calls == []


def test_a_view_showing_tor_never_starts_a_direct_refresh_t302(world: World) -> None:
    world.choose({"mode": "socks5", "host": "127.0.0.1", "port": 9050})  # this view shows Tor
    assert world.choose({"mode": "direct"}).status == 200  # another window switches to direct
    reply = world.refresh({"mode": "socks5", "host": "127.0.0.1", "port": 9050})
    assert (reply.status, reply.json()) == (409, {"error": price_jobs.CHANGED})
    assert world.job() is None and world.cache.calls == []


@pytest.mark.parametrize(
    "body",
    [
        b"",  # no body at all
        {},
        {"mode": "direct"},
        {"proxy": None},
        {"proxy": "direct"},
        {"proxy": {}},
        {"proxy": {"mode": "direct"}, "extra": 1},
        {"proxy": {"mode": "direct", "extra": 1}},
        {"proxy": {"mode": "direct", "host": "127.0.0.1", "port": 9050}},
        {"proxy": {"mode": "socks5", "host": "127.0.0.1"}},
        {"proxy": {"mode": "socks5", "port": 9050}},
        {"proxy": {"mode": "socks5", "host": "127.0.0.1", "port": "9050"}},
        {"proxy": {"mode": "socks5", "host": "127.0.0.1", "port": True}},
        {"proxy": {"mode": "socks5", "host": "", "port": 9050}},
        {"proxy": {"mode": "http", "host": "127.0.0.1", "port": 9050}},
        ["direct"],
    ],
)
def test_a_refresh_needs_the_shown_choice_in_the_strict_shape(world: World, body: Any) -> None:
    world.choose({"mode": "direct"})
    if body == b"":
        headers = {**world.auth, "Content-Type": "application/json"}
        reply = call(world.app, "POST", "/api/prices/refresh", headers=headers)
    else:
        reply = call(world.app, "POST", "/api/prices/refresh", headers=world.auth, json_body=body)
    assert (reply.status, reply.json()) == (422, {"error": "invalid request"})
    assert world.job() is None and world.cache.calls == []


def test_a_queued_refresh_fails_if_the_choice_changes_before_it_runs_t302(world: World) -> None:
    """The job compares the stored choice with the one its request named again when it starts
    running, before any download: a switch made while a chain job held the worker fails it with the
    fixed message, and the cache is never called."""
    world.choose({"mode": "direct"})
    block = threading.Event()
    world.worker.submit("sync", lambda cancelled: block.wait(5))  # a long chain sync holds the worker
    try:
        job = world.refresh().json()["job"]
        assert world.job()["state"] == "queued"
        assert world.choose({"mode": "socks5", "host": "127.0.0.1", "port": 9050}).status == 200
    finally:
        block.set()
    world.cache.go.set()
    assert world.finished() == {"id": job, "state": "failed", "error": price_jobs.CHANGED, "batch": None}
    assert world.cache.calls == []


def test_a_queued_refresh_runs_with_the_stored_proxy_when_it_still_matches_t302(world: World) -> None:
    world.choose({"mode": "socks5", "host": "127.0.0.1", "port": 9050})
    block = threading.Event()
    world.worker.submit("sync", lambda cancelled: block.wait(5))
    try:
        job = world.refresh().json()["job"]
        assert world.choose({"mode": "socks5", "host": "127.0.0.1", "port": 9050}).status == 200  # resaved
    finally:
        block.set()
    world.cache.go.set()
    assert world.finished() == {"id": job, "state": "done", "error": None, "batch": 1}
    assert world.cache.calls == [Proxy("127.0.0.1", 9050)]


def test_a_choice_damaged_while_the_refresh_waited_fails_it_with_the_remedy_t408(world: World) -> None:
    world.choose({"mode": "direct"})
    block = threading.Event()
    world.worker.submit("sync", lambda cancelled: block.wait(5))
    try:
        job = world.refresh().json()["job"]
        world.db.execute("UPDATE setting SET value = 'socks5://10.0.0.5:9050' WHERE key = 'price_proxy'")
    finally:
        block.set()
    assert world.finished() == {"id": job, "state": "failed", "error": settings.DAMAGED_PROXY, "batch": None}
    assert world.cache.calls == []


def _store_batch(db: Any) -> int:
    """A refresh batch as the cache would commit it (synthetic)."""
    empty: dict[str, list[Any]] = {"USD": [], "EUR": [], "GBP": []}
    batch = store.store_refresh(
        db,
        [store.Price(date(2025, 1, 1), "USD", Decimal("93000.12"), "reference", "coinmetrics:PriceUSD")],
        hashes={"coinmetrics:PriceUSD": "ab" * 32},
        usd_through=date(2025, 1, 1),
        usd_stale=False,
        flags={
            "mismatches": [],
            "reference_gaps": [],
            "reference_outliers": [],
            "gaps": empty,
            "outliers": empty,
        },
        at=datetime(2025, 1, 10, 12, tzinfo=UTC),
    )
    assert batch is not None
    return batch


def test_the_status_never_pairs_a_done_job_with_an_older_last_refresh(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The status route reads the job before the DB. Injected: the refresh commits and finishes just
    after the route's DB read. The reply still says running (so the view keeps polling); read in the
    other order it would say done with no last refresh, and the view would stop at "No prices yet"."""
    world.choose({"mode": "direct"})
    world.cache.then = lambda cancelled: _store_batch(world.db)
    job = world.refresh().json()["job"]
    assert world.cache.started.wait(5)
    real = PriceReader.status

    def then_commit(reader: PriceReader) -> Any:
        out = real(reader)
        if not world.cache.go.is_set():  # the refresh commits right after this read
            world.cache.go.set()
            wait_for(lambda: (o := world.refresher.latest()) is not None and o.state == "done")
        return out

    monkeypatch.setattr(PriceReader, "status", then_commit)
    first = call(world.app, "GET", "/api/prices/status", headers=world.auth).json()
    assert first["refresh_job"]["state"] == "running"
    assert first["last_refresh"] is None
    second = call(world.app, "GET", "/api/prices/status", headers=world.auth).json()
    assert second["refresh_job"]["state"] == "done"
    assert second["last_refresh"]["batch"] == second["refresh_job"]["batch"]
    assert second["refresh_job"]["id"] == job


def _job(world: World, job_id: int | str) -> Reply:
    return call(world.app, "GET", f"/api/jobs/{job_id}", headers=world.auth)


def _ended(world: World, job_id: int) -> Any:
    wait_for(lambda: _job(world, job_id).json().get("state") not in ("queued", "running"))
    reply = _job(world, job_id)
    assert reply.status == 200
    return reply.json()


def test_the_job_route_needs_a_session_t104(world: World) -> None:
    world.choose({"mode": "direct"})
    world.cache.go.set()
    job = world.refresh().json()["job"]
    reply = call(world.app, "GET", f"/api/jobs/{job}")
    assert reply.status == 401 and b"prices" not in reply.body
    bad = call(world.app, "GET", f"/api/jobs/{job}", headers={"Authorization": "Bearer not-a-session"})
    assert bad.status == 401


@pytest.mark.parametrize("job_id", ["999", "0", "-1", "123456789012345678901234567890"])
def test_an_unknown_job_is_a_404_that_never_repeats_the_id(world: World, job_id: str) -> None:
    reply = _job(world, job_id)
    assert (reply.status, reply.json()) == (404, {"error": "no such job"})
    assert job_id.encode() not in reply.body


@pytest.mark.parametrize("job_id", ["abc", "1.5", "1e3"])
def test_a_job_id_that_isnt_a_whole_number_is_refused(world: World, job_id: str) -> None:
    reply = _job(world, job_id)
    assert (reply.status, reply.json()) == (422, {"error": "invalid request"})


def test_a_chain_job_isnt_reported_as_a_price_job(world: World) -> None:
    """The route reports price refresh jobs only; the tip poller's chain jobs have no SPA progress."""
    sync = world.worker.submit("sync", lambda cancelled: None)
    wait_for(lambda: (j := world.worker.job(sync)) is not None and j.state is jobs.State.DONE)
    assert (_job(world, sync).status, _job(world, sync).json()) == (404, {"error": "no such job"})


def test_the_job_route_reports_each_state_arch3(world: World) -> None:
    """queued (behind a chain sync), running, then done with its batch: the SPA polls this route for
    the job id the refresh route returned (architecture §3)."""
    world.choose({"mode": "direct"})
    block = threading.Event()
    world.worker.submit("sync", lambda cancelled: block.wait(5))
    try:
        job = world.refresh().json()["job"]
        assert _job(world, job).json() == {
            "id": job,
            "name": "prices",
            "state": "queued",
            "error": None,
            "batch": None,
        }
    finally:
        block.set()
    assert world.cache.started.wait(5)
    assert _job(world, job).json()["state"] == "running"
    world.cache.go.set()
    assert _ended(world, job) == {"id": job, "name": "prices", "state": "done", "error": None, "batch": 1}


def test_the_job_route_reports_a_failure_with_its_fixed_message_only_t403(world: World) -> None:
    def fail(cancelled: threading.Event) -> int | None:
        raise OSError("/home/someone/secret/path.db is unreadable")  # never shown

    world.choose({"mode": "direct"})
    world.cache.then = fail
    world.cache.go.set()
    job = world.refresh().json()["job"]
    out = _ended(world, job)
    assert out == {"id": job, "name": "prices", "state": "failed", "error": price_jobs.FAILED, "batch": None}
    assert "/home" not in str(out)


def test_the_job_route_reports_a_cancelled_refresh(world: World) -> None:
    world.choose({"mode": "direct"})
    world.cache.then = lambda cancelled: None
    job = world.refresh().json()["job"]
    assert world.cache.started.wait(5)
    world.worker.cancel(job)
    world.cache.go.set()
    assert _ended(world, job) == {
        "id": job,
        "name": "prices",
        "state": "cancelled",
        "error": None,
        "batch": None,
    }


def test_a_superseded_jobs_outcome_is_still_readable(world: World) -> None:
    """A client polling a refresh that a later one has followed still learns how its own ended; the
    status route reports the latest."""
    world.choose({"mode": "direct"})
    world.cache.go.set()
    batches = iter([1, 2])
    world.cache.then = lambda cancelled: next(batches)
    first = world.refresh().json()["job"]
    assert _ended(world, first)["batch"] == 1
    second = world.refresh().json()["job"]
    assert _ended(world, second)["batch"] == 2
    assert _job(world, first).json() == {
        "id": first,
        "name": "prices",
        "state": "done",
        "error": None,
        "batch": 1,
    }
    assert world.job()["id"] == second


def test_only_the_last_kept_refresh_jobs_are_reported(world: World) -> None:
    world.choose({"mode": "direct"})
    world.cache.go.set()
    ids = []
    for _ in range(price_jobs.KEPT + 1):
        ids.append(world.refresh().json()["job"])
        assert _ended(world, ids[-1])["state"] == "done"
    assert (_job(world, ids[0]).status, _job(world, ids[0]).json()) == (404, {"error": "no such job"})
    assert all(_job(world, i).json()["state"] == "done" for i in ids[1:])


def test_a_damaged_batch_never_hides_the_jobs_outcome_t408(world: World) -> None:
    """The status route refuses a damaged batch (T-408); the job's own route, read from memory, still
    reports how the refresh ended, so the view stops polling and shows it."""
    world.choose({"mode": "direct"})
    world.cache.then = lambda cancelled: _store_batch(world.db)
    world.cache.go.set()
    job = world.refresh().json()["job"]
    assert _ended(world, job)["state"] == "done"
    world.db.execute("DROP TRIGGER price_batch_is_append_only_update")  # damage that bypasses the module
    world.db.execute("UPDATE price_batch SET flags = '{}'")
    status = call(world.app, "GET", "/api/prices/status", headers=world.auth)
    assert (status.status, status.json()) == (
        422,
        {"error": "a stored price is damaged (T-408): restore the user DB from a backup"},
    )
    reply = _job(world, job)
    assert (reply.status, reply.json()) == (
        200,
        {"id": job, "name": "prices", "state": "done", "error": None, "batch": 1},
    )


class FakeCache:
    """Stands in for `PriceCache` in the runtime, so nothing is downloaded."""

    def __init__(self, conn: Any) -> None:
        self.conn = conn

    def refresh(self, proxy: Proxy | None, cancelled: threading.Event) -> int | None:
        return 5


def test_offline_the_runtime_starts_a_worker_for_price_refreshes_and_stops_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Architecture §3: no chain jobs run offline, but a refresh still runs on the job worker, which
    the launcher starts and stops like the chain jobs (before the DB closes)."""
    monkeypatch.setattr(price_cache, "PriceCache", FakeCache)
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    db = open_db(data)
    record_chain(db, "regtest")
    started: list[str] = []
    rpc = type("Rpc", (), {"host": "127.0.0.1", "port": 1, "user": "ro-client", "password": Secret("x")})()
    rt = runtime.build(
        port=PORT,
        bootstrap_token=TOKEN,
        rpc=rpc,
        volume=None,
        db=db,
        allow_unencrypted=True,
        on_claimed=lambda: None,
        check=lambda *a, **k: OFFLINE,
        start_jobs=lambda *a, **k: started.append("chain jobs"),
        open_reader=functools.partial(open_reader, data),
    )
    session = call(rt.app, "POST", "/api/session", json_body={"bootstrap": TOKEN}).json()["session"]
    auth = {"Authorization": f"Bearer {session}"}
    call(rt.app, "POST", "/api/settings/price-proxy", headers=auth, json_body={"mode": "direct"})
    before = call(rt.app, "POST", "/api/prices/refresh", headers=auth, json_body=DIRECT_BODY)
    # the launcher hasn't started the worker yet
    assert (before.status, before.json()) == (503, {"error": price_jobs.NOT_READY})
    assert rt.start_chain_jobs is not None
    worker = rt.start_chain_jobs()
    try:
        assert isinstance(worker, jobs.WorkerJobs) and not worker.stopped
        assert started == []  # no chain jobs offline
        job = call(rt.app, "POST", "/api/prices/refresh", headers=auth, json_body=DIRECT_BODY).json()["job"]

        def status() -> Any:
            return call(rt.app, "GET", "/api/prices/status", headers=auth).json()["refresh_job"]

        wait_for(lambda: status()["state"] == "done")
        assert status() == {"id": job, "state": "done", "error": None, "batch": 5}
        rt.shutdown.request("test")
        refused = call(rt.app, "POST", "/api/prices/refresh", headers=auth, json_body=DIRECT_BODY)
        assert (refused.status, refused.json()) == (503, {"error": "The app is shutting down"})
    finally:
        worker.stop()
        db.close()
    assert worker.stopped


def test_online_a_refresh_runs_on_the_chain_jobs_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One worker for every job (§3), so a refresh never runs beside a scan. The launcher's chain jobs
    are the real `jobs.ChainJobs` (its node and poller stand-ins: nothing here reaches a node)."""
    monkeypatch.setattr(price_cache, "PriceCache", FakeCache)
    d = tmp_path / "data"
    d.mkdir(mode=0o700)
    data = open_data_dir(str(d))
    db = open_db(data)
    record_chain(db, "regtest")
    worker = JobWorker()

    class Poller:
        def request_sync(self) -> None:
            pass

    chain_jobs = jobs.ChainJobs(abort_rpc=cast(Any, None), conn=db, worker=worker, poller=cast(Any, Poller()))

    rpc = type("Rpc", (), {"host": "127.0.0.1", "port": 1, "user": "ro-client", "password": Secret("x")})()
    rt = runtime.build(
        port=PORT,
        bootstrap_token=TOKEN,
        rpc=rpc,
        volume=None,
        db=db,
        allow_unencrypted=True,
        on_claimed=lambda: None,
        check=lambda *a, **k: NodeStatus(online=True, chain="regtest", reasons=()),
        start_jobs=lambda *a, **k: chain_jobs,
        open_reader=functools.partial(open_reader, data),
    )
    session = call(rt.app, "POST", "/api/session", json_body={"bootstrap": TOKEN}).json()["session"]
    auth = {"Authorization": f"Bearer {session}"}
    call(rt.app, "POST", "/api/settings/price-proxy", headers=auth, json_body={"mode": "direct"})
    assert rt.start_chain_jobs is not None
    assert rt.start_chain_jobs() is chain_jobs
    worker.start()
    try:
        job = call(rt.app, "POST", "/api/prices/refresh", headers=auth, json_body=DIRECT_BODY).json()["job"]
        wait_for(lambda: (j := worker.job(job)) is not None and j.state is jobs.State.DONE)
        assert worker.job(job).name == "prices"  # type: ignore[union-attr]
        status = call(rt.app, "GET", "/api/prices/status", headers=auth).json()["refresh_job"]
        assert status == {"id": job, "state": "done", "error": None, "batch": 5}  # FakeCache's batch
    finally:
        worker.stop()
        db.close()
