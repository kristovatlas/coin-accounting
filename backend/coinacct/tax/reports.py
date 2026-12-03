"""Report builders: pure functions from the engine's result to report rows (PLAN §8; ADR 0011, ADR 0040,
ADR 0043; T-510). They return values; the CSV writing and the report envelope are the caller's. The
free text in them (`Row.override_reason`, `Row.disposal` and `Row.lot`, `Row.review`, `BrokerFee.description`,
`IncomeRow.event` and `IncomeRow.source`, `Holding.lot` and `Holding.account`, every `replay_stopped`,
the ids in every `late`, every `Movement`'s event, records and dropped picks (an opening allocation's
stated method among them), and whatever the caller passes as `blocking`) is the user's or an import's: the
CSV writer must escape it against formula injection (T-702). What every report embeds besides the rule
set and the stated positions (PLAN §8, T-503, T-507), the app version, the settings, the unsupported
situations and the input hash, is the envelope `services.reports` adds, on a blocked report too. A
blocking condition of any year blocks every year's report (PLAN §7).

**Form 8949** (`form_8949`): one row per allocation of a sale or spend in the tax year, the engine's
lot-by-lot figures. A gift given never has a row, and neither does a fee: the engine makes no
allocation for either (ADR 0011, ADR 0043). The box is chosen per disposal from the tax year, whether
a Form 1099-B (2024 and earlier) or 1099-DA (2025 and later) reports it, and whether that form reports
its basis (`tax/rules`), or the user's override, whose reason the row carries. The caller says how each
disposal was made (`Sale`); `Sale.default` gives ADR 0011's defaults:
- an on-chain disposal (from a wallet, or sent straight from an exchange with no 1099-DA reporting it,
  ADR 0043): not reported, so C/F through 2024 and I/L from 2025
- an exchange sale: from 2025 reported without basis, H/K, including coins deposited from outside,
  which brokers treat as noncovered; G/J only for covered coins (bought in that exchange account from
  2026-01-01, a buy in that account), when the caller marks a reported basis; through 2024, C/F unless a
  1099-B reported it

A row of an inherited lot reads "INHERITED" in column (b) instead of a date (`Row.inherited`).

**Income** (`income_summary`): each `income` acquisition in the tax year, with its USD FMV at receipt
(its basis, which is also ordinary income) and the source the caller names (PLAN §8).

**Year summary** (`year_summary`): the tax year's realized short- and long-term proceeds, basis and
gain, from the same allocations as Form 8949. **Holdings** (`holdings`): the lots an engine run up to a
date left, each with its basis, its holding periods on that date and, given a price, its value and
unrealized gain (a gift's by its dual basis: a gain over the donor's basis, a loss under the FMV at the
gift with the gift date's holding period, none between), and each lot's part on each coin a
coin-traced wallet holds, with its share of the lot's bases (`HeldCoin`, for the sell planner). Every
one of them is blocked as Form 8949 is, and carries the rule set, the stated positions, the late
warnings and a stopped replay.

**Audit trail** (`audit_trail`; PLAN §8, T-503): every event of the tax year in the engine's order, each
with the lot movements the engine recorded for it, from `Result` alone (`Movement`): an acquisition's
lot; a sale's or spend's allocations with the fee sats each carries and the lots they came from (ADR
0043); a gift's records; a transfer's moved parts, with their fee carries, and a lot it created for
unrecorded sats (ADR 0009); a received coin's pool draws (ADR 0041 §4); the lots an opening
allocation replaced (ADR 0008 §6); and where a consolidation's or a wallet gift's fee basis went
(ADR 0043, #293). A disposal or transfer says how its lots were chosen (FIFO, the
user's identification, or a wallet transaction's coins), whether FIFO was the account's standing
order or the fallback, whether the choice was late (ADR 0008 §4, with the standing method's figures,
ADR 0040), whether the caller dropped it as stale and FIFO was taken (ADR 0044), with the dropped
choice's picks and time, and whether automatic mode set the stored choice aside (ADR 0021 §1). Each
event carries the txid the caller gives for it (a wallet transaction its own). The trail also
carries every late warning, a stopped replay, a late or differing opening allocation (T-508), the
pool lots left over (ADR 0041 §4), and what `Result` doesn't record yet (`NOT_RECORDED`). It is
blocked as Form 8949 is, so the blocking items are the `Blocked` reply's.

**Blocked:** a report isn't built while anything blocks (ADR 0009, ADR 0041 §3, ADR 0043; PLAN §7):
the engine's blocking conditions (unknown basis, missing lots), and those only the caller knows of,
which it must pass (`blocking`): coin tracing's blocks until the engine traces wallets, unconfirmed
transactions and the reorg review queue (T-207, T-506), ADR 0043's unsupported fee cases. `Blocked`
lists them all. A late lot identification only warns (T-508): its rows are flagged, with whether the
replay judged it (ADR 0040); the report lists every late warning, a transfer's too, since a late
withdrawal choice shapes later rows; and a stopped late-choice replay is shown.

**Review flags:** where the caller gives a disposal's broker figures (`Broker`: what its 1099-B or
1099-DA reports), the rows are flagged when the proceeds, basis or acquisition date differ from the
app's (ADR 0011; Notice 2026-20), which covers an exchange sale whose fee was taken in BTC (its gross
proceeds differ from the broker's net). A fee the broker lists as a sale of its own (`BrokerFee`) is
listed for review (ADR 0043). Rule sets cover 2013 to 2026; other years raise.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Final, Literal

from coinacct.domain.chain import SATS_PER_BTC
from coinacct.domain.money import add, share, signed_usd, subtract, usd, value_of
from coinacct.tax.engine import (
    UNRECORDED,
    Acquisition,
    Allocation,
    Disposal,
    Drawn,
    EngineError,
    Event,
    FeeBasis,
    GiftGiven,
    LateIdentification,
    LateOpening,
    Lot,
    Moved,
    OpeningAllocation,
    OpeningDiffers,
    Pick,
    PoolLot,
    Received,
    Result,
    Transfer,
    WalletTx,
    long_term,
)
from coinacct.tax.rules import BOXES, RULESET, Box, box, rules_for, y2024

type Channel = Literal["exchange", "onchain"]

SHORT_BOXES: Final[frozenset[str]] = frozenset("ABCGHI")
BASIS_BOXES: Final[frozenset[str]] = frozenset("ADGJ")  # the boxes of sales a form reports with basis
ZERO: Final = Decimal("0.00")
COVERED_FROM: Final = date(2026, 1, 1)  # a digital asset bought from then is covered (ADR 0011)
# The stated tax positions every report prints (PLAN §8), by the ADR that records each
POSITIONS: Final[tuple[str, ...]] = (
    "ADR 0008: lots are identified per account; in a self-custody wallet the coins spent identify them.",
    "ADR 0009: a gift received has a dual basis; an unknown basis blocks reports until entered.",
    "ADR 0040: a late lot choice is judged against a full replay with every late choice disregarded.",
    "ADR 0041: in a coin-traced self-custody wallet, the coins a transaction spends identify its lots,"
    " oldest first inside a coin; an account that isn't coin-traced is figured by its FIFO order.",
    "ADR 0052: within one lot, a traced transaction spends the sats a link placed before those drawn"
    " from the wallet's pool, so a coin-traced wallet's 2025 opening allocation replaces the drawn sats"
    " left on its coins and keeps the linked ones (ADR 0041 §5).",
    "ADR 0043: a network fee, or a BTC fee an exchange takes, is never a taxable event and has no Form"
    " 8949 row of its own.",
    "ADR 0043, sales and spends: Treasury's 2024 broker regulations charge a sale's transaction costs to"
    " the sale (Treas. Reg. §1.1001-7(b)(2)), and their basis rules' example treats other digital assets"
    " used to pay such costs as themselves disposed of (§1.1012-1(h)). Instead, the app adds the fee's"
    " basis to the sale and reports no separate row. For a lot with one basis the total gain is the"
    " same; only the separate fee row is missing. It can differ when the fee's basis joins another lot's"
    " row (it takes that row's holding period) or comes from a gift lot with two bases (the lower basis"
    " moves).",
    "ADR 0043, buys: a BTC fee line tied to a buy is treated as withheld from the coins bought, so it"
    " takes no older lot.",
    "ADR 0043, transfers, deposits and withdrawals: no guidance squarely addresses a fee when bitcoin moves"
    " between one's own accounts. The app treats it as a non-taxable cost: its basis stays with the"
    " coins. When the fee's lot has no row or fragment at the destination, its basis joins the oldest one"
    " and takes that holding period.",
    "ADR 0043, gifts: the fee's cost isn't recovered.",
    "ADR 0043, brokers: a broker's proceeds on Form 1099-DA are net of transaction costs, and a 1099-DA may"
    " list a fee as a sale. On an exchange sale with a fee taken in BTC, the app's proceeds are gross,"
    " with the fee's basis added instead. The total gain is the same for a one-basis lot, but the row's"
    " proceeds and basis differ from the broker's, and the report's comparison with broker figures flags"
    " each such row, and any fee the broker lists, for review.",
)


@dataclass(frozen=True)
class Broker:
    """What a Form 1099-B or 1099-DA reports for a disposal, as the user entered or imported it: its
    proceeds and, where reported, its basis and acquisition date. The report flags the disposal's rows
    where these differ from the app's figures (ADR 0011; Notice 2026-20 lets the two differ)."""

    proceeds: Decimal
    basis: Decimal | None = None
    acquired: date | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.proceeds, Decimal) or not isinstance(self.basis, Decimal | None):
            raise EngineError("a broker's figures are USD Decimals")
        try:
            signed_usd(self.proceeds)
            if self.basis is not None:
                usd(self.basis)
        except (TypeError, ValueError) as e:
            raise EngineError(f"a broker's figures are USD Decimals: {e}") from None
        if self.acquired is not None and type(self.acquired) is not date:
            raise EngineError("a broker's acquisition date is a date")


