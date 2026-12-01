"""Report exports (PLAN §8, M7; ADR 0045; architecture §3 and §6; THREAT_MODEL T-702, T-108, T-403).

An export is a report from `services.reports.Reports`, built in the request as the JSON routes build it
(ADR 0045 §1), rendered as type-aware CSV (`storage.exports.render`, T-702), or as JSON for the audit
trail, and sent to one of architecture §6's two destinations (ADR 0045 §2):

- **A file** under `<data>/exports/`, written by `storage.exports.write_export` under a name the app
  chooses (`name`), never over an existing file and never left part-written; refused once shutdown has
  begun (`stopping`, the shutdown coordinator's `requested`).
- **A browser download:** the text, which the API returns as a blob over the POST the browser sends
  with the bearer header, after the confirmation that warns about where the browser will save it
  (§6, R-5). The browser, not the app, writes that file.

**A blocked report isn't exported** (`Blocked`): the caller shows what blocks it, as the JSON route does.

**Every CSV export embeds the envelope** (PLAN §8, T-503, T-507). After the report's rows (for Form
8949, its box totals; for the audit trail, the opening allocations' differing dates, the pool lots no
coin holds and what the engine doesn't record yet) come a `late` part, every late choice with the
standing method's figures it is judged against (ADR 0040), and a part of `field,value` rows: the
report's parameter, the app version, the rule set, the input hash and its format, the time zone, the
confirmation threshold and each account's settings, every stated position, every stale choice's
warning, a stopped late-choice replay, each late opening allocation (`opening_late`), each choice
automatic mode set aside, and the situations the app doesn't handle. Each part
has its own header, and a blank line before it (`storage.exports.join`). The audit trail's JSON
export is the JSON route's reply, which carries the envelope too.

**Names** are `<report>-<year or date>-<UTC time>.<csv|json>`, such as `form-8949-2025-20261129t120000z.csv`,
from the app's clock: no user text reaches a path (T-401). A name already taken (two exports in one
second) gets `-2` to `-9` before the extension; past that, the export is refused.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Final, Literal

from coinacct.services.imports import ImportRefused
from coinacct.services.ledger import RECEIVED, UNNAMED
from coinacct.services.reports import (
    AuditTrail,
    Blocked,
    Disposal,
    Form8949,
    Holdings,
    IncomeSummary,
    Received,
    Report,
    Transfer,
    WalletTx,
    YearSummary,
    recorded_time,
)
from coinacct.storage.datadir import DataDir
from coinacct.storage.exports import (
    Column,
    ExportError,
    Kind,
    Rendered,
    join,
    render,
    render_json,
    write_export,
)

__all__ = [
    "CSV",
    "JSON",
    "Export",
    "ExportBlocked",
    "ExportError",
    "Exports",
    "Format",
    "Which",
    "csv_of",
    "name",
]

type Which = Literal["8949", "income", "summary", "holdings", "audit-trail"]
type Format = Literal["csv", "json"]
CSV: Final = "text/csv; charset=utf-8"
JSON: Final = "application/json"
_STEM: Final[dict[str, str]] = {
    "8949": "form-8949",
    "income": "income",
    "summary": "year-summary",
    "holdings": "holdings",
    "audit-trail": "audit-trail",
}
_TAKEN_TRIES: Final = 9  # the name itself, then -2 to -9
_TAKEN: Final = "an export with this name already exists; choose another name"  # storage's message
_ALL_TAKEN: Final = "an export of this report was just written under every free name; try again in a second"

T, INT, D, DAY = Kind.TEXT, Kind.INTEGER, Kind.DECIMAL, Kind.DATE


class ExportBlocked(Exception):
    """The report is blocked, so there is nothing to export: `report` says what blocks it."""

    def __init__(self, report: Report[Any]) -> None:
        super().__init__("the report is blocked; resolve what blocks it first")
        self.report = report


@dataclass(frozen=True, slots=True)
class Export:
    """An export's file name, media type and text (for a download), or where it was written."""

    name: str
    media_type: str
    text: str


