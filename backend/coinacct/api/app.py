"""The FastAPI app (architecture §1, §4; THREAT_MODEL T-101 to T-110).

`create_app` wires the security layer around the routes. The launcher passes in what the app needs
as values and callbacks: the port, the bootstrap token, the node status, and what to do on claim
and on quit. The API itself opens no files and starts nothing.

Routes:
- `GET /` and `GET /assets/<file>`: the built frontend, handed in by the launcher, which reads it
  (`api/` opens no files). Without a build, `GET /` and `GET /app.js` serve the placeholder page.
  No authentication; no data.
- `POST /api/session`: bootstrap token → session token, once (§4).
- `GET /api/status` (bearer): the node status from start-up.
- `POST /api/quit` (bearer): start shutdown.
- Accounts and imports (bearer; PLAN §3, T-701, T-703), through `services.imports.Imports`:
  - `GET /api/accounts`: the entities, tax accounts and wallet clients.
  - `POST /api/entities`, `/api/tax-accounts`, `/api/clients`: add one.
  - `POST /api/imports/addresses/preview` and `/api/imports/descriptor/preview`: what an upload holds.
  - `POST /api/imports/addresses` and `/api/imports/descriptor`: import it (the UI sends this only
    after the user confirmed the preview of the same upload).

  A refusal is a 422 with the service's fixed message, which never repeats the upload (T-403,
  T-703); a busy DB is a 503; a descriptor while offline is a 409 (T-203). Upload size is bounded by
  the security layer's body limit, before any of this runs.
- Events (bearer; PLAN §2, §7, T-408, T-508), through `services.events.Events`: `GET /api/events`
  (every event with its choice of lots), `POST /api/events` (add), `/api/events/update`,
  `/api/events/remove` and `/api/events/identify` (when, from the app's clock). The 2025 opening
  allocation (ADR 0008 §6) is an event of its own kind, with the method the user states and its lots,
  each listed with its engine id (`<id>@<n>`) for a choice. An unknown event is 404, a refusal 422 with
  a fixed message, a busy DB 503.
- Coin tracing (bearer; ADR 0041 §1, §4, T-105, T-408), through `services.tracing.Tracing`:
  `GET /api/tracking-starts` (every self-custody account's), `POST /api/tracking-starts` (set or
  replace one) and `/api/tracking-starts/clear`; `GET /api/events/links?event_id=N` (an event's links
  to wallet outputs), `POST /api/events/links` (add one, the user's) and `/api/events/links/remove`. A
  txid is only ever in a body (T-105). An unknown event is 404; an unknown or not self-custody account,
  set or cleared, is a 422 refusal, as is any other, with a fixed message that never repeats the input
  (T-403); a busy DB 503. A SQLite error is never a 500: busy is 503, anything else a fixed 422.
- Ledger (bearer; PLAN §7, ADR 0021 §1, T-507, T-508), through `services.ledger.Ledger`:
  `GET /api/ledger`, the lot engine's run of every stored event: each disposal's lots, each gift's and each
  move's, the lots held, the late choices with the standing method's figures, what blocks a report (the
  ledger's own checks of coin-traced wallets' chain data included, ADR 0041), and which stored choices weren't
  used (automatic mode's, stale ones, to warn about, and wallet spends', whose coins identify the lots, unless
  the engine blocks the spend: then FIFO's, provisionally). A refusal is a 422 with a fixed message naming at
  most the event's id, a busy DB 503.
- Report exports (bearer; PLAN §8, M7, ADR 0045, T-702, T-108), through `services.exports`: `POST
  /api/exports/<report>` with `{"year": "YYYY"}` (or `{"as_of": "YYYY-MM-DD"}` for holdings) and
  `"format": "csv"` (any report) or `"json"` (the audit trail) writes the report under
  `<data>/exports/` under a name the app chooses, and replies 201 with that name; `POST
  /api/exports/<report>/download` with the same body replies with the file itself, as an attachment,
  for the browser to save once the user has confirmed where (architecture §6). A blocked report is a
  409 with the report's JSON reply (what blocks it, and the envelope); a write the app refuses (shutdown
  has begun, or the volume can't take it) a 503 with a fixed message.
- Reports (bearer; PLAN §8, M7, ADR 0011, ADR 0040, ADR 0044, T-507 to T-510), through
  `services.reports.Reports`, each from one ledger run: `GET /api/reports/8949?year=YYYY` (Form 8949's
  rows and box totals), `/api/reports/income?year=YYYY`, `/api/reports/summary?year=YYYY` (realized
  short- and long-term totals), `/api/reports/holdings?as_of=YYYY-MM-DD` (the lots held on that
  date, or `as_of=today` in the time zone tax dates are taken in, without a price, and each traced
  coin's lots with their share of the basis: `coins`) and `/api/reports/audit-trail?year=YYYY` (the
  year's events in the engine's
  order, each with its lot movements: allocations and fee carries, gifts, moved parts, a created lot,
  how its lots were chosen (FIFO by the account's standing order or by default), whether late, stale
  (with the dropped choice) or set aside by automatic mode, and its txid; and what the engine doesn't
  record yet). Each
  carries the stated positions, every late warning, a stopped late-choice replay, and each stale
  choice's warning with the method used instead (#323). Every one, blocked or not, carries the
  envelope (PLAN §8, T-503, T-507): `app_version`, the `ruleset`, the tax-affecting `settings` (the
  time zone, the confirmation threshold, and each account's kind, standing order, automatic mode and
  1099-DA flag), the `input_hash` and its `input_hash_format`, and the `unsupported` situations, all
  from the same ledger run as its figures. A blocked report is a 200 with `blocked` (as the ledger's
  `blocking`, plus `reorged` events), the stale warnings and the envelope. A year outside the rule
  sets, or a malformed date, is a 422 with a fixed message; the CSV export is still to come (T-702).
- Settings (bearer; PLAN §2, T-207, T-403, T-503), through `services.settings.Settings`:
  `GET /api/settings`, the time zone and the confirmation threshold, with their defaults where unset,
  and how a price refresh reaches the sources (`price_proxy`: null until the user chooses, then
  `{"mode": "direct"}` or `{"mode": "socks5", "host": …, "port": …}`), from one snapshot; a damaged
  stored `price_proxy` doesn't refuse the read: it is null, with `price_proxy_error` the fixed T-408
  message and its remedy (null otherwise), so the other settings and the way to choose again remain;
  `POST /api/settings/confirmations` `{"confirmations": N}`, set the threshold, a whole number from 1
  to 100 (T-207); `POST /api/settings/price-proxy` with `price_proxy`'s shape, set it: a SOCKS5 proxy
  only on a loopback address (ADR 0039, T-302). A refusal, or a damaged stored setting, is a 422 with a
  fixed message that never repeats the value (T-403, T-408); a busy DB 503.
- Prices (bearer; PLAN §6, ADR 0039), through `services.price_cache.PriceReader`, from the cache only
  (no download): `GET /api/prices?currency=USD|EUR|GBP`, every cached price in that currency by day,
  each with its method, source and the batch that wrote it; `GET /api/prices/status`, the last
  refresh (when, the reference rate's last day, its staleness as the refresh found it (`usd_stale`)
  and as of today's UTC date by the same rule (`usd_stale_today`, from the reader's clock), each
  source's SHA-256, how many review flags of each kind) and the reference rate's last day any refresh
  priced (`reference_through`;
  later days may be Bitstamp's fill, ADR 0039), and the latest refresh job this run (`refresh_job`:
  its id, state, a failure's fixed message and the batch it stored). A damaged price is a 422 with
  the backup remedy, a busy DB 503, any other
  DB failure (a full disk, an I/O error) a 422 with "see the log". `POST /api/prices/refresh`
  `{"proxy": …}`, through `services.price_jobs.PriceRefresh`, queues a refresh on the job worker (§3)
  and replies 202 with its job id. `proxy` is the choice the view shows, in `price_proxy`'s shape and
  checked as strictly as the setting's route (else a 422 "invalid request"); the refresh runs only if
  it is the stored choice, both now and when the job starts (T-302). Refused with a fixed message as a
  409 while the user hasn't chosen how to reach the sources, when `proxy` isn't the stored choice
  (another window changed it: a fixed message that never repeats either), or while a refresh is
  queued or running, and as a 503 before the job worker runs ("not ready") or
  once shutdown has begun; a damaged stored choice is the 422 T-408 refusal with its remedy, and a
  busy DB a 503 (ADR 0039: only when the user asks). `GET /api/jobs/{id}` (architecture §3: the SPA
  polls its job) reports one of the last `price_jobs.KEPT` price refresh jobs this run, from memory
  only, so a DB refusal never hides it: `{"id", "name": "prices", "state":
  queued|running|done|failed|cancelled, "error": a failure's fixed message or null, "batch": the
  stored batch or null}`; any other id (an older refresh, a chain job, which the tip poller runs with
  no progress to show, or none) is a 404 `{"error": "no such job"}`, which never repeats the id.
- History (bearer; PLAN §3), through `services.history.History`, from the chain cache only, as of the
  last finished sync (`as_of`; each address's `scanned_to` says how far its own history is scanned):
  - `GET /api/addresses[?tax_account_id=N]`: every address, with its owner, balance, UTXO count and
    activity.
  - `POST /api/addresses/events` `{"script": …}`: one address's receives and spends (404 if not in
    the DB; 422 for a script that isn't lowercase hex). A POST, so the script never appears in a URL
    (T-105).
  - `GET /api/utxos[?tax_account_id=N]`: the user's own unspent outputs, oldest first, each marked
    `complete` when its address's history is scanned to `as_of`.

  A busy DB is a 503, and an unusable one a 422 with a fixed message, as for the import routes.
- Sell planner (bearer; PLAN §5, ADR 0010, T-504, T-505, T-511), through `services.doxx.Planner`, from
  the user DB and the chain cache only: `GET /api/sell-planner`, the user's unspent outputs grouped by
  doxx set (the identity-knowing entities that can link them; empty: no known link), each link with
  its confidence, reason, transaction, source coin and whether it rests on the cluster heuristic; the
  receipts the graph suggests and no event records; recorded receipts the engine couldn't apply; the
  transactions the cache doesn't hold (`uncached`) or holds without an input's spent coin
  (`partial`): links through them may be missing; the cached transactions nobody flagged that look
  like a CoinJoin, which count as mixing (`detected_mixes`); the owned scripts not scanned through `as_of`
  (`incomplete`) and whether the whole plan is (`complete`); withdrawals that match no output, and
  those naming no transaction; the user's holding overrides (`overrides`) and the links their removals
  kept off (`suppressed`, T-511). Each coin's basis and holding period come from the holdings report's
  `coins`, which the sell planner view joins by outpoint. `POST /api/tags/doxx-override` stores the
  user's answer whether an identity-knowing owner can link one of their coins (`present`), withdrawing a
  holding one with the other answer;
  `POST /api/tags/doxx-override/withdraw` undoes one (ADR 0010: manual overrides persist; T-408: each
  is logged).
  `GET /api/block-times` lists the user's block time overrides that hold; `POST /api/block-times` sets
  one for a cached confirmed transaction (ADR 0046 §6: within two hours of its block time, in whole
  seconds), replacing a holding one; `POST /api/block-times/withdraw` withdraws one (T-408: each is logged).
  A refusal is a 422 with a fixed message, a busy DB 503.

FastAPI's docs, OpenAPI schema and default validation errors are off: the docs page loads
third-party assets (T-106), and the default error body echoes the request input.
"""

