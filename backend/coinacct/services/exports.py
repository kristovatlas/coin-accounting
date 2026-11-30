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
8949, its box totals; for the audit trail, the pool lots no coin holds and what the engine doesn't
record yet) come a `late` part, every late choice with the standing method's figures it is judged
against (ADR 0040), and a part of `field,value` rows: the report's parameter, the app version, the
rule set, the input hash and its format, the time zone, the confirmation threshold and each
account's settings, every stated position, every stale choice's warning, a stopped late-choice
replay, each choice automatic mode set aside, and the situations the app doesn't handle. Each part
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
from coinacct.services.reports import (
    AuditTrail,
    Blocked,
    Form8949,
    Holdings,
    IncomeSummary,
    Report,
    YearSummary,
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
    Column("event", T),
    Column("account", T, optional=True),
    Column("kind", T),
    Column(
        "leaving_kind", T, optional=True
    ),  # a wallet transaction's leaving event: sell, spend, gift_out, ...
    Column("on", DAY),
    Column("txid", T, optional=True),
    Column("method", T, optional=True),
    Column("stale_choice", T),
    Column("standing_order", T),  # FIFO was the account's standing order, not the fallback
    Column("ignored_by_automatic", T),  # automatic mode set the stored choice aside (ADR 0021 §1)
    Column("picks", T, optional=True),  # the user's choice of lots the engine applied: lot:sats;...
    Column("identified_at", T, optional=True),  # and when it was made
    Column("late_choice", T),  # the choice was late: the `late` part has the standing method's figures
    Column("dropped_picks", T, optional=True),  # a stale choice, which wasn't used
    Column("dropped_at", T, optional=True),
    Column("part", T),
    Column("lot", T),
    Column("into", T, optional=True),
    Column("sats", INT),
    Column("basis", D, optional=True),
    Column("acquired", DAY, optional=True),  # a pool draw's is its lot's, not repeated here
    Column("proceeds", D, optional=True),
    Column("carried_fee", INT, optional=True),  # fee sats whose basis this part carries (ADR 0043)
    Column("carried_from", T, optional=True),  # the lots that fee basis came from: lot;lot
]


def _picks(picks: Sequence[Any] | None) -> str | None:
    return None if picks is None else ";".join(f"{p.lot}:{p.sats}" for p in picks)


def _at(at: datetime | None) -> str | None:
    return None if at is None else at.astimezone(UTC).isoformat()


def _from(lots: Sequence[str]) -> str | None:
    return ";".join(lots) or None


def _parts(trail: AuditTrail) -> Iterable[Sequence[object]]:
    """One row per lot part an event moved: a disposal's allocation, a gift's lot, a transfer's moved
    part, a lot it created, a received coin's draw or a replaced lot; and one row for an acquisition,
    whose lot is the event itself."""
    for m in trail.movements:
        e = m.event
        # a coin-traced wallet's transaction is shown as its leaving event, as the JSON route shows it
        # (ADR 0041 §2): the stored event's id, and its kind beside `wallet_tx`
        leaving = getattr(e, "leaving", None)
        shown = e if leaving is None else leaving
        head = [
            shown.id,
            getattr(shown, "account", None),
            m.kind,
            None if leaving is None else leaving.kind,
            e.on,
            m.txid,
            m.method,
            _yes(m.stale),
            _yes(m.standing_order),
            _yes(m.ignored_by_automatic),
            _picks(getattr(shown, "picks", None)),
            _at(getattr(shown, "identified_at", None)),
            _yes(m.late is not None),
            _picks(m.dropped_picks),
            _at(m.dropped_at),
        ]
        for a in m.allocations:
            yield [
                *head,
                "allocation",
                a.lot,
                None,
                a.sats,
                a.basis,
                a.acquired,
                a.proceeds,
                a.carried_fee,
                _from(a.carried_from),
            ]
        for g in m.gifts:
            basis = None if g.unknown_basis else g.basis
            yield [*head, "gift", g.lot, None, g.sats, basis, g.acquired, None, None, None]
        for mv in m.moves:
            yield [
                *head,
                "moved",
                mv.lot,
                mv.into,
                mv.sats,
                mv.basis,
                mv.acquired,
                None,
                mv.carried_fee,
                _from(mv.carried_from),
            ]
        for part, lots in (("created", m.created), ("replaced", m.replaced)):
            for lot in lots:
                basis = None if lot.unknown_basis else lot.basis
                yield [*head, part, lot.id, None, lot.sats, basis, lot.acquired, None, None, None]
        for d in m.draws:
            yield [*head, "drawn", d.lot, d.outpoint, d.sats, None, None, None, None, None]  # onto that coin
        if not (m.allocations or m.gifts or m.moves or m.created or m.replaced or m.draws):
            basis = getattr(e, "basis", None)
            kind = "acquired" if hasattr(e, "basis") else "none"
            yield [*head, kind, e.id, None, e.sats, basis, e.on, None, None, None]


def _rows_audit(r: AuditTrail) -> list[Rendered]:
    """The lot parts, then the pool lots no coin holds at the end (ADR 0041 §4), then what the engine
    doesn't record yet, as the JSON route lists them."""
    pool = render(
        [Column("pool_account", T), Column("pool_lot", T), Column("sats", INT)],
        ([p.account, p.lot, p.sats] for p in r.pool),
    )
    unrecorded = render([Column("not_recorded", T)], ([line] for line in r.not_recorded))
    return [render(_PARTS, _parts(r)), pool, unrecorded]


def _late(report: Any) -> Rendered:
    """Every late warning with the standing method's figures it is judged against (ADR 0008 §4, ADR
    0040): one row per part the standing method would have used, as the JSON route's `late` lists."""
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
        ],
        rows,
    )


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
        fields.append(("late_choice_replay_stopped_at", f"event {report.replay_stopped}"))
    fields += [("late_choice", f"event {late.disposal}") for late in report.late]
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