def name(which: Which, param: int | date, at: datetime, fmt: Format, attempt: int = 1) -> str:
    """The app's name for an export: no user text, so nothing outside `[a-z0-9.-]` (T-401)."""
    if at.tzinfo is None:
        raise ValueError("an export's time is timezone-aware")
    stamp = at.astimezone(UTC).strftime("%Y%m%dt%H%M%Sz")  # storage takes lower case only
    suffix = "" if attempt == 1 else f"-{attempt}"
    shown = str(param) if isinstance(param, int) else param.isoformat()
    return f"{_STEM[which]}-{shown}-{stamp}{suffix}.{fmt}"


def _yes(flag: bool) -> str:
    return "yes" if flag else "no"


def _rows_8949(r: Form8949) -> list[Rendered]:
    rows = render(
        [
            Column("box", T),
            Column("description", T),
            Column("date_acquired", T),  # Form 8949 (b): a date, or "INHERITED"
            Column("date_sold", DAY),
            Column("proceeds", D),
            Column("cost_basis", D),
            Column("gain_or_loss", D),
            Column("term", T),
            Column("event", T),
            Column("lot", T),
            Column("late_choice", T),
            Column("late_replayed", T, optional=True),  # judged in the replay, or after it stopped
        ],
        (
            [
                row.box,
                row.description,
                "INHERITED" if row.inherited else row.acquired.isoformat(),
                row.sold,
                row.proceeds,
                row.basis,
                row.gain,
                "long" if row.long_term else "short",
                row.disposal,
                row.lot,
                _yes(row.late),
                None if row.late_replayed is None else _yes(row.late_replayed),
            ]
            for row in r.rows
        ),
    )
    totals = render(
        [
            Column("box", T),
            Column("rows", INT),
            Column("proceeds", D),
            Column("cost_basis", D),
            Column("gain_or_loss", D),
        ],
        ([t.box, t.rows, t.proceeds, t.basis, t.gain] for t in r.totals),
    )
    return [rows, totals]


def _rows_income(r: IncomeSummary) -> list[Rendered]:
    return [
        render(
            [Column("event", T), Column("received", DAY), Column("sats", INT), Column("fmv_usd", D)],
            ([row.event, row.received, row.sats, row.fmv] for row in r.rows),
        ),
        render([Column("total_usd", D)], [[r.total]]),
    ]


def _rows_summary(r: YearSummary) -> list[Rendered]:
    return [
        render(
            [
                Column("term", T),
                Column("rows", INT),
                Column("proceeds", D),
                Column("cost_basis", D),
                Column("gain_or_loss", D),
            ],
            (
                [name, t.rows, t.proceeds, t.basis, t.gain]
                for name, t in (("short", r.short), ("long", r.long))
            ),
        )
    ]


def _rows_holdings(r: Holdings) -> list[Rendered]:
    return [
        render(
            [
                Column("lot", T),
                Column("account", T),
                Column("acquired", DAY),
                Column("sats", INT),
                Column("basis", D),
                Column("loss_basis", D, optional=True),
                Column("loss_from", DAY, optional=True),
                Column("term", T),
                Column("loss_term", T, optional=True),
            ],
            (
                [
                    h.lot,
                    h.account,
                    h.acquired,
                    h.sats,
                    h.basis,
                    h.loss_basis,
                    h.loss_from,
                    "long" if h.long_term else "short",
                    None if h.loss_long_term is None else ("long" if h.loss_long_term else "short"),
                ]
                for h in r.rows
            ),
        )
    ]