from __future__ import annotations

import functools
import logging
import re
from collections.abc import Callable, Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Final, Literal

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from coinacct.api.placeholder import APP_JS, INDEX_HTML
from coinacct.api.security import MAX_BODY_BYTES, SecurityMiddleware
from coinacct.api.session import ClaimError, Sessions
from coinacct.domain.chain import MAX_SATS
from coinacct.domain.keys import PrivateKeyError
from coinacct.services import doxx as doxx_service
from coinacct.services import events as event_service
from coinacct.services import exports as export_service
from coinacct.services import imports as import_service
from coinacct.services import ledger as ledger_service
from coinacct.services import price_cache, price_jobs
from coinacct.services import reports as report_service
from coinacct.services import settings as settings_service
from coinacct.services import tracing as tracing_service
from coinacct.services.graph import Graph, NotFound
from coinacct.services.history import History
from coinacct.services.imports import Busy, ImportRefused, Imports, OfflineError, Owner
from coinacct.services.startup import NodeStatus
from coinacct.services.tags import Tagging

log = logging.getLogger(__name__)

# The file types a Vite build emits; anything else in the bundle is not served.
BUNDLE_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".woff2": "font/woff2",
}

CLAIM_STATUS = {ClaimError.WRONG_TOKEN: 401, ClaimError.EXPIRED: 410, ClaimError.ALREADY_CLAIMED: 409}


class SessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bootstrap: str = Field(min_length=1, max_length=200)


class Unauthorized(Exception):
    pass


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewEntity(Strict):
    name: str = Field(min_length=1, max_length=200)
    kind: Literal["exchange", "employer", "merchant", "person", "unknown"]


class NewTaxAccount(Strict):
    name: str = Field(min_length=1, max_length=200)
    kind: Literal["self_custody", "custodial"]
    entity_id: int | None = None
    # ADR 0021 §1: whether the standing method selects the account's lots (the default), or the user does.
    # Only a custodial account's lots are chosen by hand: a self-custody wallet's lots follow the coins it
    # spends (ADR 0041 §2), so a free choice there could store figures the ADR doesn't allow.
    automatic: Annotated[bool, Field(strict=True)] = True
    # PLAN §2, ADR 0011: whether the exchange issues Form 1099-DA, which sets its sales' Form 8949 box.
    # Only a custodial account (a broker) issues one.
    issues_1099da: Annotated[bool, Field(strict=True)] = False

    @model_validator(mode="after")
    def _self_custody_is_automatic(self) -> NewTaxAccount:
        if self.kind == "self_custody" and not self.automatic:
            raise ValueError("a self-custody wallet's lots follow its coins (ADR 0041)")
        if self.kind == "self_custody" and self.issues_1099da:
            raise ValueError("only a custodial account issues a Form 1099-DA")
        return self


class NewClient(Strict):
    name: str = Field(min_length=1, max_length=200)
    kind: Literal["hardware", "mobile", "desktop", "web", "paper", "other"]


class Upload(Strict):
    # The security layer's body limit comes first (a 413 above it), so it is the real upload limit:
    # a longer list is imported in parts.
    text: str = Field(max_length=MAX_BODY_BYTES)


class DescriptorUpload(Upload):
    gap_limit: int = Field(default=import_service.DEFAULT_GAP_LIMIT, ge=1, le=import_service.MAX_GAP_LIMIT)


class Owned(Strict):
    entity_id: int
    tax_account_id: int | None
    label: str = Field(default="", max_length=200)
    start_height: int = Field(default=0, ge=0)
    client_ids: list[int] = Field(default_factory=list, max_length=50)

    def owner(self) -> Owner:
        return Owner(
            self.entity_id, self.tax_account_id, self.label, self.start_height, tuple(self.client_ids)
        )


class OwnedUpload(Upload, Owned):
    pass


class OwnedDescriptorUpload(DescriptorUpload, Owned):
    pass


def _known(known: Any) -> list[dict[str, Any]]:
    return [
        {
            "script": k.script_hex,
            "address": k.address,
            "entity_id": k.entity_id,
            "tax_account_id": k.tax_account_id,
        }
        for k in known
    ]


def create_app(  # noqa: PLR0913 - each is a value or callback the launcher hands in
    *,
    port: int,
    sessions: Sessions,
    status: Callable[[], NodeStatus],
    on_quit: Callable[[], None],
    bundle: Mapping[str, bytes] | None = None,
    imports: Imports | None = None,
    history: History | None = None,
    graph: Graph | None = None,
    tagging: Tagging | None = None,
    events: event_service.Events | None = None,
    ledger: ledger_service.Ledger | None = None,
    prices: price_cache.PriceReader | None = None,
    price_refresh: price_jobs.PriceRefresh | None = None,
    tracing: tracing_service.Tracing | None = None,
    settings: settings_service.Settings | None = None,
    planner: doxx_service.Planner | None = None,
    reports: report_service.Reports | None = None,
    exports: export_service.Exports | None = None,
) -> SecurityMiddleware:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def require_session(authorization: Annotated[str | None, Header()] = None) -> None:
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not sessions.is_session(token.strip()):
            raise Unauthorized

    authenticated = [Depends(require_session)]

    @app.exception_handler(Unauthorized)
    async def unauthorized(request: Request, exc: Unauthorized) -> Response:
        return JSONResponse(
            {"error": "not authenticated"}, status_code=401, headers={"WWW-Authenticate": "Bearer"}
        )

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError) -> Response:
        return JSONResponse({"error": "invalid request"}, status_code=422)

    # The services' refusals carry fixed messages that never repeat the input (T-403, T-703).
    @app.exception_handler(OfflineError)
    async def offline(request: Request, exc: OfflineError) -> Response:
        return JSONResponse({"error": str(exc)}, status_code=409)

    @app.exception_handler(ImportRefused)
    @app.exception_handler(PrivateKeyError)
    async def refused(request: Request, exc: Exception) -> Response:
        return JSONResponse({"error": str(exc)}, status_code=422)

    @app.exception_handler(Busy)
    async def busy(request: Request, exc: Busy) -> Response:
        return JSONResponse({"error": str(exc)}, status_code=503)

    @app.exception_handler(export_service.ExportError)
    async def unwritten(request: Request, exc: Exception) -> Response:
        return JSONResponse({"error": str(exc)}, status_code=503)  # storage's fixed messages (T-403)

    @app.exception_handler(export_service.ExportBlocked)
    async def blocked(request: Request, exc: export_service.ExportBlocked) -> Response:
        return JSONResponse(_report_json(exc.report), status_code=409)

    @app.exception_handler(NotFound)
    async def not_found(request: Request, exc: NotFound) -> Response:
        return JSONResponse({"error": "not found"}, status_code=404)

    if bundle is not None:
        index_html = bundle["index.html"]

        @app.get("/")
        def index() -> Response:
            return Response(index_html, media_type="text/html; charset=utf-8")

        @app.get("/assets/{name}")
        def asset(name: str) -> Response:
            body = bundle.get(f"assets/{name}")
            media_type = BUNDLE_TYPES.get(name[name.rfind(".") :] if "." in name else "")
            if body is None or media_type is None:
                return JSONResponse({"error": "not found"}, status_code=404)
            return Response(body, media_type=media_type)

    else:

        @app.get("/")
        def placeholder() -> Response:
            return Response(INDEX_HTML, media_type="text/html; charset=utf-8")

        @app.get("/app.js")
        def script() -> Response:
            return Response(APP_JS, media_type="text/javascript; charset=utf-8")

    @app.post("/api/session")
    def claim(body: SessionRequest) -> Response:
        result = sessions.claim(body.bootstrap)
        if isinstance(result, ClaimError):
            return JSONResponse({"error": result.value}, status_code=CLAIM_STATUS[result])
        return JSONResponse({"session": result})

    @app.get("/api/status", dependencies=authenticated)
    def node_status() -> dict[str, Any]:
        current = status()
        return {"online": current.online, "chain": current.chain, "reasons": list(current.reasons)}

    @app.post("/api/quit", status_code=202, dependencies=authenticated)
    def quit_app() -> dict[str, str]:
        log.info("quit requested from the UI")
        on_quit()
        return {"result": "shutting down"}

    # Each route group only when its service was handed in, in this order (the co-spend routes need two).
    groups: list[tuple[Any, Callable[[FastAPI, Any, list[Any]], None]]] = [
        (imports, _import_routes),
        (history, _history_routes),
        (graph, _graph_routes),
        (tagging, _tag_routes),
    ]
    later: list[tuple[Any, Callable[[FastAPI, Any, list[Any]], None]]] = [
        (events, _event_routes),
        (ledger, _ledger_routes),
        (prices, functools.partial(_price_routes, refresher=price_refresh)),
        (reports, _report_routes),
        (tracing, _tracing_routes),
        (settings, _settings_routes),
        (planner, _planner_routes),
    ]
    for service, routes in groups:
        if service is not None:
            routes(app, service, authenticated)
    if graph is not None and tagging is not None:
        _cospend_routes(app, graph, tagging, authenticated)
    for service, routes in later:
        if service is not None:
            routes(app, service, authenticated)
    if reports is not None and exports is not None:
        _export_routes(app, reports, exports, authenticated)
    return SecurityMiddleware(app, port=port)