@dataclass(frozen=True)
class BrokerFee:
    """A fee a broker's 1099-DA lists as a sale of its own (ADR 0043): no row of the app's, so the
    report lists it for review."""

    description: str
    sold: date
    proceeds: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.description, str) or type(self.sold) is not date:
            raise EngineError("a broker's fee row has its description and date")
        if not isinstance(self.proceeds, Decimal):
            raise EngineError("a broker's figures are USD Decimals")
        try:
            signed_usd(self.proceeds)
        except ValueError as e:
            raise EngineError(f"a broker's figures are USD Decimals: {e}") from None


@dataclass(frozen=True)
class Sale:
    """How a disposal was made, for its box: whether a 1099-B or 1099-DA reports it (`reported`) and
    its basis (`basis_reported`). `override_short`/`override_long` replace the box of its short- and
    long-term rows, with the user's `reason` (ADR 0011)."""

    channel: Channel
    reported: bool
    basis_reported: bool = False
    override_short: Box | None = None
    override_long: Box | None = None
    reason: str | None = None
    broker: Broker | None = None  # the form's figures, when the user has them

    def __post_init__(self) -> None:
        if self.channel not in ("exchange", "onchain"):
            raise EngineError(f"a sale's channel is exchange or onchain, not {self.channel!r}")
        if self.basis_reported and not self.reported:
            raise EngineError("basis is reported only on a form that reports the sale")
        if self.reason is not None and not isinstance(self.reason, str):
            raise EngineError("an override's reason is text")
        if type(self.reported) is not bool or type(self.basis_reported) is not bool:
            raise EngineError("a sale's reported and basis_reported are True or False")
        if self.broker is not None and (not isinstance(self.broker, Broker) or not self.reported):
            raise EngineError("broker figures are a Broker, for a sale a form reports")
        if self.broker is not None and self.broker.basis is not None and not self.basis_reported:
            raise EngineError("a broker's basis is given only for a form that reports basis")
        overridden = self.override_short is not None or self.override_long is not None
        if overridden != (isinstance(self.reason, str) and bool(self.reason.strip())):
            raise EngineError("an overridden box records the user's reason, and only then")

    @staticmethod
    def default(channel: Channel, tax_year: int) -> Sale:
        """ADR 0011's default: an exchange sale is reported (without basis) from 2025; an on-chain
        disposal, and an exchange sale through 2024, aren't. (An on-chain sale sent straight from an
        exchange that a 1099-DA reports anyway is `Sale("onchain", reported=True)`: ADR 0043.)"""
        rules_for(tax_year)
        return Sale(channel, reported=channel == "exchange" and tax_year > y2024.LAST_YEAR)