_PARTS: Final = [
    Column("event", T, optional=True),  # none for a received coin, which names no stored event
    Column("outpoint", T, optional=True),  # a received coin's (ADR 0041 §4), as the JSON trail shows it
    Column("account", T, optional=True),
    Column("kind", T),
    Column(
        "leaving_kind", T, optional=True
    ),  # a wallet transaction's leaving event: sell, spend, gift_out, ...
    Column("on", DAY),
    # the event's own, as the JSON trail shows them: a disposal's or transfer's moment (UTC) as the engine
    # ran it (a chain event's ordering moment, ADR 0046 §1, not always the time a late choice is judged
    # against), its total sats (a transfer's with its fee) and a disposal's proceeds
    Column("event_at", T, optional=True),
    # its recorded time, the one a stored choice of its lots is judged against (ADR 0046 §2), which
    # `event_at` need not be (#561); not an opening allocation's `recorded_at`, when the user attests it
    Column("event_recorded_time", T, optional=True),
    Column("event_sats", INT),
    Column("event_proceeds", D, optional=True),
    Column("txid", T, optional=True),
    # a chain event's block time, and the user's override of it that set its tax date (ADR 0046 §6)
    Column("block_time", T, optional=True),
    Column("block_time_override", T, optional=True),
    Column("method", T, optional=True),
    Column("stale_choice", T),
    Column("standing_order", T),  # FIFO was the account's standing order, not the fallback
    Column("ignored_by_automatic", T),  # automatic mode set the stored choice aside (ADR 0021 §1)
    Column("picks", T, optional=True),  # the user's choice of lots the engine applied: lot:sats;...
    Column("identified_at", T, optional=True),  # and when it was made
    # an opening allocation's: when the user attests they made it, judged against its deadline (T-508)
    Column("recorded_at", T, optional=True),
    Column("late_choice", T),  # the choice was late: the `late` part has the standing method's figures
    Column("dropped_picks", T, optional=True),  # a stale choice, which wasn't used
    Column("dropped_at", T, optional=True),
    # the event's own figures, as the JSON trail shows them: a transfer's destination and fee, the basis
    # and date of the sats it moved with no lot, and a received gift's FMV and donor's date (ADR 0011)
    Column("to_account", T, optional=True),
    Column("fee_sats", INT, optional=True),
    Column("missing_basis", D, optional=True),
    Column("missing_acquired", DAY, optional=True),
    Column("fmv", D, optional=True),
    Column("donor_acquired", DAY, optional=True),
    Column("donor_always_long", T, optional=True),
    Column("part", T),
    Column("lot", T),
    Column("into", T, optional=True),
    Column("sats", INT),
    Column("basis", D, optional=True),
    Column("acquired", DAY, optional=True),  # the lot's date (a received gift's: the donor's)
    Column("proceeds", D, optional=True),
    Column("carried_fee", INT, optional=True),  # fee sats whose basis this part carries (ADR 0043)
    Column("carried_from", T, optional=True),  # the lots that fee basis came from: lot;lot
    # an allocation's, as Form 8949 takes it: the sale date, the term, which basis rule applied (cost, a
    # gift's donor basis or its FMV, ADR 0011) with the lot's own bases, and the box's inputs
    Column("disposed", DAY, optional=True),
    Column("term", T, optional=True),
    Column("rule", T, optional=True),
    Column("lot_basis", D, optional=True),
    Column("lot_loss_basis", D, optional=True),
    Column("inherited", T, optional=True),
    Column("bought", T, optional=True),
    # a lot's: the account it is in (a moved part's or a created lot's may differ from the event's),
    # whether it counts as long-term whatever its dates, and a received gift's FMV basis for a loss
    Column("part_account", T, optional=True),
    Column("always_long", T, optional=True),
    Column("loss_basis", D, optional=True),
    Column("loss_from", DAY, optional=True),
    Column("received", DAY, optional=True),  # an opening allocation's gift lot: when it was received
]


def _picks(picks: Sequence[Any] | None) -> str | None:
    return None if picks is None else ";".join(f"{p.lot}:{p.sats}" for p in picks)


def _at(at: datetime | None) -> str | None:
    return None if at is None else at.astimezone(UTC).isoformat()