class ScriptQuery(Strict):
    script: str = Field(pattern=r"^(?:[0-9a-f]{2}){1,10000}$")  # a script, as lowercase hex


def _tip(tip: Any) -> dict[str, Any] | None:
    return None if tip is None else {"blockhash": tip.blockhash, "height": tip.height}


def _history_routes(app: FastAPI, history: History, authenticated: list[Any]) -> None:
    @app.get("/api/addresses", dependencies=authenticated)
    def addresses(tax_account_id: Annotated[int | None, Query()] = None) -> dict[str, Any]:
        found = history.addresses(tax_account_id)
        return {
            "as_of": _tip(found.as_of),
            "catching_up": found.catching_up,
            "addresses": [
                {
                    "script": a.script_hex,
                    "address": a.address,
                    "entity_id": a.entity_id,
                    "tax_account_id": a.tax_account_id,
                    "label": a.label,
                    "balance": a.balance,
                    "utxos": a.utxos,
                    "received": a.received,
                    "transactions": a.transactions,
                    "last_height": a.last_height,
                    "scanned_to": a.scanned_to,
                }
                for a in found.addresses
            ],
        }

    # POST, with the script in the body: a script in the URL could be kept by the browser, outside the
    # volume (T-105: sensitive queries use request bodies).
    @app.post("/api/addresses/events", dependencies=authenticated)
    def events(body: ScriptQuery) -> Response:
        found = history.events(body.script)
        if found is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse(
            {
                "events": [
                    {
                        "kind": e.kind,
                        "txid": e.txid,
                        "n": e.n,
                        "sats": e.sats,
                        "height": e.height,
                        "blockhash": e.blockhash,
                        "prevout": None
                        if e.prevout is None
                        else {"txid": e.prevout.txid, "vout": e.prevout.vout},
                    }
                    for e in found
                ]
            }
        )

    @app.get("/api/utxos", dependencies=authenticated)
    def utxos(tax_account_id: Annotated[int | None, Query()] = None) -> dict[str, Any]:
        return {
            "utxos": [
                {
                    "txid": u.txid,
                    "vout": u.vout,
                    "sats": u.sats,
                    "script": u.script_hex,
                    "address": u.address,
                    "height": u.height,
                    "complete": u.complete,
                }
                for u in history.utxos(tax_account_id)
            ]
        }


def _import_routes(app: FastAPI, imports: Imports, authenticated: list[Any]) -> None:
    @app.get("/api/accounts", dependencies=authenticated)
    def overview() -> dict[str, Any]:
        o = imports.overview()
        return {
            "online": imports.online,
            "entities": [
                {"id": e.id, "name": e.name, "kind": e.kind, "knows_identity": e.knows_identity}
                for e in o.entities
            ],
            "tax_accounts": [
                {
                    "id": a.id,
                    "name": a.name,
                    "kind": a.kind,
                    "entity_id": a.entity_id,
                    "standing_method": a.standing_method,
                    "automatic": a.automatic,
                    "issues_1099da": a.issues_1099da,
                }
                for a in o.tax_accounts
            ],
            "clients": [{"id": c.id, "name": c.name, "kind": c.kind} for c in o.clients],
        }

    @app.post("/api/entities", status_code=201, dependencies=authenticated)
    def add_entity(body: NewEntity) -> dict[str, int]:
        return {"id": imports.add_entity(body.name, body.kind)}

    @app.post("/api/tax-accounts", status_code=201, dependencies=authenticated)
    def add_tax_account(body: NewTaxAccount) -> dict[str, int]:
        return {
            "id": imports.add_tax_account(
                body.name,
                body.kind,
                entity_id=body.entity_id,
                automatic=body.automatic,
                issues_1099da=body.issues_1099da,
            )
        }

    @app.post("/api/clients", status_code=201, dependencies=authenticated)
    def add_client(body: NewClient) -> dict[str, int]:
        return {"id": imports.add_client(body.name, body.kind)}

    @app.post("/api/imports/addresses/preview", dependencies=authenticated)
    def preview_addresses(body: Upload) -> dict[str, Any]:
        p = imports.preview_addresses(body.text)
        return {
            "new": [{"script": s, "address": a} for s, a in p.new],
            "known": _known(p.known),
            "repeated": p.repeated,
            "invalid_lines": list(p.invalid_lines),
        }

    @app.post("/api/imports/addresses", dependencies=authenticated)
    def import_addresses(body: OwnedUpload) -> dict[str, Any]:
        result = imports.import_addresses(body.text, body.owner())
        return {"added": list(result.added), "conflicts": list(result.conflicts)}

    @app.post("/api/imports/descriptor/preview", dependencies=authenticated)
    def preview_descriptor(body: DescriptorUpload) -> dict[str, Any]:
        p = imports.preview_descriptor(body.text, body.gap_limit)
        return {
            "descriptor": p.info.text,
            "ranged": p.info.is_range,
            "gap_limit": p.gap_limit,
            "derived": [{"index": i, "script": s, "address": a} for i, s, a in p.derived],
            "already_imported": p.already_imported,
            "known": _known(p.known),
        }

    @app.post("/api/imports/descriptor", status_code=201, dependencies=authenticated)
    def import_descriptor(body: OwnedDescriptorUpload) -> dict[str, int]:
        return {"id": imports.import_descriptor(body.text, body.owner(), body.gap_limit)}


HASH = r"^[0-9a-f]{64}$"


class TxQuery(Strict):
    txid: str = Field(pattern=HASH)
    blockhash: str | None = Field(default=None, pattern=HASH)  # None: unconfirmed, or let the node find it


class SpenderQuery(TxQuery):
    n: int = Field(ge=0, le=100_000)


def _owner(o: Any) -> dict[str, Any] | None:
    return (
        None
        if o is None
        else {
            "entity_id": o.entity_id,
            "tax_account_id": o.tax_account_id,
            "label": o.label,
            "client_ids": list(o.client_ids),
        }
    )


def _cospend_json(c: Any) -> dict[str, Any] | None:
    """Co-spend suggestions: only suggestions, which the user accepts or ignores (T-504)."""
    if c is None:
        return None
    return {  # the candidates once per transaction, so the reply stays linear in its size (T-205)
        "withheld": c.withheld,
        "candidates": [
            {"entity_id": k.entity_id, "tax_account_ids": list(k.tax_account_ids)} for k in c.candidates
        ],
        "suggestions": [
            {
                "script": s.script_hex,
                "address": s.address,
                # rejected owners, left out of its choices, each with the id that undoes it (ADR 0047)
                "rejected": [{"entity_id": r.entity_id, "rejection_id": r.rejection_id} for r in s.rejected],
                "all_rejected": s.all_rejected,
            }
            for s in c.suggestions
        ],
    }


# POST, with txids in the body: which transactions the user expands would otherwise sit in URLs the
# browser may keep, outside the volume (T-105).
def _graph_routes(app: FastAPI, graph: Graph, authenticated: list[Any]) -> None:
    @app.post("/api/graph/tx", dependencies=authenticated)
    def tx(body: TxQuery) -> dict[str, Any]:
        found = graph.tx(body.txid, body.blockhash)
        return {
            "txid": found.txid,
            "blockhash": found.blockhash,
            "confirmations": found.confirmations,
            "block_time": found.block_time,
            "mixing": found.mixing,
            "mixing_detected": found.mixing_detected,
            "cospend": _cospend_json(found.cospend),
            "inputs": [
                {
                    "prevout": None
                    if i.prevout is None
                    else {"txid": i.prevout.txid, "vout": i.prevout.vout},
                    "sats": i.sats,
                    "script": i.script_hex,
                    "address": i.address,
                    "owner": _owner(i.owner),
                }
                for i in found.inputs
            ],
            "outputs": [
                {
                    "n": o.n,
                    "sats": o.sats,
                    "script": o.script_hex,
                    "address": o.address,
                    "unspendable": o.unspendable,
                    "owner": _owner(o.owner),
                }
                for o in found.outputs
            ],
        }

    @app.post("/api/graph/spender", dependencies=authenticated)
    def spender(body: SpenderQuery) -> dict[str, Any]:
        found = graph.spender(body.txid, body.blockhash, body.n)
        return {
            "state": found.state,
            "spending_txid": found.spending_txid,
            "blockhash": found.blockhash,
            "as_of": _tip(found.as_of),
        }


RowId = Annotated[
    int, Field(strict=True, ge=1, le=2**63 - 1)
]  # SQLite's integer range: no OverflowError, no 500