@dataclass(frozen=True)
class Row:
    """A Form 8949 row: (a) `description`, (b) `acquired` ("INHERITED" where `inherited`), (c) `sold`,
    (d) `proceeds`, (e) `basis`, (f)/(g) none (no adjustments are made), (h) `gain`; with its box, term
    and the allocation it is."""

    box: Box
    description: str
    acquired: date
    sold: date
    proceeds: Decimal
    basis: Decimal
    gain: Decimal
    long_term: bool
    disposal: str
    lot: str
    late: bool = False  # the disposal's lot choice was late and differs from the standing method's
    late_replayed: bool | None = None  # judged in the replay (False: after it stopped, ADR 0040)
    override_reason: str | None = None
    inherited: bool = False  # (b) reads "INHERITED" (Instructions for Form 8949, column (b))
    review: tuple[str, ...] = ()  # why to check the row against the broker's figures


@dataclass(frozen=True)
class Total:
    """A box's totals, for Schedule D (the sum of its rows)."""

    box: Box
    rows: int
    proceeds: Decimal
    basis: Decimal
    gain: Decimal


@dataclass(frozen=True)
class Form8949:
    tax_year: int
    rows: tuple[Row, ...]
    totals: tuple[Total, ...]
    replay_stopped: str | None  # the event the late-choice replay stopped at (ADR 0040), or None
    late: tuple[LateIdentification, ...] = ()  # every late warning of the run, any year's, a transfer's too
    broker_fees: tuple[BrokerFee, ...] = ()  # the year's fees the broker lists as sales: for review
    ruleset: str = RULESET
    positions: tuple[str, ...] = POSITIONS


@dataclass(frozen=True)
class Blocked:
    """No report: the blocking conditions, which the user resolves first."""

    blocking: tuple[object, ...]


def form_8949(
    result: Result,
    sales: Mapping[str, Sale],
    tax_year: int,
    *,
    blocking: Sequence[object],
    broker_fees: Sequence[BrokerFee] = (),
) -> Form8949 | Blocked:
    """The tax year's Form 8949 rows and box totals, or why it can't be built: the engine's blocking
    conditions and the caller's (`blocking`, see the module docstring)."""
    rules_for(tax_year)
    if not isinstance(blocking, tuple | list):
        raise EngineError("blocking is a list or tuple of the caller's blocking conditions")
    if result.blocking or blocking:
        return Blocked((*result.blocking, *blocking))
    this_year = {a.disposal for a in result.allocations if a.disposed.year == tax_year}
    for disposal, sale in sales.items():
        if not isinstance(sale, Sale):
            raise EngineError(f"disposal {disposal!r}: its facts are a Sale")
        if disposal in this_year:  # another year's sale is checked in that year's report
            _check_overrides(disposal, sale, tax_year)
    late = {w.disposal: w for w in result.late}
    rows: list[Row] = []
    for a in result.allocations:
        if a.disposed.year != tax_year:
            continue
        facts = sales.get(a.disposal)
        if facts is None:
            raise EngineError(f"disposal {a.disposal!r}: a sale's channel and forms are needed for its box")
        rows.append(_row(a, facts, tax_year, late.get(a.disposal)))
    rows = _reviewed(rows, sales)
    rows.sort(key=lambda r: (r.box, r.sold, r.disposal, r.acquired, r.lot))
    if not isinstance(broker_fees, tuple | list) or not all(isinstance(f, BrokerFee) for f in broker_fees):
        raise EngineError("a broker's fee rows are a list or tuple of BrokerFees")
    fees = tuple(f for f in broker_fees if f.sold.year == tax_year)
    return Form8949(tax_year, tuple(rows), _totals(rows), result.replay_stopped, tuple(result.late), fees)


