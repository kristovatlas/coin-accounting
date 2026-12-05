"""What the launcher starts the app with (architecture §2, §3, §4, §8.1).

The launcher may import only `config`, `storage` and `api`, so this is its one entry point into the
rest of the app: `build` runs the start-up node checks through `services/`, then creates the session
store, the shutdown coordinator and the ASGI app. The launcher keeps everything that touches the
network or the filesystem: the listening socket, uvicorn, the bootstrap file and the watchdog.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from coinacct.api.app import create_app
from coinacct.api.security import ASGIApp
from coinacct.api.session import BOOTSTRAP_TTL_SECONDS, Sessions
from coinacct.services import (
    discovery,
    doxx,
    events,
    exports,
    graph,
    history,
    imports,
    jobs,
    ledger,
    price_cache,
    price_jobs,
    reports,
    settings,
    startup,
    tags,
    tracing,
)
from coinacct.services.lifecycle import Shutdown
from coinacct.services.startup import NodeStatus, StorageRefused

__all__ = ["Runtime", "StorageRefused", "build", "new_shutdown"]

QUIT_REASON = "quit from the UI"


def new_shutdown() -> Shutdown:
    """The coordinator, for a launcher that needs it before the node checks run (§8.1): it passes
    the same one to `build`."""
    return Shutdown()


@dataclass(frozen=True)
class Runtime:
    app: ASGIApp
    sessions: Sessions
    shutdown: Shutdown
    status: NodeStatus
    # Starts the job worker (§3): with the tip poller online, alone offline, where price refreshes still
    # run on it. The launcher calls it after its last start-up checks, and stops what it returns at
    # shutdown, before the DB closes.
    start_chain_jobs: Callable[[], Any] | None = None


def build(  # noqa: PLR0913 - each value comes from a different part of start-up
    *,
    port: int,
    bootstrap_token: str,
    rpc: Any,
    volume: Any,
    db: Any,
    allow_unencrypted: bool,
    on_claimed: Callable[[], None],
    check: Callable[..., NodeStatus] = startup.check_configured_node,
    start_jobs: Callable[..., Any] = jobs.start_chain_jobs,
    ttl: float = BOOTSTRAP_TTL_SECONDS,
    shutdown: Shutdown | None = None,
    bundle: Mapping[str, bytes] | None = None,
    open_reader: Callable[[], Any] | None = None,
    data_dir: Any = None,
) -> Runtime:
    """`rpc` is `config.RpcConfig`, `volume` is `storage.volume.VolumeStatus` and `db` the open user
    DB, passed as values (architecture §2: `api/` imports none of them). `open_reader` opens a
    read-only connection to the same DB (architecture §3); with it, the account and import routes
    are served. `data_dir` is the verified `storage.datadir.DataDir`; with it too, the report export
    routes are, refused once shutdown has begun (ADR 0045). Raises `StorageRefused` when
    the storage policy forbids running (T-401); a node problem, including a chain other than the
    one recorded in the DB (T-206), only means offline mode.
    """
    status = check(
        rpc.host,
        rpc.port,
        rpc.user,
        rpc.password,
        db=db,
        volume=volume,
        allow_unencrypted=allow_unencrypted,
    )
    if shutdown is None:
        shutdown = Shutdown()
    # Created after the node checks, which can take seconds, so the token's 60 s start just before
    # the bootstrap file is written and the browser opened.
    sessions = Sessions(bootstrap_token, ttl=ttl, on_claimed=on_claimed)
    import_service = None
    mempool = jobs.LastMempool()  # the chain jobs' last mempool pass, which the ledger checks (ADR 0041 §5)
    history_service = None
    graph_service = None
    tag_service = None
    event_service = None
    ledger_service = None
    price_reader = None
    price_refresh = None
    tracing_service = None
    settings_service = None
    planner = None
    report_service = None
    export_service = None
    if open_reader is not None:
        import_service = imports.service(
            db, open_reader, rpc.host, rpc.port, rpc.user, rpc.password, online=status.online
        )
        history_service = history.History(open_reader)
        graph_service = graph.Graph(db, open_reader, import_service.node())
        tag_service = tags.Tagging(db, open_reader, import_service)
        event_service = events.Events(db, open_reader)
        ledger_service = ledger.Ledger(open_reader, mempool.get)
        report_service = reports.Reports(ledger_service)
        if data_dir is not None:
            stopping = shutdown  # the coordinator: once a shutdown is requested, exports are refused
            export_service = exports.Exports(data_dir, lambda: stopping.requested)
        price_reader = price_cache.PriceReader(open_reader)
        tracing_service = tracing.Tracing(db, open_reader)
        settings_service = settings.Settings(db, open_reader)
        stopping_now = shutdown  # once a shutdown is requested, no refresh starts
        price_refresh = price_jobs.PriceRefresh(
            price_cache.PriceCache(db),
            settings_service.refresh_proxy,
            lambda: stopping_now.requested,
            settings.NotChosen,
        )
        planner = doxx.Planner(open_reader)
    app = create_app(
        port=port,
        sessions=sessions,
        status=lambda: status,
        on_quit=lambda: shutdown.request(QUIT_REASON),
        bundle=bundle,
        imports=import_service,
        history=history_service,
        graph=graph_service,
        tagging=tag_service,
        events=event_service,
        ledger=ledger_service,
        prices=price_reader,
        price_refresh=price_refresh,
        tracing=tracing_service,
        settings=settings_service,
        planner=planner,
        reports=report_service,
        exports=export_service,
    )
    starter: Callable[[], Any] | None = None
    if status.online:
        # The chain jobs scan what has been imported (services.imports.subjects), read afresh each sync.
        start = functools.partial(
            start_jobs,
            rpc.host,
            rpc.port,
            rpc.user,
            rpc.password,
            db=db,
            subjects=functools.partial(imports.subjects, db),
            discover=discovery.extend_windows,
            mempool=mempool,
        )
        starter = functools.partial(_start_and_connect, start, import_service, price_refresh)
    elif price_refresh is not None:
        # Offline: no chain jobs, but price refreshes still need the worker (§3).
        starter = functools.partial(_start_worker, price_refresh)
    return Runtime(app=app, sessions=sessions, shutdown=shutdown, status=status, start_chain_jobs=starter)


def _start_and_connect(
    start: Callable[[], jobs.ChainJobs],
    import_service: imports.Imports | None,
    price_refresh: price_jobs.PriceRefresh | None,
) -> jobs.ChainJobs:
    """Start the chain jobs, then let imports ask them for a sync (services.imports.Imports), and price
    refreshes run on the same worker, so jobs stay sequential (§3)."""
    chain_jobs = start()
    if import_service is not None:
        import_service.jobs_started(chain_jobs.request_sync)
    if price_refresh is not None:
        price_refresh.attach(chain_jobs.worker)  # typed: a renamed field fails the type check
    return chain_jobs


def _start_worker(price_refresh: price_jobs.PriceRefresh) -> jobs.WorkerJobs:
    """Offline: start the job worker alone, for price refreshes (§3)."""
    started = jobs.start_worker()
    price_refresh.attach(started.worker)
    return started