def _from(lots: Sequence[str]) -> str | None:
    return ";".join(lots) or None


def _term(long_term: bool) -> str:
    return "long" if long_term else "short"


def _part(kind: str, lot: str, sats: int, basis: object, acquired: object) -> dict[str, object]:
    return {"part": kind, "lot": lot, "sats": sats, "basis": basis, "acquired": acquired}


def _allocation(a: Any) -> dict[str, object]:
    return {
        "proceeds": a.proceeds,
        "carried_fee": a.carried_fee,
        "carried_from": _from(a.carried_from),
        "disposed": a.disposed,
        "term": _term(a.long_term),
        "rule": a.rule,
        "lot_basis": a.lot_basis,
        "lot_loss_basis": a.lot_loss_basis,
        "inherited": _yes(a.inherited),
        "bought": _yes(a.bought),
    }


def _created(lot: Any) -> dict[str, object]:
    return {
        "part_account": lot.account,
        "always_long": _yes(lot.always_long),
        "loss_basis": lot.loss_basis,
        "loss_from": lot.loss_from,
    }


def _head(m: Any) -> dict[str, object]:
    """The columns every row of a movement shares: its event's, as the JSON trail shows them. A
    coin-traced wallet's transaction is shown as its leaving event, as the JSON route shows it (ADR 0041
    §2): the stored event's id, and its kind beside `wallet_tx`."""
    e = m.event
    leaving = getattr(e, "leaving", None)
    shown = e if leaving is None else leaving
    always = getattr(shown, "donor_always_long", None)
    outpoint = e.outpoint if isinstance(e, Received) else None  # its engine id isn't a stored event's
    unnamed = isinstance(e, WalletTx) and leaving is None  # no stored event records it: its txid names it
    place = e.place if isinstance(e, WalletTx | Received) else None
    return {
        "event": None if outpoint is not None or unnamed else shown.id,
        "outpoint": outpoint,
        "account": getattr(shown, "account", None),
        "kind": m.kind,
        "leaving_kind": None if leaving is None else leaving.kind,
        "on": e.on,
        # a received coin and an unnamed transaction show no moment of their own, as in the JSON trail
        "event_at": None if outpoint is not None or unnamed else _at(getattr(shown, "at", None)),
        "event_recorded_time": None if outpoint is not None or unnamed else _recorded_time(shown),
        "event_sats": shown.sats,
        "event_proceeds": getattr(shown, "proceeds", None),
        "txid": outpoint.rsplit(":", 1)[0] if outpoint is not None else e.txid if unnamed else m.txid,
        "block_time": _at(None if place is None else place.block_time),
        "block_time_override": _at(None if place is None else place.override),
        "method": m.method,
        "stale_choice": _yes(m.stale),
        "standing_order": _yes(m.standing_order),
        "ignored_by_automatic": _yes(m.ignored_by_automatic),
        "picks": _picks(getattr(shown, "picks", None)),
        "identified_at": _at(getattr(shown, "identified_at", None)),
        "recorded_at": _at(getattr(shown, "recorded_at", None)),
        "late_choice": _yes(m.late is not None),
        "dropped_picks": _picks(m.dropped_picks),
        "dropped_at": _at(m.dropped_at),
        "to_account": getattr(shown, "to", None),
        "fee_sats": getattr(shown, "fee_sats", None),
        "missing_basis": getattr(shown, "missing_basis", None),
        "missing_acquired": getattr(shown, "missing_acquired", None),
        "fmv": getattr(shown, "fmv", None),
        "donor_acquired": getattr(shown, "donor_acquired", None),
        "donor_always_long": None if always is None else _yes(always),
    }