def describe(sats: int) -> str:
    """Form 8949's (a): the amount and the property, "0.12345678 BTC" (from the integer sats, so no
    Decimal context can round it)."""
    whole, rest = divmod(sats, SATS_PER_BTC)
    return f"{whole}.{rest:08d} BTC"


def _row(a: Allocation, sale: Sale, tax_year: int, late: LateIdentification | None) -> Row:
    override = sale.override_long if a.long_term else sale.override_short
    # a 1099-B through 2024 reports basis as it does; from 2025 a 1099-DA only for covered coins
    covered = sale.basis_reported and (tax_year <= y2024.LAST_YEAR or _covered(a))
    if override is None:
        chosen, reason = box(tax_year, a.long_term, sale.reported, covered), None
    else:
        chosen, reason = override, sale.reason
    return Row(
        chosen,
        describe(a.sats),
        a.acquired,
        a.disposed,
        a.proceeds,
        a.basis,
        a.gain,
        a.long_term,
        a.disposal,
        a.lot,
        late is not None,
        None if late is None else late.replayed,
        reason,
        a.inherited,
    )


def _covered(a: Allocation) -> bool:
    """Whether a row's lot can be a covered security, whose basis a 1099-DA reports: bought in that
    exchange account from 2026-01-01 (Treas. Reg. §1.6045-1(a)(15)(i)(J); ADR 0011). A lot moved in
    from another account, inherited, given, received as income or bought peer to peer is not."""
    return a.bought and a.acquired >= COVERED_FROM


def _check_overrides(disposal: str, sale: Sale, tax_year: int) -> None:
    """Both of a sale's overrides, whether or not it has rows of that term."""
    for chosen, is_long in ((sale.override_short, False), (sale.override_long, True)):
        if chosen is None:
            continue
        if not isinstance(chosen, str) or chosen not in BOXES or (chosen in SHORT_BOXES) == is_long:
            term = "long" if is_long else "short"
            raise EngineError(f"disposal {disposal!r}: box {chosen!r} isn't one for its {term}-term rows")
        if (chosen in "ABCDEF") != (tax_year <= y2024.LAST_YEAR):
            year = f"{tax_year}"
            raise EngineError(
                f"disposal {disposal!r}: box {chosen!r} isn't used for digital assets in {year}"
            )


def _reviewed(rows: list[Row], sales: Mapping[str, Sale]) -> list[Row]:
    """Flag the rows of each disposal whose broker figures differ from the app's: its proceeds in all,
    its basis in all where reported, and its acquisition date where reported (any row of another date
    differs) (ADR 0011, PLAN §8)."""
    by: dict[str, list[Row]] = {}
    for r in rows:
        by.setdefault(r.disposal, []).append(r)
    out: list[Row] = []
    for disposal, its in by.items():
        broker = sales[disposal].broker
        flags: list[str] = []
        if sales[disposal].basis_reported and not all(r.box in BASIS_BOXES for r in its):
            flags.append("the form reports basis, but these coins aren't covered: check the broker's box")
        if broker is not None:
            if _sum(r.proceeds for r in its) != broker.proceeds:
                flags.append("proceeds differ from the broker's")
            if broker.basis is not None and _sum(r.basis for r in its) != broker.basis:
                # Form 8949 instructions, columns (f) and (g): an incorrect reported basis takes code B
                flags.append("basis differs from the broker's: Form 8949 needs code B and the adjustment")
            if broker.acquired is not None and {r.acquired for r in its} != {broker.acquired}:
                flags.append("acquisition date differs from the broker's")
        out.extend(replace(r, review=tuple(flags)) for r in its)
    return out


def _sum(values: Iterable[Decimal]) -> Decimal:
    total = ZERO
    for v in values:
        total = add(total, v)
    return total


def _totals(rows: list[Row]) -> tuple[Total, ...]:
    out: dict[str, Total] = {}
    for r in rows:
        t = out.get(r.box, Total(r.box, 0, ZERO, ZERO, ZERO))
        out[r.box] = Total(
            r.box, t.rows + 1, add(t.proceeds, r.proceeds), add(t.basis, r.basis), add(t.gain, r.gain)
        )
    return tuple(out[b] for b in sorted(out))


@dataclass(frozen=True)
class IncomeRow:
    event: str
    received: date
    sats: int
    fmv: Decimal  # USD at receipt: ordinary income, and the lot's basis
    source: str | None  # who paid it (an employer, a pool), as the caller names it


@dataclass(frozen=True)
class IncomeSummary:
    tax_year: int
    rows: tuple[IncomeRow, ...]
    total: Decimal
    replay_stopped: str | None = None
    late: tuple[LateIdentification, ...] = ()  # every late warning: the report shows them all
    ruleset: str = RULESET
    positions: tuple[str, ...] = POSITIONS