class AddressTag(Strict):
    script: str = Field(pattern=r"^(?:[0-9a-f]{2}){1,10000}$")
    address: str | None = Field(default=None, min_length=1, max_length=90)
    entity_id: RowId
    tax_account_id: RowId | None = None
    label: str = Field(default="", max_length=200)
    client_ids: list[RowId] = Field(default_factory=list, max_length=100)


class CoSpendAccept(TxQuery):
    script: str = Field(pattern=r"^(?:[0-9a-f]{2}){1,10000}$")
    entity_id: RowId
    tax_account_id: RowId | None = None  # the user's own address only
    label: str = Field(default="", max_length=200)


class CoSpendReject(TxQuery):
    script: str = Field(pattern=r"^(?:[0-9a-f]{2}){1,10000}$")
    entity_id: RowId  # an owner, never an account (ADR 0047)


class RejectionRef(Strict):
    id: RowId


class DoxxOverride(Strict):
    txid: str = Field(pattern=HASH)
    vout: int = Field(strict=True, ge=0, le=0xFFFFFFFF)
    entity_id: RowId  # an identity-knowing owner (ADR 0010)
    present: bool = Field(strict=True)  # True: it can link the coin; False: it can't


class RejectionsPage(Strict):
    after: int = Field(default=0, strict=True, ge=0, le=2**63 - 1)  # the last id of the page before


class MixingFlag(Strict):
    txid: str = Field(pattern=HASH)
    mixing: bool


class Subject(Strict):
    kind: Literal["address_tag", "tx_flag"]  # a 32-byte script and a txid look alike
    subject: str = Field(pattern=r"^(?:[0-9a-f]{2}){1,10000}$")  # a script or a txid


USD = Annotated[str, Field(pattern=r"^-?[0-9]{1,15}(\.[0-9]{1,2})?$")]  # exact cents, as text


_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)  # ASCII digits only
_ISO_MOMENT = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:\d{2})", re.ASCII
)


def _iso_date(value: object) -> object:
    """A date is ISO 8601 text: pydantic would read a number, or a number as text, as a Unix time."""
    if not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
        raise ValueError("an ISO 8601 date")
    return value


def _iso_moment(value: object) -> object:
    """A moment is ISO 8601 text with its zone, never a Unix time in any form."""
    if not isinstance(value, str) or not _ISO_MOMENT.fullmatch(value):
        raise ValueError("an ISO 8601 moment")
    return value


class OpeningLotBody(Strict):
    """A lot of a 2025 opening allocation: its sats, basis and date; an inheritance's `always_long`; a
    gift's `received` date, and its `loss_basis` where the FMV at the gift was below the donor's basis."""

    sats: int = Field(strict=True, ge=1, le=MAX_SATS)
    basis: USD
    acquired: Annotated[date, BeforeValidator(_iso_date)]
    always_long: bool = Field(default=False, strict=True)
    received: Annotated[date, BeforeValidator(_iso_date)] | None = None
    loss_basis: USD | None = None

    def part(self) -> event_service.OpeningPart:
        loss = None if self.loss_basis is None else Decimal(self.loss_basis)
        basis = Decimal(self.basis)
        return event_service.OpeningPart(
            self.sats, basis, self.acquired, self.always_long, self.received, loss
        )


class EventBody(Strict):
    kind: Literal[
        "buy",
        "p2p_buy",
        "income",
        "gift_in",
        "inherit",
        "self_transfer",
        "deposit",
        "withdrawal",
        "sell",
        "spend",
        "gift_out",
        "opening_allocation_2025",
    ]
    account: RowId
    to: RowId | None = None
    at: Annotated[AwareDatetime, BeforeValidator(_iso_moment)]
    sats: int = Field(strict=True, ge=1, le=MAX_SATS)
    usd: USD | None = None
    fee_sats: int = Field(default=0, strict=True, ge=0, le=MAX_SATS)
    valuation_source: str | None = Field(default=None, min_length=1, max_length=200)
    txid: str | None = Field(default=None, pattern=HASH)
    fmv: USD | None = None
    donor_acquired: Annotated[date, BeforeValidator(_iso_date)] | None = None
    donor_always_long: bool = Field(default=False, strict=True)
    missing_basis: USD | None = None
    missing_acquired: Annotated[date, BeforeValidator(_iso_date)] | None = None
    note: str | None = Field(default=None, min_length=1, max_length=2000)
    # the 2025 opening allocation's (ADR 0008 §6): the method the user states, and its lots
    method: str | None = Field(default=None, min_length=1, max_length=500)
    lots: list[OpeningLotBody] = Field(default_factory=list, max_length=1000)

    def event(self) -> event_service.Event:
        def money(v: str | None) -> Decimal | None:
            return None if v is None else Decimal(v)

        return event_service.Event(
            self.kind,
            self.account,
            self.at,
            self.sats,
            money(self.usd),
            self.to,
            self.fee_sats,
            self.valuation_source,
            self.txid,
            money(self.fmv),
            self.donor_acquired,
            self.donor_always_long,
            money(self.missing_basis),
            self.missing_acquired,
            self.note,
            self.method,
            tuple(p.part() for p in self.lots),
        )


class EventEdit(Strict):
    id: RowId
    event: EventBody


class EventRef(Strict):
    id: RowId


class ChoiceBody(Strict):
    lot: str = Field(pattern=r"^[0-9A-Za-z_.:@#-]{1,400}$")  # the engine's lot ids
    sats: int = Field(strict=True, ge=1, le=MAX_SATS)


class Identification(Strict):
    """A choice of lots made now: the app records when (ADR 0008 §3), so the body doesn't say."""

    id: RowId
    choices: list[ChoiceBody] = Field(max_length=1000)


def _event_json(
    stored: event_service.Stored, choice: tuple[tuple[event_service.Choice, ...], datetime | None]
) -> dict[str, Any]:
    e = stored.event
    choices, chosen_at = choice
    return {
        "id": stored.id,
        "kind": e.kind,
        "account": e.account,
        "to": e.to,
        "at": e.at.isoformat(),
        "sats": e.sats,
        "usd": None if e.usd is None else str(e.usd),
        "fee_sats": e.fee_sats,
        "valuation_source": e.valuation_source,
        "txid": e.txid,
        "fmv": None if e.fmv is None else str(e.fmv),
        "donor_acquired": None if e.donor_acquired is None else e.donor_acquired.isoformat(),
        "donor_always_long": e.donor_always_long,
        "missing_basis": None if e.missing_basis is None else str(e.missing_basis),
        "missing_acquired": None if e.missing_acquired is None else e.missing_acquired.isoformat(),
        "note": e.note,
        "method": e.method,  # an opening allocation's stated method: user text, shown as text (T-403)
        "lots": [
            {
                "lot": f"{stored.id}@{n}",  # its engine id, for a choice
                "sats": p.sats,
                "basis": str(p.basis),
                "acquired": p.acquired.isoformat(),
                "always_long": p.always_long,
                "received": None if p.received is None else p.received.isoformat(),
                "loss_basis": None if p.loss_basis is None else str(p.loss_basis),
            }
            for n, p in enumerate(e.lots, start=1)
        ],
        "choices": [{"lot": c.lot, "sats": c.sats} for c in choices],
        "identified_at": None if chosen_at is None else chosen_at.isoformat(),
    }


def _event_routes(app: FastAPI, service: event_service.Events, authenticated: list[Any]) -> None:
    @app.get("/api/events", dependencies=authenticated)
    def list_events() -> dict[str, Any]:
        return {"events": [_event_json(s, c) for s, c in service.list()]}

    @app.post("/api/events", status_code=201, dependencies=authenticated)
    def add_event(body: EventBody) -> dict[str, int]:
        return {"id": service.add(body.event())}

    @app.post("/api/events/update", dependencies=authenticated)
    def update_event(body: EventEdit) -> dict[str, int]:
        service.update(body.id, body.event.event())
        return {"id": body.id}

    @app.post("/api/events/remove", dependencies=authenticated)
    def remove_event(body: EventRef) -> dict[str, int]:
        service.remove(body.id)
        return {"id": body.id}

    @app.post("/api/events/identify", dependencies=authenticated)
    def identify(body: Identification) -> dict[str, int]:
        choices = tuple(event_service.Choice(c.lot, c.sats) for c in body.choices)
        service.identify(body.id, choices)
        return {"id": body.id}


class TrackingStartBody(Strict):
    account: RowId
    start: Annotated[AwareDatetime, BeforeValidator(_iso_moment)]


class AccountRef(Strict):
    account: RowId


class LinkRef(Strict):
    id: RowId
    txid: str = Field(pattern=HASH)
    vout: int = Field(strict=True, ge=0, le=tracing_service.MAX_VOUT)


class LinkBody(LinkRef):
    sats: int = Field(strict=True, ge=1, le=MAX_SATS)


class BlockTimeBody(Strict):
    txid: str = Field(pattern=HASH)
    at: Annotated[AwareDatetime, BeforeValidator(_iso_moment)]


class OverrideRef(Strict):
    id: RowId