def _parts(trail: AuditTrail) -> Iterable[Sequence[object]]:
    """One row per lot part an event moved: a disposal's allocation, a gift's lot, a transfer's moved
    part, a lot it created, a received coin's draw, a replaced lot or a lot an opening allocation made
    (`allocated`; its stated method, user text, is the events list's, not the trail's); and one row for an
    acquisition,
    whose lot is the event itself. Each row carries what the JSON trail shows of its event and part."""
    names = [c.name for c in _PARTS]
    for m in trail.movements:
        e = m.event
        head = _head(m)
        rows: list[dict[str, object]] = []
        for a in m.allocations:
            rows.append(_part("allocation", a.lot, a.sats, a.basis, a.acquired) | _allocation(a))
        for g in m.gifts:
            basis = None if g.unknown_basis else g.basis
            rows.append(
                _part("gift", g.lot, g.sats, basis, g.acquired) | {"always_long": _yes(g.always_long)}
            )
        for mv in m.moves:
            moved = {
                "into": mv.into,
                "part_account": mv.to,
                "carried_fee": mv.carried_fee,
                "carried_from": _from(mv.carried_from),
            }
            rows.append(_part("moved", mv.lot, mv.sats, mv.basis, mv.acquired) | moved)
        for kind, lots in (("created", m.created), ("replaced", m.replaced)):
            for lot in lots:
                basis = None if lot.unknown_basis else lot.basis
                rows.append(_part(kind, lot.id, lot.sats, basis, lot.acquired) | _created(lot))
        for i, p in enumerate(getattr(e, "lots", ()), start=1):  # an opening allocation's (ADR 0008 §6)
            allocated = {
                "always_long": _yes(p.always_long),
                "loss_basis": p.loss_basis,
                # a gift's loss basis runs from when it was received, as the engine's lot's `loss_from`
                "loss_from": None if p.loss_basis is None else p.received,
                "received": p.received,  # a gift's: when it reached the user, its FIFO place
            }
            rows.append(_part("allocated", f"{e.id}@{i}", p.sats, p.basis, p.acquired) | allocated)
        for d in m.draws:  # onto that coin
            rows.append(_part("drawn", d.lot, d.sats, None, None) | {"into": d.outpoint})
        if not rows:
            basis = getattr(e, "basis", None)
            kind = "acquired" if hasattr(e, "basis") else "none"
            # the lot's own date: a received gift's lot takes the donor's (ADR 0011), as the engine does
            acquired = getattr(e, "donor_acquired", None) or e.on
            rows.append(_part(kind, e.id, e.sats, basis, acquired))
        for row in rows:
            yield [(head | row).get(n) for n in names]


def _rows_audit(r: AuditTrail) -> list[Rendered]:
    """The lot parts, then the pool lots no coin holds at the end (ADR 0041 §4), then what the engine
    doesn't record yet, as the JSON route lists them."""
    pool = render(
        [Column("pool_account", T), Column("pool_lot", T), Column("sats", INT)],
        ([p.account, p.lot, p.sats] for p in r.pool),
    )
    unrecorded = render([Column("not_recorded", T)], ([line] for line in r.not_recorded))
    return [render(_PARTS, _parts(r)), _opening_differs(r), pool, unrecorded]


def _opening_differs(r: AuditTrail) -> Rendered:
    """The opening allocations' warning (ADR 0008 §6): for each acquisition date (and inheritance, a
    gift's dates), the sats and basis allocated against those replaced, where they differ, as the JSON
    route's `opening_differs`. Its late warning is the envelope's (`opening_late`)."""
    return render(
        [
            Column("differs_acquired", DAY),
            Column("always_long", T),
            Column("loss_from", DAY, optional=True),
            Column("fifo_place", DAY, optional=True),
            Column("gift", T),
            Column("unknown_basis_replaced", T),
            Column("allocated_sats", INT),
            Column("allocated_basis", D),
            Column("allocated_loss_basis", D),
            Column("replaced_sats", INT),
            Column("replaced_basis", D),
            Column("replaced_loss_basis", D),
        ],
        (
            [
                d.acquired,
                _yes(d.always_long),
                d.loss_from,
                d.fifo,
                _yes(d.gift),
                _yes(d.unknown),
                d.allocated_sats,
                d.allocated_basis,
                d.allocated_loss_basis,
                d.replaced_sats,
                d.replaced_basis,
                d.replaced_loss_basis,
            ]
            for d in r.opening_differs
        ),
    )