def income_summary(
    events: Sequence[Event],
    result: Result,
    tax_year: int,
    *,
    blocking: Sequence[object],
    sources: Mapping[str, str] | None = None,
) -> IncomeSummary | Blocked:
    """The tax year's `income` acquisitions, by date, with their FMV and total (PLAN §8), or why it can't
    be built: `result` is the engine's run of every event (`events`, checked), whose blocking conditions
    of any year block it, as the caller's do (`blocking`, as for `form_8949`). `sources` names who paid
    each income event; a row the caller names no source for has none (`source` None)."""
    rules_for(tax_year)
    _check_blocking(blocking)
    _check_run(result, events)
    named = {} if sources is None else sources
    income = [e for e in result.events if isinstance(e, Acquisition) and e.kind == "income"]
    if not isinstance(named, Mapping) or not all(
        isinstance(k, str) and isinstance(v, str) and v for k, v in named.items()
    ):
        raise EngineError("sources maps income events to the names of who paid them")
    if not set(named) <= {e.id for e in income}:
        raise EngineError(
            f"sources names events that aren't income: {sorted(set(named) - {e.id for e in income})}"
        )
    if result.blocking or blocking:
        return Blocked((*result.blocking, *blocking))
    rows = [
        IncomeRow(e.id, e.on, e.sats, _usd(e.basis, e.id), named.get(e.id))
        for e in income
        if e.on.year == tax_year and e.basis is not None  # the engine refuses income without its FMV
    ]
    rows.sort(key=lambda r: (r.received, r.event))
    return IncomeSummary(
        tax_year, tuple(rows), _sum(r.fmv for r in rows), result.replay_stopped, tuple(result.late)
    )


@dataclass(frozen=True)
class Term:
    rows: int
    proceeds: Decimal
    basis: Decimal
    gain: Decimal


@dataclass(frozen=True)
class YearSummary:
    tax_year: int
    short: Term
    long: Term
    replay_stopped: str | None = None
    late: tuple[LateIdentification, ...] = ()  # every late warning, as on Form 8949
    ruleset: str = RULESET
    positions: tuple[str, ...] = POSITIONS


def year_summary(
    events: Sequence[Event], result: Result, tax_year: int, *, blocking: Sequence[object]
) -> YearSummary | Blocked:
    """The tax year's realized short- and long-term totals, from its sales' and spends' allocations, or
    why it can't be built (the engine's blocking conditions and the caller's, as for `form_8949`).
    `result` is the engine's run of every event (`events`, checked), so a block of any year blocks it.
    """
    rules_for(tax_year)
    _check_blocking(blocking)
    _check_run(result, events)
    if result.blocking or blocking:
        return Blocked((*result.blocking, *blocking))
    terms = {False: Term(0, ZERO, ZERO, ZERO), True: Term(0, ZERO, ZERO, ZERO)}
    for a in result.allocations:
        if a.disposed.year == tax_year:
            t = terms[a.long_term]
            gain = subtract(a.proceeds, a.basis)
            terms[a.long_term] = Term(
                t.rows + 1, add(t.proceeds, a.proceeds), add(t.basis, a.basis), add(t.gain, gain)
            )
    return YearSummary(tax_year, terms[False], terms[True], result.replay_stopped, tuple(result.late))


@dataclass(frozen=True)
class Holding:
    lot: str
    account: str
    acquired: date
    sats: int
    basis: Decimal  # the gain basis (a gift's donor basis)
    loss_basis: Decimal | None  # a gift's FMV at the gift, where lower
    loss_from: date | None  # and the gift date its holding period runs from
    long_term: bool  # the gain side's holding period on the date asked about
    loss_long_term: bool | None  # a gift's loss side's (None without a loss basis)
    value: Decimal | None  # at the price given, if any
    unrealized: Decimal | None  # gain over the gain basis, loss under the loss basis, none between


@dataclass(frozen=True)
class HeldCoin:
    """One lot's part on one coin a coin-traced wallet holds (ADR 0041), with that part's share of the
    lot's bases (`share`, by sats) and the lot's holding periods on the date asked about: what a sale of
    that coin alone would take, for the sell planner (PLAN M4). Each share is rounded to the cent on its
    own, as the engine's for a sale of that part, so a lot's shares on two or more coins may differ
    from its basis by up to half a cent per coin."""

    outpoint: str  # txid:vout
    lot: str
    sats: int
    basis: Decimal
    loss_basis: Decimal | None
    acquired: date  # the lot's: a gift's is the donor's, as the gain side's holding period runs
    long_term: bool
    loss_long_term: bool | None


@dataclass(frozen=True)
class Holdings:
    as_of: date
    rows: tuple[Holding, ...]
    replay_stopped: str | None = None
    late: tuple[LateIdentification, ...] = ()
    ruleset: str = RULESET
    positions: tuple[str, ...] = POSITIONS
    coins: tuple[HeldCoin, ...] = ()  # each coin's lots, in the engine's order