def _tracing_routes(app: FastAPI, service: tracing_service.Tracing, authenticated: list[Any]) -> None:
    @app.get("/api/tracking-starts", dependencies=authenticated)
    def tracking_starts() -> dict[str, Any]:
        return {
            "tracking_starts": [
                {"account": a, "start": s.start.isoformat(), "entered_at": s.entered_at.isoformat()}
                for a, s in service.tracking_starts().items()
            ]
        }

    @app.post("/api/tracking-starts", dependencies=authenticated)
    def set_tracking_start(body: TrackingStartBody) -> dict[str, int]:
        service.set_tracking_start(body.account, body.start)
        return {"account": body.account}

    @app.post("/api/tracking-starts/clear", dependencies=authenticated)
    def clear_tracking_start(body: AccountRef) -> dict[str, int]:
        service.clear_tracking_start(body.account)
        return {"account": body.account}

    # The event id is opaque, so a query parameter; a txid is only in a body or a response (T-105).
    @app.get("/api/events/links", dependencies=authenticated)
    def links(event_id: Annotated[int, Query(ge=1, le=2**63 - 1)]) -> dict[str, Any]:
        return {
            "id": event_id,
            "links": [
                {
                    "txid": h.link.txid,
                    "vout": h.link.vout,
                    "sats": h.link.sats,
                    "source": h.link.source,
                    "linked_at": h.linked_at.isoformat(),
                }
                for h in service.links(event_id)
            ],
        }

    @app.post("/api/events/links", status_code=201, dependencies=authenticated)
    def add_link(body: LinkBody) -> dict[str, int]:
        service.add_link(body.id, body.txid, body.vout, body.sats)
        return {"id": body.id}

    @app.post("/api/events/links/remove", dependencies=authenticated)
    def remove_link(body: LinkRef) -> dict[str, int]:
        service.remove_link(body.id, body.txid, body.vout)
        return {"id": body.id}

    @app.get("/api/block-times", dependencies=authenticated)
    def block_times() -> dict[str, Any]:
        return {
            "block_times": [
                {
                    "id": o.id,
                    "txid": o.txid,
                    "blockhash": o.blockhash,
                    "at": o.at.isoformat(),
                    "made_at": o.made_at,
                }
                for o in service.block_times()
            ]
        }

    @app.post("/api/block-times", status_code=201, dependencies=authenticated)
    def set_block_time(body: BlockTimeBody) -> dict[str, int]:
        return {"id": service.set_block_time(body.txid, body.at)}

    @app.post("/api/block-times/withdraw", dependencies=authenticated)
    def withdraw_block_time(body: OverrideRef) -> dict[str, int]:
        service.withdraw_block_time(body.id)
        return {"id": body.id}


class ConfirmationsBody(Strict):
    # strict: never a string, a float or a bool; the range is the storage layer's rule (T-207)
    confirmations: Annotated[int, Field(strict=True)]


class PriceProxyBody(Strict):
    """How a price refresh reaches the sources: direct, or a SOCKS5 proxy on loopback (ADR 0039)."""

    mode: Literal["direct", "socks5"]
    host: str | None = Field(default=None, min_length=1, max_length=45)
    port: Annotated[int, Field(strict=True)] | None = None

    @model_validator(mode="after")
    def _shape(self) -> PriceProxyBody:
        given = (self.host is not None, self.port is not None)
        if given != ((False, False) if self.mode == "direct" else (True, True)):
            raise ValueError("direct has no host or port; a SOCKS5 proxy needs both")
        return self

    def choice(self) -> settings_service.PriceProxy:
        if self.mode == "direct":
            return settings_service.DIRECT
        return settings_service.PriceProxy("socks5", self.host, self.port)


class RefreshBody(Strict):
    """A refresh names the proxy choice the view shows; it runs only on that route (T-302)."""

    proxy: PriceProxyBody

    def route(self) -> price_jobs.Route:
        if self.proxy.mode == "direct":
            return None
        host, port = self.proxy.host, self.proxy.port
        if host is None or port is None:  # pragma: no cover - the model's rule: a SOCKS5 proxy has both
            raise ValueError("a SOCKS5 proxy needs a host and a port")
        return (host, port)


def _proxy_json(proxy: settings_service.PriceProxy | None) -> dict[str, Any] | None:
    if proxy is None:
        return None
    if proxy.mode == "direct":
        return {"mode": "direct"}
    return {"mode": "socks5", "host": proxy.host, "port": proxy.port}


def _settings_routes(app: FastAPI, service: settings_service.Settings, authenticated: list[Any]) -> None:
    @app.get("/api/settings", dependencies=authenticated)
    def read_settings() -> dict[str, Any]:
        values = service.values()
        return {
            "time_zone": values.time_zone,
            "confirmations": values.confirmations,
            "price_proxy": _proxy_json(values.price_proxy),
            "price_proxy_error": values.price_proxy_error,
        }

    @app.post("/api/settings/price-proxy", dependencies=authenticated)
    def set_price_proxy(body: PriceProxyBody) -> dict[str, Any]:
        choice = body.choice()
        service.set_price_proxy(choice)
        return {"price_proxy": _proxy_json(choice)}

    @app.post("/api/settings/confirmations", dependencies=authenticated)
    def set_confirmations(body: ConfirmationsBody) -> dict[str, int]:
        service.set_confirmations(body.confirmations)
        return {"confirmations": body.confirmations}


def _usd(amount: Decimal) -> str:
    return format(amount, "f")  # never an exponent


def _part(part: Any) -> dict[str, Any]:
    """A disposal's lot, a gift given's or a move's, as the ledger and the late warnings show them."""
    out: dict[str, Any] = {"lot": part.lot, "sats": part.sats, "basis": _usd(part.basis)}
    out["acquired"] = part.acquired.isoformat()
    if isinstance(part, ledger_service.Allocation):
        out |= {
            "event": int(part.disposal),
            "proceeds": _usd(part.proceeds),
            "disposed": part.disposed.isoformat(),
            "long_term": part.long_term,
            "rule": part.rule,
            "lot_basis": _maybe_usd(part.lot_basis),
            "lot_loss_basis": _maybe_usd(part.lot_loss_basis),
            "inherited": part.inherited,  # Form 8949's (b) reads INHERITED
            "bought": part.bought,  # a buy in the disposal's own account: covered from 2025 (ADR 0011)
            "carried_fee": part.carried_fee,
            "carried_from": list(part.carried_from),
        }
    elif isinstance(part, ledger_service.GiftGiven):
        out |= {
            "event": int(part.disposal),
            "unknown_basis": part.unknown_basis,
            "always_long": part.always_long,
        }
    elif isinstance(part, ledger_service.Moved):
        out |= {
            "event": int(part.transfer),
            "into": part.into,
            "to": int(part.to),
            "carried_fee": part.carried_fee,
            "carried_from": list(part.carried_from),
        }
    else:  # pragma: no cover - the engine has no other kind of part
        raise TypeError("an unknown kind of lot part")
    return out


def _untraced(item: Any) -> dict[str, Any]:
    """A coin-tracing block (ADR 0041, ADR 0046): the ledger's own checks', or the engine's."""
    if isinstance(item, ledger_service.Unchecked):  # the ledger's own checks of the chain data (ADR 0041)
        found: dict[str, object] = {"kind": "untraced", "event": item.event, "reason": item.reason}
        # the other stored event a chain-order block (ADR 0046 §1) or an over-filling `bad_link` (#534) names
        if item.other is not None:
            found["other"] = item.other
        if item.other_txid is not None:  # or a date block the received transaction that pushed it
            found["other_txid"] = item.other_txid
        return found
    if isinstance(item, ledger_service.UncheckedCoin):  # a transaction from outside paying a traced wallet
        coin: dict[str, object] = {"kind": "untraced", "account": item.account, "txid": item.txid}
        coin["reason"] = item.reason
        if item.other is not None:
            coin["other"] = item.other
        if item.other_txid is not None:
            coin["other_txid"] = item.other_txid
        if item.spends:  # it spends the wallet's coins, and no stored event records it
            coin["spends"] = True
        return coin
    # the engine's: the event's id (a wallet transaction's is its leaving event's, `Run.blocking`), a
    # received coin's outpoint, or a wallet's without a tracking start, and the fixed reason only, never
    # the engine's detail, free text the API doesn't promise (T-403)
    if item.event.startswith(ledger_service.UNNAMED):  # a wallet transaction no stored event names
        return {
            "kind": "untraced",
            "transaction": item.event.removeprefix(ledger_service.UNNAMED),
            "reason": item.reason,
        }
    if item.event.startswith(ledger_service.RECEIVED):
        return {
            "kind": "untraced",
            "outpoint": item.event.removeprefix(ledger_service.RECEIVED),
            "reason": item.reason,
        }
    named = "account" if item.reason == "no_tracking_start" else "event"
    found = {"kind": "untraced", named: int(item.event), "reason": item.reason}
    if item.outputs:  # an allocation's identical outputs, by outpoint (stored chain data, not free text)
        found["outputs"] = list(item.outputs)
    return found


def _blocking(item: Any) -> dict[str, Any]:  # noqa: PLR0911 - one return per kind of item
    if isinstance(item, ledger_service.MissingLots):
        return {
            "kind": "missing_lots",
            "event": int(item.disposal),
            "sats": item.sats,
            "proceeds": _usd(item.proceeds),
        }
    if isinstance(item, ledger_service.UnknownBasis):
        return {"kind": "unknown_basis", "lot": item.lot}
    if isinstance(item, ledger_service.UncheckedWallet):  # its unconfirmed txs, or a script's scan, pending
        return {"kind": "untraced", "account": item.account, "reason": item.reason}
    if isinstance(item, ledger_service.Untraced | ledger_service.Unchecked | ledger_service.UncheckedCoin):
        return _untraced(item)
    if isinstance(item, report_service.Reorged):  # a report's only, from the review queue (T-506)
        return {"kind": "reorged", "event": item.event}
    if isinstance(item, report_service.ReorgedTx):  # one no stored event names: its txid (T-506)
        return {"kind": "reorged", "txid": item.txid}
    if isinstance(item, ledger_service.OpeningMismatch):  # more sats allocated than the account held
        return {
            "kind": "opening_mismatch",
            "event": int(item.event),
            "held": item.held,  # in a coin-traced wallet: the sats it could replace, the linked ones aside
            "allocated": item.allocated,
            "linked": item.linked,  # a coin-traced wallet's sats on linked coins, which it can't replace
        }
    if isinstance(item, ledger_service.OpeningBasisAdded):  # more basis allocated than replaced
        return {
            "kind": "opening_basis_added",
            "allocated": _usd(item.allocated),
            "replaced": _usd(item.replaced),
            "allocated_loss_side": _usd(item.allocated_loss_side),
            "replaced_loss_side": _usd(item.replaced_loss_side),
        }
    raise TypeError("an unknown kind of blocking item")  # pragma: no cover - the engine makes no other