def _maybe_yes(part: Any, name: str) -> str | None:
    value = getattr(part, name, None)
    return None if value is None else _yes(value)


def _late(report: Any) -> Rendered:
    """Every late warning with the standing method's figures it is judged against (ADR 0008 §4, ADR
    0040): one row per part the standing method would have used, with what the JSON route's `late`
    shows of it: an allocation's lot bases and Form 8949 inputs, a fee carry, a gift's always-long flag."""
    rows: list[list[object]] = []
    for late in report.late:
        head = [late.disposal, _at(late.identified_at), _yes(late.replayed)]
        for p in late.standing:
            proceeds = getattr(p, "proceeds", None)
            unknown = getattr(p, "unknown_basis", False)
            rows.append(
                [
                    *head,
                    "moved" if hasattr(p, "into") else ("allocation" if proceeds is not None else "gift"),
                    p.lot,
                    getattr(p, "into", None),
                    p.sats,
                    None if unknown else p.basis,
                    p.acquired,
                    proceeds,
                    getattr(p, "to", None),  # a moved part's destination account
                    getattr(p, "disposed", None),  # an allocation's sale date and term (ADR 0040)
                    _term(p.long_term) if hasattr(p, "long_term") else None,
                    getattr(p, "rule", None),
                    getattr(p, "lot_basis", None),
                    getattr(p, "lot_loss_basis", None),
                    _maybe_yes(p, "inherited"),
                    _maybe_yes(p, "bought"),
                    getattr(p, "carried_fee", None),  # fee sats whose basis it carries (ADR 0043)
                    _from(getattr(p, "carried_from", ())),
                    _maybe_yes(p, "always_long"),  # a gift's
                ]
            )
    return render(
        [
            Column("late_event", T),
            Column("identified_at", T),
            Column("replayed", T),
            Column("standing_part", T),
            Column("lot", T),
            Column("into", T, optional=True),
            Column("sats", INT),
            Column("basis", D, optional=True),
            Column("acquired", DAY),
            Column("proceeds", D, optional=True),
            Column("to_account", T, optional=True),
            Column("disposed", DAY, optional=True),
            Column("term", T, optional=True),
            Column("rule", T, optional=True),
            Column("lot_basis", D, optional=True),
            Column("lot_loss_basis", D, optional=True),
            Column("inherited", T, optional=True),
            Column("bought", T, optional=True),
            Column("carried_fee", INT, optional=True),
            Column("carried_from", T, optional=True),
            Column("always_long", T, optional=True),
        ],
        rows,
    )


def _recorded_time(e: Any) -> str | None:
    """A disposal's or transfer's recorded time (ADR 0046 §2), as the JSON trail shows it; None for an
    acquisition or an allocation, which no choice of lots is judged against."""
    if not isinstance(e, Disposal | Transfer):
        return None
    return _at(recorded_time(e))


def _stopped_at(stopped: str) -> str:
    """Where the late-choice replay stopped, as the JSON report names it: a stored event, a received
    coin by its outpoint, or an unnamed wallet transaction by its txid (their engine ids name no stored
    event; ADR 0041 §2, §4)."""
    if stopped.startswith(RECEIVED):
        return f"received coin {stopped.removeprefix(RECEIVED)}"
    if stopped.startswith(UNNAMED):  # a wallet transaction no stored event names (ADR 0041 §2)
        return f"transaction {stopped.removeprefix(UNNAMED)}"
    return f"event {stopped}"