def holdings(  # noqa: PLR0913 - the events, both runs, the date, the price and the caller's blocks
    events: Sequence[Event],
    result: Result,
    upto: Result,
    as_of: date,
    price: Decimal | None = None,
    *,
    blocking: Sequence[object],
) -> Holdings | Blocked:
    """The lots `result` left, by account in the engine's order, with their holding periods on `as_of`
    and, given a USD price per BTC, their value and unrealized gain (a gift's by its dual basis), or why
    they can't be shown. `result` is the engine's run of every event (`events`), whose blocking conditions
    of any date block them, as the caller's do; `upto` is its run of the events up to `as_of`, whose lots
    are shown. Both are checked against `events`."""
    _check_blocking(blocking)
    if type(as_of) is not date:
        raise EngineError("holdings are as of a date")
    _check_run(result, events)
    if upto.events != tuple(e for e in events if e.on <= as_of):
        raise EngineError(f"upto is the engine's run of the events up to {as_of}: it took others")
    btc = None if price is None else _usd(price, "the price")
    if btc is not None and btc == ZERO:
        raise EngineError("the price: a BTC price is at least a cent")
    if result.blocking or blocking:
        return Blocked((*result.blocking, *blocking))
    rows: list[Holding] = []
    for lot in upto.holdings:
        value = None if btc is None else _value(lot.id, lot.sats, btc)
        # the FMV side runs from the gift date alone: a donor's long-term status (an inheritance) carries
        # over only with the donor's basis (Treas. Reg. §1.1223-1(b)), as the engine figures a sale
        loss_long = None if lot.loss_from is None else long_term(lot.loss_from, as_of)
        rows.append(
            Holding(
                lot.id,
                lot.account,
                lot.acquired,
                lot.sats,
                lot.basis,
                lot.loss_basis,
                lot.loss_from,
                lot.always_long or long_term(lot.acquired, as_of),
                loss_long,
                value,
                None if value is None else _unrealized(value, lot.basis, lot.loss_basis),
            )
        )
    rows.sort(key=lambda h: h.account)  # stable: each account's lots stay in the engine's order
    shown = {h.lot: h for h in rows}
    on_coins: dict[str, int] = {}  # each lot's sats on coins so far
    coins: list[HeldCoin] = []
    for c in upto.coins:
        held = shown.get(c.lot)
        on_coins[c.lot] = on_coins.get(c.lot, 0) + c.sats
        if held is None or c.sats <= 0 or on_coins[c.lot] > held.sats:
            raise EngineError(f"coin {c.outpoint}: its lot {c.lot!r} isn't held with {c.sats} sats")
        loss = None if held.loss_basis is None else share(held.loss_basis, c.sats, held.sats)
        part = share(held.basis, c.sats, held.sats)
        coins.append(
            HeldCoin(
                c.outpoint, c.lot, c.sats, part, loss, held.acquired, held.long_term, held.loss_long_term
            )
        )
    return Holdings(as_of, tuple(rows), upto.replay_stopped, tuple(upto.late), coins=tuple(coins))


def _unrealized(value: Decimal, basis: Decimal, loss_basis: Decimal | None) -> Decimal:
    """The gain or loss a sale at `value` would give: against the gain basis, or for a gift worth less
    than its loss basis against that, and none between the two (ADR 0009; IRC §1015(a))."""
    if loss_basis is None or value >= basis:
        return subtract(value, basis)
    if value < loss_basis:
        return subtract(value, loss_basis)
    return ZERO


type Method = Literal["fifo", "specific_identification", "coins"]

# What the audit trail can't show yet, because the engine's `Result` doesn't carry it (PLAN §8): every
# trail lists these, so a reader knows the trail isn't the whole record.
NOT_RECORDED: Final[tuple[str, ...]] = (
    "the basis a sale's, spend's or transfer's fee carry moved, apart from the row's or part's own basis,"
    " and, from a gift's lot, which of its two bases moved (ADR 0043); for a consolidation's fee that joins"
    " another lot, the gift lot's other basis",
    "which of the trail's entries a coin tracing record entered after the fact affects: the records"
    " themselves are listed with the trail (`after_the_fact`, ADR 0041 §5)",
)


@dataclass(frozen=True)
class Movement:
    """One event of the tax year, as the engine took it (`event`), with the lot movements it made: a
    disposal's allocations (fee carries included, `carried_fee` and `carried_from`, ADR 0043) or a gift's
    records; a transfer's moved parts and the lot it created for unrecorded sats (ADR 0009); a received
    coin's draws from its wallet's pool (ADR 0041 §4); the lots an opening allocation replaced (ADR 0008
    §6); a consolidation's or a wallet gift's fee basis (`fees`). An acquisition's lot is the event
    itself. A disposal or transfer says how its lots were chosen (`method`): the standing method (FIFO,
    the engine's only one), the user's specific identification, or the coins a wallet transaction spends
    (ADR 0041); whether FIFO was the account's standing order rather than the FIFO fallback
    (`standing_order`); whether that choice was late (`late`, with the standing method's figures: ADR 0008
    §4, ADR 0040); whether the user's choice went stale and FIFO was taken instead (`stale`, ADR 0044),
    with the choice dropped (`dropped_picks` and `dropped_at`, when the caller gives it); and whether
    automatic mode set the stored choice aside (`ignored_by_automatic`, ADR 0021 §1). `txid` is the
    event's transaction, when the caller gives one, or a wallet transaction's own."""

    event: Event
    kind: str  # the event's kind, or "wallet_tx", "received" or "opening_allocation"
    allocations: tuple[Allocation, ...] = ()
    gifts: tuple[GiftGiven, ...] = ()
    moves: tuple[Moved, ...] = ()
    created: tuple[Lot, ...] = ()
    draws: tuple[Drawn, ...] = ()
    replaced: tuple[Lot, ...] = ()
    method: Method | None = None
    late: LateIdentification | None = None
    stale: bool = False
    standing_order: bool = False  # FIFO was the account's standing order, not the fallback
    dropped_picks: tuple[Pick, ...] | None = None  # a stale event's choice, which wasn't used
    dropped_at: datetime | None = None  # and when it was made
    ignored_by_automatic: bool = False  # automatic mode didn't use the stored choice (ADR 0021 §1)
    txid: str | None = None
    # where a consolidation's or a wallet gift's fee basis went: onto which lot, or lost (ADR 0043)
    fees: tuple[FeeBasis, ...] = ()