def _maybe_usd(amount: Decimal | None) -> str | None:
    return None if amount is None else _usd(amount)


def _lot(lot: Any) -> dict[str, Any]:
    return {
        "lot": lot.id,
        "account": int(lot.account),
        "acquired": lot.acquired.isoformat(),
        "sats": lot.sats,
        "basis": _usd(lot.basis),
        "loss_basis": _maybe_usd(lot.loss_basis),
        "loss_from": None if lot.loss_from is None else lot.loss_from.isoformat(),
        "always_long": lot.always_long,
        "unknown_basis": lot.unknown_basis,
    }


def _late(late: Any) -> dict[str, Any]:
    return {
        "event": int(late.disposal),
        "identified_at": late.identified_at.isoformat(),
        "replayed": late.replayed,
        "standing": [_part(p) for p in late.standing],
    }


def _ledger_json(run: ledger_service.Run) -> dict[str, Any]:
    r = run.result
    return {
        "automatic": list(run.automatic),
        "stale": list(run.stale),
        # wallet spends whose stored choice wasn't used: the coins decide, unless the engine blocked the
        # transaction (then it is in `blocking` too, and figured by FIFO provisionally); one the ledger's
        # `unconfirmed` check, or `other_method` on a self-transfer into an untraced wallet, blocks is in
        # `blocking` too, its lots still the coins' unless the engine blocks it as well (`Run.traced`)
        "traced": list(run.traced),
        "allocations": [_part(a) for a in r.allocations],
        "gifts": [_part(g) for g in r.gifts],
        "moves": [_part(m) for m in r.moves],
        "holdings": [_lot(lot) for lot in r.holdings],
        "created": [_lot(lot) for lot in r.created],  # lots made for a withdrawal's unrecorded sats
        "late": [_late(late) for late in r.late],
        "blocking": [_blocking(b) for b in run.blocking],
        # the stored event the replay stopped at (a wallet transaction's is its leaving event's, ADR 0040)
        "replay_stopped": _stopped(run.replay_stopped),
    }


def _ledger_routes(app: FastAPI, ledger: ledger_service.Ledger, authenticated: list[Any]) -> None:
    @app.get("/api/ledger", dependencies=authenticated)
    def run_ledger() -> dict[str, Any]:
        return _ledger_json(ledger.run())


_YEAR = re.compile(r"[0-9]{4}", re.ASCII)
_AS_OF_REFUSED = "as_of is a date, YYYY-MM-DD"


def _year(text: str) -> int:
    """A tax year from the query, as four ASCII digits; the service checks its range."""
    if not _YEAR.fullmatch(text):
        raise ImportRefused(report_service.YEAR_REFUSED)
    return int(text)


def _as_of(text: str) -> date:
    if not _ISO_DATE.fullmatch(text):
        raise ImportRefused(_AS_OF_REFUSED)
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ImportRefused(_AS_OF_REFUSED) from None


def _term(t: Any) -> dict[str, Any]:
    return {"rows": t.rows, "proceeds": _usd(t.proceeds), "basis": _usd(t.basis), "gain": _usd(t.gain)}


def _report_body(report: Any) -> dict[str, Any]:
    """A built report's own fields; the free text in it is only ids, dates and amounts (T-403)."""
    if isinstance(report, report_service.Form8949):
        return {
            "tax_year": report.tax_year,
            "rows": [
                {
                    "box": r.box,
                    "description": r.description,  # "<amount> BTC", from the sats
                    "acquired": r.acquired.isoformat(),
                    "inherited": r.inherited,  # column (b) reads INHERITED
                    "sold": r.sold.isoformat(),
                    "proceeds": _usd(r.proceeds),
                    "basis": _usd(r.basis),
                    "gain": _usd(r.gain),
                    "long_term": r.long_term,
                    "event": int(r.disposal),
                    "lot": r.lot,
                    "late": r.late,
                    "late_replayed": r.late_replayed,
                }
                for r in report.rows
            ],
            "totals": [{"box": t.box, **_term(t)} for t in report.totals],
        }
    if isinstance(report, report_service.IncomeSummary):
        return {
            "tax_year": report.tax_year,
            "rows": [
                {
                    "event": int(r.event),
                    "received": r.received.isoformat(),
                    "sats": r.sats,
                    "fmv": _usd(r.fmv),
                }
                for r in report.rows
            ],
            "total": _usd(report.total),
        }
    if isinstance(report, report_service.YearSummary):
        return {"tax_year": report.tax_year, "short": _term(report.short), "long": _term(report.long)}
    if isinstance(report, report_service.Holdings):
        return {
            "as_of": report.as_of.isoformat(),
            "rows": [
                {
                    "lot": h.lot,
                    "account": int(h.account),
                    "acquired": h.acquired.isoformat(),
                    "sats": h.sats,
                    "basis": _usd(h.basis),
                    "loss_basis": _maybe_usd(h.loss_basis),
                    "loss_from": None if h.loss_from is None else h.loss_from.isoformat(),
                    "long_term": h.long_term,
                    "loss_long_term": h.loss_long_term,
                }
                for h in report.rows
            ],
            # each lot's part on each coin a coin-traced wallet holds: what a sale of the coin would take
            # (ADR 0041), for the sell planner
            "coins": [
                {
                    "outpoint": c.outpoint,
                    "lot": c.lot,
                    "sats": c.sats,
                    "basis": _usd(c.basis),
                    "loss_basis": _maybe_usd(c.loss_basis),
                    "acquired": c.acquired.isoformat(),
                    "long_term": c.long_term,
                    "loss_long_term": c.loss_long_term,
                }
                for c in report.coins
            ],
        }
    if isinstance(report, report_service.AuditTrail):
        return {
            "tax_year": report.tax_year,
            "movements": [_movement(m) for m in report.movements],
            # the 2025 opening allocations' warnings (ADR 0008 §6): recorded after the deadline (T-508),
            # and allocated sats and basis by date unlike the lots replaced
            "opening_late": [_late_opening(w) for w in report.opening_late],
            "opening_differs": [_opening_differs(d) for d in report.opening_differs],
            # a coin-traced wallet's lots on no coin at the end: probably a duplicate buy or an
            # unrecorded sale (ADR 0041 §4)
            "pool": [{"account": int(p.account), "lot": p.lot, "sats": p.sats} for p in report.pool],
            "not_recorded": list(report.not_recorded),
        }
    raise TypeError("an unknown kind of report")  # pragma: no cover - the service builds no other


def _stopped(stopped: str | None) -> int | dict[str, str] | None:
    """The event the late-choice replay stopped at: a stored event's id, a received coin's outpoint
    (`rx<outpoint>`, which names no stored event; ADR 0041 §4), or an unnamed wallet transaction's txid."""
    if stopped is None:
        return None
    if stopped.startswith(ledger_service.UNNAMED):
        return {"transaction": stopped.removeprefix(ledger_service.UNNAMED)}
    return (
        {"outpoint": stopped.removeprefix(ledger_service.RECEIVED)}
        if stopped.startswith(ledger_service.RECEIVED)
        else int(stopped)
    )


def _late_opening(w: report_service.LateOpening) -> dict[str, Any]:
    """An opening allocation recorded late: when, its deadline, and the event that set it (None: the
    2025 return's due date came first)."""
    return {
        "event": int(w.event),
        "recorded_at": w.recorded_at.isoformat(),
        "deadline": w.deadline.isoformat(),
        "first": _stopped(w.first),
    }


def _opening_differs(d: report_service.OpeningDiffers) -> dict[str, Any]:
    return {
        "acquired": d.acquired.isoformat(),
        "always_long": d.always_long,
        "loss_from": None if d.loss_from is None else d.loss_from.isoformat(),
        "allocated_sats": d.allocated_sats,
        "allocated_basis": _usd(d.allocated_basis),
        "allocated_loss_basis": _usd(d.allocated_loss_basis),
        "replaced_sats": d.replaced_sats,
        "replaced_basis": _usd(d.replaced_basis),
        "replaced_loss_basis": _usd(d.replaced_loss_basis),
        "unknown": d.unknown,  # a replaced lot's basis was unknown: only the sats are compared
        "fifo": None if d.fifo is None else d.fifo.isoformat(),  # the date the lots reached the user
        "gift": d.gift,
    }


def _movement(m: Any) -> dict[str, Any]:
    """An audit trail's event with its lot movements (PLAN §8, T-503)."""
    return {
        "kind": m.kind,
        **_event(m.event),
        "allocations": [_part(a) for a in m.allocations],
        "gifts": [_part(g) for g in m.gifts],
        "moves": [_part(p) for p in m.moves],
        "created": [_lot(lot) for lot in m.created],  # a lot made for a withdrawal's unrecorded sats
        "replaced": [_lot(lot) for lot in m.replaced],  # the lots an opening allocation replaced
        # a received coin's draws from its wallet's pool, onto that coin (ADR 0041 §4)
        "draws": [{"lot": d.lot, "sats": d.sats, "outpoint": d.outpoint} for d in m.draws],
        # where a consolidation's or a wallet gift's fee basis went (ADR 0043): onto a lot (the fee's
        # own where it stays with it), or null where it isn't recovered (a gift's, `FeeBasis`)
        "fees": [
            {
                "lot": f.lot,
                "sats": f.sats,
                "basis": str(f.basis),
                "loss_basis": None if f.loss_basis is None else str(f.loss_basis),
                "onto": f.onto,
                "kept": f.kept,
            }
            for f in m.fees
        ],
        "method": m.method,
        "late": None if m.late is None else _late(m.late),
        "stale": m.stale,  # the user's choice went stale and FIFO was taken (ADR 0044)
        # and the choice that was dropped: its lots and sats, and when it was made
        "dropped_picks": None if m.dropped_picks is None else [_pick(p) for p in m.dropped_picks],
        "dropped_at": None if m.dropped_at is None else m.dropped_at.isoformat(),
        "ignored_by_automatic": m.ignored_by_automatic,  # automatic mode didn't use it (ADR 0021 §1)
        "standing_order": m.standing_order,  # FIFO was the account's standing order, not the fallback
        "txid": _movement_txid(m.event, m.txid),
        **_block_time(m.event),
    }