def _envelope(out: Report[Any], report: Any, param: int | date) -> Rendered:
    """The `field,value` part every CSV export ends with (PLAN §8, T-503, T-507); `report` is the built
    report, never `Blocked`."""
    fields: list[tuple[str, str]] = [
        (
            "as_of" if isinstance(param, date) else "tax_year",
            str(param) if isinstance(param, int) else param.isoformat(),
        ),
        ("app_version", out.app_version),
        ("ruleset", out.ruleset),
        ("input_hash", out.input_hash),
        ("input_hash_format", str(out.input_hash_format)),
        ("time_zone", out.settings.time_zone),
        ("confirmations", str(out.settings.confirmations)),
    ]
    for a in out.settings.accounts:
        fields.append(
            (
                f"account {a.id}",
                f"kind={a.kind}; standing_method={a.standing_method or 'none'};"
                f" automatic={_yes(a.automatic)}; issues_1099da={_yes(a.issues_1099da)}",
            )
        )
    fields += [("position", p) for p in report.positions]
    fields += [("stale_choice", f"event {s.event}: {s.warning}") for s in out.stale]
    if report.replay_stopped is not None:
        fields.append(("late_choice_replay_stopped_at", _stopped_at(report.replay_stopped)))
    fields += [("late_choice", f"event {late.disposal}") for late in report.late]
    for w in out.opening_late:  # an opening allocation recorded late (T-508), on every report
        first = "the 2025 return's due date" if w.first is None else _stopped_at(w.first)
        fields.append(
            (
                "opening_late",
                f"event {w.event}: recorded {_at(w.recorded_at)}, deadline {_at(w.deadline)} ({first})",
            )
        )
    fields += [("automatic_unused_choice", f"event {i}") for i in out.automatic]
    fields += [("unsupported", u) for u in out.unsupported]
    return render([Column("field", T), Column("value", T)], fields)


_CSV: Final[dict[type, Callable[[Any], list[Rendered]]]] = {
    Form8949: _rows_8949,
    IncomeSummary: _rows_income,
    YearSummary: _rows_summary,
    Holdings: _rows_holdings,
    AuditTrail: _rows_audit,
}


def csv_of(out: Report[Any], param: int | date) -> Rendered:
    """A built report as CSV: its parts, then the envelope. Refused while it is blocked."""
    if isinstance(out.report, Blocked):
        raise ExportBlocked(out)
    try:
        parts = _CSV[type(out.report)](out.report)
        return join(*parts, _late(out.report), _envelope(out, out.report, param))
    except ExportError as e:  # a value the CSV can't take: a bug, never a cell's text (T-403)
        raise ImportRefused(f"the report couldn't be rendered as CSV ({e})") from None


class Exports:
    """Writes rendered exports under `<data>/exports/`, refused once `stopping()` (shutdown) is true."""

    def __init__(
        self,
        data_dir: DataDir,
        stopping: Callable[[], bool],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._data_dir = data_dir
        self._stopping = stopping
        self._clock = clock

    def export(self, which: Which, param: int | date, fmt: Format, rendered: Rendered) -> Export:
        """The export as a download: its name, media type and text (nothing is written)."""
        return Export(name(which, param, self._clock(), fmt), CSV if fmt == "csv" else JSON, rendered.text)

    def save(self, which: Which, param: int | date, fmt: Format, rendered: Rendered) -> str:
        """Write the export under `<data>/exports/`; its name."""
        at = self._clock()
        for attempt in range(1, _TAKEN_TRIES + 1):
            chosen = name(which, param, at, fmt, attempt)
            try:
                write_export(self._data_dir, chosen, rendered, stopping=self._stopping)
            except ExportError as e:
                if str(e) != _TAKEN:
                    raise
                continue
            return chosen
        raise ExportError(_ALL_TAKEN)

    @staticmethod
    def json_of(out: Report[Any], body: dict[str, Any]) -> Rendered:
        """The audit trail's JSON export: `body`, the JSON route's reply. Refused while it is blocked."""
        if isinstance(out.report, Blocked):
            raise ExportBlocked(out)
        return render_json(body)