@dataclass(frozen=True)
class AuditTrail:
    tax_year: int
    movements: tuple[Movement, ...]  # in the engine's order
    replay_stopped: str | None = None
    late: tuple[LateIdentification, ...] = ()  # every late warning, as on Form 8949
    opening_late: tuple[LateOpening, ...] = ()  # opening allocations recorded late (T-508)
    opening_differs: tuple[OpeningDiffers, ...] = ()  # allocated basis by date not the replaced
    pool: tuple[PoolLot, ...] = ()  # wallet lots on no coin at the end: probably a duplicate or a sale
    not_recorded: tuple[str, ...] = NOT_RECORDED
    ruleset: str = RULESET
    positions: tuple[str, ...] = POSITIONS


type Dropped = tuple[tuple[Pick, ...], datetime]  # a stored choice's picks, and when it was made


def audit_trail(  # noqa: PLR0913 - the events, the run, the year and what only the caller knows
    events: Sequence[Event],
    result: Result,
    tax_year: int,
    *,
    blocking: Sequence[object],
    stale: Sequence[str] = (),
    dropped: Mapping[str, Dropped] | None = None,
    automatic: Sequence[str] = (),
    standing: Mapping[str, str] | None = None,
    txids: Mapping[str, str] | None = None,
) -> AuditTrail | Blocked:
    """The tax year's events in the engine's order, each with the lot movements the engine recorded for
    it (`Movement`), and the run's warnings: every late choice, a stopped replay (ADR 0040), a late or
    differing opening allocation, and leftover pool lots (ADR 0041 §4); or why it can't be built (the
    engine's blocking conditions of any year and the caller's, as for `form_8949`). `result` is the
    engine's run of every event (`events`, checked). `stale` names the disposals and transfers whose
    stored choice the caller dropped as stale, so the engine took FIFO for them (ADR 0044), and
    `dropped` each one's dropped choice; `automatic` those whose stored choice automatic mode didn't use
    (ADR 0021 §1). `standing` is the standing method of each account the run was given one for (the
    engine's `methods`), and `txids` the transaction of each event that has one. While anything blocks,
    only their shapes are checked: their ids are checked against the run on the way to a trail."""
    rules_for(tax_year)
    _check_blocking(blocking)
    _check_run(result, events)
    dropped = {} if dropped is None else dropped
    standing = {} if standing is None else standing
    txids = {} if txids is None else txids
    _check_shapes(stale, dropped, automatic, standing, txids)
    if result.blocking or blocking:
        return Blocked((*result.blocking, *blocking))
    _check_choices(result, stale, dropped, automatic, txids)
    index = _Index.of(result)
    late = {w.disposal: w for w in result.late}
    caller = _Caller(set(stale), dropped, set(automatic), standing, txids)
    movements = tuple(_movement(e, index, late, caller) for e in result.events if e.on.year == tax_year)
    return AuditTrail(
        tax_year,
        movements,
        result.replay_stopped,
        tuple(result.late),
        result.opening_late,
        result.opening_differs,
        result.pool,
    )


def _check_shapes(stale: object, dropped: object, automatic: object, standing: object, txids: object) -> None:
    for ids, what in ((stale, "stale"), (automatic, "automatic")):
        if not isinstance(ids, tuple | list) or not all(isinstance(s, str) for s in ids):
            raise EngineError(f"{what} is a list or tuple of event ids")
    if not isinstance(dropped, Mapping) or not all(
        isinstance(k, str) and _is_dropped(v) for k, v in dropped.items()
    ):
        raise EngineError("dropped maps stale events to their picks and when they were made")
    if not isinstance(standing, Mapping) or not all(
        isinstance(k, str) and v == "fifo" for k, v in standing.items()
    ):
        raise EngineError("standing maps accounts to their standing method, FIFO")
    if not isinstance(txids, Mapping) or not all(
        isinstance(k, str) and _is_txid(v) for k, v in txids.items()
    ):
        raise EngineError("txids maps events to their txids, 64 lowercase hex digits")


def _is_dropped(value: object) -> bool:
    if not isinstance(value, tuple) or len(value) != 2:
        return False
    picks, at = value
    return (
        isinstance(picks, tuple)
        and len(picks) > 0
        and all(isinstance(p, Pick) for p in picks)
        and isinstance(at, datetime)
        and at.tzinfo is not None
    )


