"""The reports (PLAN §8, M7; ADR 0011, ADR 0040, ADR 0044; THREAT_MODEL T-501, T-507, T-508, T-509,
T-510): `tax.reports`' builders over one ledger run (`services.ledger.Ledger`) per report.

- **Form 8949's sale facts.** Until the user can enter a disposal's form facts (no override or broker
  figures yet), each disposal's `Sale` comes from its account, with ADR 0011's defaults
  (`Sale.default`): a self-custody wallet's disposals are on-chain (I/L from 2025), and a custodial
  account's sales exchange sales (H/K from 2025, C/F before). A spend from a custodial account is sent
  straight out, so it is on-chain (ADR 0043): I/L, unless the account issues Form 1099-DA
  (`issues_1099da`, set when the account is created, off by default), which is taken to report it, so
  H/K from 2025. An exchange that issues no 1099-DA still gets H/K for its sales until a disposal's box
  can be overridden (#360). So no row is in G/J (basis reported) and none carries an override reason
  or a broker review flag.
- **Blocking** (PLAN §7; T-207, T-506, T-509): what blocks the ledger's run, as `GET /api/ledger`
  shows it (`Run.blocking`: the engine's conditions, a wallet transaction's named by its leaving event,
  then the ledger's own checks of coin-traced wallets' chain data, an unconfirmed transaction
  included, ADR 0041), and the stored events built on a transaction a reorg removed while the review
  queue holds it (`Reorged`). Unconfirmed transactions only the mempool holds block their traced
  wallets from the chain jobs' last mempool pass, and so does a traced wallet with a script no
  holding pass covered; offline, no pass runs and none blocks. A blocking
  condition of any year blocks every report (`Blocked`).
- **Stale choices** (ADR 0044, #323): every report, blocked or not, lists each event whose stored
  choice of lots the engine couldn't apply (`Stale`), with the warning that the user's identification
  wasn't used and the method that was: the account's FIFO standing order, or FIFO otherwise (the
  ledger passes no other method).
- **Holdings** as of a date are the lots the engine's run up to that date left (`ledger.run_upto`),
  blocked by anything that blocks the whole run, and without a price (no value or unrealized gain).
  `holdings_today` takes the date from the injected clock in the run's time zone (the sell planner's
  "today", PLAN §7).
- **Income** rows name no source yet.
- **The audit trail** (`audit_trail`) is the tax year's events with the lot movements the engine
  recorded for each, and the events whose choice went stale marked as taking FIFO, with the choice
  dropped (ADR 0044); those whose stored choice automatic mode didn't use (ADR 0021 §1); whether FIFO
  was the account's standing order; and each stored event's txid (T-503). It is blocked as every
  report is.
- **The envelope** (PLAN §8; T-503, T-507): every report, blocked or not, carries the app version
  (`domain.version`), the settings that decide its tax treatment (`Settings`: the time zone tax dates
  are taken in, and each account's kind, standing order, automatic mode and 1099-DA flag), the rule
  set (the built report's own; `tax.rules.RULESET` for a blocked one, which is every supported year's,
  so known before the run), the input hash (`input_hash`) and its format (`input_hash_format`), and the
  situations the app doesn't handle (`UNSUPPORTED`). The settings and the hash come from the same ledger
  run, so the same snapshot of the user DB, as the report's figures.

An engine refusal, of the run or of a builder, is the fixed message `ledger.refused` gives (T-403). An
input the hash can't serialize one way (`input_hash`'s `_Unhashable`, and only that) is its own fixed
message, `HASH_REFUSED` (T-403): the stored rows passed storage's re-read check (T-408), so it is the
app's fault, not damage a restore would fix. It is logged by the refused value's type name only.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, fields, is_dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Final, Literal, Protocol
from zoneinfo import ZoneInfo

from coinacct.domain.version import APP_VERSION
from coinacct.services.imports import ImportRefused
from coinacct.services.ledger import (
    AfterTheFact,
    Ledger,
    Run,
    Unchecked,
    UncheckedCoin,
    UncheckedWallet,
    named,
    refused,
    run_upto,
    standing_methods,
)
from coinacct.storage.accounts import AccountKind
from coinacct.storage.accounts import Method as StandingOrder
from coinacct.storage.events import Choice
from coinacct.tax import engine
from coinacct.tax import reports as builders
from coinacct.tax.engine import (
    Acquisition,
    Disposal,
    Event,
    LateIdentification,
    LateOpening,
    OpeningAllocation,
    OpeningDiffers,
    Pick,
    Received,
    Transfer,
    WalletTx,
)
from coinacct.tax.reports import (
    POSITIONS,
    AuditTrail,
    Blocked,
    Form8949,
    Holdings,
    IncomeSummary,
    Movement,
    Row,
    Sale,
    Term,
    Total,
    YearSummary,
)
from coinacct.tax.rules import FIRST_YEAR, LAST_YEAR, RULESET, y2024

# the builders' result types are re-exported for the API, which imports only services (architecture §2)
__all__ = [
    "FIRST_YEAR",
    "HASH_REFUSED",
    "LAST_YEAR",
    "POSITIONS",
    "UNSUPPORTED",
    "YEAR_REFUSED",
    "AccountSettings",
    "Acquisition",
    "AuditTrail",
    "Blocked",
    "Disposal",
    "Form8949",
    "Holdings",
    "IncomeSummary",
    "LateIdentification",
    "LateOpening",
    "Movement",
    "OpeningAllocation",
    "OpeningDiffers",
    "Received",
    "Reorged",
    "ReorgedTx",
    "Report",
    "Reports",
    "Row",
    "Sale",
    "Settings",
    "Stale",
    "Term",
    "Total",
    "Transfer",
    "WalletTx",
    "YearSummary",
    "input_hash",
    "sales",
    "settings",
]

log = logging.getLogger(__name__)

YEAR_REFUSED: Final = f"a tax year is a whole number from {FIRST_YEAR} to {LAST_YEAR}"
# the fixed refusal when the report's input can't be hashed (T-403): a bug to report, not a restore
HASH_REFUSED: Final = "this report's input can't be recorded in its input hash: please report this as a bug"
_WARNING: Final = (
    "your choice of lots for this event couldn't be applied, so it wasn't used: {} was used instead"
)


@dataclass(frozen=True, slots=True)
class Reorged:
    """Blocking: a stored event built on a transaction a reorg removed, still in the review queue."""

    event: int


@dataclass(frozen=True, slots=True)
class ReorgedTx:
    """Blocking: a transaction a reorg removed, still in the review queue, that no stored event names (a
    received coin's, or a link's; T-506, ADR 0041 §5)."""

    txid: str


@dataclass(frozen=True, slots=True)
class Stale:
    """An event whose stored choice of lots went stale and took the standing method (ADR 0044)."""

    event: int
    standing_order: bool  # the account's FIFO standing order, or else the FIFO fallback
    method: Literal["fifo"] = "fifo"  # the only standing method the ledger passes

    @property
    def warning(self) -> str:
        used = "the account's FIFO standing order" if self.standing_order else "FIFO"
        return _WARNING.format(used)


# The situations the app doesn't handle, shown on every report so none is silently mis-reported (T-507).
# Each is out of scope for v1 (PLAN §7, "Out of scope for v1"; T-507's examples), or a tax year without
# a rule set (T-507: "anything outside the supported rules"; `tax/rules`, which the report routes refuse).
# The cases that block a report instead (PLAN §7's blocking conditions: ADR 0041 §3, ADR 0043) are listed
# in `blocked` when they apply, so they aren't repeated here.
UNSUPPORTED: Final[tuple[str, ...]] = (
    "lost or stolen coins (PLAN §7)",
    "forks and airdrops (PLAN §7)",
    "state taxes: only US federal tax is figured (PLAN §7)",
    "gift-tax basis adjustments under §1015(d) (PLAN §7)",
    f"tax years outside {FIRST_YEAR} to {LAST_YEAR}, which have no rule set (tax/rules)",
)

# The forks and airdrops of bitcoin came in a wave: Bitcoin Cash split on 2017-08-01 (block 478558), Bitcoin
# Gold on 2017-10-24 (block 491407), Bitcoin Diamond in November 2017, and others into early 2018, the last
# widely credited being Bitcoin Private's snapshot (block 511346, 2018-02-28 17:57 UTC; a position: later
# ones are left out). Bitcoin SV split from Bitcoin Cash in 2018, so its holders were Bitcoin Cash's. A tax
# date is in the user's zone, where that moment can be 2018-03-01, so the window takes in that day too.
LAST_FORK_DAY: Final = date(2018, 3, 1)
FORK_SUGGESTED: Final = (
    "Some of your bitcoin was acquired on or before 2018-03-01. If you still held it during the forks of "
    "2017 and early 2018 (Bitcoin Cash on 2017-08-01, Bitcoin Gold on 2017-10-24, and others), you may have "
    "received forked or airdropped coins, Bitcoin SV among them through Bitcoin Cash. They aren't "
    "supported: any income from receiving them, and their sales, aren't in these reports."
)
GIFT_SUGGESTED: Final = (
    "You received bitcoin as a gift that may have been worth more than the donor's basis. If the donor paid "
    "gift tax on it, part of that tax may increase your basis under §1015(d), which isn't supported: these "
    "reports add no gift-tax increase to any basis."
)


def suggested(run: Run) -> tuple[str, ...]:
    """The unsupported situations the stored data suggests may apply (PLAN §7: "the UI warns if they seem to
    apply"; T-507), as fixed text. Forked coins: when anything reached the user on or before
    `LAST_FORK_DAY` (a purchase or other acquisition, a gift by the day it was received, a coin
    received from outside, a 2025 opening lot by the day it reached the user, or a withdrawal's sats
    with no lots, by the date the user gave them); whether it was still held then isn't checked, so
    the text says "if". A gift-tax basis adjustment: when a gift was received that may have been worth
    more than the donor's basis, the only case §1015(d)(6) gives an increase (a `gift_in` whose basis
    or value is unknown, or whose value is above its basis; an opening lot received as a gift with no
    loss basis, which it has only when the value was below the donor's basis). The opening-lot signals
    take effect once opening allocations reach the run (#293). Lost or stolen coins and state taxes
    leave nothing in the data to go by: a coin-traced wallet's coins leaving with no event block the
    reports already (`unclassified_output`), and the unsupported list names both on every report."""
    acquired = [e.on for e in run.inputs if isinstance(e, engine.Acquisition | engine.Received)]
    lots = [lot for e in run.inputs if isinstance(e, engine.OpeningAllocation) for lot in e.lots]
    acquired += [lot.received or lot.acquired for lot in lots]  # a gift's: when the user got it
    acquired += [
        e.missing_acquired for e in run.inputs if isinstance(e, engine.Transfer) and e.missing_acquired
    ]
    gift = any(
        e.basis is None or e.fmv is None or e.fmv > e.basis
        for e in run.inputs
        if isinstance(e, engine.Acquisition) and e.kind == "gift_in"
    ) or any(lot.received is not None and lot.loss_basis is None for lot in lots)
    return (FORK_SUGGESTED,) * any(d <= LAST_FORK_DAY for d in acquired) + (GIFT_SUGGESTED,) * gift


@dataclass(frozen=True, slots=True)
class AccountSettings:
    """An account's settings that decide its tax treatment: its kind and 1099-DA flag pick a disposal's
    Form 8949 box (`sales`), its standing order and automatic mode which lots leave (ADR 0021 §1)."""

    id: int
    kind: AccountKind
    standing_method: StandingOrder | None  # None: no standing order, so the statutory FIFO fallback
    automatic: bool
    issues_1099da: bool


@dataclass(frozen=True, slots=True)
class Settings:
    """The stored settings a report's figures depend on, from the ledger run's snapshot (T-507)."""

    time_zone: str  # the IANA zone an event's tax date is taken in (PLAN §7)
    confirmations: int  # the threshold below which a wallet transaction blocks (T-207, ADR 0041 §5)
    accounts: tuple[AccountSettings, ...]


# The input hash's format: changed whenever what it covers, or how it is serialized, changes.
_HASH_FORMAT: Final = 11  # 2: coin tracing's input (ADR 0041); 3: the threshold and the ledger's checks;
# 4: chain places, recorded times and the chain-order blocks (ADR 0046); 5: the received coins' blocks
# and the reorged txids no event names; 6: the unnamed wallet transactions' blocks (`spends`); 7: the
# wallets whose unconfirmed transactions the last mempool pass couldn't check; 8: each chain place's block
# time override (ADR 0046 §6), the overrides that no longer hold (`override_stale`), and every holding
# override's stored record (`Run.overrides`: id, txid, block, time and when it was made); 9: coin
# tracing's change-log rows (`Run.tracing_log`: tracking starts, links and the whole-wallet FIFO setting);
# 10: a wallet's `scan_incomplete` block (ADR 0048, #465); 11: the after-the-fact marks
# (`Run.after_the_fact`, ADR 0050), which also rest on chain data a blocked run's other inputs may not carry


@dataclass(frozen=True, slots=True)
class Report[T]:
    """A report, or why it can't be built, with every stale choice's warning, automatic mode's unused
    choices (ADR 0021 §1), and the envelope every report carries (PLAN §8, T-503, T-507)."""

    report: T | Blocked
    stale: tuple[Stale, ...]
    automatic: tuple[int, ...]
    settings: Settings
    input_hash: str
    input_hash_format: int = _HASH_FORMAT
    app_version: str = APP_VERSION
    ruleset: str = RULESET  # the built report's; a blocked one's every supported year's (`_report`)
    unsupported: tuple[str, ...] = UNSUPPORTED
    # coin tracing records entered after the chain had settled what they change (ADR 0041 §5): marked
    after_the_fact: tuple[AfterTheFact, ...] = ()
    # the unsupported situations the data suggests may apply (`suggested`; T-507)
    suggested: tuple[str, ...] = ()


class _Ruled(Protocol):
    """A built report: each names the rule set it was figured under."""

    @property
    def ruleset(self) -> str: ...


def settings(run: Run) -> Settings:
    """The run's tax-affecting settings (see `Settings`), accounts in id order."""
    return Settings(
        run.time_zone,
        run.confirmations,
        tuple(
            AccountSettings(a.id, a.kind, a.standing_method, a.automatic, a.issues_1099da)
            for a in sorted(run.tax_accounts, key=lambda a: a.id)
        ),
    )


class _Unhashable(TypeError):
    """A value the input hash can't serialize one way: raised by `_canonical` and its helpers only, so
    `Reports._report` refuses this and lets every other `TypeError` (a bug) propagate. `kind` is the
    value's type name, never the value."""

    def __init__(self, message: str, kind: str) -> None:
        super().__init__(message)
        self.kind = kind


def _canonical(value: object) -> object:
    """`value` as plain JSON values, each kind of value one way only. A dataclass (an engine event or
    pick, or a setting) is its type's name and every field, so a field added later is covered too;
    anything else, such as a float, is refused rather than serialized loosely.

    Every `Decimal` in the engine's input is a USD amount (sats are ints; no BTC amount is a Decimal),
    and storage gives each one in exact cents at
    one exponent: an event's `usd`, `fmv` and `missing_basis` are written as `str(signed_usd(...))`,
    which quantizes to the cent and maps -0.00 to 0.00 (`storage.events._row`; an opening allocation's
    lots' `basis` and `loss_basis` as `str(usd(...))`, `_lot_row`), and a stored row is read
    back only if writing it again gives the same text (`storage.events._event`, T-408), so "10" or
    "-0.00" is refused as damage; `Decimal("10.00")` keeps exponent -2. The ledger passes them to the
    engine unchanged (`ledger.engine_events`; an opening lot's through `usd` again, `ledger._arrival`),
    so `str` serializes equal amounts alike. A `Decimal` not in that form, two fractional digits and no
    negative zero, is refused rather than hashed apart from an equal one (no format change for this:
    every amount it took before it takes the same way).
    Bytes (a traced output's script) are lowercase hex."""
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, Decimal):
        if value.as_tuple().exponent != -2 or (value.is_zero() and value.is_signed()):
            raise _Unhashable(
                "the input hash takes USD amounts in exact cents, written one way, only", "Decimal"
            )
        return {"decimal": str(value)}
    if isinstance(value, bytes):
        return {"hex": value.hex()}
    if isinstance(value, date):  # a datetime is a date too
        return _day_or_moment(value)
    if isinstance(value, tuple | list):
        return [_canonical(v) for v in value]
    if is_dataclass(value):
        named = {f.name: _canonical(getattr(value, f.name)) for f in fields(value)}
        return {"type": type(value).__name__, "fields": named}
    kind = type(value).__name__
    raise _Unhashable(f"the input hash can't take a {kind}", kind)


def _day_or_moment(value: date) -> dict[str, str]:
    if not isinstance(value, datetime):
        return {"date": value.isoformat()}
    if value.tzinfo is None:
        raise _Unhashable("the input hash takes timezone-aware moments only", "datetime")
    return {"at": value.astimezone(UTC).isoformat()}


def input_hash(run: Run) -> str:
    """SHA-256 (hex) of the canonical JSON of what the run's reports were figured from (PLAN §8, T-503):

    - the engine's input as the ledger built it (`Run.inputs`: every event with its tax date, sats,
      dollar figures, and the picks and time of each choice the engine applied), and the standing
      methods passed with it (`standing_methods`)
    - the tax-affecting settings (`settings`: the time zone, the confirmation threshold and each
      account's)
    - every stored choice of lots (`Run.chosen`), the ones set aside as stale or by automatic mode too
    - each stored event's txid (`Run.txids`) and the events a reorg's review queue holds (`Run.reorged`),
      and the queued txids no event names (`Run.reorged_txids`)
    - every block time override that holds, applied or stale, as stored (`Run.overrides`: its id, txid,
      the block it was set against, its time and when it was made; ADR 0046 §6)
    - coin tracing's change log (`Run.tracing_log`, ADR 0041 §5): every row recording a tracking start,
      a link or the whole-wallet FIFO setting, set, replaced or removed, with its id, time, subject,
      before and after (as the log stores them) and origin, so a removed link or a changed start
      changes the hash even where the current records are the same
    - coin tracing's input (ADR 0041): each coin-traced wallet's tracking start (`Run.wallets`), and,
      inside the events above, the lot links (`Coin`), each wallet transaction's inputs and outputs from
      the chain cache, and the coins received from outside (`Received`); each chain event's place
      (height, position in block, block time, and the user's block time override), and each event's
      recorded time (`raw_at`) beside its ordering moment (ADR 0046)
    - what the ledger's own chain checks block (`Run.unchecked`: a bad or ambiguous link, an
      unconfirmed or untraceable transaction, an override that no longer holds, a chain-order or date
      block with the other event it names, and a received transaction it can't pass, `UncheckedCoin`),
      so a blocked run and an unblocked one never share a hash

    Not covered yet: price rows (no report reads a price yet); the time-zone database's version (#316);
    and a disposal's form facts, which come from the account settings above until they can be entered. The
    report's own parameter (its tax year or date), the app version and the rule set are shown beside the
    hash, not in it; its format (`_HASH_FORMAT`) is in it and shown beside it as `input_hash_format`. A
    blocked report carries all of these too. The hash holds no file path, only the ledger's values, ids
    and the zone's IANA name, and reveals no input on its own: it can only confirm a guess at the complete
    input, or a guess at one part of it, given the rest (as the audit trail shows).

    A value it can't serialize one way raises `_Unhashable`, a `TypeError` (see `_canonical`).
    """
    return hashlib.sha256(_payload(run).encode("ascii")).hexdigest()


def _payload(run: Run) -> str:
    """The canonical JSON text `input_hash` digests."""
    payload = {
        "format": _HASH_FORMAT,
        "settings": _canonical(settings(run)),
        "methods": _canonical(sorted(standing_methods(run.tax_accounts).items())),
        "events": _canonical(run.inputs),
        "choices": [[i, _canonical(picks), _canonical(at)] for i, (picks, at) in sorted(run.chosen.items())],
        "txids": _canonical(sorted(run.txids.items())),
        "reorged": _canonical(sorted(run.reorged)),
        "reorged_txids": _canonical(sorted(run.reorged_txids)),
        "overrides": _canonical(run.overrides),
        "tracing_log": [
            [r.id, r.at, r.kind, r.subject, r.before, r.after, r.origin] for r in run.tracing_log
        ],
        "after_the_fact": [
            [m.log, m.at, m.kind, m.subject, m.txid, _canonical(m.coin_at)] for m in run.after_the_fact
        ],
        # sorted on keys that never compare None with a number (a `TypeError` would escape `_Unhashable`)
        "unchecked": _canonical(
            sorted(
                (
                    [u.event, u.reason, u.other, u.other_txid]
                    for u in run.unchecked
                    if isinstance(u, Unchecked)
                ),
                key=lambda x: (x[0], x[1], -1 if x[2] is None else x[2], x[3] or ""),
            )
        ),
        "unchecked_coins": _canonical(
            sorted(
                (
                    [u.account, u.txid, u.reason, u.other, u.other_txid, u.spends]
                    for u in run.unchecked
                    if isinstance(u, UncheckedCoin)
                ),
                key=lambda x: (x[0], x[1], x[2], -1 if x[3] is None else x[3], x[4] or "", x[5]),
            )
        ),
        "unchecked_wallets": _canonical(
            sorted([u.account, u.reason] for u in run.unchecked if isinstance(u, UncheckedWallet))
        ),
        "wallets": None
        if run.wallets is None
        else [[account, _canonical(w)] for account, w in sorted(run.wallets.items())],
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def sales(run: Run, tax_year: int) -> dict[str, Sale]:
    """The tax year's disposals' sale facts, by their account (see the module docstring)."""
    kinds = {str(a.id): a for a in run.tax_accounts}
    out: dict[str, Sale] = {}
    for e in _disposals(run.inputs):
        account = kinds.get(e.account)
        if e.on.year != tax_year or account is None:
            continue  # an unknown account leaves the disposal without facts: the builder names it
        if account.kind == "self_custody":
            out[e.id] = Sale.default("onchain", tax_year)
        elif e.kind != "spend":
            out[e.id] = Sale.default("exchange", tax_year)  # ADR 0011: H/K from 2025, C/F before
        elif account.issues_1099da and tax_year > y2024.LAST_YEAR:
            out[e.id] = Sale("onchain", reported=True)  # ADR 0043: a 1099-DA reports it, so H/K
        else:
            out[e.id] = Sale.default("onchain", tax_year)  # ADR 0043: sent straight out, I/L
    return out


def _disposals(inputs: Sequence[Event]) -> Iterator[Disposal]:
    """Every disposal in the engine's input, a coin-traced wallet's included: those go in as the
    leaving events of their wallet transactions (ADR 0041 §2)."""
    for e in inputs:
        if isinstance(e, Disposal):
            yield e
        elif isinstance(e, WalletTx):
            yield from (d for d in (e.leaving, *e.also) if isinstance(d, Disposal))


def _stale(run: Run) -> tuple[Stale, ...]:
    account = {e.id: e.account for e in run.inputs}
    fifo = standing_methods(run.tax_accounts)
    return tuple(Stale(i, account.get(str(i)) in fifo) for i in run.stale)


def _dropped(choice: tuple[tuple[Choice, ...], datetime]) -> builders.Dropped:
    """A stale event's stored choice, as the engine's picks, for the audit trail (ADR 0044)."""
    picks, identified_at = choice
    return tuple(Pick(c.lot, c.sats) for c in picks), identified_at


def _checked_year(tax_year: object) -> int:
    if type(tax_year) is not int or not FIRST_YEAR <= tax_year <= LAST_YEAR:
        raise ImportRefused(YEAR_REFUSED)
    return tax_year


class Reports:
    """The reports over the ledger's run of everything stored, for the API's report routes."""

    def __init__(self, ledger: Ledger, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._ledger = ledger
        self._now = now  # an aware datetime: the clock "today" is read from

    def form_8949(self, tax_year: int) -> Report[Form8949]:
        year = _checked_year(tax_year)
        return self._report(
            lambda run, blocking: builders.form_8949(
                named(run.result), sales(run, year), year, blocking=blocking
            )
        )

    def income(self, tax_year: int) -> Report[IncomeSummary]:
        year = _checked_year(tax_year)
        return self._report(
            lambda run, blocking: builders.income_summary(
                run.inputs, named(run.result), year, blocking=blocking
            )
        )

    def summary(self, tax_year: int) -> Report[YearSummary]:
        year = _checked_year(tax_year)
        return self._report(
            lambda run, blocking: builders.year_summary(
                run.inputs, named(run.result), year, blocking=blocking
            )
        )

    def audit_trail(self, tax_year: int) -> Report[AuditTrail]:
        year = _checked_year(tax_year)
        return self._report(
            lambda run, blocking: builders.audit_trail(
                run.inputs,
                named(run.result),
                year,
                blocking=blocking,
                stale=[str(i) for i in run.stale],
                dropped={str(i): _dropped(run.chosen[i]) for i in run.stale},
                automatic=[str(i) for i in run.automatic],
                standing=standing_methods(run.tax_accounts),
                # a coin-traced wallet's spend goes in as its transaction, which carries its own txid
                txids={str(i): txid for i, txid in run.txids.items() if str(i) in {e.id for e in run.inputs}},
            )
        )

    def holdings(self, as_of: date) -> Report[Holdings]:
        if type(as_of) is not date:
            raise ImportRefused("holdings are as of a date")
        return self._report(
            lambda run, blocking: builders.holdings(
                run.inputs, named(run.result), named(run_upto(run, as_of)), as_of, blocking=blocking
            )
        )

    def holdings_today(self) -> Report[Holdings]:
        """The holdings on today's date in the time zone the run takes tax dates in (PLAN §7), from the
        same snapshot: what a sale now would fall on, for the sell planner. The report names the date."""

        def build(run: Run, blocking: list[object]) -> Holdings | Blocked:
            today = self._now().astimezone(ZoneInfo(run.time_zone)).date()
            return builders.holdings(
                run.inputs, named(run.result), named(run_upto(run, today)), today, blocking=blocking
            )

        return self._report(build)

    def _report[T: _Ruled](self, build: Callable[[Run, list[object]], T | Blocked]) -> Report[T]:
        run = self._ledger.run()
        blocking: list[object] = [
            *run.unchecked,
            *(Reorged(i) for i in run.reorged),
            *(ReorgedTx(t) for t in run.reorged_txids),
        ]
        try:
            built = build(run, blocking)
        except engine.EngineError as e:
            raise refused(e) from None
        try:
            digest = input_hash(run)
        except _Unhashable as e:  # only the hash's own refusal; any other TypeError is a bug, raised
            # a fixed line naming only the value's type, never the value (T-403)
            log.warning("a report was refused: its input hash can't take a %s", e.kind)
            raise ImportRefused(HASH_REFUSED) from None
        # one rule set covers every supported year, so a blocked report carries that one (T-503)
        ruleset = RULESET if isinstance(built, Blocked) else built.ruleset
        return Report(
            built,
            _stale(run),
            run.automatic,
            settings(run),
            digest,
            ruleset=ruleset,
            after_the_fact=run.after_the_fact,
            suggested=suggested(run),
        )