def _block_time(e: Any) -> dict[str, str | None]:
    """A chain event's block time, and the user's override of it, which set its tax date and where its
    moment starts (ADR 0046 §6): shown together, so a date the user stated is never taken for the
    chain's. None for an event with no place in the chain."""
    place = e.place if isinstance(e, report_service.WalletTx | report_service.Received) else None
    return {
        "block_time": None if place is None else place.block_time.isoformat(),
        "block_time_override": None
        if place is None or place.override is None
        else place.override.isoformat(),
    }


def _movement_txid(e: Any, listed: str | None) -> str | None:
    """A movement's transaction: a received coin's outpoint's, and a wallet transaction's own (neither
    names a stored event, so the run lists none for an unnamed one or a coin), else the run's."""
    if isinstance(e, report_service.Received):
        return str(e.outpoint.rsplit(":", 1)[0])
    if isinstance(e, report_service.WalletTx):
        return str(e.txid)
    return listed


def _pick(p: Any) -> dict[str, Any]:
    return {"lot": p.lot, "sats": p.sats}


def _event(e: Any) -> dict[str, Any]:  # noqa: PLR0911 - one return per kind of event
    """An event as the engine took it: the ledger passes acquisitions, disposals and transfers, and a
    coin-traced wallet's spend as the transaction its txid names, shown as its leaving event with that
    txid and its kind (`leaving_kind`: a sale, spend, gift, deposit or self-transfer; ADR 0041 §2):
    the coins it spends chose its lots."""
    if isinstance(e, report_service.WalletTx):
        if e.also:  # pragma: no cover - the ledger passes no transaction with several leaving events
            raise TypeError("a wallet transaction the ledger doesn't pass")
        if e.leaving is None:  # one no stored event names (a consolidation): its txid names it
            return {"transaction": e.txid, "account": int(e.account), "on": e.on.isoformat(), "sats": e.sats}
        return _event(e.leaving) | {"txid": e.txid, "leaving_kind": e.leaving.kind}
    if isinstance(e, report_service.Received):  # a coin, not a stored event: its outpoint names it
        return {"outpoint": e.outpoint, "account": int(e.account), "on": e.on.isoformat(), "sats": e.sats}
    out: dict[str, Any] = {
        "event": int(e.id),
        "account": int(e.account),
        "on": e.on.isoformat(),
        "sats": e.sats,
    }
    if isinstance(e, report_service.Acquisition):
        donor = None if e.donor_acquired is None else e.donor_acquired.isoformat()
        return out | {
            "basis": _maybe_usd(e.basis),
            "fmv": _maybe_usd(e.fmv),
            "donor_acquired": donor,
            "donor_always_long": e.donor_always_long,  # an inherited donor lot: always long-term (#241)
        }
    if isinstance(e, report_service.OpeningAllocation):
        # its lots as allocated (the engine's `<id>@<n>`), and when the user attests they made it; its
        # stated method is user text the events list shows, not the trail (T-403, T-702)
        return out | {
            "recorded_at": e.recorded_at.isoformat(),
            "lots": [
                {
                    "lot": f"{e.id}@{n}",
                    "sats": p.sats,
                    "basis": _usd(p.basis),
                    "acquired": p.acquired.isoformat(),
                    "always_long": p.always_long,
                    "received": None if p.received is None else p.received.isoformat(),
                    "loss_basis": _maybe_usd(p.loss_basis),
                }
                for n, p in enumerate(e.lots, start=1)
            ],
        }
    if not isinstance(e, report_service.Disposal | report_service.Transfer):
        raise TypeError("an event the ledger doesn't pass")  # pragma: no cover
    out |= {
        "at": e.at.isoformat(),
        "picks": None if e.picks is None else [_pick(p) for p in e.picks],
        "identified_at": None if e.identified_at is None else e.identified_at.isoformat(),
    }
    if isinstance(e, report_service.Disposal):
        return out | {"proceeds": _usd(e.proceeds)}
    missing = None if e.missing_acquired is None else e.missing_acquired.isoformat()
    return out | {
        "to": int(e.to),
        "fee_sats": e.fee_sats,
        "missing_basis": _maybe_usd(e.missing_basis),
        "missing_acquired": missing,
    }


def _report_json(out: report_service.Report[Any]) -> dict[str, Any]:
    """A report with what every report shows (PLAN §8, ADR 0040, ADR 0044, T-507), or why it is
    blocked: either way with the envelope (the app version, rule set, settings, input hash and its
    format, unsupported list, and the unsupported situations the data suggests may apply)."""
    shown: dict[str, Any] = {
        "stale": [
            {"event": s.event, "method": s.method, "standing_order": s.standing_order, "warning": s.warning}
            for s in out.stale
        ],
        "automatic": list(out.automatic),
        # coin tracing records entered after the chain had settled what they change (ADR 0041 §5)
        "after_the_fact": [
            {
                "log": m.log,
                "at": m.at,
                "kind": m.kind,
                "subject": m.subject,
                "txid": m.txid,
                "coin_at": m.coin_at.isoformat(),
            }
            for m in out.after_the_fact
        ],
        # the envelope (PLAN §8, T-503, T-507): from the same ledger run as the figures
        "app_version": out.app_version,
        "ruleset": out.ruleset,
        "settings": {
            "time_zone": out.settings.time_zone,
            "confirmations": out.settings.confirmations,
            "accounts": [
                {
                    "id": a.id,
                    "kind": a.kind,
                    "standing_method": a.standing_method,
                    "automatic": a.automatic,
                    "issues_1099da": a.issues_1099da,
                }
                for a in out.settings.accounts
            ],
        },
        "input_hash": out.input_hash,
        "input_hash_format": out.input_hash_format,
        "unsupported": list(out.unsupported),
        "suggested": list(out.suggested),  # the unsupported situations the data suggests may apply
    }
    report = out.report
    if isinstance(report, report_service.Blocked):
        # the stated positions too (PLAN M7: every report prints ADR 0040's), but no late warnings or
        # stopped replay: a blocked run has no figures to judge them by
        return {
            "blocked": [_blocking(b) for b in report.blocking],
            "positions": list(report_service.POSITIONS),
            **shown,
        }
    return {
        **_report_body(report),
        "positions": list(report.positions),
        "late": [_late(late) for late in report.late],
        "replay_stopped": _stopped(report.replay_stopped),
        **shown,
    }


def _report_routes(app: FastAPI, reports: report_service.Reports, authenticated: list[Any]) -> None:
    @app.get("/api/reports/8949", dependencies=authenticated)
    def form_8949(year: Annotated[str, Query(max_length=8)]) -> dict[str, Any]:
        return _report_json(reports.form_8949(_year(year)))

    @app.get("/api/reports/income", dependencies=authenticated)
    def income(year: Annotated[str, Query(max_length=8)]) -> dict[str, Any]:
        return _report_json(reports.income(_year(year)))

    @app.get("/api/reports/summary", dependencies=authenticated)
    def summary(year: Annotated[str, Query(max_length=8)]) -> dict[str, Any]:
        return _report_json(reports.summary(_year(year)))

    @app.get("/api/reports/audit-trail", dependencies=authenticated)
    def audit_trail(year: Annotated[str, Query(max_length=8)]) -> dict[str, Any]:
        return _report_json(reports.audit_trail(_year(year)))

    @app.get("/api/reports/holdings", dependencies=authenticated)
    def holdings(as_of: Annotated[str, Query(max_length=16)]) -> dict[str, Any]:
        # "today": the date in the time zone tax dates are taken in, which the report names (the planner)
        if as_of == "today":
            return _report_json(reports.holdings_today())
        return _report_json(reports.holdings(_as_of(as_of)))


class ExportRequest(Strict):
    year: str | None = Field(default=None, max_length=8)
    as_of: str | None = Field(default=None, max_length=16)
    format: Literal["csv", "json"] = "csv"


type ExportWhich = Literal["8949", "income", "summary", "holdings", "audit-trail"]
_EXPORT_PARAM: Final = "holdings take as_of (YYYY-MM-DD) and every other report a year (YYYY), not both"
_JSON_ONLY_AUDIT: Final = "only the audit trail is exported as JSON; every report is exported as CSV"


def _export_routes(
    app: FastAPI, reports: report_service.Reports, exports: export_service.Exports, authenticated: list[Any]
) -> None:
    def rendered(which: ExportWhich, body: ExportRequest) -> tuple[int | date, Any]:
        """The report, built in this request (ADR 0045), and its rendered export."""
        if (which == "holdings") != (body.as_of is not None) or (body.year is None) == (body.as_of is None):
            raise ImportRefused(_EXPORT_PARAM)
        if body.format == "json" and which != "audit-trail":
            raise ImportRefused(_JSON_ONLY_AUDIT)
        param: int | date
        if body.as_of is not None:
            param = _as_of(body.as_of)
            out: report_service.Report[Any] = reports.holdings(param)
        else:
            param = _year(body.year or "")
            build = {
                "8949": reports.form_8949,
                "income": reports.income,
                "summary": reports.summary,
                "audit-trail": reports.audit_trail,
            }[which]
            out = build(param)
        if body.format == "json":
            return param, export_service.Exports.json_of(out, _report_json(out))
        return param, export_service.csv_of(out, param)

    @app.post("/api/exports/{which}", status_code=201, dependencies=authenticated)
    def save(which: ExportWhich, body: ExportRequest) -> dict[str, str]:
        param, text = rendered(which, body)
        return {"name": exports.save(which, param, body.format, text)}

    @app.post("/api/exports/{which}/download", dependencies=authenticated)
    def download(which: ExportWhich, body: ExportRequest) -> Response:
        param, text = rendered(which, body)
        export = exports.export(which, param, body.format, text)
        # the app's own name: no user text reaches the header (T-401); the browser saves it (§6, R-5)
        disposition = f'attachment; filename="{export.name}"'
        return Response(
            export.text, media_type=export.media_type, headers={"Content-Disposition": disposition}
        )