def _is_txid(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= set("0123456789abcdef")


def _check_choices(
    result: Result,
    stale: Sequence[str],
    dropped: Mapping[str, Dropped],
    automatic: Sequence[str],
    txids: Mapping[str, str],
) -> None:
    """The caller's ids against the run: a dropped or unused choice is a disposal's or transfer's that
    took FIFO, a dropped choice a stale event's, and a txid an event's."""
    choosing = {e.id: e for e in result.events if isinstance(e, Disposal | Transfer)}
    for s in stale:
        if s not in choosing or choosing[s].picks is not None:
            raise EngineError(f"event {s!r}: a stale choice is a disposal's or transfer's, taking FIFO")
    for d in dropped:
        if d not in stale:
            raise EngineError(f"event {d!r}: a dropped choice is a stale event's")
    for a in automatic:
        if a not in choosing or choosing[a].picks is not None or a in stale:
            raise EngineError(
                f"event {a!r}: a choice automatic mode didn't use is a disposal's or transfer's,"
                " taking FIFO, and not a stale one"
            )
    ids = {e.id for e in result.events}
    for t in txids:
        if t not in ids:
            raise EngineError(f"event {t!r}: a txid is an event's of the run")


@dataclass(frozen=True)
class _Caller:
    """What only the caller knows about the run's choices and transactions (see `audit_trail`)."""

    stale: set[str]
    dropped: Mapping[str, Dropped]
    automatic: set[str]
    standing: Mapping[str, str]
    txids: Mapping[str, str]


@dataclass(frozen=True)
class _Index:
    """The run's records by the event they belong to, each list in the run's order, so the trail is
    built in one pass over them (#387). Each record is kept with its position in the run, so records
    of several events (a wallet transaction's leaving events) merge back into the run's order."""

    allocations: dict[str, list[tuple[int, Allocation]]]
    gifts: dict[str, list[tuple[int, GiftGiven]]]
    moves: dict[str, list[tuple[int, Moved]]]
    created: dict[str, list[tuple[int, Lot]]]  # by the lot's own id
    draws: dict[str, list[tuple[int, Drawn]]]
    replaced: dict[str, list[tuple[int, Lot]]]  # by account
    fees: dict[str, list[tuple[int, FeeBasis]]]  # by the wallet transaction's or gift's id

    @staticmethod
    def of(result: Result) -> _Index:
        return _Index(
            _by(result.allocations, lambda a: a.disposal),
            _by(result.gifts, lambda g: g.disposal),
            _by(result.moves, lambda m: m.transfer),
            _by(result.created, lambda lot: lot.id),
            _by(result.draws, lambda d: d.received),
            _by(result.replaced, lambda lot: lot.account),
            _by(result.fees, lambda f: f.event),
        )


def _by[T](records: Iterable[T], key: Callable[[T], str]) -> dict[str, list[tuple[int, T]]]:
    out: dict[str, list[tuple[int, T]]] = {}
    for position, record in enumerate(records):
        out.setdefault(key(record), []).append((position, record))
    return out


def _of[T](index: Mapping[str, list[tuple[int, T]]], ids: Iterable[str]) -> tuple[T, ...]:
    """The records of `ids`, in the run's order."""
    found = [entry for i in ids for entry in index.get(i, ())]
    found.sort(key=lambda entry: entry[0])
    return tuple(record for _, record in found)


def _movement(e: Event, index: _Index, late: Mapping[str, LateIdentification], caller: _Caller) -> Movement:
    if isinstance(e, Acquisition):
        return Movement(e, e.kind, txid=caller.txids.get(e.id))
    if isinstance(e, OpeningAllocation):
        # an account has one opening allocation at most (the engine refuses a second)
        return Movement(e, "opening_allocation", replaced=_of(index.replaced, (e.account,)))
    if isinstance(e, Received):
        return Movement(e, "received", draws=_of(index.draws, (e.id,)), txid=caller.txids.get(e.id))
    if isinstance(e, WalletTx):
        # a transaction with further leaving events (`also`) blocks (ADR 0041 §3), and the engine figures
        # each of them by FIFO provisionally (#293): their records are listed here all the same
        leaving = [x.id for x in (e.leaving, *e.also) if x is not None]
        fees = _of(index.fees, (e.id, *leaving))  # a consolidation's by the transaction, a gift's by itself
        return Movement(e, "wallet_tx", *_parts(index, leaving), method="coins", txid=e.txid, fees=fees)
    allocations, gifts, moves = _parts(index, [e.id])
    created = _of(index.created, (f"{e.id}{UNRECORDED}",))
    fifo = e.picks is None
    method: Method = "fifo" if fifo else "specific_identification"
    choice = caller.dropped.get(e.id)
    return Movement(
        e,
        e.kind,
        allocations,
        gifts,
        moves,
        created,
        method=method,
        late=late.get(e.id),
        stale=e.id in caller.stale,
        standing_order=fifo and caller.standing.get(e.account) == "fifo",
        dropped_picks=None if choice is None else choice[0],
        dropped_at=None if choice is None else choice[1],
        ignored_by_automatic=e.id in caller.automatic,
        txid=caller.txids.get(e.id),
        fees=_of(index.fees, (e.id,)),
    )


def _parts(
    index: _Index, ids: Sequence[str]
) -> tuple[tuple[Allocation, ...], tuple[GiftGiven, ...], tuple[Moved, ...]]:
    return (_of(index.allocations, ids), _of(index.gifts, ids), _of(index.moves, ids))


def _check_run(result: Result, events: Sequence[Event]) -> None:
    if result.events != tuple(events):
        raise EngineError("result is the engine's run of these events: it took others")


def _value(lot: str, sats: int, price: Decimal) -> Decimal:
    try:
        return value_of(sats, price)
    except (TypeError, ValueError):
        raise EngineError(f"lot {lot!r}: its value at that price is too large") from None


def _check_blocking(blocking: object) -> None:
    if not isinstance(blocking, tuple | list):
        raise EngineError("blocking is a list or tuple of the caller's blocking conditions")


def _usd(value: Decimal, what: str) -> Decimal:
    try:
        return usd(value)
    except (TypeError, ValueError) as e:
        raise EngineError(f"{what}: {e}") from None