def _price_routes(
    app: FastAPI,
    reader: price_cache.PriceReader,
    authenticated: list[Any],
    refresher: price_jobs.PriceRefresh | None = None,
) -> None:
    @app.get("/api/prices", dependencies=authenticated)
    def list_prices(currency: Annotated[Literal["USD", "EUR", "GBP"], Query()] = "USD") -> dict[str, Any]:
        return {
            "currency": currency,
            "prices": [
                {
                    "day": p.day.isoformat(),
                    "price": format(p.price, "f"),  # never an exponent
                    "method": p.method,
                    "source": p.source,
                    "batch": p.batch,
                }
                for p in reader.prices(currency)
            ],
        }

    @app.get("/api/prices/status", dependencies=authenticated)
    def price_status() -> dict[str, Any]:
        # The job first, then the DB: a job is recorded done only after its batch has committed, so a
        # job seen done here has its batch in the read below. Read the other way round, a refresh
        # committing between the two reads would be reported done with the previous batch as the last.
        job = None if refresher is None else refresher.latest()
        last, through = reader.status()
        refresh = None
        if last is not None:
            refresh = {
                "batch": last.id,
                "at": last.at.isoformat(),
                "usd_through": None if last.usd_through is None else last.usd_through.isoformat(),
                "usd_stale": last.usd_stale,
                "usd_stale_today": reader.stale_today(last.usd_through),
                "hashes": dict(sorted(last.hashes.items())),
                "flags": {k: _flag_count(v) for k, v in sorted(last.flags.items())},
            }
        return {
            "last_refresh": refresh,
            "reference_through": None if through is None else through.isoformat(),
            "refresh_job": None
            if job is None
            else {"id": job.id, "state": job.state, "error": job.error, "batch": job.batch},
        }

    if refresher is None:
        return

    @app.post("/api/prices/refresh", status_code=202, dependencies=authenticated)
    def refresh_prices(body: RefreshBody) -> Response:
        try:
            job_id = refresher.start(body.route())
        except price_jobs.RefreshRefused as e:  # a fixed message (T-403)
            return JSONResponse({"error": str(e)}, status_code=e.status)
        return JSONResponse({"job": job_id}, status_code=202)

    @app.get("/api/jobs/{job_id}", dependencies=authenticated)
    def read_job(job_id: int) -> Response:
        # From memory only: a DB refusal on the status route never hides how a job ended.
        job = refresher.outcome(job_id)
        if job is None:
            return JSONResponse({"error": "no such job"}, status_code=404)  # fixed: never the id
        return JSONResponse(
            {
                "id": job.id,
                "name": price_jobs.JOB_NAME,
                "state": job.state,
                "error": job.error,
                "batch": job.batch,
            }
        )


def _flag_count(value: object) -> int:
    """How many review flags of one kind a refresh recorded: a list's length, or a per-currency map's
    total. Storage has checked every kind's shape as it read the batch (`storage.prices._check_flags`)."""
    if isinstance(value, list):
        return len(value)
    if isinstance(value, dict) and all(isinstance(v, list) for v in value.values()):
        return sum(len(v) for v in value.values())
    raise TypeError("a review flag of a shape the service didn't check")  # never shown as 0


def _cospend_routes(app: FastAPI, graph: Graph, tagging: Tagging, authenticated: list[Any]) -> None:
    @app.post("/api/tags/cospend", dependencies=authenticated)
    def accept_cospend(body: CoSpendAccept) -> dict[str, Any]:
        new = tagging.accept_cospend(
            graph,
            body.txid,
            body.blockhash,
            body.script,
            entity_id=body.entity_id,
            tax_account_id=body.tax_account_id,
            label=body.label,
        )
        return {"new": new}

    @app.post("/api/tags/cospend/reject", dependencies=authenticated)
    def reject_cospend(body: CoSpendReject) -> dict[str, Any]:
        rejection = tagging.reject_cospend(graph, body.txid, body.blockhash, body.script, body.entity_id)
        return {"id": rejection}

    @app.post("/api/tags/rejections/withdraw", dependencies=authenticated)
    def withdraw_rejection(body: RejectionRef) -> dict[str, Any]:
        tagging.withdraw_rejection(body.id)
        return {"id": body.id}

    # every holding rejection, paged by id; it needs no transaction loaded (ADR 0047)
    @app.post("/api/tags/rejections", dependencies=authenticated)
    def rejections(body: RejectionsPage) -> dict[str, Any]:
        page, after = tagging.rejections(body.after)
        return {
            "rejections": [
                {
                    "id": r.id,
                    "kind": r.kind,
                    "script": r.script_hex,
                    "entity_id": r.entity_id,
                    "source_txid": r.source_txid,
                    "rejected_at": r.rejected_at,
                }
                for r in page
            ],
            "next": after,  # pass as `after` for the next page; None on the last
        }


# POST bodies, as for the graph: scripts and txids stay out of URLs (T-105).
def _tag_routes(app: FastAPI, tagging: Tagging, authenticated: list[Any]) -> None:
    @app.post("/api/tags/address", dependencies=authenticated)
    def tag_address(body: AddressTag) -> dict[str, Any]:
        new = tagging.tag_address(
            body.script,
            text=body.address,
            entity_id=body.entity_id,
            tax_account_id=body.tax_account_id,
            label=body.label,
            client_ids=body.client_ids,
        )
        return {"new": new}

    @app.post("/api/tags/mixing", dependencies=authenticated)
    def set_mixing(body: MixingFlag) -> dict[str, Any]:
        tagging.set_mixing(body.txid, body.mixing)
        return {"mixing": body.mixing}

    # the user's doxx overrides (ADR 0010: manual overrides persist); the sell planner shows them
    @app.post("/api/tags/doxx-override", dependencies=authenticated)
    def set_doxx_override(body: DoxxOverride) -> dict[str, Any]:
        return {"id": tagging.set_override(body.txid, body.vout, body.entity_id, present=body.present)}

    @app.post("/api/tags/doxx-override/withdraw", dependencies=authenticated)
    def withdraw_doxx_override(body: RejectionRef) -> dict[str, Any]:
        tagging.withdraw_override(body.id)
        return {"id": body.id}

    @app.post("/api/tags/history", dependencies=authenticated)
    def history(body: Subject) -> dict[str, Any]:
        return {
            "changes": [
                {"at": c.at, "kind": c.kind, "before": c.before, "after": c.after, "origin": c.origin}
                for c in tagging.changes(body.kind, body.subject)
            ]
        }


def _point(o: Any) -> dict[str, Any]:
    return {"txid": o.txid, "vout": o.vout}


def _link_json(link: doxx_service.Link) -> dict[str, Any]:
    return {
        "entity": link.entity_id,
        "confidence": link.confidence,
        "reason": link.reason,
        "txid": link.txid,
        "source": None if link.source is None else _point(link.source),
        "heuristic": link.heuristic,
    }


def _plan_json(plan: doxx_service.Plan) -> dict[str, Any]:
    return {
        "as_of": _tip(plan.as_of),
        "catching_up": plan.catching_up,
        "complete": plan.complete,
        "entities": [{"id": k, "name": name} for k, name in plan.entities.items()],
        "groups": [
            {
                "entities": list(g.entity_ids),
                "sats": g.sats,
                "utxos": [
                    {
                        "txid": c.utxo.txid,
                        "vout": c.utxo.vout,
                        "sats": c.utxo.sats,
                        "script": c.utxo.script_hex,
                        "address": c.utxo.address,
                        "height": c.utxo.height,
                        "complete": c.utxo.complete,
                        "links": [_link_json(link) for link in c.links],
                    }
                    for c in g.coins
                ],
            }
            for g in plan.groups
        ],
        "suggestions": [
            {**_point(s.outpoint), "entity": s.entity_id, "from_txid": s.txid} for s in plan.suggestions
        ],
        "unresolved": [
            {**_point(u.outpoint), "entity": u.entity_id, "why": u.why, "kind": u.kind}
            for u in plan.unresolved
        ],
        "overrides": [
            {
                "id": o.id,
                "txid": o.txid,
                "vout": o.vout,
                "entity": o.entity_id,
                "present": o.present,
                "made_at": o.made_at,
            }
            for o in plan.overrides
        ],
        "suppressed": [{**_point(s.outpoint), "link": _link_json(s.link)} for s in plan.suppressed],
        "uncached": list(plan.uncached),
        "partial": list(plan.partial),
        "detected_mixes": list(plan.detected_mixes),
        "incomplete": list(plan.incomplete),  # script hex, as the history routes name addresses
        "unmatched_events": list(plan.unmatched),
        "withdrawals_without_txid": list(plan.withdrawals_without_txid),
    }


def _planner_routes(app: FastAPI, planner: doxx_service.Planner, authenticated: list[Any]) -> None:
    @app.get("/api/sell-planner", dependencies=authenticated)
    def sell_planner() -> dict[str, Any]:
        return _plan_json(planner.plan())
